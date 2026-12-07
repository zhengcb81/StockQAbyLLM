"""Checkpoint transactions over the original work ledger and response."""

from __future__ import annotations

import hashlib
import json
import sqlite3
import uuid
from contextlib import AbstractContextManager
from dataclasses import dataclass
from typing import Any, Callable, Optional

from src.core.models import (
    QUICK_SCAN_ANSWER_DESCRIPTION_MAX_CHARS,
    REUSABLE_ANSWER_STATUSES,
)
from src.interfaces.quick_scan_work_values import ENTITY_ID as _ENTITY_ID
from src.interfaces.quick_scan_work_values import (
    Lease,
    LeaseFencedError,
    WorkConflictError,
)
from src.interfaces.quick_scan_work_values import (
    canonical_source_urls as _canonical_source_urls,
)
from src.interfaces.quick_scan_work_values import (
    quick_scan_receipt_sha256,
)
from src.interfaces.quick_scan_work_values import (
    sanitize_transport_receipt as _sanitized_receipt,
)
from src.interfaces.quick_scan_work_values import validate_safe_identifier as _safe
from src.interfaces.quick_scan_work_values import validate_timestamp as _timestamp
from src.interfaces.quick_scan_work_values import validate_transport_text as _safe_text
from src.storage.attempt_repo import read_final_checkpoint_response
from src.storage.checkpoint_repo import read_external_checkpoint_projection
from src.storage.owner_decision_history_repo import (
    derive_original_physical_receipt,
    read_provided_sources,
)
from src.storage.work_checkpoint_query import read_verified_checkpoint
from src.storage.work_decision_request_repo import terminal_received_failure
from src.storage.work_item_repo import (
    append_work_event,
    assert_work_lease,
    read_work_item,
)


@dataclass(frozen=True, slots=True)
class CheckpointRecovery:
    """Existing owner proof, already bound to the original work and attempt."""

    recovery_only: Callable[[], bool]
    require_current: Callable[[], None]
    allow_sqlite_direct: bool = False


class AnswerCheckpointWriter:
    """Persist the answer, frozen sources and original response atomically."""

    def __init__(
        self,
        transaction: Callable[[], AbstractContextManager[sqlite3.Connection]],
        now: Callable[[], float],
        *,
        prepare_standard_inputs: Callable[..., dict],
        bind_context: Callable[..., None],
        write_transaction: Callable[[], AbstractContextManager[sqlite3.Connection]] | None = None,
    ) -> None:
        self.__transaction = transaction
        self.__write_transaction = transaction if write_transaction is None else write_transaction
        self.__now = now
        self.__prepare_standard_inputs = prepare_standard_inputs
        self.__bind_context = bind_context

    def save(
        self,
        work_item_id: str,
        lease: Lease,
        attempt_id: str,
        *,
        answer: dict,
        execution_receipt: dict,
        observation_context: Optional[dict] = None,
        standard_answer: Optional[dict] = None,
        external_context_use: Optional[dict] = None,
        recovery: CheckpointRecovery | None = None,
    ) -> dict:
        """Atomically persist one validated answer and mark its question complete.

        ``observation_context`` + ``standard_answer`` are the Q10 complete
        path: the frozen owner context and the model's full standard body are
        validated FIRST and then written to immutable side tables in the same
        transaction as the compact checkpoint, so a sealed package can never
        be built from a body that was not checked.
        """
        if not isinstance(answer, dict) or set(answer) != {
            "entity_id",
            "question_id",
            "status",
            "score",
            "description",
        }:
            raise ValueError("answer must match the normalized checkpoint contract")
        entity_id = answer["entity_id"]
        question_id = _safe(answer["question_id"], "question_id")
        if not _ENTITY_ID.fullmatch(_safe(entity_id, "entity_id")):
            raise ValueError("invalid answer entity_id")
        status = answer["status"]
        score = answer["score"]
        description = _safe_text(
            answer["description"],
            "answer description",
            maximum=QUICK_SCAN_ANSWER_DESCRIPTION_MAX_CHARS,
        )
        if not isinstance(status, str) or status not in REUSABLE_ANSWER_STATUSES:
            raise ValueError("answer status is not reusable")
        if status == "scored":
            if type(score) is not int or not 1 <= score <= 10:
                raise ValueError("scored answer requires an integer score from 1 to 10")
        elif score is not None:
            raise ValueError("non-scored answer must have a null score")
        normalized_answer = {
            "entity_id": entity_id,
            "question_id": question_id,
            "status": status,
            "score": score,
            "description": description,
        }

        if not isinstance(execution_receipt, dict):
            raise ValueError("execution receipt is required")
        receipt = _sanitized_receipt(execution_receipt)
        if not receipt:
            raise ValueError("execution receipt is empty")
        with self.__transaction() as connection:
            external_projection = read_external_checkpoint_projection(
                connection, attempt_id, external_context_use
            )
            if external_projection is None and receipt.get("search_status") != "executed":
                raise ValueError("answer checkpoint requires a verified search")
            actual_provider = receipt.get("provider")
            if not isinstance(actual_provider, str) or (
                actual_provider
                not in {
                    "openai",
                    "minimax",
                    "mimo",
                }
                and not (actual_provider == "deepseek" and external_projection is not None)
            ):
                raise ValueError("execution receipt has no verified provider")
            actual_model = _safe_text(receipt.get("actual_model"), "actual_model", maximum=160)
            response_id = _safe_text(receipt.get("response_id"), "response_id", maximum=300)
            provider_attempt_id = _safe_text(
                receipt.get("attempt_id"), "provider_attempt_id", maximum=300
            )
            search_receipt_id = _safe_text(
                (
                    receipt.get("search_receipt_id")
                    if external_projection is None
                    else external_projection["search_receipt_id"]
                ),
                "search_receipt_id",
                maximum=300,
            )
            if receipt.get("response_status") != "completed":
                raise ValueError("execution receipt response is not complete")
            if type(receipt.get("http_status_code")) is not int or not (
                200 <= receipt["http_status_code"] < 300
            ):
                raise ValueError("execution receipt has no successful HTTP status")
            completed_at = _timestamp(receipt.get("completed_at"), "response completion timestamp")
            source_urls = _canonical_source_urls(
                receipt.get("source_urls")
                if external_projection is None
                else external_projection["source_urls"]
            )
            provided_sources = read_provided_sources(
                connection, work_item_id=work_item_id, attempt_id=attempt_id, receipt=receipt
            )
            answer_source_urls = list(
                dict.fromkeys(source_urls + [r["source_url"] for r in provided_sources])
            )
            if provided_sources and (
                not source_urls
                or (receipt.get("search_status") != "executed" and external_projection is None)
            ):
                raise ValueError("provided_context_requires_original_executed_search")
            request_id = receipt.get("request_id")
            if request_id is not None:
                request_id = _safe_text(request_id, "request_id", maximum=300)
            receipt_sha256 = quick_scan_receipt_sha256(execution_receipt)
            side_tables: Optional[dict] = None
            if observation_context is not None or standard_answer is not None:
                side_tables = self.__prepare_standard_inputs(
                    question_id=question_id,
                    normalized_answer=normalized_answer,
                    source_urls=answer_source_urls,
                    observation_context=observation_context,
                    standard_answer=standard_answer,
                )
            if status == "answered" and (
                side_tables is None or side_tables["standard_encoded"] is None
            ):
                raise ValueError("fact checkpoint requires its frozen context and complete body")
            now = self.__now()
            item = read_work_item(connection, work_item_id)
            if side_tables is not None:
                store_checkpoint_inputs(
                    connection,
                    work_item_id=work_item_id,
                    item=dict(item),
                    now=now,
                    bind_context=self.__bind_context,
                    **side_tables,
                )
                record_frozen_run_refs(
                    connection,
                    work_item_id=work_item_id,
                    context_encoded=side_tables["context_encoded"],
                    now=now,
                )
            existing = connection.execute(
                "SELECT * FROM answer_checkpoint WHERE work_item_id=?", (work_item_id,)
            ).fetchone()
            if existing is not None:
                saved = read_verified_checkpoint(connection, existing)
                saved_provenance = saved["payload"]["provenance"]
                if (
                    saved["attempt_id"] == attempt_id
                    and saved["payload"]["answer"] == normalized_answer
                    and saved_provenance.get("receipt_sha256") == receipt_sha256
                ):
                    return saved
                raise WorkConflictError("answer checkpoint is immutable")
            recovered_received = recovery is not None
            if recovery is not None:
                attempt_for_recovery = connection.execute(
                    "SELECT * FROM attempt WHERE attempt_id=? AND work_item_id=?",
                    (attempt_id, work_item_id),
                ).fetchone()
                recovering_leased_response = bool(
                    recovery.recovery_only()
                    and item["status"] == "leased"
                    and attempt_for_recovery is not None
                    and attempt_for_recovery["phase"] == "response_available"
                )
                if recovery.allow_sqlite_direct:
                    if (
                        attempt_for_recovery is None
                        or item["status"] not in {"leased", "failed"}
                        or attempt_for_recovery["phase"] != "response_available"
                    ):
                        raise WorkConflictError(
                            "received_checkpoint_original_failed_member_required"
                        )
                elif attempt_for_recovery is None or not (
                    recovering_leased_response
                    or terminal_received_failure(
                        connection, item, attempt_for_recovery, "answer_validation_rejected"
                    )
                ):
                    raise WorkConflictError("received_checkpoint_original_failed_member_required")
                if connection.execute(
                    "SELECT 1 FROM work_item WHERE entity_id=? AND question_id=? AND scope=? "
                    "AND scope_id=? AND generation>? LIMIT 1",
                    (
                        item["entity_id"],
                        item["question_id"],
                        item["scope"],
                        item["scope_id"],
                        item["generation"],
                    ),
                ).fetchone():
                    raise WorkConflictError("received_checkpoint_later_generation_exists")
                if not recovery.allow_sqlite_direct:
                    physical = derive_original_physical_receipt(
                        connection, item, attempt_for_recovery
                    )
                    if (
                        physical["receipt_sha256"] != receipt_sha256
                        or physical["response_status"] != "completed"
                        or physical["lease_token"] != lease.lease_token
                        or physical["lease_epoch"] != lease.lease_epoch
                    ):
                        raise WorkConflictError("received_checkpoint_original_response_mismatch")
                recovery.require_current()
            else:
                assert_work_lease(item, lease, now)
            if item["identity_state"] != "verified":
                raise WorkConflictError("answer checkpoint requires verified identity")
            if entity_id != item["entity_id"] or question_id != item["question_id"]:
                raise WorkConflictError("answer entity/question does not match work item")
            attempt = connection.execute(
                "SELECT * FROM attempt WHERE attempt_id=? AND work_item_id=?",
                (attempt_id, work_item_id),
            ).fetchone()
            if (
                attempt is None
                or attempt["phase"] != "response_available"
                or attempt["lease_epoch"] != lease.lease_epoch
                or attempt["lease_token"] != lease.lease_token
                or attempt["http_status_code"] != receipt["http_status_code"]
                or attempt["receipt_sha256"] != receipt_sha256
                or attempt["request_id"] != request_id
            ):
                raise WorkConflictError("execution receipt does not match successful attempt")
            response = read_final_checkpoint_response(connection, attempt, receipt_sha256)
            if response["receipt"] != receipt or response["model_resolved"] != actual_model:
                raise WorkConflictError("checkpoint receipt differs from durable response")
            work = {
                key: item[key]
                for key in (
                    "entity_id",
                    "question_id",
                    "generation",
                    "scope",
                    "scope_id",
                    "identity_revision",
                    "source_binding_version",
                    "identity_state",
                    "source_binding_ref",
                    "source_binding_refs_json",
                    "identity_snapshot_sha256",
                    "question_fingerprint",
                    "routing_fingerprint",
                )
            }
            payload: dict[str, Any] = {
                "checkpoint_schema": "quick-scan-answer",
                "checkpoint_schema_version": 1 if external_projection is None else 2,
                "work_item_id": work_item_id,
                "attempt_id": attempt_id,
                "work": work,
                "answer": normalized_answer,
                "provenance": {
                    "attempt_lease_epoch": attempt["lease_epoch"],
                    "route_id": attempt["route_id"],
                    "route_provider": attempt["provider"],
                    "actual_provider": actual_provider,
                    "model_requested": attempt["model_requested"],
                    "actual_model": actual_model,
                    "model_resolution_binding": "durable-response-v1",
                    "response_sha256": response["response_sha256"],
                    "work_prompt_sha256": attempt["prompt_sha256"],
                    "provider_prompt_sha256": receipt.get("prompt_sha256"),
                    "request_id": request_id,
                    "provider_attempt_id": provider_attempt_id,
                    "response_id": response_id,
                    "search_receipt_id": search_receipt_id,
                    "response_status": "completed",
                    "http_status_code": receipt["http_status_code"],
                    "search_status": "executed",
                    "source_urls": source_urls,
                    "response_completed_at": completed_at,
                    "receipt_sha256": receipt_sha256,
                    "answer_contract": "validated-normalized-v1",
                },
                "checkpointed_at": now,
            }
            if provided_sources:
                payload["provenance"]["provided_context_sources"] = provided_sources
            if external_projection is not None:
                payload["provenance"].update(
                    search_binding="external-context-use-v1_1",
                    external_context_use=external_projection["proof"],
                    native_search_status=receipt.get("search_status"),
                    native_search_receipt_id=receipt.get("search_receipt_id"),
                    native_source_urls=receipt.get("source_urls"),
                )
            encoded = json.dumps(payload, sort_keys=True, separators=(",", ":"), ensure_ascii=True)
            payload_sha256 = hashlib.sha256(encoded.encode("utf-8")).hexdigest()
            checkpoint_id = "CHECKPOINT_" + uuid.uuid4().hex
            connection.execute(
                "INSERT INTO answer_checkpoint (checkpoint_id,work_item_id,attempt_id,"
                "checkpoint_schema_version,payload_json,payload_sha256,checkpointed_at) "
                "VALUES (?,?,?,?,?,?,?)",
                (
                    checkpoint_id,
                    work_item_id,
                    attempt_id,
                    payload["checkpoint_schema_version"],
                    encoded,
                    payload_sha256,
                    now,
                ),
            )
            if recovery is not None and not recovering_leased_response:
                recovery.require_current()
                changed = connection.execute(
                    "UPDATE work_item SET status='result_ready',updated_at=? "
                    "WHERE work_item_id=? AND status='failed' AND lease_epoch=? "
                    "AND lease_token IS NULL AND lease_expires_at IS NULL AND uncertain_attempt_id IS NULL",
                    (now, work_item_id, lease.lease_epoch),
                ).rowcount
            else:
                if recovery is not None:
                    recovery.require_current()
                changed = connection.execute(
                    "UPDATE work_item SET status='result_ready',lease_token=NULL,"
                    "lease_expires_at=NULL,uncertain_attempt_id=NULL,updated_at=? "
                    "WHERE work_item_id=? AND status='leased' AND lease_epoch=? AND lease_token=?",
                    (now, work_item_id, lease.lease_epoch, lease.lease_token),
                ).rowcount
            if changed != 1:
                raise LeaseFencedError("quick-scan work lease changed before checkpoint commit")
            append_work_event(
                connection,
                work_item_id,
                "received_answer_checkpointed" if recovered_received else "answer_checkpointed",
                lease.lease_epoch,
                now,
                attempt_id=attempt_id,
                old=item["status"],
                new="result_ready",
            )
            row = connection.execute(
                "SELECT c.*,w.*,a.attempt_id AS bound_attempt_id "
                "FROM answer_checkpoint c JOIN work_item w ON w.work_item_id=c.work_item_id "
                "JOIN attempt a ON a.attempt_id=c.attempt_id WHERE c.work_item_id=?",
                (work_item_id,),
            ).fetchone()
            return read_verified_checkpoint(connection, row)

    def attach_standard_inputs(
        self,
        work_item_id: str,
        *,
        observation_context: dict,
        standard_answer: dict,
    ) -> dict:
        """Supplement an EXISTING checkpoint with its frozen context and body."""
        _safe(work_item_id, "work_item_id")
        if not isinstance(observation_context, dict) or not isinstance(standard_answer, dict):
            raise ValueError("standard inputs must be documents")
        with self.__write_transaction() as connection:
            item = read_work_item(connection, work_item_id)
            row = connection.execute(
                "SELECT c.*,w.*,a.attempt_id AS bound_attempt_id "
                "FROM answer_checkpoint c JOIN work_item w ON w.work_item_id=c.work_item_id "
                "JOIN attempt a ON a.attempt_id=c.attempt_id WHERE c.work_item_id=?",
                (work_item_id,),
            ).fetchone()
            if row is None:
                raise WorkConflictError("standard inputs require an existing answer checkpoint")
            checkpoint = read_verified_checkpoint(connection, row, validate_status=True)
            payload = checkpoint["payload"]
            side_tables = self.__prepare_standard_inputs(
                question_id=item["question_id"],
                normalized_answer=payload["answer"],
                source_urls=list(
                    dict.fromkeys(
                        list(payload["provenance"].get("source_urls") or [])
                        + [
                            r["source_url"]
                            for r in payload["provenance"].get("provided_context_sources", [])
                        ]
                    )
                ),
                observation_context=observation_context,
                standard_answer=standard_answer,
            )
            store_checkpoint_inputs(
                connection,
                work_item_id=work_item_id,
                item=dict(item),
                now=self.__now(),
                bind_context=self.__bind_context,
                **side_tables,
            )
            return {
                "context_sha256": side_tables["context_sha256"],
                "answer_sha256": side_tables["standard_sha256"],
            }

    def freeze_observation_context_before_send(
        self,
        work_item_id: str,
        lease: Lease,
        *,
        context_encoded: str,
        context_sha256: str,
    ) -> dict:
        """Freeze context2 before the first transport attempt; no answer required."""
        with self.__write_transaction() as connection:
            now = self.__now()
            item = read_work_item(connection, work_item_id)
            assert_work_lease(item, lease, now)
            existing = connection.execute(
                "SELECT context_sha256 FROM quick_scan_work_context WHERE work_item_id=?",
                (work_item_id,),
            ).fetchone()
            if (
                existing is None
                and connection.execute(
                    "SELECT 1 FROM attempt WHERE work_item_id=? LIMIT 1",
                    (work_item_id,),
                ).fetchone()
                is not None
            ):
                raise WorkConflictError("subject context must be frozen before any attempt")
            store_checkpoint_inputs(
                connection,
                work_item_id=work_item_id,
                item=dict(item),
                now=now,
                context_encoded=context_encoded,
                context_sha256=context_sha256,
                standard_encoded=None,
                standard_sha256=None,
                bind_context=self.__bind_context,
            )
        return {"context_sha256": context_sha256}


def store_checkpoint_inputs(
    connection: sqlite3.Connection,
    *,
    work_item_id: str,
    item: dict,
    now: float,
    context_encoded: str,
    context_sha256: str,
    standard_encoded: Optional[str],
    standard_sha256: Optional[str],
    bind_context: Callable[..., None],
) -> None:
    """Persist the frozen context and the complete standard answer.

    Both tables are append-only. Binding a DIFFERENT frozen context to a
    task that already has one is a conflict — the second writer never
    silently wins, and neither row can be rewritten or deleted.
    """
    context_document = json.loads(context_encoded)
    bind_context(context_document, work_item=item, question_id=item["question_id"])
    connection.execute(
        "INSERT OR IGNORE INTO quick_scan_observation_context "
        "(context_sha256,context_json,created_at) VALUES (?,?,?)",
        (context_sha256, context_encoded, now),
    )
    stored = connection.execute(
        "SELECT context_sha256 FROM quick_scan_observation_context WHERE context_sha256=?",
        (context_sha256,),
    ).fetchone()
    if stored is None or stored["context_sha256"] != context_sha256:
        raise WorkConflictError("observation context could not be persisted")
    bound = connection.execute(
        "SELECT context_sha256 FROM quick_scan_work_context WHERE work_item_id=?",
        (work_item_id,),
    ).fetchone()
    if bound is None:
        connection.execute(
            "INSERT INTO quick_scan_work_context "
            "(work_item_id,context_sha256,created_at) VALUES (?,?,?)",
            (work_item_id, context_sha256, now),
        )
    elif bound["context_sha256"] != context_sha256:
        raise WorkConflictError("task already bound to a different observation context")
    if standard_encoded is None or standard_sha256 is None:
        return
    answer_row = connection.execute(
        "SELECT answer_sha256 FROM quick_scan_standard_answer WHERE work_item_id=?",
        (work_item_id,),
    ).fetchone()
    if answer_row is None:
        connection.execute(
            "INSERT INTO quick_scan_standard_answer "
            "(work_item_id,answer_sha256,answer_json,created_at) VALUES (?,?,?,?)",
            (work_item_id, standard_sha256, standard_encoded, now),
        )
    elif answer_row["answer_sha256"] != standard_sha256:
        raise WorkConflictError("task already has a different complete standard answer")


def record_frozen_run_refs(
    connection: sqlite3.Connection,
    *,
    work_item_id: str,
    context_encoded: str,
    now: float,
) -> None:
    """Persist the frozen context's run/scan labels against THIS work item.

    Written in the SAME transaction as the answer checkpoint, the row is
    the immutable mapping between the owner's frozen namespace and the
    dispatch run/attempt that actually produced the answer. Later attach
    and seal paths only VERIFY this mapping — they never invent one —
    so a foreign run/scan can never impersonate the real execution.
    """
    context = json.loads(context_encoded)
    pairs = {
        (question["metadata"]["run_id"], question["metadata"]["scan_id"])
        for question in context["questions"].values()
    }
    for run_id, scan_id in sorted(pairs):
        connection.execute(
            "INSERT OR IGNORE INTO work_run_ref (work_item_id,run_id,scan_id,attached_at) "
            "VALUES (?,?,?,?)",
            (work_item_id, _safe(run_id, "run_id"), _safe(scan_id, "scan_id"), now),
        )
