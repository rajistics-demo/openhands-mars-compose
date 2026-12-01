"""Warm-pool init over one shared tunnel (DO_MARS_INIT_TUNNEL_REUSE): focused regressions.

The transport tests use the real tunnel code against a local provider
WebSocket bridge and guest, with no conftest fixtures (``--noconftest`` safe).
The service tests need the Enterprise tree and skip without it.
"""

import asyncio
import inspect
import logging

import pytest
from aiohttp import web

from openhands.app_server.errors import SandboxError
from openhands.app_server.sandbox import do_mars_tunnel as tunnel
from openhands.app_server.sandbox.do_mars_tunnel import (
    SharedTunnelUnavailable,
    TunnelHttpResponse,
    shared_or_fresh_request,
    shared_tunnel,
)

DIAG = 'openhands.app_server.sandbox.do_mars_diagnostics'
TOKEN = 'synthetic-team-token'


class Guest:
    """Agent Server stand-in: records each request and the TCP connection it used."""

    def __init__(self):
        self.requests: list[tuple[str, int]] = []
        self.mode: list[str] = []  # per-request behaviour, consumed in order

    async def handle(self, request: web.Request):
        mode = self.mode.pop(0) if self.mode else 'ok'
        await request.read()
        self.requests.append((request.method, id(request.transport)))
        if mode == 'drop':  # read the request, then vanish without replying
            request.transport.close()
            await asyncio.sleep(0.05)
            return web.Response()
        headers = {'Connection': 'close'} if mode == 'close' else {}
        if mode == 'big':
            return web.Response(body=b'x' * (4 * 1024 * 1024 + 1))
        if mode == 'redirect':
            return web.Response(status=302, headers={'Location': 'https://elsewhere.example.invalid/'})
        return web.json_response({'state': 'dormant'}, headers=headers)


class Provider:
    """MARS port-forward stand-in: one WebSocket per dial, bridged to the guest."""

    def __init__(self, guest_port: int):
        self.guest_port = guest_port
        self.dials = 0

    async def forward(self, request: web.Request):
        self.dials += 1
        ws = web.WebSocketResponse()
        await ws.prepare(request)
        reader, writer = await asyncio.open_connection('127.0.0.1', self.guest_port)

        async def up():
            async for msg in ws:
                writer.write(msg.data)
                await writer.drain()
            writer.close()

        async def down():
            while data := await reader.read(65536):
                await ws.send_bytes(data)
            await ws.close()

        tasks = [asyncio.create_task(up()), asyncio.create_task(down())]
        await asyncio.wait(tasks, return_when=asyncio.FIRST_COMPLETED)
        for task in tasks:
            task.cancel()
        await asyncio.gather(*tasks, return_exceptions=True)
        writer.close()
        return ws


async def _serve(app):
    runner = web.AppRunner(app)
    await runner.setup()
    site = web.TCPSite(runner, '127.0.0.1', 0)
    await site.start()
    return runner, site._server.sockets[0].getsockname()[1]


@pytest.fixture
async def rig():
    guest = Guest()
    gapp = web.Application()
    gapp.router.add_route('*', '/{tail:.*}', guest.handle)
    grunner, gport = await _serve(gapp)
    provider = Provider(gport)
    papp = web.Application()
    papp.router.add_get('/forward', provider.forward)
    prunner, pport = await _serve(papp)
    records: list[str] = []

    class Capture(logging.Handler):
        def emit(self, record):
            records.append(record.getMessage())

    handler = Capture(logging.DEBUG)
    logger = logging.getLogger(DIAG)
    old = logger.level
    logger.setLevel(logging.DEBUG)
    logger.addHandler(handler)
    try:
        yield guest, provider, f'ws://127.0.0.1:{pport}/forward', records
    finally:
        logger.removeHandler(handler)
        logger.setLevel(old)
        await prunner.cleanup()
        await grunner.cleanup()


async def _init(shared, url, method, body=b''):
    return await shared_or_fresh_request(
        shared, url, do_bearer_token=TOKEN, http_host='localhost', method=method,
        path='/api/init', headers={}, body=body,
        operation='init.probe' if method == 'GET' else 'init.post',
    )


async def test_get_and_post_share_one_websocket_and_one_tcp_connection(rig):
    guest, provider, url, records = rig
    async with shared_tunnel(url, TOKEN) as shared:
        probe, a = await _init(shared, url, 'GET')
        post, b = await _init(shared, url, 'POST', b'{"x": 1}')
    assert probe.status_code == post.status_code == 200 and a and b
    assert provider.dials == 1
    assert [m for m, _ in guest.requests] == ['GET', 'POST']
    assert len({conn for _, conn in guest.requests}) == 1  # keep-alive reuse
    assert 'do_mars.init_tunnel_fresh' not in records


async def test_peer_closing_between_requests_falls_back_before_sending(rig):
    guest, provider, url, records = rig
    guest.mode = ['close']  # GET reply ends the connection
    async with shared_tunnel(url, TOKEN) as shared:
        _, a = await _init(shared, url, 'GET')
        await asyncio.sleep(0.05)
        post, b = await _init(shared, url, 'POST', b'{}')
    assert a and not b and post.status_code == 200
    # The POST reached the guest exactly once, over a fresh tunnel.
    assert [m for m, _ in guest.requests] == ['GET', 'POST'] and provider.dials == 2
    assert records.count('do_mars.init_tunnel_fresh') == 1


async def test_second_tcp_connection_is_refused_before_it_is_created(rig):
    guest, provider, url, _ = rig
    guest.mode = ['close']
    async with shared_tunnel(url, TOKEN) as shared:
        await shared.request(http_host='localhost', method='GET', path='/api/init', headers={})
        await asyncio.sleep(0.05)
        with pytest.raises(SharedTunnelUnavailable):
            await shared.request(http_host='localhost', method='POST', path='/api/init', headers={})
        assert shared.broken
    assert [m for m, _ in guest.requests] == ['GET'] and provider.dials == 1


async def test_failure_before_post_headers_are_written_falls_back_unsent(rig, monkeypatch):
    guest, provider, url, records = rig
    async with shared_tunnel(url, TOKEN) as shared:
        await _init(shared, url, 'GET')
        real = shared._client.request

        def refuse_before_send(*args, **kwargs):
            import aiohttp

            raise aiohttp.ClientConnectionError('synthetic: before headers')

        monkeypatch.setattr(shared._client, 'request', refuse_before_send)
        post, used = await _init(shared, url, 'POST', b'{}')
        monkeypatch.setattr(shared._client, 'request', real)
    assert not used and post.status_code == 200
    # Nothing was written on the shared connection: exactly one POST, fresh.
    assert [m for m, _ in guest.requests] == ['GET', 'POST'] and provider.dials == 2
    assert records.count('do_mars.init_tunnel_fresh') == 1


async def test_ambiguous_post_failure_is_never_replayed(rig):
    guest, provider, url, records = rig
    guest.mode = ['ok', 'drop']  # POST read by the guest, reply lost
    async with shared_tunnel(url, TOKEN) as shared:
        await _init(shared, url, 'GET')
        with pytest.raises(SandboxError, match='transport failed'):
            await _init(shared, url, 'POST', b'{}')
    assert [m for m, _ in guest.requests] == ['GET', 'POST']
    assert provider.dials == 1  # no fresh tunnel, no second POST
    assert 'do_mars.init_tunnel_fresh' not in records


async def test_shared_requests_keep_body_and_redirect_bounds(rig):
    guest, _, url, _ = rig
    guest.mode = ['redirect']
    async with shared_tunnel(url, TOKEN) as shared:
        response, _ = await _init(shared, url, 'GET')
    assert response.status_code == 302 and len(guest.requests) == 1
    guest.mode = ['big']
    async with shared_tunnel(url, TOKEN) as shared:
        with pytest.raises(SandboxError, match='exceeds limit'):
            await _init(shared, url, 'GET')
        assert shared.broken


async def test_cancellation_closes_the_shared_tunnel(rig):
    _, provider, url, _ = rig

    async def hold():
        async with shared_tunnel(url, TOKEN) as shared:
            await shared.request(http_host='localhost', method='GET', path='/api/init', headers={})
            await asyncio.sleep(30)

    task = asyncio.create_task(hold())
    await asyncio.sleep(0.2)
    task.cancel()
    with pytest.raises(asyncio.CancelledError):
        await asyncio.wait_for(task, 2)
    assert provider.dials == 1


# --- service wiring (Enterprise tree only) ---------------------------------


def _service_module():
    pytest.importorskip('openhands.agent_server')
    from openhands.app_server.sandbox import do_mars_sandbox_service

    return do_mars_sandbox_service


def _fixtures(mod):
    from unittest.mock import AsyncMock

    from pydantic import SecretStr

    from openhands.app_server.sandbox.do_mars_client import DoMarsSession
    from openhands.app_server.sandbox.do_mars_spec_service import DoMarsSpecInfo
    from openhands.app_server.sandbox.sandbox_store import StoredSandbox

    service = mod.DoMarsSandboxService(
        user_context=AsyncMock(), db_session=AsyncMock(), httpx_client=AsyncMock(),
        max_num_sandboxes=6, sandbox_spec_service=AsyncMock(), do=AsyncMock(),
        do_bearer_token=TOKEN, gateway_base_url='https://runtime.example.test',
        callback_url='https://callback.example.test',
    )
    service.do.port_forward_url = lambda *args: 'wss://provider.example.test/forward'
    row = StoredSandbox(id='fixture', session_api_key=SecretStr('k'), backend='do-mars',
                        sandbox_spec_id='fixture')
    spec = DoMarsSpecInfo(id='fixture', config_id='fixture', init_api_key=SecretStr('b'),
                          command=None, working_dir='/workspace')
    session = DoMarsSession('a' * 32, 'fixture', 'SESSION_STATUS_READY', 'fixture', None)
    return service, row, spec, session


async def test_flag_off_and_cold_init_use_fresh_tunnels_exactly_as_before(monkeypatch):
    mod = _service_module()
    from unittest.mock import AsyncMock

    service, row, spec, session = _fixtures(mod)
    fresh = AsyncMock(side_effect=[TunnelHttpResponse(200, {}, b'{"state":"dormant"}'),
                                   TunnelHttpResponse(200, {}, b'{}')])
    monkeypatch.setattr(mod, 'tunnel_http_request', fresh)
    monkeypatch.setattr(mod, 'shared_tunnel', lambda *a: pytest.fail('shared tunnel used'))
    await service._init_agent_server(row, session, spec, None)
    assert [c.kwargs['method'] for c in fresh.call_args_list] == ['GET', 'POST']
    # Only the warm-pool claim passes the flag; the cold create path never does.
    source = inspect.getsource(mod)
    assert source.count('reuse_tunnel=self.init_tunnel_reuse') == 1
    assert 'reuse_tunnel=self.init_tunnel_reuse' in inspect.getsource(
        mod.DoMarsSandboxService._start_sandbox_from_pool)


async def test_flag_on_warm_init_shares_the_tunnel_and_logs_it(monkeypatch, caplog):
    mod = _service_module()
    from contextlib import asynccontextmanager

    service, row, spec, session = _fixtures(mod)
    sent: list[str] = []

    class Shared:
        broken = False

        async def request(self, *, method, **kwargs):
            sent.append(method)
            body = b'{"state":"dormant"}' if method == 'GET' else b'{}'
            return TunnelHttpResponse(200, {}, body)

    @asynccontextmanager
    async def fake_shared(*args):
        yield Shared()

    monkeypatch.setattr(mod, 'shared_tunnel', fake_shared)
    monkeypatch.setattr(mod, 'tunnel_http_request', lambda *a, **k: pytest.fail('fresh tunnel used'))
    with caplog.at_level(logging.INFO, logger=DIAG):
        await service._init_agent_server(row, session, spec, None, reuse_tunnel=True)
    assert sent == ['GET', 'POST']
    assert [r.getMessage() for r in caplog.records].count('do_mars.init_tunnel_shared') == 1
    assert not any('fixture' in str(vars(r)) or TOKEN in str(vars(r)) for r in caplog.records)


def test_flag_is_strict_and_off_by_default(monkeypatch):
    mod = _service_module()
    monkeypatch.delenv('DO_MARS_INIT_TUNNEL_REUSE', raising=False)
    assert mod._init_tunnel_reuse_from_env() is False
    monkeypatch.setenv('DO_MARS_INIT_TUNNEL_REUSE', 'true')
    assert mod._init_tunnel_reuse_from_env() is True
    monkeypatch.setenv('DO_MARS_INIT_TUNNEL_REUSE', 'yes')
    with pytest.raises(ValueError):
        mod._init_tunnel_reuse_from_env()


def test_shared_helpers_exist_on_the_tunnel_module():
    assert tunnel.shared_tunnel is shared_tunnel
