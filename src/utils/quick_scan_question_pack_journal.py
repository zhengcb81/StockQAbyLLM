"""Immutable physical question packs using the existing logical work ledger.

This module never owns a second execution or budget state machine. Each grouped
operation invokes the released single-item store methods in nested savepoints.
External-context-v1 proofs deliberately remain single-question contracts.
"""

from __future__ import annotations

import json
import uuid
from contextlib import contextmanager

from src.interfaces.model_resolution import (
    model_resolution_allowed,
    model_resolution_sha256,
    normalize_model_resolution,
)
from src.interfaces.quick_scan_work_values import (
    Lease,
    LeaseFencedError,
    WorkConflictError,
)
from src.storage.question_pack_repo import COMMON_MEMBER_FIELDS as _COMMON_FIELDS
from src.storage.question_pack_repo import canonical_pack as _canonical
from src.storage.question_pack_repo import (
    pack_member_fingerprint,
)
from src.storage.question_pack_repo import pack_sha256 as _sha
from src.storage.question_pack_repo import read_question_pack as read_question_pack
from src.storage.question_pack_repo import validate_pack_records as validate_tables
from src.storage.work_schema_control import DDL_V17_ADDITIONS as DDL_V17_ADDITIONS

# Opaque runtime capability: only this owning journal may mint the token.
_QUESTION_PACK_OPERATION_CAPABILITY = object()


@contextmanager
def _operation(store, pack_id):
    with store.question_pack_operation(
        pack_id, capability=_QUESTION_PACK_OPERATION_CAPABILITY
    ) as connection:
        yield connection


def guard_individual(connection, store, attempt_id):
    row = connection.execute(
        "SELECT pack_id FROM quick_scan_question_pack_member WHERE attempt_id=?", (attempt_id,)
    ).fetchone()
    if row is not None and store.current_question_pack_id != row["pack_id"]:
        raise WorkConflictError("question pack member requires the atomic question pack operation")


def _validate_members(store, connection, pack, *, guard_subject, now):
    from .quick_scan_owner_refresh_journal import (
        api_owner_refresh_journal_guard_send as guard_owner_send,
    )
    from .quick_scan_subject_journal import guard_send as guard_subject_send

    for member in pack["members"]:
        item = store.item_in_transaction(connection, member["work_item_id"])
        store.assert_lease(item, Lease(member["lease_token"], member["lease_epoch"]), now)
        if _canonical(pack_member_fingerprint(item)) != member["fingerprint_json"]:
            raise WorkConflictError("question pack work fingerprint changed")
        attempt = connection.execute(
            "SELECT * FROM attempt WHERE attempt_id=?", (member["attempt_id"],)
        ).fetchone()
        if attempt is None or any(
            attempt[k] != pack[k]
            for k in ("route_id", "provider", "model_requested", "prompt_sha256")
        ):
            raise WorkConflictError("question pack request identity changed")
        if (
            attempt["work_item_id"] != member["work_item_id"]
            or attempt["lease_epoch"] != member["lease_epoch"]
            or attempt["lease_token"] != member["lease_token"]
            or attempt["phase"] != pack["phase"]
        ):
            raise WorkConflictError("question pack attempt phase or lease changed")
        if connection.execute(
            "SELECT 1 FROM answer_checkpoint WHERE work_item_id=?", (member["work_item_id"],)
        ).fetchone():
            raise WorkConflictError("question pack member already has an answer checkpoint")
        guard_owner_send(connection, dict(item), now=now)
        if guard_subject:
            guard_subject_send(connection, dict(item), member["attempt_id"])
            row = connection.execute(
                "SELECT receipt_json FROM quick_scan_subject_send_receipt WHERE attempt_id=?",
                (member["attempt_id"],),
            ).fetchone()
            if row is not None:
                request = json.loads(row["receipt_json"])["dispatch_request"]
                if (
                    request["execution_attempt_id"] != pack["execution_attempt_id"]
                    or request["dispatch_prompt_sha256"] != pack["provider_prompt_sha256"]
                ):
                    raise WorkConflictError(
                        "question pack shared subject dispatch identity mismatch"
                    )


def prepare(
    store,
    members,
    *,
    route_id,
    provider,
    model_requested,
    execution_attempt_id,
    prompt_sha256,
    provider_prompt_sha256,
    request_payload_sha256,
    model_resolution=None,
    search_mode="native_search",
):
    from src.interfaces.quick_scan_work_values import validate_safe_identifier as _safe
    from src.interfaces.quick_scan_work_values import validate_sha256 as _sha256

    if search_mode != "native_search":
        raise ValueError(
            "question packs currently require native_search; external context v1 is single-question"
        )
    if not isinstance(members, (list, tuple)) or not 1 <= len(members) <= 30:
        raise ValueError("question pack requires 1..30 distinct ordered members")
    ids = []
    for member in members:
        if (
            not isinstance(member, dict)
            or set(member) != {"work_item_id", "lease"}
            or not isinstance(member["lease"], Lease)
        ):
            raise ValueError("question pack member requires exact work_item_id and Lease")
        ids.append(_safe(member["work_item_id"], "work_item_id"))
    if len(set(ids)) != len(ids):
        raise ValueError("duplicate question pack work item")
    for key, value in (
        ("route_id", route_id),
        ("provider", provider),
        ("model_requested", model_requested),
        ("execution_attempt_id", execution_attempt_id),
    ):
        _safe(value, key)
    for key, value in (
        ("prompt_sha256", prompt_sha256),
        ("provider_prompt_sha256", provider_prompt_sha256),
        ("request_payload_sha256", request_payload_sha256),
    ):
        _sha256(value, key)
    resolution = normalize_model_resolution(model_resolution)
    pack_id = "PACK_" + uuid.uuid4().hex
    with _operation(store, pack_id) as connection:
        items = [store.item_in_transaction(connection, work_id) for work_id in ids]
        now = store.now()
        for item, member in zip(items, members):
            store.assert_lease(item, member["lease"], now)
            if item["identity_state"] != "verified" or any(
                item[k] != items[0][k] for k in _COMMON_FIELDS
            ):
                raise WorkConflictError(
                    "question pack requires one verified company, scope and frozen identity"
                )
        if len({item["question_id"] for item in items}) != len(items):
            raise ValueError("duplicate question pack question id")
        if connection.execute(
            "SELECT 1 FROM quick_scan_question_pack WHERE execution_attempt_id=?",
            (execution_attempt_id,),
        ).fetchone():
            raise WorkConflictError("question pack physical execution id was already prepared")
        rows = []
        for ordinal, (item, member) in enumerate(zip(items, members)):
            if connection.execute(
                "SELECT 1 FROM answer_checkpoint WHERE work_item_id=?", (item["work_item_id"],)
            ).fetchone():
                raise WorkConflictError("question pack member already has an answer checkpoint")
            request_key = "REQ_" + _sha(
                {
                    "pack_id": pack_id,
                    "work_item_id": item["work_item_id"],
                    "ordinal": ordinal,
                    "payload_sha256": request_payload_sha256,
                    "model_resolution": resolution,
                }
            )
            attempt = store.prepare_attempt(
                item["work_item_id"],
                member["lease"],
                route_id=route_id,
                provider=provider,
                model_requested=model_requested,
                request_cache_key=request_key,
                prompt_sha256=prompt_sha256,
                model_resolution=resolution,
            )
            rows.append(
                dict(
                    ordinal=ordinal,
                    work_item_id=item["work_item_id"],
                    question_id=item["question_id"],
                    attempt_id=attempt["attempt_id"],
                    lease_epoch=member["lease"].lease_epoch,
                    lease_token=member["lease"].lease_token,
                    fingerprint_json=_canonical(pack_member_fingerprint(item)),
                )
            )
        connection.execute(
            "INSERT INTO quick_scan_question_pack VALUES (?,?,?,?,?,?,?,?,?,?,?,?,?)",
            (
                pack_id,
                execution_attempt_id,
                route_id,
                provider,
                model_requested,
                prompt_sha256,
                provider_prompt_sha256,
                request_payload_sha256,
                _canonical(resolution),
                _canonical(rows),
                _sha(rows),
                len(rows),
                now,
            ),
        )
        for row in rows:
            connection.execute(
                "INSERT INTO quick_scan_question_pack_member VALUES (?,?,?,?,?,?,?,?)",
                (
                    pack_id,
                    row["ordinal"],
                    row["work_item_id"],
                    row["question_id"],
                    row["attempt_id"],
                    row["lease_epoch"],
                    row["lease_token"],
                    row["fingerprint_json"],
                ),
            )
        return read_question_pack(connection, pack_id)


def mark(store, pack_id, *, budget_policy, budget_route, company_request_scope=None):
    with _operation(store, pack_id) as connection:
        pack = read_question_pack(connection, pack_id)
        if pack is None or pack["phase"] != "prepared":
            raise WorkConflictError(
                "question pack is not prepared; a durable send intent cannot be repeated"
            )
        _validate_members(store, connection, pack, guard_subject=True, now=store.now())
        if not isinstance(budget_route, dict) or any(
            budget_route.get(k) != pack[k] for k in ("route_id", "provider", "model_requested")
        ):
            raise WorkConflictError("question pack budget route mismatch")
        budget_id = "PACK_BUDGET_" + pack_id.removeprefix("PACK_")
        store.reserve_budget_attempt(
            budget_policy,
            budget_attempt_id=budget_id,
            company_request_scope=company_request_scope,
            **budget_route,
            model_resolution=pack["model_resolution"],
        )
        for row in pack["members"]:
            store.mark_send_intent(
                row["work_item_id"],
                Lease(row["lease_token"], row["lease_epoch"]),
                row["attempt_id"],
            )
        now = store.now()
        connection.execute(
            "INSERT INTO quick_scan_question_pack_send VALUES (?,?,?)", (pack_id, budget_id, now)
        )
        return read_question_pack(connection, pack_id)


def validate_for_post(store, pack_id):
    with store.transaction() as connection:
        pack = read_question_pack(connection, pack_id)
        if pack is None or pack["phase"] != "send_intent":
            raise WorkConflictError("question pack has no unresolved send intent")
        _validate_members(store, connection, pack, guard_subject=True, now=store.now())
        return pack


def record(
    store,
    pack_id,
    *,
    outcome,
    execution_receipt,
    http_status_code=None,
    request_id=None,
    failure_category=None,
    provider_error_code=None,
    actual_cost=None,
    cost_source_ref=None,
):
    from src.interfaces.quick_scan_work_values import (
        quick_scan_receipt_sha256,
    )
    from src.interfaces.quick_scan_work_values import (
        sanitize_transport_receipt as _sanitized_receipt,
    )

    from .quick_scan_subject_journal import guard_response

    with _operation(store, pack_id) as connection:
        pack = read_question_pack(connection, pack_id)
        if pack is None or pack["phase"] != "send_intent":
            raise WorkConflictError("question pack has no unresolved send intent")
        if not isinstance(execution_receipt, dict):
            raise ValueError("question pack requires original physical provider receipt")
        receipt = _sanitized_receipt(execution_receipt)
        if (
            any(
                receipt.get(k) != pack[v]
                for k, v in (
                    ("attempt_id", "execution_attempt_id"),
                    ("prompt_sha256", "provider_prompt_sha256"),
                    ("request_payload_sha256", "request_payload_sha256"),
                    ("requested_model", "model_requested"),
                )
            )
            or receipt.get("provider") not in {"mimo", "minimax", "openai", "deepseek"}
            or receipt.get("model_resolution_sha256")
            != model_resolution_sha256(pack["model_resolution"])
        ):
            raise WorkConflictError("question pack physical provider receipt identity mismatch")
        if receipt.get("http_status_code") != http_status_code:
            raise WorkConflictError("question pack HTTP outcome conflicts with original receipt")
        actual_provider = receipt.get("provider")
        search_protocol = receipt.get("search_protocol")
        if outcome == "response_available" and (
            not isinstance(actual_provider, str)
            or not isinstance(search_protocol, str)
            or not model_resolution_allowed(
                actual_provider,
                search_protocol,
                pack["model_requested"],
                receipt.get("actual_model"),
                pack["model_resolution"],
            )
        ):
            raise WorkConflictError("question pack actual model does not match frozen resolution")
        if request_id is not None and request_id != receipt.get("request_id"):
            raise WorkConflictError("question pack request id conflicts with original receipt")
        request_id = receipt.get("request_id")
        receipt_sha = quick_scan_receipt_sha256(receipt)
        now = store.now()
        late = False
        for row in pack["members"]:
            guard_response(connection, row["attempt_id"], receipt)
            try:
                store.assert_lease(
                    store.item_in_transaction(connection, row["work_item_id"]),
                    Lease(row["lease_token"], row["lease_epoch"]),
                    now,
                )
            except LeaseFencedError:
                late = True
        for row in pack["members"]:
            lease = Lease(row["lease_token"], row["lease_epoch"])
            try:
                store.assert_lease(
                    store.item_in_transaction(connection, row["work_item_id"]), lease, now
                )
            except LeaseFencedError:
                store.recover_expired(row["work_item_id"])
                store.note_late_receipt(
                    row["work_item_id"],
                    lease,
                    row["attempt_id"],
                    receipt_sha256=receipt_sha,
                    execution_receipt=execution_receipt,
                )
            else:
                store.record_attempt_outcome(
                    row["work_item_id"],
                    lease,
                    row["attempt_id"],
                    outcome="unknown" if late else outcome,
                    execution_receipt=execution_receipt,
                    http_status_code=http_status_code,
                    receipt_sha256=receipt_sha,
                    request_id=request_id,
                    failure_category=failure_category,
                    provider_error_code=provider_error_code,
                )
        store.record_budget_outcome(
            pack["budget_attempt_id"],
            outcome=outcome,
            http_status_code=http_status_code,
            actual_cost=actual_cost,
            cost_source_ref=cost_source_ref,
            execution_receipt=execution_receipt,
        )
        connection.execute(
            "INSERT INTO quick_scan_question_pack_outcome VALUES (?,?,?,?,?,?)",
            (
                pack_id,
                outcome,
                int(late or outcome == "unknown"),
                _canonical(receipt),
                receipt_sha,
                now,
            ),
        )
        return read_question_pack(connection, pack_id)


def get(store, pack_id):
    from src.interfaces.quick_scan_work_values import validate_safe_identifier as _safe

    _safe(pack_id, "pack_id")
    with store.transaction() as connection:
        return read_question_pack(connection, pack_id)


# Additive, versioned owner exports for cross-module consumers.
MODULE_API_PROTOCOL = "stockqa.question-pack-journal-module/1.3.0"
api_question_pack_journal_fingerprint = pack_member_fingerprint
api_question_pack_journal_read = read_question_pack
api_question_pack_journal_ddl_v17 = DDL_V17_ADDITIONS
api_question_pack_journal_guard_individual = guard_individual
api_question_pack_journal_get = get
api_question_pack_journal_mark = mark
api_question_pack_journal_prepare = prepare
api_question_pack_journal_read_question_pack = read_question_pack
api_question_pack_journal_record = record
api_question_pack_journal_validate_for_post = validate_for_post
api_question_pack_journal_validate_tables = validate_tables


def api_question_pack_journal_validates_operation_capability(candidate):
    """Return whether candidate is the journal-owned transaction capability."""
    return candidate is _QUESTION_PACK_OPERATION_CAPABILITY


MODULE_API_EXPORTS = frozenset(
    {
        "read_question_pack",
        "api_question_pack_journal_fingerprint",
        "api_question_pack_journal_read",
        "api_question_pack_journal_ddl_v17",
        "api_question_pack_journal_guard_individual",
        "api_question_pack_journal_get",
        "api_question_pack_journal_mark",
        "api_question_pack_journal_prepare",
        "api_question_pack_journal_read_question_pack",
        "api_question_pack_journal_record",
        "api_question_pack_journal_validate_for_post",
        "api_question_pack_journal_validate_tables",
        "api_question_pack_journal_validates_operation_capability",
    }
)
