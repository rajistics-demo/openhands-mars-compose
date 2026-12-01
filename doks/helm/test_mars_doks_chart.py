"""Gateway preconnect defaults in the mars-doks chart (needs a `helm` binary).

  python3 -m pytest doks/helm/test_mars_doks_chart.py
"""

import shutil
import subprocess
from pathlib import Path

import pytest
import yaml

CHART = Path(__file__).resolve().parent / 'charts' / 'mars-doks'
HELM = shutil.which('helm')
pytestmark = pytest.mark.skipif(not HELM, reason='helm not installed')

SITE = [
    '--set', 'image.repository=registry.example.com/openhands-enterprise-mars',
    '--set', 'image.tag=test',
    '--set', 'webUrl=https://app.example.com',
    '--set', 'gatewayUrl=https://gateway.example.com',
    '--set', 'secrets.existingSecret=mars-secrets',
    '--set', 'database.host=db.example.internal',
    '--set', 'database.existingSecret=db',
    '--set', 'doMars.configId=3f2a9c1e-5b6d-4e7f-8a9b-0c1d2e3f4a5b',
]
POOL = ['--set', 'doMars.pool.enabled=true', '--set', 'doMars.pool.sandboxSpecId=spec-1',
        '--set', 'doMars.pool.minHot=1', '--set', 'doMars.pool.maxTotal=2']
SECRET = ['--set', 'gatewayPreconnect.existingSecret=mars-gateway-prepare']


def render(*args):
    res = subprocess.run([HELM, 'template', 'mars-doks', str(CHART), '-n', 'ns', *SITE, *args],
                         capture_output=True, text=True)
    return res


def docs(*args):
    res = render(*args)
    assert res.returncode == 0, res.stderr
    return {(d['kind'], d['metadata']['name']): d for d in yaml.safe_load_all(res.stdout) if d}


def gateway(d):
    pod = d[('Deployment', 'mars-doks-mars-gateway')]['spec']['template']['spec']
    container = pod['containers'][0]
    return pod, container, {e['name']: e.get('value') for e in container['env']}


def test_eligible_default_turns_preconnect_on_and_fails_safe():
    d = docs(*POOL, *SECRET)
    pod, container, env = gateway(d)
    # Earlier images parse only the legacy boolean, which stays unset here.
    assert env['DO_MARS_GATEWAY_PRECONNECT_MODE'] == 'auto' and 'DO_MARS_GATEWAY_PRECONNECT' not in env
    assert container['command'][-2:] == ['--prepare-port', '8101']
    volume = next(v for v in pod['volumes'] if v['name'] == 'mars-gateway-prepare')
    assert volume['secret']['optional'] is True  # a missing Secret never blocks the pod
    assert container['readinessProbe']['httpGet']['port'] == 8100
    ports = {p['name']: p['port'] for p in d[('Service', 'mars-doks-mars-gateway')]['spec']['ports']}
    assert ports == {'http': 8100, 'prepare': 8101}
    assert d[('ConfigMap', 'mars-gateway-prepare-endpoint')]['data'] == {
        'prepare_url': 'http://mars-doks-mars-gateway.ns.svc.cluster.local:8101'}
    for (kind, _), doc in d.items():
        if kind == 'Ingress':  # the prepare listener is never routed publicly
            assert 'prepare' not in yaml.safe_dump(doc) and '8101' not in yaml.safe_dump(doc)


@pytest.mark.parametrize('extra', [
    [],  # pool not enabled
    ['--set', 'replicaCount.gateway=2', *POOL],  # more than one gateway replica
    ['--set', 'gatewayPreconnect.enabled=false', *POOL],  # explicit disable wins
])
def test_ineligible_or_disabled_renders_exactly_like_before(extra):
    with_secret = docs(*extra, *SECRET)
    _, container, env = gateway(with_secret)
    assert container['command'][0] == 'uvicorn' and 'DO_MARS_GATEWAY_PRECONNECT' not in env
    assert 'DO_MARS_GATEWAY_PRECONNECT_MODE' not in env
    assert not any(kind == 'ConfigMap' for kind, _ in with_secret)
    # Configuring the Secret changes nothing while preconnect is not active.
    assert render(*extra, *SECRET).stdout == render(*extra).stdout


def test_pool_without_a_dedicated_credential_stays_off():
    _, container, env = gateway(docs(*POOL))
    assert container['command'][0] == 'uvicorn' and 'DO_MARS_GATEWAY_PRECONNECT' not in env


def test_explicit_opt_in_stays_strict():
    _, _, env = gateway(docs(*SECRET, '--set', 'gatewayPreconnect.enabled=true'))
    assert env['DO_MARS_GATEWAY_PRECONNECT'] == 'true'
    for args in (['--set', 'gatewayPreconnect.enabled=true'],
                 ['--set', 'gatewayPreconnect.enabled=true', '--set', 'replicaCount.gateway=2', *SECRET],
                 [*POOL, '--set', 'gatewayPreconnect.existingSecret=mars-secrets'],
                 ['--set', 'gatewayPreconnect.enabled=yes']):
        assert render(*args).returncode != 0, args
