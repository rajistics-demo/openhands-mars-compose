"""Default (``auto``) gateway preconnect activation: focused regressions.

``auto`` is what the installer and Helm chart set when a deployment is
eligible. It must turn preconnect on with a valid dedicated token, let an
explicit ``false`` win, keep explicit ``true`` strict, and never take the
public gateway down: an absent, unreadable or invalid token, or a prepare
listener that cannot start, only leaves preconnect off. No conftest fixtures
are used, so this module also runs with ``--noconftest``.
"""

import asyncio
import importlib
import logging
import os
import secrets
import signal
import socket

import httpx
import pytest

import openhands.app_server.sandbox.do_mars_preconnect as preconnect
import openhands.app_server.sandbox.do_mars_proxy as proxy

DIAG = 'openhands.app_server.sandbox.do_mars_diagnostics'


class Records(logging.Handler):
    def __init__(self):
        super().__init__(logging.DEBUG)
        self.items: list[tuple[str, str]] = []

    def emit(self, record):
        if record.getMessage() == 'do_mars.gateway_prepare':
            self.items.append((record.mars_operation, getattr(record, 'mars_outcome', '')))
            # Bounded records only: no field may carry a path, URL or token.
            fields = {k: v for k, v in vars(record).items() if k.startswith('mars_')}
            assert not any('/' in str(v) or len(str(v)) > 40 for v in fields.values()), fields


@pytest.fixture
def env(monkeypatch, tmp_path):
    monkeypatch.setenv('DO_MARS_SESSION_SIGNING_KEY', secrets.token_urlsafe(48))
    monkeypatch.setenv('DO_MARS_TEAM_TOKEN', 'synthetic-team-token')
    monkeypatch.setenv('DO_MARS_APP_ORIGIN', 'https://app.example.invalid')
    monkeypatch.delenv('DO_MARS_GATEWAY_PREPARE_TOKEN', raising=False)
    monkeypatch.delenv('DO_MARS_GATEWAY_PREPARE_TOKEN_FILE', raising=False)
    monkeypatch.delenv(preconnect.PREPARE_URL_ENV, raising=False)
    monkeypatch.delenv(preconnect.PREPARE_URL_ENV + '_FILE', raising=False)
    monkeypatch.delenv(preconnect.PREPARE_AVAILABLE_FILE_ENV, raising=False)
    monkeypatch.delenv(preconnect.PRECONNECT_MODE_ENV, raising=False)
    records = Records()
    logger = logging.getLogger(DIAG)
    logger.addHandler(records)
    old_level = logger.level
    logger.setLevel(logging.DEBUG)
    yield monkeypatch, tmp_path, records
    logger.removeHandler(records)
    logger.setLevel(old_level)
    monkeypatch.delenv(preconnect.PRECONNECT_MODE_ENV, raising=False)
    monkeypatch.setenv('DO_MARS_GATEWAY_PRECONNECT', 'false')
    importlib.reload(proxy)


def _token_file(tmp_path, value=None):
    path = tmp_path / 'prepare_token'
    path.write_text(value if value is not None else secrets.token_urlsafe(48))
    return path


async def _public_alive(gw) -> int:
    async with httpx.AsyncClient(transport=httpx.ASGITransport(app=gw.app), base_url='http://g') as c:
        return (await c.get('/alive')).status_code


async def _prepare_status(gw) -> int:
    async with httpx.AsyncClient(transport=httpx.ASGITransport(app=gw.prepare_app), base_url='http://p') as c:
        return (await c.post('/prepare/x')).status_code


def test_mode_accepts_auto_and_defaults_off(monkeypatch):
    monkeypatch.delenv('DO_MARS_GATEWAY_PRECONNECT', raising=False)
    assert preconnect.preconnect_mode() == 'false'
    monkeypatch.setenv('DO_MARS_GATEWAY_PRECONNECT', ' Auto ')
    assert preconnect.preconnect_mode() == 'auto'
    assert preconnect.preconnect_enabled() is False
    monkeypatch.setenv('DO_MARS_GATEWAY_PRECONNECT', 'yes')
    with pytest.raises(ValueError, match='true, false or auto'):
        preconnect.preconnect_mode()


async def test_auto_with_a_valid_dedicated_token_turns_preconnect_on(env):
    monkeypatch, tmp_path, records = env
    # As packaged: legacy boolean false for earlier images, mode signal auto.
    monkeypatch.setenv('DO_MARS_GATEWAY_PRECONNECT', 'false')
    monkeypatch.setenv(preconnect.PRECONNECT_MODE_ENV, 'auto')
    monkeypatch.setenv('DO_MARS_GATEWAY_PREPARE_TOKEN_FILE', str(_token_file(tmp_path)))
    gw = importlib.reload(proxy)
    assert gw._PRECONNECT and gw._SLOTS is not None and gw._PRECONNECT_OPTIONAL
    assert await _prepare_status(gw) == 401  # listener live, token required
    assert records.items == []


async def test_explicit_false_wins_over_a_valid_token(env):
    monkeypatch, tmp_path, records = env
    monkeypatch.setenv('DO_MARS_GATEWAY_PRECONNECT', 'false')
    monkeypatch.setenv('DO_MARS_GATEWAY_PREPARE_TOKEN_FILE', str(_token_file(tmp_path)))
    gw = importlib.reload(proxy)
    assert not gw._PRECONNECT and gw._SLOTS is None
    assert await _prepare_status(gw) == 404
    assert await _public_alive(gw) == 200
    assert preconnect.GatewayPrepareClient.from_env() is None
    assert records.items == []


@pytest.mark.parametrize('problem', ['absent', 'missing_file', 'unreadable', 'short', 'empty', 'reused'])
async def test_auto_with_an_unusable_token_keeps_the_public_gateway(env, problem):
    monkeypatch, tmp_path, records = env
    monkeypatch.setenv('DO_MARS_GATEWAY_PRECONNECT', 'auto')
    if problem == 'missing_file':
        monkeypatch.setenv('DO_MARS_GATEWAY_PREPARE_TOKEN_FILE', str(tmp_path / 'nope'))
    elif problem == 'unreadable':
        # A directory raises OSError for every user, including root in CI.
        (tmp_path / 'dir').mkdir()
        monkeypatch.setenv('DO_MARS_GATEWAY_PREPARE_TOKEN_FILE', str(tmp_path / 'dir'))
    elif problem == 'short':
        monkeypatch.setenv('DO_MARS_GATEWAY_PREPARE_TOKEN_FILE', str(_token_file(tmp_path, 'short')))
    elif problem == 'empty':
        monkeypatch.setenv('DO_MARS_GATEWAY_PREPARE_TOKEN_FILE', str(_token_file(tmp_path, '\n')))
    elif problem == 'reused':
        monkeypatch.setenv('DO_MARS_TEAM_TOKEN', 's' * 48)
        monkeypatch.setenv('DO_MARS_GATEWAY_PREPARE_TOKEN_FILE', str(_token_file(tmp_path, 's' * 48)))
    gw = importlib.reload(proxy)
    assert not gw._PRECONNECT and gw._SLOTS is None and gw._PREPARE_TOKEN == ''
    assert await _public_alive(gw) == 200
    assert await _prepare_status(gw) == 404
    assert records.items == [('gateway.prepare_setup', 'unavailable')]


def test_explicit_true_stays_strict(env):
    monkeypatch, tmp_path, _ = env
    monkeypatch.setenv('DO_MARS_GATEWAY_PRECONNECT', 'true')
    monkeypatch.setenv('DO_MARS_GATEWAY_PREPARE_TOKEN_FILE', str(_token_file(tmp_path, 'short')))
    with pytest.raises(ValueError, match='at least 32'):
        importlib.reload(proxy)


def _free_port() -> int:
    with socket.socket() as s:
        s.bind(('127.0.0.1', 0))
        return s.getsockname()[1]


async def test_auto_prepare_listener_failure_keeps_public_listener_serving(env):
    from openhands.app_server.sandbox import do_mars_gateway_server as launcher

    monkeypatch, tmp_path, records = env
    monkeypatch.setenv('DO_MARS_GATEWAY_PRECONNECT', 'auto')
    monkeypatch.setenv('DO_MARS_GATEWAY_PREPARE_TOKEN_FILE', str(_token_file(tmp_path)))
    gw = importlib.reload(proxy)
    launcher = importlib.reload(launcher)
    assert gw._PRECONNECT
    public_port = _free_port()
    busy = socket.socket()  # the prepare port is already taken
    busy.bind(('127.0.0.1', 0))
    busy.listen()
    prepare_port = busy.getsockname()[1]
    serving = asyncio.create_task(launcher.serve('127.0.0.1', public_port, '127.0.0.1', prepare_port))
    try:
        for _ in range(200):
            if ('gateway.prepare_setup', 'unavailable') in records.items:
                break
            await asyncio.sleep(0.02)
        assert ('gateway.prepare_setup', 'unavailable') in records.items
        assert gw._SLOTS is None and not gw._PRECONNECT
        async with httpx.AsyncClient() as c:
            for _ in range(200):
                try:
                    response = await c.get(f'http://127.0.0.1:{public_port}/alive')
                    break
                except httpx.TransportError:
                    await asyncio.sleep(0.02)
            assert response.status_code == 200
        assert not serving.done()
    finally:
        os.kill(os.getpid(), signal.SIGTERM)  # the launcher's own handler stops it
        await asyncio.wait_for(serving, 10)
        busy.close()
        asyncio.get_running_loop().remove_signal_handler(signal.SIGTERM)
        asyncio.get_running_loop().remove_signal_handler(signal.SIGINT)


def test_mode_signal_is_separate_from_the_legacy_boolean(monkeypatch):
    # Packaging keeps the legacy setting true/false/unset (earlier images parse
    # it as a boolean) and signals default activation separately.
    monkeypatch.setenv('DO_MARS_GATEWAY_PRECONNECT', 'false')
    monkeypatch.setenv(preconnect.PRECONNECT_MODE_ENV, 'auto')
    assert preconnect.preconnect_mode() == 'auto'
    monkeypatch.setenv(preconnect.PRECONNECT_MODE_ENV, 'false')  # explicit opt-out
    assert preconnect.preconnect_mode() == 'false'
    monkeypatch.setenv(preconnect.PRECONNECT_MODE_ENV, '')  # empty: legacy decides
    monkeypatch.setenv('DO_MARS_GATEWAY_PRECONNECT', 'true')
    assert preconnect.preconnect_mode() == 'true'
    monkeypatch.setenv(preconnect.PRECONNECT_MODE_ENV, 'sometimes')
    with pytest.raises(ValueError, match=preconnect.PRECONNECT_MODE_ENV):
        preconnect.preconnect_mode()


def _auto_app_env(monkeypatch, tmp_path, marker=True):
    monkeypatch.setenv('DO_MARS_GATEWAY_PRECONNECT', 'false')
    monkeypatch.setenv(preconnect.PRECONNECT_MODE_ENV, 'auto')
    monkeypatch.setenv(preconnect.PREPARE_URL_ENV, 'http://mars-gateway:8101')
    path = tmp_path / 'prepare_url'
    if marker:
        path.write_text('http://mars-gateway:8101\n')
    monkeypatch.setenv(preconnect.PREPARE_AVAILABLE_FILE_ENV, str(path))
    monkeypatch.setenv('DO_MARS_GATEWAY_PREPARE_TOKEN_FILE', str(_token_file(tmp_path)))
    return path


@pytest.mark.parametrize('problem', ['no_marker', 'no_url', 'bad_url', 'bad_token', 'unreadable_token'])
def test_app_auto_setup_failure_is_soft_and_logged_once(env, problem):
    monkeypatch, tmp_path, records = env
    _auto_app_env(monkeypatch, tmp_path, marker=problem != 'no_marker')
    if problem == 'no_url':
        monkeypatch.delenv(preconnect.PREPARE_URL_ENV)
    elif problem == 'bad_url':
        monkeypatch.setenv(preconnect.PREPARE_URL_ENV, 'http://gw:8101/prepare?x=1')
    elif problem == 'bad_token':
        _token_file(tmp_path, 'short')
    elif problem == 'unreadable_token':
        (tmp_path / 'dir').mkdir()
        monkeypatch.setenv('DO_MARS_GATEWAY_PREPARE_TOKEN_FILE', str(tmp_path / 'dir'))
    assert preconnect.GatewayPrepareClient.from_env() is None
    assert records.items == [('gateway.prepare_setup', 'unavailable')]


async def test_app_auto_reads_configuration_only_at_startup_never_in_a_claim(env):
    monkeypatch, tmp_path, records = env
    marker = _auto_app_env(monkeypatch, tmp_path)
    client = preconnect.GatewayPrepareClient.from_env()
    assert isinstance(client, preconnect.GatewayPrepareClient)
    # Configuration broken after startup: a claim's fire() touches no file and
    # cannot fail; the change takes effect on the next rollout.
    marker.unlink()
    (tmp_path / 'prepare_token').unlink()

    def no_io(*args, **kwargs):
        raise AssertionError('configuration I/O during a claim')

    monkeypatch.setattr(preconnect, 'read_secret', no_io)
    monkeypatch.setattr(preconnect.os.path, 'isfile', no_io)
    monkeypatch.setattr(client, '_send', lambda *a: asyncio.sleep(0))
    client.fire('sid', 'session-key')
    await client.aclose()
    assert records.items == []


async def test_modified_marker_cannot_redirect_credential_bearing_prepares(env):
    monkeypatch, tmp_path, _ = env
    marker = _auto_app_env(monkeypatch, tmp_path)
    marker.write_text('https://attacker.example.invalid\n')
    monkeypatch.setenv(preconnect.PREPARE_URL_ENV + '_FILE', str(marker))  # ignored in auto
    sent: list[str] = []

    class Recorder(httpx.AsyncBaseTransport):
        async def handle_async_request(self, request):
            sent.append(f'{request.url.scheme}://{request.url.netloc.decode()}')
            return httpx.Response(202)

    real = httpx.AsyncClient
    monkeypatch.setattr(httpx, 'AsyncClient', lambda **kw: real(transport=Recorder(), **kw))
    client = preconnect.GatewayPrepareClient.from_env()
    client.fire('sid', 'session-key')
    await asyncio.sleep(0.05)
    await client.aclose()
    assert sent == ['http://mars-gateway:8101']
    # Without the pinned destination the marker alone never enables prepares.
    monkeypatch.delenv(preconnect.PREPARE_URL_ENV)
    assert preconnect.GatewayPrepareClient.from_env() is None


def test_explicit_opt_in_still_fails_fast_and_works(env):
    monkeypatch, tmp_path, _ = env
    monkeypatch.setenv('DO_MARS_GATEWAY_PRECONNECT', 'true')
    monkeypatch.setenv(preconnect.PREPARE_URL_ENV, 'http://gw:8101')
    monkeypatch.setenv('DO_MARS_GATEWAY_PREPARE_TOKEN_FILE', str(_token_file(tmp_path)))
    assert isinstance(preconnect.GatewayPrepareClient.from_env(), preconnect.GatewayPrepareClient)
    _token_file(tmp_path, 'short')
    with pytest.raises(ValueError, match='at least 32'):
        preconnect.GatewayPrepareClient.from_env()
