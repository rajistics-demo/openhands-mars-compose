"""HTTP and WebSocket clients over MARS' raw TCP port-forward transport.

A loopback listener adapts one local TCP connection to one DO WebSocket. HTTP
framing, chunking and inner WebSocket frames are handled by aiohttp, rather
than interpreting partial TCP packets as complete HTTP messages.
"""

import asyncio
from contextlib import asynccontextmanager, suppress
from dataclasses import dataclass
from typing import AsyncIterator

import aiohttp

from openhands.app_server.errors import SandboxError
from openhands.app_server.sandbox.do_mars_diagnostics import (
    error_class,
    log_diagnostic,
)

DEFAULT_TUNNEL_TIMEOUT_SECONDS = 30.0
# Prepared sockets only: a dead provider peer must not stall the close
# handshake, which would delay the caller's fresh-tunnel fallback.
PREPARED_WS_CLOSE_TIMEOUT_SECONDS = 0.2
_PREPARED_CLOSE_BOUND_SECONDS = 0.3


@dataclass
class PreparedWebSocket:
    """An already-open provider WebSocket and the client session that owns it.

    Owned by exactly one holder at a time; ``aclose`` is idempotent.
    """

    ws: aiohttp.ClientWebSocketResponse
    session: aiohttp.ClientSession

    async def aclose(self) -> None:
        try:
            with suppress(Exception):
                await asyncio.wait_for(self.ws.close(), _PREPARED_CLOSE_BOUND_SECONDS)
        finally:
            with suppress(Exception):
                await self.session.close()


def _dial(
    session: aiohttp.ClientSession,
    websocket_url: str,
    token: str,
    **options,
):
    return session.ws_connect(
        websocket_url,
        headers={'Authorization': f'Bearer {token}'},
        max_msg_size=16 * 1024 * 1024,
        autoclose=True,
        autoping=True,
        **options,
    )


async def open_prepared_websocket(websocket_url: str, token: str) -> PreparedWebSocket:
    """Dial exactly as ``tcp_forward`` does, but hand the open socket to the caller."""
    session = aiohttp.ClientSession(
        timeout=aiohttp.ClientTimeout(total=None, connect=20)
    )
    try:
        ws = await _dial(
            session,
            websocket_url,
            token,
            timeout=aiohttp.ClientWSTimeout(ws_close=PREPARED_WS_CLOSE_TIMEOUT_SECONDS),
        )
    except BaseException:
        await session.close()
        raise
    return PreparedWebSocket(ws, session)


@asynccontextmanager
async def _websocket(
    upstream: aiohttp.ClientSession,
    websocket_url: str,
    token: str,
    prepared: PreparedWebSocket | None,
) -> AsyncIterator[aiohttp.ClientWebSocketResponse]:
    if prepared is not None:
        try:
            yield prepared.ws
        finally:
            await prepared.aclose()
        return
    async with _dial(upstream, websocket_url, token) as ws:
        yield ws


@dataclass
class TunnelHttpResponse:
    status_code: int
    headers: dict[str, str]
    body: bytes


@asynccontextmanager
async def tcp_forward(
    websocket_url: str,
    token: str,
    *,
    prepared: PreparedWebSocket | None = None,
) -> AsyncIterator[str]:
    """Expose a loopback endpoint for exactly one TCP connection.

    The listener stops accepting after the first client, so each forward is
    one local TCP connection to one provider WebSocket. ``prepared`` replaces
    the dial with an already-open socket; this forward then owns it and closes
    it on every exit path, including when no client ever connects.
    """
    tasks: set[asyncio.Task] = set()
    accepted: list[asyncio.Task] = []
    async with aiohttp.ClientSession(
        timeout=aiohttp.ClientTimeout(total=None, connect=20)
    ) as upstream:

        async def connection(
            reader: asyncio.StreamReader, writer: asyncio.StreamWriter
        ):
            task = asyncio.current_task()
            assert task is not None
            if accepted:
                # One loopback connection per forward: a second local client
                # must never ride this caller's authenticated provider dial.
                writer.close()
                return
            accepted.append(task)
            server.close()
            tasks.add(task)
            phase = 'handshake'
            try:
                async with _websocket(upstream, websocket_url, token, prepared) as ws:
                    phase = 'stream'

                    async def send():
                        while chunk := await reader.read(65536):
                            await ws.send_bytes(chunk)

                    async def receive():
                        async for message in ws:
                            if message.type == aiohttp.WSMsgType.BINARY:
                                writer.write(message.data)
                                await writer.drain()
                            elif message.type in (
                                aiohttp.WSMsgType.TEXT,
                                aiohttp.WSMsgType.ERROR,
                            ):
                                # Type only: a provider text frame may carry
                                # an error message, never logged verbatim.
                                log_diagnostic(
                                    'do_mars.tunnel_ws_closed',
                                    phase='provider_frame',
                                    frame_type=message.type.name,
                                )
                                break

                    pumps = [
                        asyncio.create_task(send()),
                        asyncio.create_task(receive()),
                    ]
                    try:
                        await asyncio.wait(pumps, return_when=asyncio.FIRST_COMPLETED)
                    finally:
                        for pump in pumps:
                            pump.cancel()
                        await asyncio.gather(*pumps, return_exceptions=True)
                    if ws.close_code not in (None, 1000):
                        log_diagnostic(
                            'do_mars.tunnel_ws_closed',
                            phase='stream',
                            close_code=ws.close_code,
                        )
            except aiohttp.WSServerHandshakeError as exc:
                log_diagnostic(
                    'do_mars.tunnel_ws_failed',
                    phase='handshake',
                    handshake_status=exc.status,
                    error_class=error_class(exc),
                )
            except (aiohttp.ClientError, OSError, TimeoutError) as exc:
                log_diagnostic(
                    'do_mars.tunnel_ws_failed',
                    phase=phase,
                    error_class=error_class(exc),
                )
            finally:
                writer.close()
                with suppress(OSError):
                    await writer.wait_closed()
                tasks.discard(task)

        server = await asyncio.start_server(connection, '127.0.0.1', 0)
        assert server.sockets
        port = server.sockets[0].getsockname()[1]
        try:
            yield f'http://127.0.0.1:{port}'
        finally:
            server.close()
            # Cancel first: on Python 3.12+ wait_closed() also waits for
            # active connections, which would otherwise hang on a stuck pump.
            active = list(tasks)
            for task in active:
                task.cancel()
            await asyncio.gather(*active, return_exceptions=True)
            await server.wait_closed()
            if prepared is not None:
                await prepared.aclose()


async def tunnel_http_request(
    websocket_url: str,
    *,
    do_bearer_token: str,
    http_host: str,
    method: str,
    path: str,
    headers: dict[str, str],
    body: bytes = b'',
    timeout_seconds: float = DEFAULT_TUNNEL_TIMEOUT_SECONDS,
) -> TunnelHttpResponse:
    """Bounded HTTP request; only idempotent readiness GETs are retried.

    A POST whose reply was lost must be reconciled by its caller, never replayed
    here. Redirects are disabled so session credentials stay in this guest.
    """
    deadline = asyncio.get_running_loop().time() + timeout_seconds
    attempts = 0
    while True:
        remaining = deadline - asyncio.get_running_loop().time()
        if remaining <= 0:
            log_diagnostic(
                'do_mars.tunnel_request_failed',
                method=method,
                reason='confirmation_timeout',
                attempts=attempts,
            )
            raise SandboxError('MARS guest request timed out', status_code=502)
        attempts += 1
        try:
            async with tcp_forward(websocket_url, do_bearer_token) as origin:
                async with aiohttp.ClientSession(
                    timeout=aiohttp.ClientTimeout(total=remaining),
                    auto_decompress=False,
                ) as client:
                    async with client.request(
                        method,
                        origin + path,
                        headers={**headers, 'Host': http_host},
                        data=body or None,
                        allow_redirects=False,
                    ) as response:
                        content = bytearray()
                        async for chunk in response.content.iter_chunked(65536):
                            content.extend(chunk)
                            if len(content) > 4 * 1024 * 1024:
                                raise SandboxError('MARS guest response exceeds limit')
                        return TunnelHttpResponse(
                            response.status, dict(response.headers), bytes(content)
                        )
        except (aiohttp.ClientError, TimeoutError) as exc:
            if method != 'GET' or asyncio.get_running_loop().time() >= deadline:
                log_diagnostic(
                    'do_mars.tunnel_request_failed',
                    method=method,
                    reason='transport_error',
                    error_class=error_class(exc),
                    attempts=attempts,
                )
                raise SandboxError(
                    'MARS guest transport failed', status_code=502
                ) from exc
            await asyncio.sleep(min(1.0, max(0.0, remaining)))


class SharedTunnelUnavailable(Exception):
    """The shared connection cannot carry this request and nothing was sent."""


class SharedTunnel:
    """Sequential requests over one keep-alive loopback TCP connection.

    Used only by warm-pool init (``DO_MARS_INIT_TUNNEL_REUSE=true``). A
    request either raises ``SharedTunnelUnavailable`` before anything was
    written (the caller may use a fresh tunnel), or behaves like one bounded
    ``tunnel_http_request`` attempt with no retry. After any failure the
    tunnel is marked broken and refuses further requests.
    """

    def __init__(self, client: aiohttp.ClientSession | None, origin: str):
        self._client = client
        self._origin = origin
        self.broken = False
        # Set by the session's request-headers-sent trace. A failure before it
        # fires means nothing of this request was written to the connection.
        self.headers_sent = False

    async def request(
        self,
        *,
        http_host: str,
        method: str,
        path: str,
        headers: dict[str, str],
        body: bytes = b'',
        timeout_seconds: float = DEFAULT_TUNNEL_TIMEOUT_SECONDS,
    ) -> TunnelHttpResponse:
        if self.broken:
            raise SharedTunnelUnavailable()
        assert self._client is not None
        self.headers_sent = False
        try:
            async with self._client.request(
                method,
                self._origin + path,
                headers={**headers, 'Host': http_host},
                data=body or None,
                allow_redirects=False,
                timeout=aiohttp.ClientTimeout(total=timeout_seconds),
            ) as response:
                content = bytearray()
                async for chunk in response.content.iter_chunked(65536):
                    content.extend(chunk)
                    if len(content) > 4 * 1024 * 1024:
                        raise SandboxError('MARS guest response exceeds limit')
                return TunnelHttpResponse(
                    response.status, dict(response.headers), bytes(content)
                )
        except (aiohttp.ClientError, TimeoutError) as exc:
            self.broken = True
            if not self.headers_sent:
                raise SharedTunnelUnavailable() from exc
            raise
        except BaseException:
            self.broken = True
            raise


@asynccontextmanager
async def shared_tunnel(websocket_url: str, token: str) -> AsyncIterator[SharedTunnel]:
    """One provider WebSocket (``tcp_forward``) and one keep-alive client
    connection to it, owned by one caller and closed on every exit path.

    ``tcp_forward`` accepts a single loopback connection, so a second TCP
    connection is refused before it is created: if the first was closed by
    the peer, the next request raises ``SharedTunnelUnavailable`` unsent.
    """
    async with tcp_forward(websocket_url, token) as origin:
        created = 0
        tunnel = SharedTunnel(None, origin)

        async def on_create(*_args) -> None:
            nonlocal created
            created += 1
            if created > 1:
                raise SharedTunnelUnavailable()

        async def on_headers_sent(*_args) -> None:
            tunnel.headers_sent = True

        trace = aiohttp.TraceConfig()
        trace.on_connection_create_start.append(on_create)
        trace.on_request_headers_sent.append(on_headers_sent)
        async with aiohttp.ClientSession(
            connector=aiohttp.TCPConnector(limit=1),
            trace_configs=[trace],
            auto_decompress=False,
        ) as client:
            tunnel._client = client
            yield tunnel


async def shared_or_fresh_request(
    shared: SharedTunnel,
    websocket_url: str,
    *,
    do_bearer_token: str,
    http_host: str,
    method: str,
    path: str,
    headers: dict[str, str],
    body: bytes = b'',
    operation: str,
) -> tuple[TunnelHttpResponse, bool]:
    """One request over ``shared``, else a fresh ``tunnel_http_request``.

    Falls back only when nothing was sent (shared tunnel broken, its
    connection gone before the request was written, or a failure before the
    request headers were written), or for an idempotent GET. A peer that
    closes after the headers were written is still ambiguous (known race). A non-GET whose shared transport failed may have been sent: it is
    never replayed, and fails like an unconfirmed ``tunnel_http_request``.
    Returns the response and whether the shared transport carried it.
    """
    failure: BaseException | None = None
    if not shared.broken:
        try:
            response = await shared.request(
                http_host=http_host,
                method=method,
                path=path,
                headers=headers,
                body=body,
            )
            return response, True
        except SharedTunnelUnavailable:
            pass
        except (aiohttp.ClientError, TimeoutError) as exc:
            if method != 'GET':
                log_diagnostic(
                    'do_mars.tunnel_request_failed',
                    method=method,
                    reason='transport_error',
                    error_class=error_class(exc),
                    attempts=1,
                )
                raise SandboxError('MARS guest transport failed', status_code=502) from exc
            failure = exc
    log_diagnostic(
        'do_mars.init_tunnel_fresh',
        operation=operation,
        reason='transport_error',
        error_class=error_class(failure),
    )
    response = await tunnel_http_request(
        websocket_url,
        do_bearer_token=do_bearer_token,
        http_host=http_host,
        method=method,
        path=path,
        headers=headers,
        body=body,
    )
    return response, False
