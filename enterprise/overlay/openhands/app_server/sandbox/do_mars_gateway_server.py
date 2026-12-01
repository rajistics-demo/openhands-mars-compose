"""Gateway process entry point for the optional preconnect listener.

``python -m openhands.app_server.sandbox.do_mars_gateway_server`` serves the
public gateway exactly as ``uvicorn ...do_mars_proxy:app --no-access-log
--proxy-headers`` does and, only when preconnect is on, the cluster-local
prepare listener on its own port in the same process, so both share one
prepared-socket table. Run one process per pod; prepared sockets are never
shared across processes. Without preconnect, the stock uvicorn command
remains the supported default.

With DO_MARS_GATEWAY_PRECONNECT=true either listener failing stops the
process. With ``auto`` the prepare listener is optional: if it cannot start
or stops, preconnect is turned off and the public listener keeps serving.
"""

import argparse
import asyncio
import contextlib
import signal
from typing import Iterator

import uvicorn

from openhands.app_server.sandbox import do_mars_proxy
from openhands.app_server.sandbox.do_mars_preconnect import DEFAULT_PREPARE_PORT


class _Server(uvicorn.Server):
    @contextlib.contextmanager
    def capture_signals(self) -> Iterator[None]:
        # One handler below stops both listeners; per-server capture would
        # let the second server's handler replace the first's.
        yield


def _servers(host: str, port: int, prepare_host: str, prepare_port: int) -> list[_Server]:
    servers = [
        _Server(
            uvicorn.Config(
                do_mars_proxy.app,
                host=host,
                port=port,
                access_log=False,
                proxy_headers=True,
            )
        )
    ]
    if do_mars_proxy._PRECONNECT:
        servers.append(
            _Server(
                uvicorn.Config(
                    do_mars_proxy.prepare_app,
                    host=prepare_host,
                    port=prepare_port,
                    access_log=False,
                    proxy_headers=False,
                    lifespan='off',
                )
            )
        )
    return servers


async def _serve_optional(server: _Server, stopping: asyncio.Event) -> None:
    """Auto mode: a prepare listener failure only turns preconnect off."""
    failure: BaseException | None = None
    try:
        await server.serve()
    except asyncio.CancelledError:
        raise
    except (Exception, SystemExit) as exc:  # uvicorn calls sys.exit when it cannot bind
        failure = exc
    if stopping.is_set() and failure is None:
        return
    await do_mars_proxy.disable_preconnect(failure)


async def serve(host: str, port: int, prepare_host: str, prepare_port: int) -> None:
    servers = _servers(host, port, prepare_host, prepare_port)
    optional = do_mars_proxy._PRECONNECT_OPTIONAL
    stopping = asyncio.Event()

    def stop() -> None:
        stopping.set()
        for server in servers:
            server.should_exit = True

    loop = asyncio.get_running_loop()
    for sig in (signal.SIGINT, signal.SIGTERM):
        loop.add_signal_handler(sig, stop)
    required = servers[:1] if optional else servers
    tasks = [asyncio.create_task(server.serve()) for server in required]
    extra = [
        asyncio.create_task(_serve_optional(server, stopping))
        for server in servers[len(required):]
    ]
    try:
        done, _ = await asyncio.wait(tasks, return_when=asyncio.FIRST_COMPLETED)
    finally:
        stop()
        await asyncio.gather(*tasks, *extra, return_exceptions=True)
        await do_mars_proxy.close_preconnect()
    for task in done:
        task.result()
    if any(server.started is False for server in required):
        raise SystemExit(1)


def main() -> None:
    parser = argparse.ArgumentParser()
    parser.add_argument('--host', default='0.0.0.0')
    parser.add_argument('--port', type=int, default=8100)
    parser.add_argument('--prepare-host', default='0.0.0.0')
    parser.add_argument('--prepare-port', type=int, default=DEFAULT_PREPARE_PORT)
    args = parser.parse_args()
    asyncio.run(serve(args.host, args.port, args.prepare_host, args.prepare_port))


if __name__ == '__main__':
    main()
