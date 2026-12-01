#!/usr/bin/env python3
"""Mount MARS credentials for official Helm workloads configured to use them."""

import os
import re
import sys

import yaml

MOUNT = {'name': 'mars-secrets', 'mountPath': '/run/mars-secrets', 'readOnly': True}
KEYS = ('mars_team_token', 'mars_session_signing_key', 'mars_init_api_key')
TEAM_TOKEN_ENV = 'DO_MARS_TEAM_TOKEN_FILE'
# Optional gateway preconnect (docs/GATEWAY_PRECONNECT.md): a dedicated Secret
# holding only the prepare token, never a key of the MARS Secret above.
PREPARE_MOUNT = {
    'name': 'mars-gateway-prepare',
    'mountPath': '/run/mars-gateway-prepare',
    'readOnly': True,
}
PREPARE_KEY = 'prepare_token'
PREPARE_URL_KEY = 'prepare_url'
PRECONNECT_ENV = 'DO_MARS_GATEWAY_PRECONNECT'
PRECONNECT_MODE_ENV = 'DO_MARS_GATEWAY_PRECONNECT_MODE'
# The prepare Secret's name, from the same name in the app's values `env`
# (rendered into the container, so later upgrades keep it). Default activation
# requires that durable binding; the shell value is still accepted for an
# explicit opt-in, and both must agree when both are set.
PREPARE_SECRET_ENV = 'MARS_GATEWAY_PREPARE_SECRET'
# Published by the mars-doks release only while its gateway preconnect is on.
ENDPOINT_SUFFIX = '-endpoint'
# The endpoint file is only an availability marker; the destination is the
# durable DO_MARS_GATEWAY_PREPARE_URL from the app's values env.
PREPARE_URL_ENV = 'DO_MARS_GATEWAY_PREPARE_URL'
AUTO_ENV = {
    'DO_MARS_GATEWAY_PREPARE_TOKEN_FILE': PREPARE_MOUNT['mountPath'] + '/' + PREPARE_KEY,
    'DO_MARS_GATEWAY_PREPARE_AVAILABLE_FILE': PREPARE_MOUNT['mountPath'] + '/' + PREPARE_URL_KEY,
}
_DNS_SUBDOMAIN = re.compile(r'^(?=.{1,244}$)[a-z0-9]([-a-z0-9]*[a-z0-9])?(\.[a-z0-9]([-a-z0-9]*[a-z0-9])?)*$')
PROVIDER_ENV = {
    'OH_SANDBOX_KIND': 'openhands.app_server.sandbox.do_mars_sandbox_service.DoMarsSandboxServiceInjector',
    'OH_SANDBOX_SPEC_KIND': 'openhands.app_server.sandbox.do_mars_spec_service.DoMarsSpecServiceInjector',
}


def pod_spec(doc: dict) -> dict | None:
    spec = doc.get('spec') or {}
    if doc.get('kind') == 'CronJob':
        spec = (spec.get('jobTemplate') or {}).get('spec') or {}
    elif doc.get('kind') not in {'Deployment', 'Job'}:
        return None
    return (spec.get('template') or {}).get('spec')


def needs_credentials(container: dict, app_image: str) -> bool:
    return container.get('image') == app_image and any(
        setting.get('name') == TEAM_TOKEN_ENV
        and setting.get('value') == MOUNT['mountPath'] + '/' + KEYS[0]
        for setting in (container.get('env') or [])
    )


def env_value(container: dict, name: str) -> str | None:
    for entry in container.get('env') or []:
        if entry.get('name') == name and 'value' in entry:
            return str(entry['value'])
    return None


def delivers_own_token(container: dict) -> bool:
    """An explicit opt-in that already gets its token another way (its own
    mount or env valueFrom) is left exactly as the values render it."""
    if any(e.get('name') == 'DO_MARS_GATEWAY_PREPARE_TOKEN' for e in container.get('env') or []):
        return True
    path = env_value(container, 'DO_MARS_GATEWAY_PREPARE_TOKEN_FILE') or ''
    return any(
        path.startswith(m.get('mountPath', '').rstrip('/') + '/')
        for m in container.get('volumeMounts') or [] if m.get('mountPath')
    )


def preconnect_plan(container: dict, shell_secret: str | None, secret_name: str) -> tuple[str, str | None]:
    """('off' | 'true' | 'auto', prepare Secret) for one MARS container.

    The mode is DO_MARS_GATEWAY_PRECONNECT_MODE when set, else the legacy
    boolean DO_MARS_GATEWAY_PRECONNECT; with neither, default activation is
    considered. false always wins. true (explicit opt-in) mounts the bound
    Secret as before; without a binding it is left unchanged if it delivers
    its own token, and fails the render otherwise. Default activation needs
    the warm pool explicitly enabled, the durable values binding and a pinned
    DO_MARS_GATEWAY_PREPARE_URL; it never sets the legacy boolean, which
    earlier images parse.
    """
    mode = (env_value(container, PRECONNECT_MODE_ENV) or '').strip().lower() \
        or (env_value(container, PRECONNECT_ENV) or 'auto').strip().lower()
    if mode not in ('auto', 'true', 'false'):
        raise SystemExit(f'mount_mars_secrets: {PRECONNECT_MODE_ENV}/{PRECONNECT_ENV} must be auto, true or false.')
    if mode == 'false':
        return 'off', None
    values_secret = env_value(container, PREPARE_SECRET_ENV)
    if shell_secret and values_secret and shell_secret != values_secret:
        raise SystemExit(f'mount_mars_secrets: {PREPARE_SECRET_ENV} differs between the shell and the values env.')
    prepare = values_secret or shell_secret
    if prepare and not _DNS_SUBDOMAIN.match(prepare):
        raise SystemExit(f'mount_mars_secrets: {PREPARE_SECRET_ENV} is not a valid Secret name.')
    if prepare and prepare == secret_name:
        raise SystemExit('mount_mars_secrets: MARS_GATEWAY_PREPARE_SECRET must be a dedicated Secret.')
    if mode == 'true':
        if prepare:
            return 'true', prepare
        if delivers_own_token(container):
            return 'off', None
        raise SystemExit(
            f'mount_mars_secrets: {PRECONNECT_ENV} is true but its token file is not mounted; set '
            f'{PREPARE_SECRET_ENV} in the OpenHands values env, mount the token yourself, or set it to false.'
        )
    if env_value(container, 'DO_MARS_POOL_ENABLED') != 'true':
        return 'off', None
    if not values_secret:
        if shell_secret:
            raise SystemExit(
                f'mount_mars_secrets: {PREPARE_SECRET_ENV} is set only in the shell. Default preconnect '
                'needs it in the OpenHands values env so later upgrades keep the binding; add it there '
                f'(with a pinned {PREPARE_URL_ENV}), or set {PRECONNECT_MODE_ENV}: "false".'
            )
        return 'off', None
    if not env_value(container, PREPARE_URL_ENV):
        return 'off', None
    return 'auto', prepare


def prepare_volume(mode: str, prepare: str) -> dict:
    if mode == 'true':
        # Unchanged explicit opt-in: the Secret must exist.
        return {
            'name': PREPARE_MOUNT['name'],
            'secret': {
                'secretName': prepare,
                'defaultMode': 0o440,
                'items': [{'key': PREPARE_KEY, 'path': PREPARE_KEY}],
            },
        }
    # Default activation never blocks the pod: both sources are optional. The
    # endpoint exists only while the gateway release has preconnect on.
    return {
        'name': PREPARE_MOUNT['name'],
        'projected': {
            'defaultMode': 0o440,
            'sources': [
                {'secret': {'name': prepare, 'optional': True,
                            'items': [{'key': PREPARE_KEY, 'path': PREPARE_KEY}]}},
                {'configMap': {'name': prepare + ENDPOINT_SUFFIX, 'optional': True,
                               'items': [{'key': PREPARE_URL_KEY, 'path': PREPARE_URL_KEY}]}},
            ],
        },
    }


def add_named(target: dict, key: str, item: dict) -> None:
    items = target.get(key) or []
    existing = [entry for entry in items if entry.get('name') == item['name']]
    if existing and existing != [item]:
        raise SystemExit(f'mount_mars_secrets: conflicting {key} entry for {item["name"]}')
    if not existing:
        items.append(item)
    target[key] = items


def main() -> None:
    secret_name = os.environ.get('MARS_SECRET_NAME')
    if not secret_name:
        raise SystemExit('mount_mars_secrets: set MARS_SECRET_NAME to the existing Kubernetes Secret.')
    prepare_secret = os.environ.get('MARS_GATEWAY_PREPARE_SECRET')
    if prepare_secret == secret_name:
        raise SystemExit('mount_mars_secrets: MARS_GATEWAY_PREPARE_SECRET must be a dedicated Secret.')
    deployment_name = os.environ.get('MARS_POSTRENDER_DEPLOYMENT', 'openhands')
    container_name = os.environ.get('MARS_POSTRENDER_CONTAINER', 'openhands')
    docs = list(yaml.safe_load_all(sys.stdin))
    apps = [
        pod_spec(doc) for doc in docs
        if isinstance(doc, dict) and doc.get('kind') == 'Deployment'
        and doc.get('metadata', {}).get('name') == deployment_name
    ]
    if len(apps) != 1 or not apps[0]:
        raise SystemExit(f'mount_mars_secrets: expected one Deployment/{deployment_name}.')
    containers = [c for c in apps[0].get('containers', []) if c.get('name') == container_name]
    if len(containers) != 1 or not needs_credentials(containers[0], containers[0]['image']):
        raise SystemExit(f'mount_mars_secrets: expected MARS file configuration for {container_name}.')
    app_image = containers[0]['image']
    volume = {
        'name': MOUNT['name'],
        'secret': {
            'secretName': secret_name,
            'defaultMode': 0o440,
            'items': [{'key': key, 'path': key} for key in KEYS],
        },
    }
    for doc in docs:
        if (
            not isinstance(doc, dict)
            or 'helm.sh/hook' in (doc.get('metadata', {}).get('annotations') or {})
            or not (spec := pod_spec(doc))
        ):
            continue
        matching = [
            c for group in ('containers', 'initContainers') for c in (spec.get(group) or [])
            if needs_credentials(c, app_image)
        ]
        if matching:
            add_named(spec, 'volumes', volume)
            for container in matching:
                add_named(container, 'volumeMounts', MOUNT)
                mode, prepare = preconnect_plan(container, prepare_secret, secret_name)
                extra = {}
                if mode != 'off':
                    add_named(spec, 'volumes', prepare_volume(mode, prepare))
                    add_named(container, 'volumeMounts', PREPARE_MOUNT)
                if mode == 'auto':
                    extra = {PRECONNECT_MODE_ENV: 'auto', **AUTO_ENV}
                container['env'] = [
                    entry for entry in container['env']
                    if entry['name'] not in PROVIDER_ENV and entry['name'] not in extra
                ] + [{'name': name, 'value': value} for name, value in {**PROVIDER_ENV, **extra}.items()]
    yaml.safe_dump_all(docs, sys.stdout, sort_keys=False)


if __name__ == '__main__':
    main()
