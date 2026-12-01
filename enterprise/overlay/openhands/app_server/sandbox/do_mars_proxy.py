"""Authenticated Agent Server bridge on a separate runtime origin.

Agent Server uses port 8000. Browser previews are opt-in on per-sandbox origins.
A stored session-key hash is checked before opening any provider connection;
the gateway never loads the encrypted plaintext key or forwards app cookies.
Run uvicorn with access logs disabled because legacy WS query keys are secrets.
"""

import asyncio
import hmac
import json
import logging
import os
from dataclasses import dataclass
from urllib.parse import parse_qsl, unquote, urlencode

import aiohttp
from fastapi import FastAPI, HTTPException, Request, WebSocket
from fastapi.middleware.cors import CORSMiddleware
from fastapi.responses import JSONResponse, Response, StreamingResponse
from sqlalchemy import select
from starlette.applications import Starlette
from starlette.background import BackgroundTask
from starlette.routing import Host, Mount
from starlette.websockets import WebSocketDisconnect

from openhands.app_server.sandbox.do_mars_client import DO_MARS_BACKEND, DoMarsClient
from openhands.app_server.sandbox.do_mars_credentials import valid_session_key
from openhands.app_server.sandbox.do_mars_diagnostics import (
    error_class,
    log_diagnostic,
)
from openhands.app_server.sandbox.do_mars_preview import (
    PREVIEW_COOKIE,
    PREVIEW_PORT,
    PREVIEW_SESSION_PATH,
    PREVIEW_TTL,
    issue_preview_cookie,
    preview_domain,
    preview_origin,
    valid_preview_cookie,
)
from openhands.app_server.sandbox.do_mars_preconnect import (
    PREPARE_TOKEN_HEADER,
    PreparedSlots,
    gateway_prepare_token,
    log_prepare_outcome,
    log_setup_unavailable,
    preconnect_mode,
    valid_prepare_token,
)
from openhands.app_server.sandbox.do_mars_secrets import read_secret
from openhands.app_server.sandbox.do_mars_tunnel import (
    PreparedWebSocket,
    open_prepared_websocket,
    tcp_forward,
)
from openhands.app_server.sandbox.sandbox_store import (
    LifecycleState,
    StoredSandbox,
    hash_session_api_key,
)

app = FastAPI(docs_url=None, redoc_url=None, openapi_url=None)
APP_ORIGIN = os.environ.get('DO_MARS_APP_ORIGIN', '')
if APP_ORIGIN:
    app.add_middleware(
        CORSMiddleware,
        allow_origins=[APP_ORIGIN],
        allow_methods=['*'],
        allow_headers=['Content-Type', 'X-Session-API-Key'],
        allow_credentials=False,
    )
HOP_HEADERS = {
    'host',
    'connection',
    'keep-alive',
    'proxy-authenticate',
    'proxy-authorization',
    'te',
    'trailer',
    'transfer-encoding',
    'upgrade',
    'content-length',
    'set-cookie',
}
STRIPPED_DOWNSTREAM_HEADERS = HOP_HEADERS | {
    'cookie',
    'authorization',
    'x-init-api-key',
}


@dataclass
class GatewayRow:
    provider_resource_id: str
    session_api_key_hash: str
    lifecycle_state: str


async def _load_row(sandbox_id: str) -> GatewayRow | None:
    """Read only the id mapping, key hash and settled lifecycle state.

    A plain MVCC read, never a row lock: the lifecycle worker probes idle time
    through this gateway while it holds the row ``FOR UPDATE``, so any lock
    here would make that probe conflict with itself. The gateway never writes
    the row.
    """
    from storage.database import a_session_maker

    async with a_session_maker() as db:
        row = (
            await db.execute(
                select(
                    StoredSandbox.provider_resource_id,
                    StoredSandbox.session_api_key_hash,
                    StoredSandbox.lifecycle_state,
                ).where(
                    StoredSandbox.id == sandbox_id,
                    StoredSandbox.backend == DO_MARS_BACKEND,
                )
            )
        ).first()
    if not row or not row[0] or not row[1]:
        return None
    return GatewayRow(row[0], row[1], row[2])


async def authorize(sandbox_id: str, port: int, key: str | None) -> GatewayRow:
    """Authenticate the caller, then allow a dial only to a RUNNING row.

    The key is checked before any state is revealed. A settled paused row is
    never dialed: MARS port-forwarding can wake a paused VM, and only an
    explicit Enterprise resume may do that. The check is not atomic with a
    concurrent pause: a dial authorized just before the pause commits can
    still reach the provider.
    """
    if port != 8000:
        raise HTTPException(404)
    row = await _load_row(sandbox_id)
    if row is None:
        raise HTTPException(404)
    if not key or not hmac.compare_digest(
        hash_session_api_key(key), row.session_api_key_hash
    ):
        raise HTTPException(401, 'Invalid or missing session key')
    if not valid_session_key(key, sandbox_id, row.provider_resource_id):
        raise HTTPException(401, 'Expired or incorrectly scoped session key')
    if row.lifecycle_state != LifecycleState.RUNNING:
        raise HTTPException(409, 'Sandbox is not running; resume it in Enterprise')
    return row


def _safe_path(path: str) -> None:
    decoded = path
    for _ in range(8):
        value = unquote(decoded)
        if value == decoded:
            break
        decoded = value
    # Also reject normalized traversal forms and encoded separators. Init is
    # exclusively server-side, authenticated with the bootstrap key.
    parts = [p for p in decoded.replace('\\', '/').split('/') if p]
    if (
        any(c in decoded for c in '%?#')
        or any(ord(c) < 0x20 or ord(c) == 0x7F for c in decoded)
        or any(p in ('.', '..') for p in parts)
        or [p.lower() for p in parts[:2]] == ['api', 'init']
    ):
        raise HTTPException(403)


def forwarded_headers(raw: list[tuple[bytes, bytes]]) -> dict[str, str]:
    blocked = set(STRIPPED_DOWNSTREAM_HEADERS)
    for key, value in raw:
        if key.lower() == b'connection':
            blocked.update(
                part.strip().lower() for part in value.decode('latin1').split(',')
            )
    return {
        key.decode('latin1'): value.decode('latin1')
        for key, value in raw
        if key.decode('latin1').lower() not in blocked
        and not key.decode('latin1').lower().startswith('sec-websocket-')
    }


def _tunnel_url(row: GatewayRow, port: int = 8000) -> str:
    # URL validation is shared with the control client; no token needed here.
    return DoMarsClient.port_forward_url(row.provider_resource_id, port)


# Optional preconnect (do_mars_preconnect.py). Read once; nothing is read and
# no slot table exists unless preconnect_mode() is true or auto. In auto mode
# an unusable token only leaves preconnect off (public app unchanged) and the
# prepare listener is optional (do_mars_gateway_server.py).
_PRECONNECT_MODE = preconnect_mode()
_PRECONNECT_OPTIONAL = _PRECONNECT_MODE == 'auto'
_PREPARE_TOKEN = gateway_prepare_token(_PRECONNECT_MODE)
_PRECONNECT = bool(_PREPARE_TOKEN)
_SLOTS = PreparedSlots(open_prepared_websocket) if _PRECONNECT else None
# Bounds only the wait for response headers over a prepared socket, so a
# stale one leaves time for the fresh-tunnel fallback to dial.
_PREPARED_ALIVE_RESPONSE_TIMEOUT_SECONDS = 0.5


@app.get('/alive')
async def alive():
    return {'status': 'ok'}


@app.api_route(
    '/{sandbox_id}/{port}/{path:path}',
    methods=['GET', 'POST', 'PUT', 'PATCH', 'DELETE', 'HEAD', 'OPTIONS'],
)
async def proxy_http(request: Request, sandbox_id: str, port: int, path: str):
    _safe_path(path)
    row = await authorize(sandbox_id, port, request.headers.get('x-session-api-key'))
    if _SLOTS is not None and _is_plain_alive(request, port, path):
        return await _proxy_alive(request, sandbox_id, row)
    return await _proxy_guest_http(request, row, port, path)


def _is_plain_alive(request: Request, port: int, path: str) -> bool:
    """The only request a prepared socket may carry: idempotent, body-less."""
    headers = request.headers
    return (
        request.method == 'GET'
        and port == 8000
        and path == 'alive'
        and not request.scope['query_string']
        and headers.get('content-length', '0') == '0'
        and 'transfer-encoding' not in headers
        and 'upgrade' not in headers
    )


async def _proxy_alive(request: Request, sandbox_id: str, row: GatewayRow):
    assert _SLOTS is not None
    prepared, outcome = _SLOTS.take(
        sandbox_id, row.provider_resource_id, row.session_api_key_hash
    )
    if outcome != 'miss_none':
        log_prepare_outcome('gateway.prepare_use', outcome)
    if prepared is None:
        return await _proxy_guest_http(request, row, 8000, 'alive')
    try:
        return await _proxy_guest_http(request, row, 8000, 'alive', prepared=prepared)
    except HTTPException as exc:
        if exc.status_code != 502:
            raise
    # Only a transport failure before any response: this GET is idempotent,
    # so exactly one fresh-tunnel attempt is safe. Nothing else is retried.
    log_prepare_outcome('gateway.prepare_use', 'stale_fallback', level=logging.WARNING)
    # The prepared attempt can outlive a pause or key rotation; the fresh dial
    # is authorized again against the current row and fails closed otherwise.
    row = await authorize(sandbox_id, 8000, request.headers.get('x-session-api-key'))
    return await _proxy_guest_http(request, row, 8000, 'alive')


async def _proxy_guest_http(
    request: Request,
    row: GatewayRow,
    port: int,
    path: str,
    *,
    prepared: PreparedWebSocket | None = None,
):
    tunnel = tcp_forward(
        _tunnel_url(row, port), read_secret('DO_MARS_TEAM_TOKEN'), prepared=prepared
    )
    try:
        origin = await tunnel.__aenter__()
    except BaseException:
        if prepared is not None:
            await prepared.aclose()
        raise
    client = aiohttp.ClientSession(
        timeout=aiohttp.ClientTimeout(total=None, connect=20), auto_decompress=False
    )
    response: aiohttp.ClientResponse | None = None
    closed = False

    async def close():
        nonlocal closed
        if closed:
            return
        closed = True
        if response is not None:
            response.close()
        await client.close()
        await tunnel.__aexit__(None, None, None)

    try:
        query = request.scope['query_string'].decode('ascii')
        target = origin + '/' + path + ('?' + query if query else '')
        headers = forwarded_headers(request.scope['headers'])
        if port == PREVIEW_PORT:
            # Browser and provider auth must never land in the preview app.
            headers = {
                key: value
                for key, value in headers.items()
                if key.lower()
                not in {'x-session-api-key', 'x-access-token', 'x-forwarded-host'}
            }
        sending = client.request(
            request.method,
            target,
            # A prepared attempt is only ever a body-less GET /alive; leaving
            # the request stream unread keeps the fresh-tunnel fallback valid.
            data=None if prepared is not None else request.stream(),
            headers=headers,
            allow_redirects=False,
        )
        if prepared is not None:
            response = await asyncio.wait_for(
                sending, _PREPARED_ALIVE_RESPONSE_TIMEOUT_SECONDS
            )
        else:
            response = await sending
        if response.status >= 400:
            log_diagnostic(
                'do_mars.gateway_guest_response',
                operation='gateway.http',
                method=request.method,
                status_code=response.status,
            )

        async def chunks():
            try:
                async for chunk in response.content.iter_chunked(65536):
                    yield chunk
            finally:
                await close()

        headers_out = {
            key: value
            for key, value in response.headers.items()
            if key.lower() not in HOP_HEADERS
            and (port != PREVIEW_PORT or not key.lower().startswith('access-control-'))
        }
        streamed = StreamingResponse(
            chunks(),
            status_code=response.status,
            headers=headers_out,
            background=BackgroundTask(close),
        )
        if port == PREVIEW_PORT:
            streamed.headers.append(
                'Content-Security-Policy',
                f"frame-ancestors {APP_ORIGIN}; worker-src 'none'",
            )
            streamed.headers['Cache-Control'] = 'private, no-store'
            streamed.headers['Referrer-Policy'] = 'no-referrer'
        return streamed
    except (aiohttp.ClientError, TimeoutError) as exc:
        log_diagnostic(
            'do_mars.gateway_guest_transport_error',
            operation='gateway.http',
            method=request.method,
            error_class=error_class(exc),
        )
        await close()
        raise HTTPException(502, 'MARS guest transport unavailable') from None
    except BaseException:
        await close()
        raise


@app.websocket('/{sandbox_id}/{port}/{path:path}')
async def proxy_websocket(websocket: WebSocket, sandbox_id: str, port: int, path: str):
    accepted = False
    try:
        _safe_path(path)
        if port != 8000:
            raise HTTPException(404)
        origin_header = websocket.headers.get('origin')
        if origin_header and origin_header != APP_ORIGIN:
            raise HTTPException(403)
        header_key = websocket.headers.get('x-session-api-key')
        query_key = websocket.query_params.get('session_api_key')
        if header_key and query_key and not hmac.compare_digest(header_key, query_key):
            raise HTTPException(401)
        supplied_key = header_key or query_key
        if not supplied_key:
            # Current SDK authenticates in its first WS frame. Accept only
            # the outer socket, with no provider connection until validated.
            await websocket.accept()
            accepted = True
            frame = await asyncio.wait_for(websocket.receive_text(), timeout=5)
            if len(frame) > 8192:
                raise HTTPException(401)
            auth = json.loads(frame)
            if not isinstance(auth, dict) or auth.get('type') != 'auth':
                raise HTTPException(401)
            supplied_key = auth.get('session_api_key')
            if not isinstance(supplied_key, str):
                raise HTTPException(401)
        row = await authorize(sandbox_id, port, supplied_key)
    except (HTTPException, ValueError, TimeoutError, WebSocketDisconnect):
        await websocket.close(code=1008)
        return
    try:
        async with tcp_forward(
            _tunnel_url(row), read_secret('DO_MARS_TEAM_TOKEN')
        ) as origin:
            async with aiohttp.ClientSession(
                timeout=aiohttp.ClientTimeout(total=None, connect=20)
            ) as client:
                query = urlencode(
                    [
                        (k, v)
                        for k, v in parse_qsl(
                            websocket.scope['query_string'].decode('ascii'),
                            keep_blank_values=True,
                        )
                        if k != 'session_api_key'
                    ]
                )
                target = origin + '/' + path + ('?' + query if query else '')
                headers = forwarded_headers(websocket.scope['headers'])
                headers['X-Session-API-Key'] = supplied_key or ''
                protocols = [
                    x.strip()
                    for x in websocket.headers.get('sec-websocket-protocol', '').split(
                        ','
                    )
                    if x.strip()
                ]
                async with client.ws_connect(
                    target,
                    headers=headers,
                    protocols=protocols,
                    max_msg_size=16 * 1024 * 1024,
                ) as ws:
                    if not accepted:
                        await websocket.accept(subprotocol=ws.protocol)

                    async def send():
                        while True:
                            message = await websocket.receive()
                            if message['type'] == 'websocket.disconnect':
                                break
                            if message.get('text') is not None:
                                await ws.send_str(message['text'])
                            elif message.get('bytes') is not None:
                                await ws.send_bytes(message['bytes'])

                    async def receive():
                        async for message in ws:
                            if message.type == aiohttp.WSMsgType.TEXT:
                                await websocket.send_text(message.data)
                            elif message.type == aiohttp.WSMsgType.BINARY:
                                await websocket.send_bytes(message.data)

                    tasks = [
                        asyncio.create_task(send()),
                        asyncio.create_task(receive()),
                    ]
                    try:
                        await asyncio.wait(tasks, return_when=asyncio.FIRST_COMPLETED)
                    finally:
                        for task in tasks:
                            task.cancel()
                        await asyncio.gather(*tasks, return_exceptions=True)
    except aiohttp.WSServerHandshakeError as exc:
        log_diagnostic(
            'do_mars.gateway_guest_ws_failed',
            operation='gateway.ws',
            phase='handshake',
            handshake_status=exc.status,
            error_class=error_class(exc),
        )
    except (aiohttp.ClientError, TimeoutError) as exc:
        log_diagnostic(
            'do_mars.gateway_guest_ws_failed',
            operation='gateway.ws',
            phase='stream',
            error_class=error_class(exc),
        )
    except WebSocketDisconnect:
        pass
    finally:
        try:
            await websocket.close()
        except RuntimeError:
            pass


def build_preview_app(domain: str) -> FastAPI:
    preview_app = FastAPI(
        docs_url=None, redoc_url=None, openapi_url=None, redirect_slashes=False
    )
    preview_app.add_middleware(
        CORSMiddleware,
        allow_origins=[APP_ORIGIN],
        allow_methods=['POST'],
        allow_headers=['X-Session-API-Key'],
        allow_credentials=True,
    )

    def preview_target(request: Request) -> tuple[str, str]:
        sandbox_id = request.path_params['sandbox_id']
        try:
            origin = preview_origin(domain, sandbox_id)
        except ValueError:
            raise HTTPException(404) from None
        if request.headers.get('host') != origin.removeprefix('https://'):
            raise HTTPException(404)
        return sandbox_id, origin

    @preview_app.post(PREVIEW_SESSION_PATH)
    async def start_preview_session(request: Request):
        sandbox_id, _ = preview_target(request)
        if request.headers.get('origin') != APP_ORIGIN:
            raise HTTPException(403)
        row = await authorize(
            sandbox_id, 8000, request.headers.get('x-session-api-key')
        )
        response = Response(status_code=204, headers={'Cache-Control': 'no-store'})
        response.set_cookie(
            PREVIEW_COOKIE,
            issue_preview_cookie(
                sandbox_id, row.provider_resource_id, row.session_api_key_hash
            ),
            max_age=PREVIEW_TTL,
            secure=True,
            httponly=True,
            samesite='strict',
        )
        return response

    @preview_app.api_route(
        '/{path:path}', methods=['GET', 'HEAD', 'POST', 'PUT', 'PATCH', 'DELETE']
    )
    async def preview_http(request: Request, path: str):
        sandbox_id, origin = preview_target(request)
        _safe_path(path)
        if unquote('/' + path).rstrip('/') == PREVIEW_SESSION_PATH:
            raise HTTPException(404)
        if (
            request.method not in ('GET', 'HEAD')
            and request.headers.get('origin') != origin
        ):
            raise HTTPException(403)
        row = await _load_row(sandbox_id)
        if not row:
            raise HTTPException(404)
        cookie = request.cookies.get(PREVIEW_COOKIE)
        if not cookie or not valid_preview_cookie(
            cookie, sandbox_id, row.provider_resource_id, row.session_api_key_hash
        ):
            raise HTTPException(401, 'Preview session required')
        if row.lifecycle_state != LifecycleState.RUNNING:
            raise HTTPException(409, 'Sandbox is not running; resume it in Enterprise')
        return await _proxy_guest_http(request, row, PREVIEW_PORT, path)

    return preview_app


_preview_domain = preview_domain(APP_ORIGIN)
if _preview_domain:
    app = Starlette(
        routes=[
            Host('{sandbox_id}.' + _preview_domain, build_preview_app(_preview_domain)),
            Mount('/', app),
        ]
    )


# Cluster-local prepare listener. Never mounted on ``app``: it is served only
# by do_mars_gateway_server on its own port, which no public route reaches.
prepare_app = FastAPI(docs_url=None, redoc_url=None, openapi_url=None)


@prepare_app.post('/prepare/{sandbox_id}')
async def prepare_preconnect(request: Request, sandbox_id: str):
    slots = _SLOTS
    if slots is None:
        raise HTTPException(404)
    if not valid_prepare_token(request.headers.get(PREPARE_TOKEN_HEADER), _PREPARE_TOKEN):
        raise HTTPException(401)
    row = await authorize(sandbox_id, 8000, request.headers.get('x-session-api-key'))
    outcome = slots.offer(
        sandbox_id,
        row.provider_resource_id,
        row.session_api_key_hash,
        _tunnel_url(row),
        read_secret('DO_MARS_TEAM_TOKEN'),
    )
    log_prepare_outcome('gateway.prepare', outcome)
    status = {'accepted': 202, 'duplicate': 409, 'busy': 503}[outcome]
    return JSONResponse({'outcome': outcome}, status_code=status)


async def close_preconnect() -> None:
    if _SLOTS is not None:
        await _SLOTS.aclose()


async def disable_preconnect(exc: BaseException | None = None) -> None:
    """Auto mode: the optional prepare listener is unavailable, so turn
    preconnect off for this process. Requests already use the normal transport
    whenever no slot exists; the public app is never affected."""
    global _SLOTS, _PRECONNECT
    slots, _SLOTS, _PRECONNECT = _SLOTS, None, False
    log_setup_unavailable(exc)
    if slots is not None:
        await slots.aclose()
