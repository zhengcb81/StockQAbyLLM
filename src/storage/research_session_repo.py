"""Store registered research turns and recover their original visible response."""

from __future__ import annotations

import hashlib
import json
import uuid
from typing import Callable, NoReturn

from src.interfaces.model_resolution import model_resolution_sha256
from src.interfaces.quick_scan_owner_refresh import OwnerRefreshSnapshot
from src.interfaces.quick_scan_work_values import (
    Lease,
    WorkConflictError,
    validate_sha256,
)
from src.interfaces.sqlite_reader import SQLiteReadConnection
from src.storage.c06_observation_repo import read_observation_context
from src.storage.owner_decision_history_repo import (
    read_original_binding as read_owner_binding,
)
from src.storage.research_output_repo import read_visible_output
from src.storage.work_item_repo import assert_work_lease, read_work_item


def encode_registration(value):
    return json.dumps(
        value, sort_keys=True, ensure_ascii=False, separators=(",", ":"), allow_nan=False
    )


def registration_sha256(value):
    return hashlib.sha256(encode_registration(value).encode("utf8")).hexdigest()


def reject_session(reason: str) -> NoReturn:
    raise WorkConflictError("native_research_session_" + reason)


def register_native_session(
    connection,
    work_item_id: str,
    lease: Lease,
    snapshot: Callable[[], OwnerRefreshSnapshot],
    *,
    clock: Callable[[], float],
    task_sha256: str,
    route_id: str,
    provider: str,
    model_requested: str,
    max_turns: int,
    model_resolution,
    provider_actual: str | None,
) -> tuple[str, bool]:
    item = read_work_item(connection, work_item_id)
    assert_work_lease(item, lease, clock())
    qid = item["question_id"]
    approved = snapshot()
    if qid not in approved.fields:
        reject_session("question_not_approved")
    binding = read_owner_binding(connection, work_item_id)
    if binding is None:
        reject_session("owner_binding_missing")
    bound = binding["binding"]
    for key in (
        "manifest_raw_sha256",
        "decision_id",
        "anchor_version",
        "subject_key",
        "provider",
        "model",
    ):
        if bound.get(key) != approved.plan.get(key):
            reject_session("owner_binding_mismatch")
    actual = provider if provider_actual is None else provider_actual
    if actual != bound.get("provider") or model_requested != bound.get("model"):
        reject_session("owner_route_mismatch")
    context = read_observation_context(connection, work_item_id)
    if context is None or registration_sha256(context["context"]) != registration_sha256(
        approved.observation_context
    ):
        reject_session("observation_context_mismatch")
    registration = {
        "protocol": "stockqa.native-research-session/1.0.0",
        "work_item_id": work_item_id,
        "task_sha256": task_sha256,
        "owner_binding_sha256": registration_sha256(bound),
        "observation_context_sha256": registration_sha256(context["context"]),
        "route_id": route_id,
        "provider": provider,
        "provider_actual": actual,
        "model_requested": model_requested,
        "model_resolution_sha256": model_resolution_sha256(model_resolution),
        "max_turns": max_turns,
    }
    encoded = encode_registration(registration)
    prior = connection.execute(
        "SELECT * FROM quick_scan_research_session WHERE work_item_id=? AND lease_epoch=?",
        (work_item_id, lease.lease_epoch),
    ).fetchone()
    if prior is not None:
        if (
            prior["lease_token"] != lease.lease_token
            or prior["registration_json"] != encoded
            or prior["registration_sha256"] != registration_sha256(registration)
        ):
            reject_session("registration_conflict")
        return str(prior["session_id"]), False
    if connection.execute(
        "SELECT 1 FROM attempt WHERE work_item_id=? LIMIT 1", (work_item_id,)
    ).fetchone():
        reject_session("cannot_adopt_prior_attempts")
    session_id = "RSESSION_" + uuid.uuid4().hex
    connection.execute(
        "INSERT INTO quick_scan_research_session VALUES (?,?,?,?,?,?,?)",
        (
            session_id,
            work_item_id,
            lease.lease_epoch,
            lease.lease_token,
            encoded,
            registration_sha256(registration),
            clock(),
        ),
    )
    return session_id, True


def register_native_session_in_store(
    store,
    work_item_id: str,
    lease: Lease,
    snapshot: Callable[[], OwnerRefreshSnapshot],
    *,
    task_sha256: str,
    route_id: str,
    provider: str,
    model_requested: str,
    max_turns: int,
    model_resolution,
    provider_actual: str | None,
) -> tuple[str, bool]:
    with store.transaction() as connection:
        return register_native_session(
            connection,
            work_item_id,
            lease,
            snapshot,
            clock=store.now,
            task_sha256=task_sha256,
            route_id=route_id,
            provider=provider,
            model_requested=model_requested,
            max_turns=max_turns,
            model_resolution=model_resolution,
            provider_actual=provider_actual,
        )


def guard_native_turn(
    connection,
    item,
    lease,
    previous,
    *,
    session_id,
    route_id,
    provider,
    model_requested,
    request_cache_key,
    model_resolution,
    intent_sha256,
):
    """Run in prepare_attempt's SAME transaction before allocating the attempt."""
    validate_sha256(intent_sha256, "research intent hash")

    row = connection.execute(
        "SELECT * FROM quick_scan_research_session WHERE session_id=?", (session_id,)
    ).fetchone()
    if (
        row is None
        or row["work_item_id"] != item["work_item_id"]
        or row["lease_epoch"] != lease.lease_epoch
        or row["lease_token"] != lease.lease_token
    ):
        reject_session("registration_not_current")
    reg = json.loads(row["registration_json"])
    if (
        registration_sha256(reg) != row["registration_sha256"]
        or encode_registration(reg) != row["registration_json"]
    ):
        reject_session("registration_corrupt")
    for key, value in (
        ("route_id", route_id),
        ("provider", provider),
        ("model_requested", model_requested),
        ("model_resolution_sha256", model_resolution_sha256(model_resolution)),
    ):
        if reg.get(key) != value:
            reject_session("route_or_resolution_changed")
    turns = connection.execute(
        "SELECT * FROM quick_scan_research_turn WHERE session_id=? ORDER BY turn_index",
        (session_id,),
    ).fetchall()
    if len(turns) >= reg["max_turns"] or [t["turn_index"] for t in turns] != list(
        range(1, len(turns) + 1)
    ):
        reject_session("turn_limit_or_chain_invalid")
    if any(t["intent_sha256"] == intent_sha256 for t in turns):
        reject_session("intent_already_sent_inspect_original")
    if any(t["request_cache_key"] == request_cache_key for t in turns):
        reject_session("duplicate_request")
    if (previous is None) != (not turns) or (
        previous is not None and turns[-1]["attempt_id"] != previous["attempt_id"]
    ):
        reject_session("original_attempt_chain_mismatch")
    if previous is not None:
        if (
            previous["lease_epoch"] != lease.lease_epoch
            or previous["lease_token"] != lease.lease_token
            or previous["phase"] != "response_available"
        ):
            reject_session("previous_response_unknown_or_unusable")
        output = read_visible_output(connection, previous["attempt_id"])
        if output is None:
            reject_session("previous_visible_output_missing")
    return len(turns) + 1


def record_native_turn(
    connection, session_id, turn_index, attempt_id, request_cache_key, intent_sha256
):
    connection.execute(
        "INSERT INTO quick_scan_research_turn VALUES (?,?,?,?,?)",
        (session_id, turn_index, attempt_id, request_cache_key, intent_sha256),
    )


def read_session_attempt(connection: SQLiteReadConnection, session_id, intent_sha256):
    """Original native attempt lookup only. This function never dispatches.

    The first-party owner adapter scopes the session to its own task/work before
    calling; a bare SDK ID or caller-supplied response is never an answer proof.
    """
    validate_sha256(intent_sha256, "research intent hash")

    row = connection.execute(
        "SELECT t.attempt_id FROM quick_scan_research_turn t JOIN quick_scan_research_session s USING(session_id) WHERE s.session_id=? AND t.intent_sha256=?",
        (session_id, intent_sha256),
    ).fetchone()
    if row is None:
        return None
    attempt = connection.execute(
        "SELECT * FROM attempt WHERE attempt_id=?", (row["attempt_id"],)
    ).fetchone()
    output = read_visible_output(connection, row["attempt_id"])
    return {
        "attempt": {
            key: attempt[key]
            for key in (
                "attempt_id",
                "work_item_id",
                "phase",
                "route_id",
                "provider",
                "model_requested",
                "prompt_sha256",
                "request_cache_key",
                "ordinal",
            )
        },
        "visible_output": output,
    }


def read_task_attempt(connection: SQLiteReadConnection, work_item_id, task_sha256, intent_sha256):
    """Recover the session join from native rows, never a process-local handle."""
    validate_sha256(task_sha256, "research task hash")
    validate_sha256(intent_sha256, "research intent hash")

    rows = connection.execute(
        "SELECT DISTINCT s.* FROM quick_scan_research_session s "
        "JOIN quick_scan_research_turn t USING(session_id) "
        "WHERE s.work_item_id=? AND t.intent_sha256=?",
        (work_item_id, intent_sha256),
    ).fetchall()
    matches = []
    for row in rows:
        registration = json.loads(row["registration_json"])
        if (
            encode_registration(registration) != row["registration_json"]
            or registration_sha256(registration) != row["registration_sha256"]
        ):
            reject_session("registration_corrupt")
        if registration.get("task_sha256") == task_sha256:
            matches.append(row["session_id"])
    if len(matches) > 1:
        reject_session("ambiguous_original_intent")
    if not matches:
        return None
    return read_session_attempt(connection, matches[0], intent_sha256)
