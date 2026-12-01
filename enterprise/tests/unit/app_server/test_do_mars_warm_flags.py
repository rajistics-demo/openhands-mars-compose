"""Optional warm-create flags: focused regressions.

Pure rule tests (do_mars_warm.py) run standalone; the service wiring tests
need the Enterprise tree and skip without it.
"""

import inspect
import json
from contextlib import asynccontextmanager
from unittest.mock import AsyncMock

import pytest

from openhands.app_server.sandbox.do_mars_tunnel import TunnelHttpResponse
from openhands.app_server.sandbox.do_mars_warm import (
    WARM_READY_REUSE_MAX_AGE_SECONDS,
    admission_is_noop,
    ready_reuse_reason,
    single_post_ready,
)

PID = 'provider-vm-1'
HASH = 'hash-of-this-create'
RUNNING = 'running'


def _reason(**overrides):
    args = dict(
        observed_id=PID, observed_status='SESSION_STATUS_READY', expected_id=PID,
        row_provider_id=PID, age_seconds=0.5, current=(PID, HASH, RUNNING),
        key_hash=HASH, running=RUNNING,
    )
    args.update(overrides)
    return ready_reuse_reason(**args)


# --- DO_MARS_WARM_REUSE_READY ------------------------------------------------


def test_ready_reuse_only_for_the_same_fresh_vm_and_unchanged_row():
    assert _reason() is None


@pytest.mark.parametrize('overrides', [
    {'observed_id': 'other-vm'},
    {'row_provider_id': 'other-vm'},
    {'observed_status': 'SESSION_STATUS_PAUSING'},
])
def test_ready_reuse_identity_mismatch_falls_back(overrides):
    assert _reason(**overrides) == 'mismatch'


@pytest.mark.parametrize('age', [WARM_READY_REUSE_MAX_AGE_SECONDS + 0.01, 60.0, -1.0])
def test_ready_reuse_stale_observation_falls_back(age):
    assert _reason(age_seconds=age) == 'stale'


@pytest.mark.parametrize('current', [
    None,  # row gone
    (PID, 'rotated-key-hash', RUNNING),  # key changed
    (PID, HASH, 'paused'),  # lifecycle changed
    ('other-vm', HASH, RUNNING),  # provider binding changed
])
def test_ready_reuse_committed_row_change_falls_back(current):
    assert _reason(current=current) == 'mismatch'


# --- DO_MARS_WARM_QUOTA_FAST_PATH --------------------------------------------


@pytest.mark.parametrize('count,has_next,cap,noop', [
    (0, False, 10, True),  # empty pool/user: nothing to pause
    (8, False, 10, True),  # below max - 1
    (9, False, 10, False),  # at max - 1: normal check
    (10, False, 10, False),
    (3, True, 10, False),  # more pages: uncertain
    (0, False, 1, False),  # cap 1: threshold 0, always normal check
    (0, False, 2, True),
    (1, False, 2, False),
])
def test_quota_fast_path_boundary(count, has_next, cap, noop):
    assert admission_is_noop(count, has_next, cap) is noop


# --- DO_MARS_WARM_SINGLE_INIT_POST -------------------------------------------


@pytest.mark.parametrize('status,body,reason', [
    (200, b'{"state": "ready", "error": null}', None),
    (200, b'{"state": "initializing"}', 'not_ready'),
    (200, b'{"state": "dormant"}', 'not_ready'),
    (200, b'{}', 'not_ready'),
    (200, b'not json', 'not_ready'),
    (200, b'[]', 'not_ready'),
    (400, b'{"detail": "server already in state: ready"}', 'bad_status'),
    (500, b'', 'bad_status'),
])
def test_single_post_requires_an_explicit_ready_state(status, body, reason):
    assert single_post_ready(status, body) == reason


# --- service wiring (Enterprise tree only) ------------------------------------


def _mod():
    pytest.importorskip('openhands.agent_server')
    from openhands.app_server.sandbox import do_mars_sandbox_service

    return do_mars_sandbox_service


def _service(mod, **flags):
    from pydantic import SecretStr

    from openhands.app_server.sandbox.do_mars_client import DoMarsSession
    from openhands.app_server.sandbox.do_mars_spec_service import DoMarsSpecInfo
    from openhands.app_server.sandbox.sandbox_store import StoredSandbox

    service = mod.DoMarsSandboxService(
        user_context=AsyncMock(), db_session=AsyncMock(), httpx_client=AsyncMock(),
        max_num_sandboxes=6, sandbox_spec_service=AsyncMock(), do=AsyncMock(),
        do_bearer_token='t', gateway_base_url='https://runtime.example.test',
        callback_url='https://callback.example.test', **flags,
    )
    service.do.port_forward_url = lambda *args: 'wss://provider.example.test/forward'
    row = StoredSandbox(id='fixture', session_api_key=SecretStr('k'), backend='do-mars',
                        sandbox_spec_id='fixture')
    spec = DoMarsSpecInfo(id='fixture', config_id='fixture', init_api_key=SecretStr('b'),
                          command=None, working_dir='/workspace')
    session = DoMarsSession(PID, 'fixture', 'SESSION_STATUS_READY', 'fixture', None)
    return service, row, spec, session


async def test_single_post_sends_one_post_and_never_replays(monkeypatch):
    mod = _mod()
    service, row, spec, session = _service(mod)
    calls = AsyncMock(return_value=TunnelHttpResponse(200, {}, b'{"state":"ready"}'))
    monkeypatch.setattr(mod, 'tunnel_http_request', calls)
    await service._init_agent_server(row, session, spec, None, reuse_tunnel=True, single_post=True)
    assert [c.kwargs['method'] for c in calls.call_args_list] == ['POST']
    assert json.loads(calls.call_args.kwargs['body'])['session_api_keys'] == ['k']
    from openhands.app_server.errors import SandboxError

    calls = AsyncMock(side_effect=SandboxError('MARS guest transport failed'))
    monkeypatch.setattr(mod, 'tunnel_http_request', calls)
    with pytest.raises(SandboxError):
        await service._init_agent_server(row, session, spec, None, single_post=True)
    assert calls.await_count == 1


async def test_quota_fast_path_skips_only_a_proven_noop_and_pool_miss_rechecks(monkeypatch):
    mod = _mod()

    class Page:
        def __init__(self, n, nxt=None):
            self.items, self.next_page_id = [object()] * n, nxt

    service, *_ = _service(mod, warm_quota_fast_path=True)
    monkeypatch.setattr(mod, 'search_stored_sandboxes', AsyncMock(return_value=Page(2)))
    assert await service._admission_is_noop() is True
    monkeypatch.setattr(mod, 'search_stored_sandboxes', AsyncMock(return_value=Page(5)))
    assert await service._admission_is_noop() is False
    source = inspect.getsource(mod.DoMarsSandboxService.start_sandbox)
    assert 'if not admitted:' in source and source.count('pause_old_sandboxes') == 2


def test_flags_are_strict_and_off_by_default(monkeypatch):
    mod = _mod()
    for name in ('DO_MARS_WARM_REUSE_READY', 'DO_MARS_WARM_QUOTA_FAST_PATH',
                 'DO_MARS_WARM_SINGLE_INIT_POST'):
        monkeypatch.delenv(name, raising=False)
        assert mod._env_flag(name) is False
        monkeypatch.setenv(name, 'yes')
        with pytest.raises(ValueError):
            mod._env_flag(name)
