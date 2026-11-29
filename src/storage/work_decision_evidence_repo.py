"""Read decisions against the original native attempts and accounting snapshot."""

from dataclasses import dataclass
from functools import partial
from pathlib import Path

from src.interfaces.quick_scan_work_values import Lease, budget_policy_projection
from src.storage.budget_ledger_repo import validate_original_decision_policy
from src.storage.c06_observation_repo import read_subject_dispatch_receipt
from src.storage.owner_decision_history_repo import (
    derive_original_physical_receipt,
    read_existing_owner_resolution,
)
from src.storage.sqlite_engine import ReadOnlySQLiteEngine
from src.storage.work_checkpoint_query import read_answer_checkpoint
from src.storage.work_decision_request_repo import (
    read_resolution_request,
    read_retry_request,
    terminal_received_failure,
)
from src.storage.work_item_repo import read_work_item
from src.storage.work_schema_program import validate_read_only_layout


@dataclass(frozen=True)
class WorkDecisionEvidence:
    request: dict
    subject_dispatch_receipt: dict


class SQLiteWorkDecisionEvidenceSource:
    """Read the original journal without loading the refresh or work writers."""

    def __init__(self, path: Path) -> None:
        self.__engine = ReadOnlySQLiteEngine(path, validate_read_only_layout)

    def read(
        self, value: dict, *, policy: dict, now: float, derive: bool, comparison_target: dict | None
    ) -> WorkDecisionEvidence:
        resolution = value["kind"] == "known_response_resolution"
        with self.__engine.snapshot() as con:
            item = read_work_item(con, value["work_item_id"])
            if resolution:
                attempt = con.execute(
                    "SELECT * FROM attempt WHERE attempt_id=? AND work_item_id=?",
                    (value["attempt_id"], value["work_item_id"]),
                ).fetchone()
                if attempt is None:
                    raise ValueError("owner_work_attempt_missing")
                original = derive_original_physical_receipt(con, item, attempt)
                request, item = read_resolution_request(
                    con,
                    value["work_item_id"],
                    attempt_id=value["attempt_id"],
                    expected_lease=Lease(attempt["lease_token"], attempt["lease_epoch"]),
                    receipt_sha256=original["receipt_sha256"],
                    request_payload_sha256=original["request_payload_sha256"],
                    reason=value["reason"],
                    idempotency_key=value["idempotency_key"],
                    diagnostic=value["diagnostic"],
                    now=now,
                )
                if item["status"] not in {"leased", "uncertain"} and not (
                    item["status"] == "failed"
                    and (
                        read_existing_owner_resolution(
                            con,
                            value["work_item_id"],
                            value["idempotency_key"],
                            request,
                        )
                        or terminal_received_failure(con, item, attempt, value["reason"])
                    )
                ):
                    raise ValueError("owner_work_read_resolution_state_invalid")
            else:
                request, _ = read_retry_request(
                    con,
                    partial(read_answer_checkpoint, con),
                    value["work_item_id"],
                    purpose=value["purpose"],
                    retry_after_seconds=value["retry_after_seconds"],
                    idempotency_key=value["idempotency_key"],
                    comparison_controls=value["comparison_controls"],
                    now=now,
                )
            if not derive and request != value:
                raise ValueError("owner_work_read_original_request_mismatch")
            validate_original_decision_policy(con, policy, request["physical"])
            if comparison_target is not None:
                if (
                    derive
                    or request["kind"] != "retry_decision"
                    or request["purpose"] != "comparison"
                    or not isinstance(comparison_target, dict)
                    or set(comparison_target)
                    != {"policy_id", "route_id", "provider_config_ref", "model"}
                ):
                    raise ValueError("owner_work_target_read_invalid")
                projected = budget_policy_projection(policy)
                target = projected["route_identity"].get(comparison_target["route_id"])
                if (
                    target is None
                    or comparison_target["policy_id"] != projected["policy_id"]
                    or any(
                        target[k] != comparison_target[k] for k in ("provider_config_ref", "model")
                    )
                ):
                    raise ValueError("owner_work_target_route_changed")
            receipt = read_subject_dispatch_receipt(con, request["attempt_id"])
            if receipt is None:
                raise ValueError("owner_work_dispatch_proof_missing")
            return WorkDecisionEvidence(request, receipt)
