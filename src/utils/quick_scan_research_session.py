"""Explicit bounded agent turns inside the ORIGINAL native work database.

This records no conversation, answers, accounting or independent owner grant.
Every turn still goes through the native lease/owner/subject/budget/send guards.
Only a validated, durable visible response may precede a continuation.
"""

from __future__ import annotations

import contextvars
from contextlib import contextmanager

from src.interfaces.quick_scan_work_values import validate_sha256 as _sha256
from src.storage.research_session_repo import encode_registration as _encode
from src.storage.research_session_repo import (
    guard_native_turn,
    read_session_attempt,
    read_task_attempt,
)
from src.storage.research_session_repo import record_native_turn as attach_turn
from src.storage.research_session_repo import (
    register_native_session,
)
from src.storage.research_session_repo import registration_sha256 as _sha
from src.storage.research_session_repo import reject_session as _fail
from src.storage.sqlite_engine import ReadOnlySQLiteEngine
from src.storage.work_schema_program import validate_read_only_layout
from src.storage.work_schema_research import (
    DDL_RESEARCH_SESSION as DDL_RESEARCH_SESSION,
)

_ACTIVE: contextvars.ContextVar[tuple | None] = contextvars.ContextVar(
    "native_research_session", default=None
)


def register(
    store,
    owner,
    work_item_id,
    lease,
    *,
    task_sha256,
    route_id,
    provider,
    model_requested,
    max_turns=24,
    model_resolution=None,
    provider_actual=None,
):
    """Register once per actual native work/lease epoch, before its first send.

    An actual original owner session is mandatory. Later calls may recover the
    identical registration; they cannot renew the turn cap or replace inputs.
    """
    from .quick_scan_owner_refresh_api import adapt_owner_refresh
    from .quick_scan_work_store import QuickScanWorkStore

    try:
        owner = adapt_owner_refresh(owner)
    except ValueError as error:
        raise ValueError("native_research_session_actual_owner_required") from error
    owner.snapshot()
    if not isinstance(store, QuickScanWorkStore) or not owner.is_bound_to(store):
        _fail("actual_owner_required")
    if type(max_turns) is not int or not 1 <= max_turns <= 32:
        _fail("turn_limit_invalid")
    _sha256(task_sha256, "task_sha256")
    owner.check()
    with store.transaction() as connection:
        session_id, created = register_native_session(
            connection,
            work_item_id,
            lease,
            owner.snapshot,
            clock=store.now,
            task_sha256=task_sha256,
            route_id=route_id,
            provider=provider,
            model_requested=model_requested,
            max_turns=max_turns,
            model_resolution=model_resolution,
            provider_actual=provider_actual,
        )
    if created:
        owner.check()
    return session_id


@contextmanager
def bind(store, work_item_id, lease, session_id, *, intent_sha256):
    """Bind only this native work; never applies to budget-only or pack sends."""
    if _ACTIVE.get() is not None:
        _fail("nested_binding")
    _sha256(intent_sha256, "research intent hash")
    value = (store, work_item_id, lease, session_id, intent_sha256)
    token = _ACTIVE.set(value)
    try:
        yield
    finally:
        _ACTIVE.reset(token)


def active_id(store, work_item_id, lease):
    value = _ACTIVE.get()
    if value is None:
        return None
    if value[:3] != (store, work_item_id, lease):
        _fail("active_work_mismatch")
    return value[3]


def active_intent_sha256():
    value = _ACTIVE.get()
    return None if value is None else value[4]


def guard_turn(store, connection, item, lease, previous, **options):
    """Compatibility entry for the established native turn guard."""
    return guard_native_turn(connection, item, lease, previous, **options)


def find_attempt_for_intent(store, session_id, intent_sha256):
    source = ReadOnlySQLiteEngine(store.path, validate_read_only_layout)
    with source.snapshot() as connection:
        return read_session_attempt(connection, session_id, intent_sha256)


def find_attempt_for_task_intent(store, work_item_id, task_sha256, intent_sha256):
    source = ReadOnlySQLiteEngine(store.path, validate_read_only_layout)
    with source.snapshot() as connection:
        return read_task_attempt(connection, work_item_id, task_sha256, intent_sha256)


# Versioned schema-owner export. Peer modules compose this DDL through the
# declared contract rather than reaching into an unversioned implementation name.
MODULE_API_PROTOCOL = "stockqa.quick-scan-research-session-module/1.0.0"
api_research_session_ddl_v23 = DDL_RESEARCH_SESSION
api_research_session_register = register
api_research_session_bind = bind
api_research_session_active_id = active_id
api_research_session_guard_turn = guard_turn
api_research_session_attach_turn = attach_turn
api_research_session_active_intent_sha256 = active_intent_sha256
api_research_session_find_attempt_for_intent = find_attempt_for_intent
api_research_session_find_attempt_for_task_intent = find_attempt_for_task_intent
STORE_TABLE_DEPENDENCIES = frozenset(
    {"work_item", "attempt", "quick_scan_research_session", "quick_scan_research_turn"}
)
MODULE_API_EXPORTS = frozenset(
    {
        "api_research_session_ddl_v23",
        "api_research_session_register",
        "api_research_session_bind",
        "api_research_session_active_id",
        "api_research_session_guard_turn",
        "api_research_session_attach_turn",
        "api_research_session_active_intent_sha256",
        "api_research_session_find_attempt_for_intent",
        "api_research_session_find_attempt_for_task_intent",
        "STORE_TABLE_DEPENDENCIES",
    }
)
