"""Gateway preconnect wiring in the post-renderer (python3 -m pytest doks/helm/postrender).

Synthetic official-chart output only: one app Deployment with a migration
init container, both configured for MARS credentials like the real chart.
"""

import os
import subprocess
import sys
from pathlib import Path

import pytest
import yaml

SCRIPT = Path(__file__).resolve().parent / 'mount_mars_secrets.py'
IMAGE = 'registry.example.com/openhands-enterprise-mars:test'


def manifests(**env):
    base = {'DO_MARS_TEAM_TOKEN_FILE': '/run/mars-secrets/mars_team_token', **env}
    container = {
        'name': 'openhands', 'image': IMAGE,
        'env': [{'name': k, 'value': v} for k, v in base.items()],
    }
    init = {**container, 'name': 'migrate-db', 'env': list(container['env'])}
    other = {'kind': 'Deployment', 'metadata': {'name': 'agent-canvas'},
             'spec': {'template': {'spec': {'containers': [{'name': 'c', 'image': 'canvas', 'env': []}]}}}}
    app = {'kind': 'Deployment', 'metadata': {'name': 'openhands'},
           'spec': {'template': {'spec': {'containers': [container], 'initContainers': [init]}}}}
    return yaml.safe_dump_all([app, other], sort_keys=False)


def render(text, **shell):
    env = {k: v for k, v in os.environ.items() if k not in ('MARS_GATEWAY_PREPARE_SECRET',)}
    env.update({'MARS_SECRET_NAME': 'mars-secrets', **shell})
    res = subprocess.run([sys.executable, str(SCRIPT)], input=text, capture_output=True, text=True, env=env)
    return res


def app_spec(res):
    assert res.returncode == 0, res.stderr
    app = next(yaml.safe_load_all(res.stdout))
    return app['spec']['template']['spec']


def envmap(container):
    return {e['name']: e['value'] for e in container['env']}


POOL = {'DO_MARS_POOL_ENABLED': 'true'}
PINNED = 'http://mars-doks-mars-gateway.ns.svc.cluster.local:8101'
BOUND = {**POOL, 'MARS_GATEWAY_PREPARE_SECRET': 'mars-gateway-prepare', 'DO_MARS_GATEWAY_PREPARE_URL': PINNED}


def test_default_eligibility_mounts_optional_token_and_gateway_endpoint():
    spec = app_spec(render(manifests(**BOUND)))
    volume = next(v for v in spec['volumes'] if v['name'] == 'mars-gateway-prepare')
    sources = volume['projected']['sources']
    assert sources[0]['secret'] == {'name': 'mars-gateway-prepare', 'optional': True,
                                    'items': [{'key': 'prepare_token', 'path': 'prepare_token'}]}
    assert sources[1]['configMap'] == {'name': 'mars-gateway-prepare-endpoint', 'optional': True,
                                       'items': [{'key': 'prepare_url', 'path': 'prepare_url'}]}
    for container in spec['containers'] + spec['initContainers']:
        env = envmap(container)
        # Separate mode signal; the legacy boolean that earlier images parse stays unset.
        assert env['DO_MARS_GATEWAY_PRECONNECT_MODE'] == 'auto' and 'DO_MARS_GATEWAY_PRECONNECT' not in env
        assert env['DO_MARS_GATEWAY_PREPARE_TOKEN_FILE'] == '/run/mars-gateway-prepare/prepare_token'
        # The endpoint is only an availability marker; the destination stays pinned.
        assert env['DO_MARS_GATEWAY_PREPARE_AVAILABLE_FILE'] == '/run/mars-gateway-prepare/prepare_url'
        assert env['DO_MARS_GATEWAY_PREPARE_URL'] == PINNED
        assert 'DO_MARS_GATEWAY_PREPARE_URL_FILE' not in env
        assert {'name': 'mars-gateway-prepare', 'mountPath': '/run/mars-gateway-prepare',
                'readOnly': True} in container['volumeMounts']


def test_binding_is_stable_when_a_later_upgrade_does_not_export_it():
    first = render(manifests(**BOUND), MARS_GATEWAY_PREPARE_SECRET='mars-gateway-prepare')
    later = render(manifests(**BOUND))
    assert first.returncode == later.returncode == 0
    assert first.stdout == later.stdout


@pytest.mark.parametrize('values', [
    {**BOUND, 'DO_MARS_GATEWAY_PRECONNECT': 'false'},  # explicit disable wins
    {'MARS_GATEWAY_PREPARE_SECRET': 'mars-gateway-prepare'},  # pool not explicitly enabled
    POOL,  # no dedicated credential configured
    {**POOL, 'MARS_GATEWAY_PREPARE_SECRET': 'mars-gateway-prepare'},  # no pinned destination
])
def test_ineligible_or_disabled_leaves_the_app_unchanged(values):
    spec = app_spec(render(manifests(**values)))
    assert [v['name'] for v in spec['volumes']] == ['mars-secrets']
    env = envmap(spec['containers'][0])
    assert 'DO_MARS_GATEWAY_PREPARE_TOKEN_FILE' not in env
    assert env.get('DO_MARS_GATEWAY_PRECONNECT') == values.get('DO_MARS_GATEWAY_PRECONNECT')


def test_explicit_disable_wins_over_a_shell_binding():
    spec = app_spec(render(manifests(**POOL, DO_MARS_GATEWAY_PRECONNECT='false'),
                           MARS_GATEWAY_PREPARE_SECRET='mars-gateway-prepare'))
    assert [v['name'] for v in spec['volumes']] == ['mars-secrets']


def test_existing_explicit_opt_in_is_unchanged_and_never_loses_its_binding():
    explicit = {
        'DO_MARS_GATEWAY_PRECONNECT': 'true',
        'DO_MARS_GATEWAY_PREPARE_URL': 'http://mars-doks-mars-gateway.ns.svc.cluster.local:8101',
        'DO_MARS_GATEWAY_PREPARE_TOKEN_FILE': '/run/mars-gateway-prepare/prepare_token',
    }
    spec = app_spec(render(manifests(**explicit), MARS_GATEWAY_PREPARE_SECRET='mars-gateway-prepare'))
    volume = next(v for v in spec['volumes'] if v['name'] == 'mars-gateway-prepare')
    assert volume['secret'] == {'secretName': 'mars-gateway-prepare', 'defaultMode': 0o440,
                                'items': [{'key': 'prepare_token', 'path': 'prepare_token'}]}
    env = envmap(spec['containers'][0])
    assert env['DO_MARS_GATEWAY_PRECONNECT'] == 'true' and 'DO_MARS_GATEWAY_PREPARE_URL_FILE' not in env
    # A later upgrade that forgets the shell export fails to render instead of
    # starting an app that cannot read its token.
    res = render(manifests(**explicit))
    assert res.returncode != 0 and 'token file is not mounted' in res.stderr


def test_binding_conflicts_and_reuse_fail_closed():
    res = render(manifests(**BOUND), MARS_GATEWAY_PREPARE_SECRET='other')
    assert res.returncode != 0 and 'differs' in res.stderr
    res = render(manifests(**POOL, MARS_GATEWAY_PREPARE_SECRET='mars-secrets'))
    assert res.returncode != 0 and 'dedicated' in res.stderr
    res = render(manifests(**POOL, MARS_GATEWAY_PREPARE_SECRET='Bad_Name'))
    assert res.returncode != 0 and 'valid Secret name' in res.stderr


def _with(text, mutate):
    docs = list(yaml.safe_load_all(text))
    for container in docs[0]['spec']['template']['spec']['containers'] + \
            docs[0]['spec']['template']['spec']['initContainers']:
        mutate(container)
    return yaml.safe_dump_all(docs, sort_keys=False)


@pytest.mark.parametrize('own', ['mount', 'valueFrom'])
def test_explicit_opt_in_that_delivers_its_own_token_is_left_unchanged(own):
    explicit = {'DO_MARS_GATEWAY_PRECONNECT': 'true', 'DO_MARS_GATEWAY_PREPARE_URL': PINNED}

    def mutate(container):
        if own == 'mount':
            container['env'].append({'name': 'DO_MARS_GATEWAY_PREPARE_TOKEN_FILE', 'value': '/etc/prepare/token'})
            container['volumeMounts'] = [{'name': 'own-prepare', 'mountPath': '/etc/prepare', 'readOnly': True}]
        else:
            container['env'].append({'name': 'DO_MARS_GATEWAY_PREPARE_TOKEN', 'valueFrom': {
                'secretKeyRef': {'name': 'own-prepare', 'key': 'prepare_token'}}})

    text = _with(manifests(**explicit), mutate)
    spec = app_spec(render(text))
    assert [v['name'] for v in spec['volumes']] == ['mars-secrets']
    container = spec['containers'][0]
    before = next(yaml.safe_load_all(text))['spec']['template']['spec']['containers'][0]
    after = {k: v for k, v in envmap_all(container).items() if not k.startswith('OH_SANDBOX_')}
    assert after == envmap_all(before)
    assert container['volumeMounts'][:-1] == (before.get('volumeMounts') or [])


def envmap_all(container):
    return {e['name']: e.get('value', e.get('valueFrom')) for e in container['env']}


def test_default_activation_needs_the_durable_values_binding():
    values = {**POOL, 'DO_MARS_GATEWAY_PREPARE_URL': PINNED}
    res = render(manifests(**values), MARS_GATEWAY_PREPARE_SECRET='mars-gateway-prepare')
    assert res.returncode != 0 and 'only in the shell' in res.stderr and 'values env' in res.stderr


def test_mode_signal_false_is_an_explicit_opt_out():
    spec = app_spec(render(manifests(**BOUND, DO_MARS_GATEWAY_PRECONNECT_MODE='false')))
    assert [v['name'] for v in spec['volumes']] == ['mars-secrets']
