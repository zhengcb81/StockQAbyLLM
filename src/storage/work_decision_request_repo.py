"""Build read-only resolution and retry requests from the native ledger."""

import copy
import math
from typing import Callable

from src.interfaces.owner_work_decision_values import format_decision_time as _utc
from src.interfaces.owner_work_decision_values import (
    validate_decision_identifier as _safe,
)
from src.interfaces.owner_work_decision_values import validate_decision_sha256 as _sha
from src.interfaces.quick_scan_work_values import (
    Lease,
    LeaseFencedError,
    WorkConflictError,
)
from src.interfaces.sqlite_reader import SQLiteReadConnection
from src.storage.owner_decision_history_repo import (
    derive_original_physical_receipt,
    read_native_owner_work_decision,
    read_unusable_checkpoint_proof,
)
from src.storage.work_item_repo import read_work_item


def terminal_received_failure(con, item, attempt, reason):
    """Original deterministic member rejection; never permission to retry.

    Called only after resolution_request has revalidated the settled physical
    receipt, exact lease fence and owner-bound diagnostic. A failed parser
    member has already closed its lease, so it must not wait for lease expiry
    or be reset to pending merely to record the separate owner resolution.
    """
    if (
        item["status"] != "failed"
        or attempt["phase"] != "response_available"
        or item["lease_token"] is not None
        or item["lease_expires_at"] is not None
        or item["uncertain_attempt_id"] is not None
        or item["lease_epoch"] != attempt["lease_epoch"]
    ):
        return False
    if con.execute(
        "SELECT 1 FROM answer_checkpoint WHERE work_item_id=? "
        "UNION ALL SELECT 1 FROM quick_scan_result_delivery WHERE work_item_id=? LIMIT 1",
        (item["work_item_id"], item["work_item_id"]),
    ).fetchone():
        return False
    reasons = {
        "missing_question_answer": {"missing_question"},
        "answer_validation_rejected": {"invalid_question", "answer_generator_rejected_member"},
        "known_response_no_accepted_answer": {
            "missing_question",
            "invalid_question",
            "answer_generator_rejected_member",
        },
        "output_length": {
            "missing_question",
            "invalid_question",
            "answer_generator_rejected_member",
        },
    }.get(reason, set())
    event = con.execute(
        "SELECT event_type,attempt_id,lease_epoch,from_status FROM work_event "
        "WHERE work_item_id=? AND to_status='failed' ORDER BY event_id DESC LIMIT 1",
        (item["work_item_id"],),
    ).fetchone()
    return bool(
        event is not None
        and event["from_status"] == "leased"
        and event["event_type"] in {"received_without_answer:" + value for value in reasons}
        and event["attempt_id"] == attempt["attempt_id"]
        and event["lease_epoch"] == attempt["lease_epoch"]
    )


def read_resolution_request(
    con: SQLiteReadConnection,
    work_item_id,
    *,
    attempt_id,
    expected_lease,
    receipt_sha256,
    request_payload_sha256,
    reason,
    idempotency_key,
    diagnostic=None,
    now,
):
    _safe(work_item_id, "work_id")
    _safe(attempt_id, "attempt_id")
    _safe(idempotency_key, "idempotency_key")
    _sha(receipt_sha256)
    _sha(request_payload_sha256)
    if not isinstance(expected_lease, Lease):
        raise TypeError("owner_work_original_lease_required")
    if reason not in {
        "output_length",
        "answer_validation_rejected",
        "missing_question_answer",
        "known_response_no_accepted_answer",
    }:
        raise ValueError("owner_work_resolution_reason_invalid")
    item = read_work_item(con, work_item_id)
    attempt = con.execute(
        "SELECT * FROM attempt WHERE attempt_id=? AND work_item_id=?",
        (attempt_id, work_item_id),
    ).fetchone()
    if attempt is None:
        raise WorkConflictError("owner_work_attempt_missing")
    if (
        attempt["lease_token"] != expected_lease.lease_token
        or attempt["lease_epoch"] != expected_lease.lease_epoch
        or item["lease_epoch"] != expected_lease.lease_epoch
    ):
        raise LeaseFencedError("owner_work_original_lease_mismatch")
    if item["status"] == "leased" and item["lease_expires_at"] > now:
        raise LeaseFencedError("owner_work_active_lease_until_" + _utc(item["lease_expires_at"]))
    if item["status"] == "leased" and item["lease_token"] != expected_lease.lease_token:
        raise LeaseFencedError("owner_work_current_lease_mismatch")
    if item["status"] == "uncertain" and item["uncertain_attempt_id"] != attempt_id:
        raise LeaseFencedError("owner_work_uncertain_attempt_mismatch")
    if con.execute(
        "SELECT 1 FROM answer_checkpoint WHERE work_item_id=?", (work_item_id,)
    ).fetchone():
        raise WorkConflictError("owner_work_existing_checkpoint_preserved")
    physical = derive_original_physical_receipt(con, item, attempt)
    if (
        physical["receipt_sha256"] != receipt_sha256
        or physical["request_payload_sha256"] != request_payload_sha256
    ):
        raise WorkConflictError("owner_work_caller_proof_mismatch")
    # A neutral resolution records the missing checkpoint for a known,
    # settled response. Specific diagnostics describe the response itself.
    if reason == "output_length":
        if physical["response_status"] != "length" or diagnostic is not None:
            raise WorkConflictError("owner_work_length_receipt_required")
    elif (
        not isinstance(diagnostic, dict)
        or set(diagnostic) != {"code", "artifact_ref", "artifact_sha256", "response_sha256"}
        or diagnostic["code"]
        != (
            {
                "missing_question_answer": "missing_question_answer",
                "answer_validation_rejected": "standard_answer_invalid",
                "known_response_no_accepted_answer": "known_response_no_accepted_answer",
            }[reason]
        )
        or diagnostic["response_sha256"] != physical["response_sha256"]
        or (
            reason != "known_response_no_accepted_answer"
            and physical["response_status"] != "completed"
        )
    ):
        raise WorkConflictError("owner_work_bound_validation_diagnostic_required")
    if diagnostic is not None:
        _safe(diagnostic["artifact_ref"], "diagnostic_ref")
        _sha(diagnostic["artifact_sha256"])
    request = dict(
        kind="known_response_resolution",
        work_item_id=work_item_id,
        attempt_id=attempt_id,
        idempotency_key=idempotency_key,
        physical=physical,
        reason=reason,
        diagnostic=copy.deepcopy(diagnostic),
    )
    return request, item


def derive_retry_request(
    con: SQLiteReadConnection,
    read_checkpoint: Callable[[str], dict | None],
    work_item_id,
    *,
    purpose,
    retry_after_seconds,
    idempotency_key,
    comparison_controls=None,
    now,
):
    _safe(work_item_id, "work_id")
    _safe(idempotency_key, "idempotency_key")
    if (
        type(retry_after_seconds) not in {int, float}
        or not math.isfinite(retry_after_seconds)
        or not 0 <= retry_after_seconds <= 86400
    ):
        raise ValueError("owner_work_retry_delay_invalid")
    if purpose not in {
        "retry_unusable_answer",
        "retry_unknown_answer",
        "comparison",
        "retry_unusable_checkpoint",
    }:
        raise ValueError("owner_work_retry_purpose_invalid")
    if purpose == "comparison":
        if (
            not isinstance(comparison_controls, dict)
            or set(comparison_controls) != {"pack_size", "thinking_enabled", "max_output_tokens"}
            or type(comparison_controls["pack_size"]) is not int
            or not 1 <= comparison_controls["pack_size"] <= 30
            or type(comparison_controls["thinking_enabled"]) is not bool
            or type(comparison_controls["max_output_tokens"]) is not int
            or not 1 <= comparison_controls["max_output_tokens"] <= 32768
        ):
            raise ValueError("owner_work_comparison_controls_invalid")
    elif comparison_controls is not None:
        raise ValueError("owner_work_unexpected_comparison_controls")
    item = read_work_item(con, work_item_id)
    previous = con.execute(
        "SELECT * FROM quick_scan_owner_work_decision WHERE work_item_id=? AND idempotency_key=?",
        (work_item_id, idempotency_key),
    ).fetchone()
    if previous is not None:
        original = read_native_owner_work_decision(con, previous)
        request = original["request"]
        if (
            request["kind"] != "retry_decision"
            or request["purpose"] != purpose
            or request["retry_after_seconds"] != retry_after_seconds
            or request["comparison_controls"] != comparison_controls
        ):
            raise WorkConflictError("owner_work_idempotency_conflict")
        return request, item, original
    attempt = con.execute(
        "SELECT * FROM attempt WHERE work_item_id=? ORDER BY ordinal DESC LIMIT 1",
        (work_item_id,),
    ).fetchone()
    if attempt is None:
        raise WorkConflictError("owner_work_known_attempt_required")
    checkpoint = con.execute(
        "SELECT * FROM answer_checkpoint WHERE work_item_id=?", (work_item_id,)
    ).fetchone()
    resolution = None
    checkpoint_sha = None
    unusable = None
    if purpose == "retry_unusable_checkpoint":
        unusable = read_unusable_checkpoint_proof(con, item, attempt)
        latest_generation = con.execute(
            "SELECT MAX(generation) FROM work_item WHERE entity_id=? AND question_id=? AND scope=? AND scope_id=?",
            (item["entity_id"], item["question_id"], item["scope"], item["scope_id"]),
        ).fetchone()[0]
        if latest_generation != item["generation"]:
            raise WorkConflictError("owner_work_latest_generation_required")
        checkpoint_sha = checkpoint["payload_sha256"]
    elif purpose == "retry_unusable_answer" or (
        purpose == "comparison" and item["status"] == "failed"
    ):
        row = con.execute(
            "SELECT * FROM quick_scan_owner_work_decision WHERE work_item_id=? AND kind='known_response_resolution' ORDER BY decided_at DESC,decision_id DESC LIMIT 1",
            (work_item_id,),
        ).fetchone()
        if item["status"] != "failed" or row is None or checkpoint is not None:
            raise WorkConflictError("owner_work_known_resolution_required")
        resolution = read_native_owner_work_decision(con, row)["decision_id"]
    else:
        if checkpoint is None or item["status"] not in {"result_ready", "delivered"}:
            raise WorkConflictError("owner_work_lawful_checkpoint_required")
        saved = read_checkpoint(work_item_id)
        if saved is None or checkpoint["attempt_id"] != attempt["attempt_id"]:
            raise WorkConflictError("owner_work_checkpoint_attempt_mismatch")
        answer = saved["payload"]["answer"]
        if purpose == "retry_unknown_answer" and answer["status"] not in {
            "unknown",
            "insufficient_evidence",
        }:
            raise WorkConflictError("owner_work_unknown_answer_required")
        if (
            con.execute(
                "SELECT 1 FROM quick_scan_standard_answer WHERE work_item_id=?",
                (work_item_id,),
            ).fetchone()
            is None
        ):
            raise WorkConflictError("owner_work_standard_checkpoint_required")
        checkpoint_sha = checkpoint["payload_sha256"]
    physical = derive_original_physical_receipt(con, item, attempt)
    request = dict(
        kind="retry_decision",
        work_item_id=work_item_id,
        attempt_id=attempt["attempt_id"],
        idempotency_key=idempotency_key,
        physical=physical,
        purpose=purpose,
        source_resolution_id=resolution,
        source_checkpoint_sha256=checkpoint_sha,
        target_generation=item["generation"] + 1,
        retry_after_seconds=retry_after_seconds,
        comparison_controls=copy.deepcopy(comparison_controls),
        requires_prior_delivery=checkpoint is not None
        and purpose not in {"comparison", "retry_unusable_checkpoint"},
    )
    if unusable is not None:
        if physical["response_status"] != "completed":
            raise WorkConflictError("owner_work_completed_response_required")
        request["unusable_checkpoint"] = unusable
    return request, item, None


def read_retry_request(
    con: SQLiteReadConnection,
    read_checkpoint: Callable[[str], dict | None],
    work_item_id,
    *,
    purpose,
    retry_after_seconds,
    idempotency_key,
    comparison_controls=None,
    now,
):
    request, item, _ = derive_retry_request(
        con,
        read_checkpoint,
        work_item_id,
        purpose=purpose,
        retry_after_seconds=retry_after_seconds,
        idempotency_key=idempotency_key,
        comparison_controls=comparison_controls,
        now=now,
    )
    return request, item
