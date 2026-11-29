"""Derive the original settled pack or singleton receipt from read-only evidence."""

from typing import Callable

from src.interfaces.owner_work_decision_values import validate_decision_sha256 as _sha
from src.interfaces.quick_scan_work_values import WorkConflictError
from src.interfaces.research_intent_codec import binding_from_row
from src.interfaces.sqlite_reader import SQLiteReadConnection
from src.storage.attempt_repo import read_final_checkpoint_response, response_record
from src.storage.question_pack_repo import pack_member_fingerprint as _fingerprint
from src.storage.question_pack_repo import read_question_pack
from src.storage.subject_dispatch_repo import (
    bound_context,
    dispatch_request,
    guard_response,
    receipt_record,
)

BindingReader = Callable[[SQLiteReadConnection, str], dict | None]


def _single_physical(
    con: SQLiteReadConnection, item, attempt, read_original_binding: BindingReader
):
    """Known singleton proof from its original pre-send intent, never a fake pack.

    Legacy singles without the immutable research-intent/receipt association
    remain unsupported. This is a versioned carrier within the existing work
    decision envelope; the released pack carrier stays byte-for-byte unchanged.
    """
    aid = attempt["attempt_id"]
    intent = con.execute(
        "SELECT * FROM quick_scan_research_intent WHERE native_attempt_id=?", (aid,)
    ).fetchone()
    if intent is None:
        raise WorkConflictError("owner_work_frozen_native_singleton_intent_required")
    # Revalidate the original join in THIS transaction, including table checks
    # during reopen on a native read snapshot.
    try:
        original = binding_from_row(intent)
    except ValueError as error:
        raise WorkConflictError("owner_work_original_singleton_proof_required") from error
    members = original["work_item_ids"]
    for key in ("task_sha256", "intent_sha256", "request_payload_sha256"):
        _sha(original[key])
    if members != [item["work_item_id"]]:
        raise WorkConflictError("owner_work_original_singleton_proof_required")
    budget = con.execute(
        "SELECT * FROM quick_scan_budget_attempt WHERE budget_attempt_id=?", (aid,)
    ).fetchone()
    terminal = con.execute(
        "SELECT * FROM quick_scan_budget_terminal WHERE budget_attempt_id=?", (aid,)
    ).fetchone()
    if (
        budget is None
        or terminal is None
        or budget["work_attempt_id"] != aid
        or budget["status"] != "settled"
        or terminal["terminal_outcome"] != "completed"
        or budget["actual_cost_micros"] is None
        or budget["in_flight"] != 0
        or budget["request_counted"] != 1
        or terminal["settled_at"] != budget["reconciled_at"]
        or any(budget[k] != attempt[k] for k in ("route_id", "provider", "model_requested"))
    ):
        raise WorkConflictError("owner_work_physical_not_settled")
    receipt_sha = attempt["receipt_sha256"] or attempt["late_receipt_sha256"]
    response = read_final_checkpoint_response(con, attempt, receipt_sha)
    receipt = response["receipt"]
    if (
        receipt.get("request_payload_sha256") != original["request_payload_sha256"]
        or receipt.get("research_intent_binding_sha256") != intent["binding_sha256"]
        or response["receipt_sha256"]
        not in {attempt["receipt_sha256"], attempt["late_receipt_sha256"]}
        or type(receipt.get("http_status_code")) is not int
        or not 200 <= receipt["http_status_code"] < 300
        or attempt["phase"] == "response_available"
        and (
            attempt["receipt_sha256"] != response["receipt_sha256"]
            or attempt["http_status_code"] != receipt["http_status_code"]
            or attempt["request_id"] != receipt.get("request_id")
        )
    ):
        raise WorkConflictError("owner_work_physical_receipt_mismatch")
    context = bound_context(con, item)
    pre = con.execute(
        "SELECT * FROM quick_scan_subject_send_receipt WHERE attempt_id=?", (aid,)
    ).fetchone()
    binding = read_original_binding(con, item["work_item_id"])
    if context is None or pre is None or binding is None:
        raise WorkConflictError("owner_work_context2_owner_dispatch_required")
    owner_receipt = receipt_record(con, pre)
    expected = dispatch_request(
        item,
        attempt,
        context,
        execution_attempt_id=receipt["attempt_id"],
        provider_actual=receipt["provider"],
        provider_prompt_sha256=receipt["prompt_sha256"],
    )
    if owner_receipt["receipt"]["dispatch_request"] != expected:
        raise WorkConflictError("owner_work_singleton_dispatch_mismatch")
    guard_response(con, aid, receipt)
    if item["lease_epoch"] != attempt["lease_epoch"]:
        raise WorkConflictError("owner_work_member_fence_mismatch")
    return dict(
        proof_protocol="stockqa.native_singleton_known_response/1.0.0",
        research_task_sha256=intent["task_sha256"],
        research_intent_sha256=intent["intent_sha256"],
        research_intent_binding_sha256=intent["binding_sha256"],
        work_fingerprint=_fingerprint(item),
        subject_binding=context["subject_binding"],
        subject_dispatch_receipt_sha256=owner_receipt["receipt_sha256"],
        owner_refresh_binding_sha256=binding["binding_sha256"],
        attempt_id=aid,
        lease_epoch=attempt["lease_epoch"],
        lease_token=attempt["lease_token"],
        execution_attempt_id=receipt["attempt_id"],
        receipt_sha256=response["receipt_sha256"],
        response_sha256=response["response_sha256"],
        response_status=receipt.get("response_status"),
        request_payload_sha256=original["request_payload_sha256"],
        prompt_sha256=attempt["prompt_sha256"],
        provider_prompt_sha256=receipt["prompt_sha256"],
        provider=receipt["provider"],
        route_id=attempt["route_id"],
        route_provider=attempt["provider"],
        model_requested=attempt["model_requested"],
        actual_model=response["model_resolved"],
        model_resolution_sha256=receipt["model_resolution_sha256"],
        budget_attempt_id=aid,
        budget_policy_id=budget["policy_id"],
        budget_policy_version=budget["policy_version"],
        budget_currency=budget["currency"],
        actual_cost_micros=budget["actual_cost_micros"],
        physical_terminal="completed",
        settled_at=terminal["settled_at"],
    )


def derive_original_physical_receipt(
    con: SQLiteReadConnection, item, attempt, *, read_original_binding: BindingReader
):
    """Re-derive settled physical evidence, not a caller receipt or status flag."""
    latest = con.execute(
        "SELECT attempt_id FROM attempt WHERE work_item_id=? ORDER BY ordinal DESC LIMIT 1",
        (item["work_item_id"],),
    ).fetchone()
    if latest is None or latest["attempt_id"] != attempt["attempt_id"]:
        raise WorkConflictError("owner_work_latest_attempt_required")
    member = con.execute(
        "SELECT * FROM quick_scan_question_pack_member WHERE attempt_id=?",
        (attempt["attempt_id"],),
    ).fetchone()
    late_pack = attempt["phase"] == "send_intent" and member is not None
    if attempt["phase"] not in {"response_available", "uncertain"} and not late_pack:
        raise WorkConflictError("owner_work_known_response_required")
    # Original research SDK singles carry a separately anchored pre-send intent.
    # Never invent pack membership to resolve their known unusable responses.
    if member is None:
        return _single_physical(con, item, attempt, read_original_binding)
    pack = read_question_pack(con, member["pack_id"])
    if pack is None or pack["physical_outcome"] != "response_available":
        raise WorkConflictError("owner_work_known_response_required")
    if late_pack:
        # Native late recording deliberately preserves send_intent. Accept
        # only its original shared receipt and append-only audit event; this
        # is evidence for owner control, never a checkpoint or resend permit.
        late_sha = attempt["late_receipt_sha256"]
        late_event = con.execute(
            "SELECT 1 FROM work_event WHERE work_item_id=? AND attempt_id=? "
            "AND lease_epoch=? AND event_type='late_receipt' "
            "AND from_status IS NULL AND to_status IS NULL AND occurred_at>=? LIMIT 1",
            (
                item["work_item_id"],
                attempt["attempt_id"],
                attempt["lease_epoch"],
                pack["intent_time"],
            ),
        ).fetchone()
        if (
            not late_sha
            or late_sha != pack["receipt_sha256"]
            or attempt["receipt_sha256"] not in {None, late_sha}
            or late_event is None
        ):
            raise WorkConflictError("owner_work_known_response_required")
    budget = con.execute(
        "SELECT * FROM quick_scan_budget_attempt WHERE budget_attempt_id=?",
        (pack["budget_attempt_id"],),
    ).fetchone()
    terminal = con.execute(
        "SELECT * FROM quick_scan_budget_terminal WHERE budget_attempt_id=?",
        (pack["budget_attempt_id"],),
    ).fetchone()
    if (
        budget is None
        or terminal is None
        or budget["status"] != "settled"
        or terminal["terminal_outcome"] != "completed"
        or budget["actual_cost_micros"] is None
        or budget["in_flight"] != 0
        or budget["request_counted"] != 1
        or terminal["settled_at"] != budget["reconciled_at"]
    ):
        raise WorkConflictError("owner_work_physical_not_settled")
    response = read_final_checkpoint_response(con, attempt, pack["receipt_sha256"])
    receipt = response["receipt"]
    if (
        response["receipt_sha256"]
        not in {attempt["receipt_sha256"], attempt["late_receipt_sha256"]}
        or attempt["phase"] == "response_available"
        and (
            attempt["receipt_sha256"] != response["receipt_sha256"]
            or attempt["http_status_code"] != receipt.get("http_status_code")
            or attempt["request_id"] != receipt.get("request_id")
        )
    ):
        raise WorkConflictError("owner_work_logical_receipt_mismatch")
    physical_row = con.execute(
        "SELECT * FROM quick_scan_attempt_response WHERE attempt_id=?",
        (pack["budget_attempt_id"],),
    ).fetchone()
    if physical_row is None:
        raise WorkConflictError("owner_work_physical_response_missing")
    physical = response_record(con, physical_row)
    if (
        physical["receipt_sha256"] != response["receipt_sha256"]
        or physical["receipt"] != receipt
        or receipt.get("attempt_id") != pack["execution_attempt_id"]
        or receipt.get("request_payload_sha256") != pack["request_payload_sha256"]
        or receipt.get("prompt_sha256") != pack["provider_prompt_sha256"]
        or receipt.get("requested_model") != pack["model_requested"]
        or type(receipt.get("http_status_code")) is not int
        or not 200 <= receipt["http_status_code"] < 300
    ):
        raise WorkConflictError("owner_work_physical_receipt_mismatch")
    context = bound_context(con, item)
    pre = con.execute(
        "SELECT * FROM quick_scan_subject_send_receipt WHERE attempt_id=?",
        (attempt["attempt_id"],),
    ).fetchone()
    if context is None or pre is None:
        raise WorkConflictError("owner_work_context2_dispatch_required")
    original_owner = receipt_record(con, pre)

    original_binding = read_original_binding(con, item["work_item_id"])
    guard_response(con, attempt["attempt_id"], receipt)
    expected = next(m for m in pack["members"] if m["attempt_id"] == attempt["attempt_id"])
    if (
        expected["work_item_id"] != item["work_item_id"]
        or expected["lease_epoch"] != attempt["lease_epoch"]
        or expected["lease_token"] != attempt["lease_token"]
        or item["lease_epoch"] != attempt["lease_epoch"]
    ):
        raise WorkConflictError("owner_work_member_fence_mismatch")
    return dict(
        work_fingerprint=_fingerprint(item),
        subject_binding=context["subject_binding"],
        subject_dispatch_receipt_sha256=original_owner["receipt_sha256"],
        owner_refresh_binding_sha256=(
            None if original_binding is None else original_binding["binding_sha256"]
        ),
        attempt_id=attempt["attempt_id"],
        lease_epoch=attempt["lease_epoch"],
        lease_token=attempt["lease_token"],
        pack_id=pack["pack_id"],
        pack_manifest_sha256=pack["manifest_sha256"],
        execution_attempt_id=pack["execution_attempt_id"],
        receipt_sha256=response["receipt_sha256"],
        response_sha256=response["response_sha256"],
        response_status=receipt.get("response_status"),
        request_payload_sha256=pack["request_payload_sha256"],
        prompt_sha256=pack["prompt_sha256"],
        provider_prompt_sha256=pack["provider_prompt_sha256"],
        provider=receipt["provider"],
        route_id=pack["route_id"],
        route_provider=pack["provider"],
        model_requested=pack["model_requested"],
        actual_model=response["model_resolved"],
        model_resolution_sha256=receipt["model_resolution_sha256"],
        budget_attempt_id=pack["budget_attempt_id"],
        budget_policy_id=budget["policy_id"],
        budget_policy_version=budget["policy_version"],
        budget_currency=budget["currency"],
        actual_cost_micros=budget["actual_cost_micros"],
        physical_terminal="completed",
        settled_at=terminal["settled_at"],
    )
