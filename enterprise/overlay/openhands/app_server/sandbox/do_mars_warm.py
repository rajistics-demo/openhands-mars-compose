"""Pure decisions for the optional, default-off warm-create flags.

Kept free of Enterprise imports so each rule is testable on its own:
``DO_MARS_WARM_QUOTA_FAST_PATH`` (admission_is_noop),
``DO_MARS_WARM_REUSE_READY`` (ready_reuse_reason) and
``DO_MARS_WARM_SINGLE_INIT_POST`` (single_post_ready).
"""

import json

# The newest provider READY observation a warm create may reuse.
WARM_READY_REUSE_MAX_AGE_SECONDS = 10.0
SESSION_STATUS_READY = 'SESSION_STATUS_READY'


def admission_is_noop(row_count: int, has_next_page: bool, max_num_sandboxes: int) -> bool:
    """True only if ``pause_old_sandboxes(max_num_sandboxes - 1)`` must pause
    nothing: every user/backend-scoped row, counted raw regardless of status
    (an upper bound on RUNNING ones), fits on one page and is fewer than
    ``max_num_sandboxes - 1``. At or near the cap, or with more pages, the
    caller runs the normal check. This does not make admission atomic."""
    return not has_next_page and row_count < max_num_sandboxes - 1


def ready_reuse_reason(
    *,
    observed_id: str,
    observed_status: str,
    expected_id: str,
    row_provider_id: str | None,
    age_seconds: float,
    current: tuple | None,
    key_hash: str | None,
    running: object,
) -> str | None:
    """None when a warm create may reuse its own READY observation, else the
    bounded reason to fall back to the normal provider lookup.

    ``current`` is the committed (provider_resource_id, session_api_key_hash,
    lifecycle_state) of the row, read just now; None means no row. The
    observation must be of the exact VM this create claimed, still READY,
    no older than WARM_READY_REUSE_MAX_AGE_SECONDS, and the committed row must
    still name that VM, this create's key and RUNNING.
    """
    if (
        observed_id != expected_id
        or row_provider_id != expected_id
        or observed_status != SESSION_STATUS_READY
    ):
        return 'mismatch'
    if not 0 <= age_seconds <= WARM_READY_REUSE_MAX_AGE_SECONDS:
        return 'stale'
    if current is None or tuple(current) != (expected_id, key_hash, running):
        return 'mismatch'
    return None


def single_post_ready(status_code: int, body: bytes) -> str | None:
    """None when a single authenticated POST /api/init reported an explicit
    ready state (the Agent Server deferred-init contract: 200 and
    ``{"state": "ready"}``; 400 unless it was dormant), else the reason."""
    if status_code != 200:
        return 'bad_status'
    try:
        state = json.loads(body).get('state')
    except (ValueError, AttributeError):
        state = None
    return None if state == 'ready' else 'not_ready'
