"""Optional gateway preconnect (do_mars_preconnect.py): focused regressions.

Real gateway, tunnel and credential code against a real local provider
WebSocket bridge and guest. Only the database row lookup is replaced. No
conftest fixtures are used, so this module also runs with ``--noconftest``.
"""

import asyncio
import importlib
import logging
import secrets
import time

import httpx
import pytest
from aiohttp import WSMsgType, web

import openhands.app_server.sandbox.do_mars_preconnect as preconnect
import openhands.app_server.sandbox.do_mars_proxy as proxy
from openhands.app_server.sandbox.do_mars_credentials import issue_session_key
from openhands.app_server.sandbox.do_mars_tunnel import (
    open_prepared_websocket,
    tcp_forward,
)
from openhands.app_server.sandbox.sandbox_store import (
    LifecycleState,
    hash_session_api_key,
)

DIAG = 'openhands.app_server.sandbox.do_mars_diagnostics'
SID = 'a' * 32
PID = 'provider-vm-1'


class Guest:
    def __init__(self):
        self.requests: list[tuple[str, str]] = []

    async def handle(self, request: web.Request) -> web.Response:
        self.requests.append((request.method, request.path))
        await request.read()
        return web.json_response({'status': 'ok'})


class Provider:
    """MARS port-forward stand-in: one WebSocket per dial, bridged to the guest."""

    def __init__(self, guest_port: int):
        self.guest_port = guest_port
        self.dials = 0
        self.open = 0
        self.mode: list[str] = []  # per-dial behaviour, consumed in order
        self.handshake_delay = 0.0
        self.release = asyncio.Event()

    async def forward(self, request: web.Request):
        self.dials += 1
        mode = self.mode.pop(0) if self.mode else 'ok'
        if mode == 'reject':
            return web.Response(status=403)
        await asyncio.sleep(self.handshake_delay)
        ws = web.WebSocketResponse()
        await ws.prepare(request)
        self.open += 1
        try:
            if mode == 'drop':
                await ws.close()
                return ws
            if mode == 'hang':
                async for _ in ws:
                    pass
                return ws
            if mode == 'stall':
                # Never reads: a close frame is never answered, like a dead peer.
                await self.release.wait()
                return ws
            reader, writer = await asyncio.open_connection('127.0.0.1', self.guest_port)

            async def up():
                async for msg in ws:
                    if msg.type == WSMsgType.BINARY:
                        writer.write(msg.data)
                        await writer.drain()
                writer.close()

            async def down():
                while chunk := await reader.read(65536):
                    await ws.send_bytes(chunk)
                await ws.close()

            await asyncio.gather(up(), down(), return_exceptions=True)
            return ws
        finally:
            self.open -= 1


async def _serve(app: web.Application) -> tuple[web.AppRunner, int]:
    runner = web.AppRunner(app)
    await runner.setup()
    site = web.TCPSite(runner, '127.0.0.1', 0)
    await site.start()
    return runner, site._server.sockets[0].getsockname()[1]


class Rig:
    def __init__(self, gateway, guest, provider, key, rows, records):
        self.gw, self.guest, self.provider = gateway, guest, provider
        self.key, self.rows, self.records = key, rows, records

    def outcomes(self) -> list[str]:
        return [r.mars_outcome for r in self.records if hasattr(r, 'mars_outcome')]

    async def prepare(self, sid=SID, key=None, token=None):
        async with httpx.AsyncClient(
            transport=httpx.ASGITransport(app=self.gw.prepare_app), base_url='http://p'
        ) as c:
            return await c.post(
                f'/prepare/{sid}',
                headers={
                    preconnect.PREPARE_TOKEN_HEADER: token or self.token,
                    'X-Session-API-Key': key or self.key,
                },
            )

    async def public(self, method, path, sid=SID, key=None, **kw):
        async with httpx.AsyncClient(
            transport=httpx.ASGITransport(app=self.gw.app), base_url='http://g'
        ) as c:
            return await c.request(
                method, f'/{sid}/8000/{path}', headers={'X-Session-API-Key': key or self.key, **kw.pop('headers', {})}, **kw
            )

    async def settle(self):
        for _ in range(100):
            slot = self.gw._SLOTS._slots.get(SID) if self.gw._SLOTS else None
            if slot is None or slot.prepared is not None or slot.failed:
                return
            await asyncio.sleep(0.01)


@pytest.fixture
async def rig(monkeypatch, tmp_path, request):
    enabled = getattr(request, 'param', True)
    signing = secrets.token_urlsafe(48)
    monkeypatch.setenv('DO_MARS_SESSION_SIGNING_KEY', signing)
    monkeypatch.setenv('DO_MARS_TEAM_TOKEN', 'synthetic-team-token')
    monkeypatch.setenv('DO_MARS_APP_ORIGIN', 'https://app.example.invalid')
    token = secrets.token_urlsafe(48)
    (tmp_path / 'prepare').write_text(token)
    monkeypatch.setenv('DO_MARS_GATEWAY_PRECONNECT', 'true' if enabled else 'false')
    monkeypatch.setenv('DO_MARS_GATEWAY_PREPARE_TOKEN_FILE', str(tmp_path / 'prepare'))

    guest = Guest()
    gapp = web.Application()
    gapp.router.add_route('*', '/{tail:.*}', guest.handle)
    grunner, gport = await _serve(gapp)
    provider = Provider(gport)
    papp = web.Application()
    papp.router.add_get('/forward', provider.forward)
    prunner, pport = await _serve(papp)

    gw = importlib.reload(proxy)
    url = f'ws://127.0.0.1:{pport}/forward'
    monkeypatch.setattr(gw.DoMarsClient, 'port_forward_url', staticmethod(lambda pid, port: url))
    key = issue_session_key(SID, PID)
    rows = {SID: gw.GatewayRow(PID, hash_session_api_key(key), LifecycleState.RUNNING)}

    async def load_row(sandbox_id):
        return rows.get(sandbox_id)

    monkeypatch.setattr(gw, '_load_row', load_row)
    records: list[logging.LogRecord] = []

    class Capture(logging.Handler):
        def emit(self, record):
            if record.getMessage() == 'do_mars.gateway_prepare':
                records.append(record)

    handler = Capture()
    logging.getLogger(DIAG).addHandler(handler)
    r = Rig(gw, guest, provider, key, rows, records)
    r.token = token
    try:
        yield r
    finally:
        await gw.close_preconnect()
        provider.release.set()
        logging.getLogger(DIAG).removeHandler(handler)
        await prunner.cleanup()
        await grunner.cleanup()
        monkeypatch.setenv('DO_MARS_GATEWAY_PRECONNECT', 'false')
        importlib.reload(proxy)


@pytest.mark.parametrize('rig', [False], indirect=True)
async def test_disabled_has_no_prepare_and_alive_dials_fresh(rig):
    assert rig.gw._SLOTS is None
    assert (await rig.prepare()).status_code == 404
    assert (await rig.public('GET', 'alive')).status_code == 200
    assert rig.provider.dials == 1 and rig.outcomes() == []


async def test_ready_slot_serves_alive_without_a_new_dial(rig):
    assert (await rig.prepare()).status_code == 202
    await rig.settle()
    assert rig.provider.dials == 1
    response = await rig.public('GET', 'alive')
    assert response.status_code == 200 and response.json() == {'status': 'ok'}
    assert rig.provider.dials == 1
    assert rig.guest.requests == [('GET', '/alive')]
    assert rig.outcomes() == ['accepted', 'hit']
    assert len(rig.gw._SLOTS) == 0


async def test_pending_slot_is_a_prompt_miss_and_stays_for_later(rig):
    rig.provider.handshake_delay = 1.0
    assert (await rig.prepare()).status_code == 202
    started = time.monotonic()
    rig.provider.handshake_delay = 0.0
    assert (await rig.public('GET', 'alive')).status_code == 200
    assert time.monotonic() - started < 0.9
    assert rig.outcomes() == ['accepted', 'miss_pending']
    assert len(rig.gw._SLOTS) == 1


async def test_failed_handshake_is_a_miss_then_fresh_dial(rig):
    rig.provider.mode = ['reject']
    assert (await rig.prepare()).status_code == 202
    await rig.settle()
    assert (await rig.public('GET', 'alive')).status_code == 200
    assert rig.outcomes() == ['accepted', 'open_failed', 'miss_failed']
    assert rig.provider.dials == 2 and len(rig.gw._SLOTS) == 0


async def test_expired_slot_is_closed_by_its_timer(rig, monkeypatch):
    rig.gw._SLOTS = preconnect.PreparedSlots(open_prepared_websocket, ttl_seconds=0.2)
    assert (await rig.prepare()).status_code == 202
    await rig.settle()
    assert rig.provider.open == 1
    await asyncio.sleep(0.5)
    assert len(rig.gw._SLOTS) == 0 and rig.provider.open == 0
    assert (await rig.public('GET', 'alive')).status_code == 200
    assert rig.outcomes() == ['accepted', 'expired'] and rig.provider.dials == 2


async def test_stale_prepared_socket_falls_back_once_after_reauthorizing(rig):
    rig.provider.mode = ['drop']
    assert (await rig.prepare()).status_code == 202
    await rig.settle()
    assert (await rig.public('GET', 'alive')).status_code == 200
    assert rig.outcomes() == ['accepted', 'hit', 'stale_fallback']
    assert rig.provider.dials == 2 and rig.guest.requests == [('GET', '/alive')]


async def test_stalled_close_handshake_cannot_delay_the_fresh_fallback(rig):
    rig.provider.mode = ['stall']
    assert (await rig.prepare()).status_code == 202
    await rig.settle()
    started = time.monotonic()
    assert (await rig.public('GET', 'alive')).status_code == 200
    # 0.5 s response bound + bounded teardown + one local fresh dial.
    assert time.monotonic() - started < 1.5
    assert rig.outcomes() == ['accepted', 'hit', 'stale_fallback']
    assert rig.provider.dials == 2


@pytest.mark.parametrize('change', ['pause', 'rotate_key'])
async def test_change_during_prepared_attempt_fails_closed_without_second_dial(
    rig, change
):
    rig.provider.mode = ['hang']
    assert (await rig.prepare()).status_code == 202
    await rig.settle()
    attempt = asyncio.create_task(rig.public('GET', 'alive'))
    await asyncio.sleep(0.15)
    row = rig.rows[SID]
    if change == 'pause':
        rig.rows[SID] = rig.gw.GatewayRow(PID, row.session_api_key_hash, LifecycleState.PAUSED)
    else:
        rotated = issue_session_key(SID, 'provider-vm-rotated')
        rig.rows[SID] = rig.gw.GatewayRow(PID, hash_session_api_key(rotated), LifecycleState.RUNNING)
    response = await attempt
    assert response.status_code == (409 if change == 'pause' else 401)
    assert rig.provider.dials == 1  # only the prepare dial; no fresh dial
    assert rig.guest.requests == []
    assert rig.outcomes() == ['accepted', 'hit', 'stale_fallback']


async def test_provider_change_after_prepare_is_a_mismatch_and_closes_the_socket(rig):
    assert (await rig.prepare()).status_code == 202
    await rig.settle()
    moved = issue_session_key(SID, 'provider-vm-2')
    rig.rows[SID] = rig.gw.GatewayRow('provider-vm-2', hash_session_api_key(moved), LifecycleState.RUNNING)
    assert (await rig.public('GET', 'alive', key=moved)).status_code == 200
    assert rig.outcomes() == ['accepted', 'miss_mismatch']
    await asyncio.sleep(0.05)
    assert rig.provider.dials == 2 and len(rig.gw._SLOTS) == 0


async def test_prepare_requires_token_scoped_key_and_running_row(rig):
    other = issue_session_key('b' * 32, PID)
    assert (await rig.prepare(token='x' * 48)).status_code == 401
    assert (await rig.prepare(key=other)).status_code == 401
    rig.rows[SID] = rig.gw.GatewayRow(PID, rig.rows[SID].session_api_key_hash, LifecycleState.PAUSED)
    assert (await rig.prepare()).status_code == 409
    assert (await rig.prepare(sid='c' * 32)).status_code == 404
    assert rig.provider.dials == 0 and rig.outcomes() == []


async def test_busy_and_duplicate_prepares_are_refused_without_dialing(rig):
    rig.gw._SLOTS = preconnect.PreparedSlots(open_prepared_websocket, max_slots=1)
    other = 'b' * 32
    other_key = issue_session_key(other, PID)
    rig.rows[other] = rig.gw.GatewayRow(PID, hash_session_api_key(other_key), LifecycleState.RUNNING)
    assert (await rig.prepare()).status_code == 202
    assert (await rig.prepare()).status_code == 409
    assert (await rig.prepare(sid=other, key=other_key)).status_code == 503
    await rig.settle()
    assert rig.provider.dials == 1
    assert rig.outcomes() == ['accepted', 'duplicate', 'busy']


async def test_shutdown_cancels_pending_opens_and_refuses_new_prepares(rig):
    rig.provider.handshake_delay = 1.0
    assert (await rig.prepare()).status_code == 202
    await asyncio.sleep(0.1)
    await rig.gw.close_preconnect()
    assert len(rig.gw._SLOTS) == 0
    assert (await rig.prepare()).status_code == 503
    await asyncio.sleep(1.2)
    assert rig.provider.open == 0
    assert rig.outcomes() == ['accepted', 'cancelled', 'busy']


@pytest.mark.parametrize(
    'kwargs',
    [
        {'params': {'probe': '1'}},
        {'content': b'x'},
        {'headers': {'Upgrade': 'websocket'}},
    ],
    ids=['query', 'body', 'upgrade'],
)
async def test_atypical_alive_gets_never_touch_a_prepared_socket(rig, kwargs):
    assert (await rig.prepare()).status_code == 202
    await rig.settle()
    await rig.public('GET', 'alive', **kwargs)
    assert rig.provider.dials == 2 and len(rig.gw._SLOTS) == 1
    assert rig.outcomes() == ['accepted']


async def test_other_requests_use_the_normal_transport_and_are_never_retried(rig):
    assert (await rig.prepare()).status_code == 202
    await rig.settle()
    assert (await rig.public('GET', 'api/conversations')).status_code == 200
    rig.provider.mode = ['drop']
    assert (await rig.public('POST', 'api/conversations', content=b'{}')).status_code == 502
    assert rig.provider.dials == 3 and len(rig.gw._SLOTS) == 1
    assert ('POST', '/api/conversations') not in rig.guest.requests
    assert rig.outcomes() == ['accepted']


async def test_tunnel_closes_a_prepared_socket_no_client_ever_used(rig):
    url = rig.gw.DoMarsClient.port_forward_url(PID, 8000)
    prepared = await open_prepared_websocket(url, 'synthetic-team-token')
    await asyncio.sleep(0.05)
    assert rig.provider.open == 1
    async with tcp_forward(url, 'synthetic-team-token', prepared=prepared):
        pass
    await asyncio.sleep(0.1)
    assert rig.provider.open == 0 and prepared.session.closed


async def test_app_client_is_off_by_default_and_fails_fast_when_misconfigured(
    monkeypatch, tmp_path
):
    monkeypatch.delenv('DO_MARS_GATEWAY_PRECONNECT', raising=False)
    assert preconnect.GatewayPrepareClient.from_env() is None
    monkeypatch.setenv('DO_MARS_GATEWAY_PRECONNECT', 'true')
    (tmp_path / 't').write_text('s' * 48)
    monkeypatch.setenv('DO_MARS_GATEWAY_PREPARE_TOKEN_FILE', str(tmp_path / 't'))
    monkeypatch.delenv(preconnect.PREPARE_URL_ENV, raising=False)
    with pytest.raises(KeyError):
        preconnect.GatewayPrepareClient.from_env()
    monkeypatch.setenv(preconnect.PREPARE_URL_ENV, 'http://gw:8101/prepare?x=1')
    with pytest.raises(ValueError):
        preconnect.GatewayPrepareClient.from_env()
    monkeypatch.setenv('DO_MARS_TEAM_TOKEN', 's' * 48)
    monkeypatch.setenv(preconnect.PREPARE_URL_ENV, 'http://gw:8101')
    with pytest.raises(ValueError, match='must not reuse'):
        preconnect.GatewayPrepareClient.from_env()
    (tmp_path / 't').write_text('short')
    with pytest.raises(ValueError, match='at least 32'):
        preconnect.GatewayPrepareClient.from_env()


async def test_app_client_fire_prepares_over_the_listener_without_blocking(rig):
    import uvicorn

    server = uvicorn.Server(
        uvicorn.Config(rig.gw.prepare_app, host='127.0.0.1', port=0, lifespan='off', log_level='warning')
    )
    serving = asyncio.create_task(server.serve())
    while not server.started:
        await asyncio.sleep(0.01)
    port = server.servers[0].sockets[0].getsockname()[1]
    client = preconnect.GatewayPrepareClient(f'http://127.0.0.1:{port}', rig.token)
    started = time.monotonic()
    client.fire(SID, rig.key)
    assert time.monotonic() - started < 0.05
    for _ in range(100):
        if rig.outcomes():
            break
        await asyncio.sleep(0.02)
    await client.aclose()
    server.should_exit = True
    await serving
    assert rig.outcomes()[0] == 'accepted' and len(rig.gw._SLOTS) == 1


async def test_idle_prepared_socket_close_is_bounded_in_the_request_path(rig):
    # Tunnel teardown before any loopback client attached: no reader is in
    # flight, so an unanswered close would otherwise wait aiohttp's 10 s default.
    rig.provider.mode = ['stall']
    url = rig.gw.DoMarsClient.port_forward_url(PID, 8000)
    prepared = await open_prepared_websocket(url, 'synthetic-team-token')
    started = time.monotonic()
    async with tcp_forward(url, 'synthetic-team-token', prepared=prepared):
        pass
    assert time.monotonic() - started < 0.5
    assert prepared.session.closed


async def test_shutdown_with_a_stalled_ready_socket_is_bounded(rig):
    rig.provider.mode = ['stall']
    assert (await rig.prepare()).status_code == 202
    await rig.settle()
    started = time.monotonic()
    await rig.gw.close_preconnect()
    assert time.monotonic() - started < 0.5
    assert len(rig.gw._SLOTS) == 0
