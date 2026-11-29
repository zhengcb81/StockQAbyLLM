"""Original ledger checkpoint rows and evidence joins owned by storage."""

from __future__ import annotations

import hashlib
import json
import sqlite3
from typing import Protocol, cast

from src.core.models import (
    QUICK_SCAN_ANSWER_DESCRIPTION_MAX_CHARS,
    REUSABLE_ANSWER_STATUSES,
)
from src.interfaces.quick_scan_work_values import (
    WorkConflictError,
)
from src.interfaces.quick_scan_work_values import (
    canonical_source_urls as _canonical_source_urls,
)
from src.interfaces.quick_scan_work_values import validate_sha256 as _sha256
from src.interfaces.quick_scan_work_values import validate_timestamp as _timestamp
from src.interfaces.quick_scan_work_values import validate_transport_text as _safe_text
from src.interfaces.sqlite_reader import SQLiteReadConnection
from src.storage.attempt_repo import (
    read_attempt_response,
    read_final_checkpoint_response,
)
from src.utils.quick_scan_external_journal import read_use


class ProvidedSourceReader(Protocol):
    def __call__(
        self, connection: SQLiteReadConnection, *, work_item_id: str, attempt_id: str, receipt: dict
    ) -> list[dict]: ...


class ResearchCheckpointValidator(Protocol):
    def __call__(
        self,
        connection: SQLiteReadConnection,
        row: sqlite3.Row,
        payload: dict,
        *,
        validate_status: bool,
    ) -> dict: ...


def read_external_checkpoint_projection(
    connection: SQLiteReadConnection,
    attempt_id: str,
    supplied: dict | None,
    *,
    original_receipt: dict | None = None,
) -> dict | None:
    """Read owner proof, never accept a caller's self-signed replacement."""
    row = None
    if connection.execute("PRAGMA user_version").fetchone()[0] >= 10:
        row = connection.execute(
            "SELECT * FROM quick_scan_external_use_intent WHERE attempt_id=?",
            (attempt_id,),
        ).fetchone()
    if row is None:
        if supplied is not None:
            raise WorkConflictError("external proof has no actual context-use intent")
        return None
    use = read_use(connection, row)
    proof = use["proof"]
    if (
        proof is None
        or proof.get("schema") != "stockqa.external_context_use/1.1.0"
        or supplied != proof
    ):
        raise WorkConflictError("checkpoint requires the actual external context-use proof")
    if original_receipt is None:
        original = read_attempt_response(connection, attempt_id)
        if original is None:
            raise WorkConflictError("external proof has no durable response")
        original_receipt = original["receipt"]
    urls = _canonical_source_urls(
        list(original_receipt.get("source_urls") or []) + proof["source_urls"]
    )
    return {
        "proof": proof,
        "source_urls": urls,
        "search_receipt_id": proof["use_id"],
    }


def read_native_checkpoint(
    connection: SQLiteReadConnection,
    row: sqlite3.Row,
    *,
    read_provided_sources: ProvidedSourceReader,
    validate_research: ResearchCheckpointValidator,
    validate_status: bool = True,
) -> dict:
    payload = _checkpoint_payload(row)
    if row["checkpoint_schema_version"] == 3:
        return validate_research(connection, row, payload, validate_status=validate_status)
    return _compact_checkpoint(
        connection,
        row,
        payload,
        read_provided_sources=read_provided_sources,
        validate_status=validate_status,
    )


def read_compact_checkpoint(
    connection: SQLiteReadConnection,
    row: sqlite3.Row,
    *,
    read_provided_sources: ProvidedSourceReader,
) -> dict:
    """Verify the original v1/v2 checkpoint, whose result is compact only."""
    return _compact_checkpoint(
        connection,
        row,
        _checkpoint_payload(row),
        read_provided_sources=read_provided_sources,
        validate_status=True,
    )


def _checkpoint_payload(row: sqlite3.Row) -> dict:
    try:
        payload = json.loads(row["payload_json"])
    except (TypeError, json.JSONDecodeError) as source_error:
        raise ValueError("answer checkpoint payload is invalid") from source_error
    expected_hash = hashlib.sha256(
        json.dumps(payload, sort_keys=True, separators=(",", ":"), ensure_ascii=True).encode(
            "utf-8"
        )
    ).hexdigest()
    if expected_hash != row["payload_sha256"]:
        raise ValueError("answer checkpoint hash mismatch")
    return cast(dict, payload)


def _compact_checkpoint(
    connection: SQLiteReadConnection,
    row: sqlite3.Row,
    payload: dict,
    *,
    read_provided_sources: ProvidedSourceReader,
    validate_status: bool,
) -> dict:
    if (
        not isinstance(payload, dict)
        or payload.get("checkpoint_schema") != "quick-scan-answer"
        or type(payload.get("checkpoint_schema_version")) is not int
        or payload.get("checkpoint_schema_version") not in {1, 2}
        or row["checkpoint_schema_version"] != payload.get("checkpoint_schema_version")
        or payload.get("checkpointed_at") != row["checkpointed_at"]
        or payload.get("attempt_id") != row["attempt_id"]
        or payload.get("work_item_id") != row["work_item_id"]
    ):
        raise ValueError("answer checkpoint binding mismatch")
    item = connection.execute(
        "SELECT * FROM work_item WHERE work_item_id=?", (row["work_item_id"],)
    ).fetchone()
    attempt = connection.execute(
        "SELECT * FROM attempt WHERE attempt_id=? AND work_item_id=?",
        (row["attempt_id"], row["work_item_id"]),
    ).fetchone()
    if item is None or attempt is None:
        raise ValueError("answer checkpoint references missing work")
    expected_work = {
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
    if payload.get("work") != expected_work or item["identity_state"] != "verified":
        raise ValueError("answer checkpoint identity/question binding mismatch")
    answer = payload.get("answer")
    answer_status = answer.get("status") if isinstance(answer, dict) else None
    if (
        not isinstance(answer, dict)
        or set(answer) != {"entity_id", "question_id", "status", "score", "description"}
        or answer.get("entity_id") != item["entity_id"]
        or answer.get("question_id") != item["question_id"]
        or not isinstance(answer.get("description"), str)
        or not answer["description"].strip()
        or len(answer["description"]) > QUICK_SCAN_ANSWER_DESCRIPTION_MAX_CHARS
        or not isinstance(answer_status, str)
        or answer_status not in REUSABLE_ANSWER_STATUSES
        or (
            answer_status == "scored"
            and (type(answer.get("score")) is not int or not 1 <= answer["score"] <= 10)
        )
        or (answer_status != "scored" and answer.get("score") is not None)
    ):
        raise ValueError("answer checkpoint answer contract mismatch")
    provenance = payload.get("provenance")
    actual_provider = provenance.get("actual_provider") if isinstance(provenance, dict) else None
    if (
        not isinstance(provenance, dict)
        or provenance.get("route_id") != attempt["route_id"]
        or provenance.get("route_provider") != attempt["provider"]
        or provenance.get("model_requested") != attempt["model_requested"]
        or provenance.get("work_prompt_sha256") != attempt["prompt_sha256"]
        or provenance.get("receipt_sha256") != attempt["receipt_sha256"]
        or provenance.get("attempt_lease_epoch") != attempt["lease_epoch"]
        or not isinstance(actual_provider, str)
        or (
            actual_provider not in {"openai", "minimax", "mimo"}
            and not (actual_provider == "deepseek" and payload["checkpoint_schema_version"] == 2)
        )
        or provenance.get("search_status") != "executed"
        or provenance.get("response_status") != "completed"
        or provenance.get("http_status_code") != attempt["http_status_code"]
        or attempt["phase"] != "response_available"
        or attempt["http_status_code"] is None
        or not 200 <= attempt["http_status_code"] < 300
    ):
        raise ValueError("answer checkpoint attempt binding mismatch")
    if provenance.get("model_resolution_binding") == "durable-response-v1":
        response = read_final_checkpoint_response(connection, attempt, provenance["receipt_sha256"])
        original = response["receipt"]
        expected = {
            "actual_provider": original.get("provider"),
            "actual_model": original.get("actual_model"),
            "request_id": original.get("request_id"),
            "response_id": original.get("response_id"),
            "provider_attempt_id": original.get("attempt_id"),
            "provider_prompt_sha256": original.get("prompt_sha256"),
            "search_receipt_id": original.get("search_receipt_id"),
            "search_status": original.get("search_status"),
            "response_status": original.get("response_status"),
            "http_status_code": original.get("http_status_code"),
            "source_urls": original.get("source_urls"),
            "response_completed_at": original.get("completed_at"),
        }
        if payload["checkpoint_schema_version"] == 2:
            projection = read_external_checkpoint_projection(
                connection,
                attempt["attempt_id"],
                provenance.get("external_context_use"),
            )
            if (
                projection is None
                or provenance.get("search_binding") != "external-context-use-v1_1"
            ):
                raise ValueError("external checkpoint has no actual owner proof")
            expected.update(
                search_status="executed",
                search_receipt_id=projection["search_receipt_id"],
                source_urls=projection["source_urls"],
                native_search_status=original.get("search_status"),
                native_search_receipt_id=original.get("search_receipt_id"),
                native_source_urls=original.get("source_urls"),
            )
        else:
            read_external_checkpoint_projection(connection, attempt["attempt_id"], None)
        if (
            provenance.get("actual_model") != response["model_resolved"]
            or provenance.get("response_sha256") != response["response_sha256"]
            or provenance.get("response_id") != response["response_id"]
            or provenance.get("provider_attempt_id") != response["provider_attempt_id"]
            or any(provenance.get(key) != value for key, value in expected.items())
        ):
            raise ValueError("answer checkpoint durable response binding mismatch")
    else:
        frozen = None
        if connection.execute("PRAGMA user_version").fetchone()[0] >= 8:
            frozen = connection.execute(
                "SELECT 1 FROM quick_scan_attempt_resolution WHERE attempt_id=?",
                (attempt["attempt_id"],),
            ).fetchone()
        if (
            payload["checkpoint_schema_version"] != 1
            or frozen is not None
            or provenance.get("model_resolution_binding") is not None
            or provenance.get("actual_model") != attempt["model_requested"]
        ):
            raise ValueError("historical checkpoint exact model binding mismatch")
    provided = (
        read_provided_sources(
            connection,
            work_item_id=row["work_item_id"],
            attempt_id=row["attempt_id"],
            receipt=response["receipt"],
        )
        if provenance.get("model_resolution_binding") == "durable-response-v1"
        else []
    )
    if provenance.get("provided_context_sources", []) != provided:
        raise ValueError("checkpoint provided-context summary differs from original sent context")
    try:
        _sha256(provenance.get("receipt_sha256"), "checkpoint receipt hash")
        _sha256(provenance.get("provider_prompt_sha256"), "provider prompt hash")
        _safe_text(
            provenance.get("provider_attempt_id"),
            "provider attempt id",
            maximum=300,
        )
        _timestamp(provenance.get("response_completed_at"), "response completion timestamp")
        _canonical_source_urls(provenance.get("source_urls"))
    except ValueError as error:
        raise ValueError("answer checkpoint provenance is invalid") from error
    if validate_status and item["status"] not in {"result_ready", "delivered"}:
        raise ValueError("answer checkpoint work status mismatch")
    return {
        "checkpoint_id": row["checkpoint_id"],
        "work_item_id": row["work_item_id"],
        "attempt_id": row["attempt_id"],
        "checkpoint_schema_version": row["checkpoint_schema_version"],
        "payload_sha256": row["payload_sha256"],
        "checkpointed_at": row["checkpointed_at"],
        "payload": payload,
    }
