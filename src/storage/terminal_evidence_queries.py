"""Original question terminal evidence from the ledger's read-only snapshots."""

from __future__ import annotations

import json
from contextlib import closing
from typing import Callable

from src.interfaces.quick_scan_work_values import WorkConflictError
from src.interfaces.sqlite_reader import CloseableSQLiteReader
from src.storage.attempt_repo import read_final_checkpoint_response
from src.storage.owner_decision_history_repo import (
    derive_original_physical_receipt,
    read_original_binding,
)
from src.storage.question_pack_repo import read_question_pack
from src.storage.work_checkpoint_query import read_verified_checkpoint
from src.storage.work_item_repo import read_work_item


class TerminalEvidenceQueries:
    """Observe native terminal records without acquiring a write capability."""

    def __init__(self, open_snapshot_connection: Callable[[], CloseableSQLiteReader]) -> None:
        self.__open_snapshot_connection = open_snapshot_connection

    def assert_question_pack_terminal_persistence(
        self,
        handles: list[dict],
        failures: dict[str, str],
        *,
        entity_id: str,
        expected_bindings: dict[str, tuple[str, str, int]],
    ) -> list[str]:
        """Verify persisted terminal evidence without exposing SQL schema to callers.

        The return value contains only detached question IDs in original pack
        order. Current owner authority remains the lifecycle adapter's job.
        """

        if (
            not isinstance(handles, list)
            or not handles
            or not isinstance(failures, dict)
            or not isinstance(expected_bindings, dict)
            or not isinstance(entity_id, str)
            or not entity_id
        ):
            raise WorkConflictError("question_pack_terminal_proof_not_supported")

        with closing(self.__open_snapshot_connection()) as connection:
            attempts = []
            for handle in handles:
                if not isinstance(handle, dict) or handle.get("claimed") is not True:
                    raise WorkConflictError("question_pack_terminal_handle_invalid")
                lease = handle.get("lease")
                work_item_id = handle.get("work_item_id")
                if not isinstance(work_item_id, str) or not work_item_id:
                    raise WorkConflictError("question_pack_terminal_handle_invalid")
                attempt = connection.execute(
                    "SELECT * FROM attempt WHERE work_item_id=? ORDER BY ordinal DESC LIMIT 1",
                    (work_item_id,),
                ).fetchone()
                if (
                    attempt is None
                    or attempt["lease_epoch"] != getattr(lease, "lease_epoch", None)
                    or attempt["lease_token"] != getattr(lease, "lease_token", None)
                ):
                    raise WorkConflictError("question_pack_terminal_attempt_changed")
                attempts.append(attempt)

            if len({attempt["work_item_id"] for attempt in attempts}) != len(handles):
                raise WorkConflictError("question_pack_terminal_duplicate_member")
            attempt_ids = [attempt["attempt_id"] for attempt in attempts]
            membership = connection.execute(
                "SELECT pack_id,attempt_id FROM quick_scan_question_pack_member "
                "WHERE attempt_id IN (SELECT value FROM json_each(?))",
                (json.dumps(attempt_ids),),
            ).fetchall()
            if (
                len(membership) != len(attempt_ids)
                or len({member["pack_id"] for member in membership}) != 1
            ):
                raise WorkConflictError("question_pack_terminal_membership_changed")
            pack = read_question_pack(connection, membership[0]["pack_id"])
            if (
                pack is None
                or {member["attempt_id"] for member in pack["members"]} != set(attempt_ids)
                or pack["physical_outcome"] != "response_available"
                or pack["members_uncertain"]
            ):
                raise WorkConflictError("question_pack_terminal_physical_unresolved")
            receipt = pack["execution_receipt"]
            if (
                not isinstance(receipt, dict)
                or receipt.get("search_status") != "executed"
                or not receipt.get("search_receipt_id")
                or not receipt.get("source_urls")
                or receipt.get("response_status") != "completed"
                or type(receipt.get("http_status_code")) is not int
                or not 200 <= receipt["http_status_code"] < 300
            ):
                raise WorkConflictError("question_pack_terminal_response_unknown")
            budget = connection.execute(
                "SELECT b.status,b.in_flight,b.http_status_code,t.terminal_outcome "
                "FROM quick_scan_budget_attempt b "
                "JOIN quick_scan_budget_terminal t USING(budget_attempt_id) "
                "WHERE b.budget_attempt_id=?",
                (pack["budget_attempt_id"],),
            ).fetchone()
            if budget is None or tuple(budget) != (
                "settled",
                0,
                receipt["http_status_code"],
                "completed",
            ):
                raise WorkConflictError("question_pack_terminal_fee_unresolved")

            question_ids = []
            found_failures = set()
            for attempt in attempts:
                work_item_id = attempt["work_item_id"]
                item = read_work_item(connection, work_item_id)
                question_id = item["question_id"]
                binding = expected_bindings.get(question_id)
                if (
                    not isinstance(binding, tuple)
                    or len(binding) != 3
                    or binding[0] not in {"entity", "security", "segment"}
                    or not isinstance(binding[1], str)
                    or not binding[1]
                    or type(binding[2]) is not int
                ):
                    raise WorkConflictError("question_pack_terminal_scope_unresolved")
                scope, scope_id, generation = binding
                if (
                    item["entity_id"] != entity_id
                    or item["scope"] != scope
                    or item["scope_id"] != scope_id
                    or item["generation"] != generation
                    or item["lease_epoch"] != attempt["lease_epoch"]
                    or item["uncertain_attempt_id"] is not None
                    or attempt["phase"] != "response_available"
                    or attempt["receipt_sha256"] != pack["receipt_sha256"]
                ):
                    raise WorkConflictError("question_pack_terminal_work_changed")
                original = read_final_checkpoint_response(
                    connection, attempt, pack["receipt_sha256"]
                )
                if (
                    original["receipt_sha256"] != pack["receipt_sha256"]
                    or original["receipt"].get("http_status_code") != receipt["http_status_code"]
                ):
                    raise WorkConflictError("question_pack_terminal_receipt_conflict")
                checkpoint = connection.execute(
                    "SELECT c.*,w.*,a.attempt_id AS bound_attempt_id "
                    "FROM answer_checkpoint c "
                    "JOIN work_item w ON w.work_item_id=c.work_item_id "
                    "JOIN attempt a ON a.attempt_id=c.attempt_id "
                    "WHERE c.work_item_id=?",
                    (work_item_id,),
                ).fetchone()
                if question_id in failures:
                    found_failures.add(question_id)
                    event = connection.execute(
                        "SELECT event_type,attempt_id,lease_epoch FROM work_event "
                        "WHERE work_item_id=? AND to_status='failed' "
                        "ORDER BY event_id DESC LIMIT 1",
                        (work_item_id,),
                    ).fetchone()
                    if (
                        item["status"] != "failed"
                        or checkpoint is not None
                        or event is None
                        or tuple(event)
                        != (
                            "received_without_answer:" + failures[question_id],
                            attempt["attempt_id"],
                            attempt["lease_epoch"],
                        )
                    ):
                        raise WorkConflictError("question_pack_terminal_failure_not_durable")
                else:
                    if (
                        item["status"] not in {"result_ready", "delivered"}
                        or checkpoint is None
                        or checkpoint["attempt_id"] != attempt["attempt_id"]
                    ):
                        raise WorkConflictError("question_pack_terminal_checkpoint_missing")
                    read_verified_checkpoint(connection, checkpoint)
                unresolved = connection.execute(
                    "SELECT 1 FROM work_item w WHERE w.entity_id=? AND w.scope=? "
                    "AND w.scope_id=? AND (w.status='uncertain' OR "
                    "(w.status='leased' AND EXISTS (SELECT 1 FROM attempt a "
                    "WHERE a.work_item_id=w.work_item_id AND a.phase IN "
                    "('send_intent','response_available','uncertain')))) LIMIT 1",
                    (entity_id, scope, scope_id),
                ).fetchone()
                if unresolved is not None:
                    raise WorkConflictError("question_pack_terminal_owner_scope_unresolved")
                question_ids.append(question_id)
            if found_failures != set(failures):
                raise WorkConflictError("question_pack_terminal_foreign_failure")
            return question_ids

    def inspect_question_skip_terminal(
        self,
        work_item_id: str,
        *,
        question_id: str,
        entity_id: str,
        scope: str,
        scope_id: str,
        generation: int,
        identity: dict,
        question_fingerprint: str,
        subject_binding: dict,
    ) -> dict:
        """Return detached persistence evidence for a skipped failed question.

        This is the storage owner's read-only snapshot operation. Owner-plan
        policy remains with the lifecycle adapter that consumes the returned
        binding; table names and SQL never escape this module.
        """

        if (
            not isinstance(work_item_id, str)
            or not work_item_id
            or not isinstance(question_id, str)
            or not question_id
            or not isinstance(entity_id, str)
            or not entity_id
            or scope not in {"entity", "security", "segment"}
            or not isinstance(scope_id, str)
            or not scope_id
            or type(generation) is not int
            or not isinstance(identity, dict)
            or not isinstance(subject_binding, dict)
        ):
            raise WorkConflictError("question_skip_terminal_request_invalid")

        with closing(self.__open_snapshot_connection()) as connection:
            item = read_work_item(connection, work_item_id)
            if (
                item["status"] != "failed"
                or item["question_id"] != question_id
                or item["entity_id"] != entity_id
                or item["scope"] != scope
                or item["scope_id"] != scope_id
                or item["generation"] != generation
                or item["identity_revision"] != identity.get("identity_revision")
                or item["source_binding_version"] != identity.get("source_binding_version")
                or item["identity_state"] != identity.get("identity_state")
                or item["source_binding_ref"] != identity.get("source_binding_ref")
                or sorted(json.loads(item["source_binding_refs_json"]))
                != sorted(identity.get("source_binding_refs") or [])
                or item["identity_snapshot_sha256"] != identity.get("identity_snapshot_sha256")
                or item["question_fingerprint"] != question_fingerprint
                or item["lease_token"] is not None
                or item["uncertain_attempt_id"] is not None
            ):
                raise WorkConflictError("question_skip_terminal_work_mismatch")
            bound = read_original_binding(connection, work_item_id)
            if bound is None:
                raise WorkConflictError("question_skip_terminal_registered_binding_mismatch")
            if (
                connection.execute(
                    "SELECT 1 FROM answer_checkpoint WHERE work_item_id=?", (work_item_id,)
                ).fetchone()
                is not None
            ):
                raise WorkConflictError("question_skip_terminal_checkpoint_conflict")
            attempt = connection.execute(
                "SELECT * FROM attempt WHERE work_item_id=? ORDER BY ordinal DESC LIMIT 1",
                (work_item_id,),
            ).fetchone()
            if attempt is None or attempt["phase"] != "response_available":
                raise WorkConflictError("question_skip_terminal_known_response_required")
            physical = derive_original_physical_receipt(connection, item, attempt)
            if physical.get("pack_id") is None or physical["subject_binding"] != subject_binding:
                raise WorkConflictError("question_skip_terminal_original_pack_required")
            pack = read_question_pack(connection, physical["pack_id"])
            if (
                pack is None
                or pack["members_uncertain"]
                or pack["physical_outcome"] != "response_available"
            ):
                raise WorkConflictError("question_skip_terminal_pack_unresolved")

            for member in pack["members"]:
                sibling = read_work_item(connection, member["work_item_id"])
                latest = connection.execute(
                    "SELECT attempt_id,phase,receipt_sha256 FROM attempt "
                    "WHERE work_item_id=? ORDER BY ordinal DESC LIMIT 1",
                    (member["work_item_id"],),
                ).fetchone()
                if latest is None or tuple(latest) != (
                    member["attempt_id"],
                    "response_available",
                    pack["receipt_sha256"],
                ):
                    raise WorkConflictError("question_skip_terminal_sibling_attempt_changed")
                checkpoint = connection.execute(
                    "SELECT c.*,w.*,a.attempt_id AS bound_attempt_id "
                    "FROM answer_checkpoint c "
                    "JOIN work_item w ON w.work_item_id=c.work_item_id "
                    "JOIN attempt a ON a.attempt_id=c.attempt_id "
                    "WHERE c.work_item_id=?",
                    (member["work_item_id"],),
                ).fetchone()
                if sibling["status"] == "failed":
                    if checkpoint is not None:
                        raise WorkConflictError(
                            "question_skip_terminal_sibling_checkpoint_conflict"
                        )
                elif sibling["status"] in {"result_ready", "delivered"} and checkpoint is not None:
                    read_verified_checkpoint(connection, checkpoint)
                else:
                    raise WorkConflictError("question_skip_terminal_sibling_unresolved")

            unresolved = connection.execute(
                "SELECT 1 FROM work_item w WHERE w.entity_id=? AND w.scope=? "
                "AND w.scope_id=? AND (w.status='uncertain' OR "
                "(w.status='leased' AND EXISTS (SELECT 1 FROM attempt a "
                "WHERE a.work_item_id=w.work_item_id AND a.phase IN "
                "('send_intent','response_available','uncertain')))) LIMIT 1",
                (entity_id, scope, scope_id),
            ).fetchone()
            if unresolved is not None:
                raise WorkConflictError("question_skip_terminal_owner_scope_unresolved")
            return {"item": dict(item), "owner_binding": dict(bound)}
