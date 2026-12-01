"""Optional gateway preconnect for claimed warm-pool sandboxes (default off).

When an app process claims a warm slot it may ask the gateway, on a
cluster-local listener that the public router never reaches, to open the
provider WebSocket for that sandbox's Agent Server port early. The next
authenticated, body-less ``GET /{sandbox_id}/8000/alive`` handled by the same
gateway process may consume that socket instead of dialing. Every other
request, and every miss, uses the normal fresh tunnel unchanged.

Disabled unless ``DO_MARS_GATEWAY_PRECONNECT=true``; nothing else is read
while disabled. Enabling requires a dedicated operator secret
``DO_MARS_GATEWAY_PREPARE_TOKEN`` (``_FILE`` supported) that must not reuse
provider or key material.
"""

import asyncio
import hmac
import logging
import os
from dataclasses import dataclass
from typing import Awaitable, Callable
from urllib.parse import quote, urlsplit

import httpx

from openhands.app_server.sandbox.do_mars_diagnostics import (
    error_class,
    log_diagnostic,
)
from openhands.app_server.sandbox.do_mars_secrets import read_secret
from openhands.app_server.sandbox.do_mars_tunnel import PreparedWebSocket

PRECONNECT_ENV = 'DO_MARS_GATEWAY_PRECONNECT'
PREPARE_TOKEN_SECRET = 'DO_MARS_GATEWAY_PREPARE_TOKEN'
PREPARE_URL_ENV = 'DO_MARS_GATEWAY_PREPARE_URL'
PREPARE_TOKEN_HEADER = 'X-Mars-Gateway-Prepare-Token'
DEFAULT_PREPARE_PORT = 8101
SLOT_TTL_SECONDS = 15.0
OPEN_TIMEOUT_SECONDS = 10.0
MAX_SLOTS = 16
CLIENT_TIMEOUT_SECONDS = 2.0
CLIENT_MAX_IN_FLIGHT = 32
_MIN_TOKEN_LENGTH = 32
_OTHER_SECRETS = (
    'DO_MARS_TEAM_TOKEN',
    'DO_MARS_SESSION_SIGNING_KEY',
    'DO_MARS_INIT_API_KEY',
)


def preconnect_enabled() -> bool:
    raw = os.environ.get(PRECONNECT_ENV, 'false').strip().lower()
    if raw not in ('true', 'false'):
        raise ValueError(f'{PRECONNECT_ENV} must be true or false')
    return raw == 'true'


def read_prepare_token() -> str:
    """The dedicated prepare token; refuses short or reused credentials."""
    token = read_secret(PREPARE_TOKEN_SECRET)
    if len(token) < _MIN_TOKEN_LENGTH:
        raise ValueError(f'{PREPARE_TOKEN_SECRET} must be at least 32 characters')
    for name in _OTHER_SECRETS:
        if not (os.getenv(name) or os.getenv(f'{name}_FILE')):
            continue
        if hmac.compare_digest(token.encode(), read_secret(name).encode()):
            raise ValueError(f'{PREPARE_TOKEN_SECRET} must not reuse {name}')
    return token


def valid_prepare_token(supplied: str | None, expected: str) -> bool:
    return bool(supplied) and hmac.compare_digest(
        supplied.encode('utf-8', 'surrogateescape'), expected.encode()
    )


def log_prepare_outcome(operation: str, outcome: str, level: int = logging.INFO, **fields) -> None:
    log_diagnostic(
        'do_mars.gateway_prepare',
        level=level,
        operation=operation,
        outcome=outcome,
        **fields,
    )


@dataclass(eq=False)
class _Slot:
    provider_resource_id: str
    key_hash: str
    deadline: float
    opening: asyncio.Task | None = None
    expiry: asyncio.TimerHandle | None = None
    prepared: PreparedWebSocket | None = None
    failed: bool = False
    closed: bool = False


class PreparedSlots:
    """Per-process table of at most one prepared provider WebSocket per sandbox.

    A slot is bound to the provider id and session-key hash current when it
    was prepared; ``take`` re-checks both against the row the caller has just
    authorized. ``take`` never waits: a slot still handshaking is a miss and
    the caller dials normally. Expired, failed, mismatched, replaced and
    shut-down slots are always closed.
    """

    def __init__(
        self,
        open_socket: Callable[[str, str], Awaitable[PreparedWebSocket]],
        *,
        max_slots: int = MAX_SLOTS,
        ttl_seconds: float = SLOT_TTL_SECONDS,
        open_timeout_seconds: float = OPEN_TIMEOUT_SECONDS,
    ):
        self._open_socket = open_socket
        self._max_slots = max_slots
        self._ttl = ttl_seconds
        self._open_timeout = min(open_timeout_seconds, ttl_seconds)
        self._slots: dict[str, _Slot] = {}
        self._closing: set[asyncio.Task] = set()
        self._closed = False

    def __len__(self) -> int:
        return len(self._slots)

    def offer(
        self,
        sandbox_id: str,
        provider_resource_id: str,
        key_hash: str,
        websocket_url: str,
        token: str,
    ) -> str:
        if self._closed:
            return 'busy'
        if sandbox_id in self._slots:
            return 'duplicate'
        if len(self._slots) >= self._max_slots:
            return 'busy'
        loop = asyncio.get_running_loop()
        slot = _Slot(provider_resource_id, key_hash, loop.time() + self._ttl)
        self._slots[sandbox_id] = slot
        slot.expiry = loop.call_later(self._ttl, self._expire, sandbox_id, slot)
        slot.opening = loop.create_task(self._open(slot, websocket_url, token))
        return 'accepted'

    async def _open(self, slot: _Slot, websocket_url: str, token: str) -> None:
        try:
            prepared = await asyncio.wait_for(
                self._open_socket(websocket_url, token), self._open_timeout
            )
        except asyncio.CancelledError:
            raise
        except Exception as exc:  # noqa: BLE001 - a failed prepare is only a miss
            slot.failed = True
            log_prepare_outcome(
                'gateway.prepare',
                'open_failed',
                level=logging.WARNING,
                error_class=error_class(exc),
            )
            return
        if slot.closed:
            await prepared.aclose()
            return
        slot.prepared = prepared

    def take(
        self, sandbox_id: str, provider_resource_id: str, key_hash: str
    ) -> tuple[PreparedWebSocket | None, str]:
        slot = self._slots.get(sandbox_id)
        if slot is None:
            return None, 'miss_none'
        if asyncio.get_running_loop().time() >= slot.deadline:
            self._discard(sandbox_id, slot)
            return None, 'miss_expired'
        if slot.provider_resource_id != provider_resource_id or not hmac.compare_digest(
            slot.key_hash, key_hash
        ):
            self._discard(sandbox_id, slot)
            return None, 'miss_mismatch'
        if slot.failed:
            self._discard(sandbox_id, slot)
            return None, 'miss_failed'
        if slot.prepared is None:
            return None, 'miss_pending'
        prepared, slot.prepared = slot.prepared, None
        self._discard(sandbox_id, slot)
        return prepared, 'hit'

    def _discard(self, sandbox_id: str, slot: _Slot) -> None:
        if self._slots.get(sandbox_id) is slot:
            del self._slots[sandbox_id]
        slot.closed = True
        if slot.expiry is not None:
            slot.expiry.cancel()
        if slot.opening is not None and not slot.opening.done():
            slot.opening.cancel()
            self._track(slot.opening)
        if slot.prepared is not None:
            prepared, slot.prepared = slot.prepared, None
            self._track(asyncio.get_running_loop().create_task(prepared.aclose()))

    def _track(self, task: asyncio.Task) -> None:
        self._closing.add(task)
        task.add_done_callback(self._closing.discard)

    def _expire(self, sandbox_id: str, slot: _Slot) -> None:
        if self._slots.get(sandbox_id) is slot:
            self._discard(sandbox_id, slot)
            log_prepare_outcome('gateway.prepare', 'expired')

    async def aclose(self) -> None:
        """Refuse new slots, then cancel and close everything, awaited."""
        self._closed = True
        for sandbox_id, slot in list(self._slots.items()):
            self._discard(sandbox_id, slot)
            log_prepare_outcome('gateway.prepare', 'cancelled')
        while self._closing:
            await asyncio.gather(*list(self._closing), return_exceptions=True)


def _prepare_origin(raw: str) -> str:
    parts = urlsplit(raw.strip())
    if (
        parts.scheme not in ('http', 'https')
        or not parts.hostname
        or parts.username
        or parts.password
        or parts.path not in ('', '/')
        or parts.query
        or parts.fragment
    ):
        raise ValueError(f'{PREPARE_URL_ENV} must be a plain http(s) origin')
    return f'{parts.scheme}://{parts.netloc}'


class GatewayPrepareClient:
    """App side: asks the gateway to prepare a just-claimed sandbox.

    Fire-and-forget and best effort: it never delays, fails or retries a
    claim, and its failures are diagnostics only.
    """

    def __init__(
        self,
        origin: str,
        token: str,
        *,
        timeout_seconds: float = CLIENT_TIMEOUT_SECONDS,
        max_in_flight: int = CLIENT_MAX_IN_FLIGHT,
    ):
        self._origin = _prepare_origin(origin)
        self._token = token
        self._timeout = timeout_seconds
        self._max_in_flight = max_in_flight
        self._tasks: set[asyncio.Task] = set()

    @classmethod
    def from_env(cls) -> 'GatewayPrepareClient | None':
        if not preconnect_enabled():
            return None
        return cls(os.environ[PREPARE_URL_ENV], read_prepare_token())

    def fire(self, sandbox_id: str, session_api_key: str) -> None:
        if len(self._tasks) >= self._max_in_flight:
            log_prepare_outcome('gateway.prepare', 'busy', level=logging.WARNING)
            return
        task = asyncio.get_running_loop().create_task(
            self._send(sandbox_id, session_api_key)
        )
        self._tasks.add(task)
        task.add_done_callback(self._tasks.discard)

    async def _send(self, sandbox_id: str, session_api_key: str) -> None:
        url = f'{self._origin}/prepare/{quote(sandbox_id, safe="")}'
        try:
            async with httpx.AsyncClient(
                timeout=self._timeout, trust_env=False, follow_redirects=False
            ) as client:
                response = await client.post(
                    url,
                    headers={
                        PREPARE_TOKEN_HEADER: self._token,
                        'X-Session-API-Key': session_api_key,
                    },
                )
        except Exception as exc:  # noqa: BLE001 - best effort, never affects a claim
            log_diagnostic(
                'do_mars.gateway_prepare',
                operation='gateway.prepare',
                reason='transport_error',
                error_class=error_class(exc),
            )
            return
        if response.status_code != 202:
            log_diagnostic(
                'do_mars.gateway_prepare',
                operation='gateway.prepare',
                reason='bad_status',
                status_code=response.status_code,
            )

    async def aclose(self) -> None:
        for task in list(self._tasks):
            task.cancel()
        await asyncio.gather(*list(self._tasks), return_exceptions=True)
