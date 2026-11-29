"""Receipt-bound visible research archives in the original native work ledger."""

import json
import sqlite3

from src.interfaces.quick_scan_work_values import WorkConflictError, validate_sha256
from src.interfaces.research_visible_output import (
    canonical_visible_json,
    normalize_visible_output,
    visible_json_sha256,
)
from src.interfaces.sqlite_reader import SQLiteReadConnection
from src.storage.attempt_repo import read_attempt_response
from src.storage.work_schema_research import (
    VISIBLE_OUTPUT_RECOVERY_SCHEMA_VERSION,
    VISIBLE_OUTPUT_SCHEMA_VERSION,
)


def _source(connection: SQLiteReadConnection, attempt_id: str) -> dict:
    source = read_attempt_response(connection, attempt_id)
    if source is None:
        raise ValueError("research_visible_native_receipt_missing")
    receipt = source["receipt"]
    if (
        not isinstance(receipt.get("search_protocol"), str)
        or receipt.get("actual_model") != source["model_resolved"]
        or not isinstance(receipt.get("http_status_code"), int)
        or not 200 <= receipt["http_status_code"] < 300
    ):
        raise ValueError("research_visible_native_response_invalid")
    validate_sha256(receipt.get("request_payload_sha256"), "research request hash")
    attempt = connection.execute(
        "SELECT phase FROM attempt WHERE attempt_id=?", (attempt_id,)
    ).fetchone()
    budget = connection.execute(
        "SELECT status FROM quick_scan_budget_attempt WHERE budget_attempt_id=?", (attempt_id,)
    ).fetchone()
    terminal = connection.execute(
        "SELECT terminal_outcome FROM quick_scan_budget_terminal WHERE budget_attempt_id=?",
        (attempt_id,),
    ).fetchone()
    if attempt is not None:
        if attempt["phase"] != "response_available":
            raise ValueError("research_visible_native_outcome_unavailable")
    elif budget is None or not (
        budget["status"] == "response_unpriced"
        or (budget["status"] == "settled" and terminal is not None and terminal[0] == "completed")
    ):
        raise ValueError("research_visible_native_outcome_unavailable")
    return source


def persist_visible_output(
    connection: sqlite3.Connection, attempt_id: str, visible_output: object, *, now: float
) -> None:
    """Project one receipt-bound response in its owning write transaction."""
    output = normalize_visible_output(visible_output)
    source = _source(connection, attempt_id)
    receipt = source["receipt"]
    if receipt.get("research_visible_output_sha256") != visible_json_sha256(
        canonical_visible_json(output)
    ):
        raise WorkConflictError("research visible output differs from native receipt digest")
    payload = _public_payload(attempt_id, source, output)
    encoded = canonical_visible_json(payload)
    prior = connection.execute(
        "SELECT * FROM quick_scan_research_visible_output WHERE attempt_id=?", (attempt_id,)
    ).fetchone()
    if prior is not None:
        read_visible_output(connection, attempt_id)
        if prior["payload_json"] != encoded:
            raise WorkConflictError("research visible output differs from original")
        return
    connection.execute(
        "INSERT INTO quick_scan_research_visible_output VALUES (?,?,?,?,?,?,?,?,?,?)",
        (
            attempt_id,
            1,
            source["provider_attempt_id"],
            source["receipt_sha256"],
            receipt["request_payload_sha256"],
            source["response_sha256"],
            source["model_resolved"],
            encoded,
            visible_json_sha256(encoded),
            now,
        ),
    )


def stage_visible_output(
    connection: sqlite3.Connection, attempt_id: str, visible_output: object, *, now: float
) -> None:
    """Durably retain a safe paid answer before a retryable projection attempt."""
    output = normalize_visible_output(visible_output)
    source = _source(connection, attempt_id)
    output_sha256 = visible_json_sha256(canonical_visible_json(output))
    if source["receipt"].get("research_visible_output_sha256") != output_sha256:
        raise WorkConflictError("research output recovery differs from native receipt digest")
    recovery = {
        "schema": "stockqa.research-visible-output-recovery/1.0.0",
        "attempt_id": attempt_id,
        "provider_attempt_id": source["provider_attempt_id"],
        "receipt_sha256": source["receipt_sha256"],
        "response_sha256": source["response_sha256"],
        "visible_output_sha256": output_sha256,
        "visible_output": output,
    }
    encoded = canonical_visible_json(recovery)
    prior = connection.execute(
        "SELECT * FROM quick_scan_research_visible_output_recovery WHERE attempt_id=?",
        (attempt_id,),
    ).fetchone()
    if prior is not None:
        _read_recovery(prior, source)
        if prior["payload_json"] != encoded:
            raise WorkConflictError("research output recovery differs from original")
        return
    connection.execute(
        "INSERT INTO quick_scan_research_visible_output_recovery " "VALUES (?,?,?,?,?,?,?)",
        (
            attempt_id,
            1,
            source["receipt_sha256"],
            source["response_sha256"],
            encoded,
            visible_json_sha256(encoded),
            now,
        ),
    )


def _public_payload(attempt_id: str, source: dict, visible_output: dict) -> dict:
    return {
        "schema": "stockqa.research-visible-output/1.0.0",
        "attempt_id": attempt_id,
        "provider_attempt_id": source["provider_attempt_id"],
        "receipt_sha256": source["receipt_sha256"],
        "request_payload_sha256": source["receipt"]["request_payload_sha256"],
        "response_sha256": source["response_sha256"],
        "actual_model": source["model_resolved"],
        "visible_output": visible_output,
    }


def _read_recovery(row: sqlite3.Row, source: dict) -> dict:
    recovery = json.loads(row["payload_json"])
    if not isinstance(recovery, dict):
        raise ValueError("research_visible_output_recovery_provenance_mismatch")
    visible_output = normalize_visible_output(recovery.get("visible_output"))
    expected = {
        "schema": "stockqa.research-visible-output-recovery/1.0.0",
        "attempt_id": row["attempt_id"],
        "provider_attempt_id": source["provider_attempt_id"],
        "receipt_sha256": source["receipt_sha256"],
        "response_sha256": source["response_sha256"],
        "visible_output_sha256": visible_json_sha256(canonical_visible_json(visible_output)),
        "visible_output": visible_output,
    }
    if (
        recovery != expected
        or row["schema_version"] != 1
        or row["receipt_sha256"] != source["receipt_sha256"]
        or row["response_sha256"] != source["response_sha256"]
        or source["receipt"].get("research_visible_output_sha256")
        != expected["visible_output_sha256"]
        or row["payload_json"] != canonical_visible_json(recovery)
        or row["payload_sha256"] != visible_json_sha256(row["payload_json"])
    ):
        raise ValueError("research_visible_output_recovery_provenance_mismatch")
    return _public_payload(row["attempt_id"], source, visible_output)


def read_visible_output(connection: SQLiteReadConnection, reference: str) -> dict | None:
    """Resolve an immutable recorded output by native or provider attempt ID."""
    if not isinstance(reference, str) or not reference or len(reference) > 300:
        raise ValueError("research_visible_reference_invalid")
    version = connection.execute("PRAGMA user_version").fetchone()[0]
    if version < VISIBLE_OUTPUT_SCHEMA_VERSION:
        return None
    rows = connection.execute(
        "SELECT * FROM quick_scan_research_visible_output WHERE attempt_id=? OR provider_attempt_id=?",
        (reference, reference),
    ).fetchall()
    recovery_rows: list[sqlite3.Row] = []
    if version >= VISIBLE_OUTPUT_RECOVERY_SCHEMA_VERSION:
        recovery_rows = connection.execute(
            "SELECT recovery.* FROM quick_scan_research_visible_output_recovery recovery "
            "JOIN quick_scan_attempt_response source USING(attempt_id) "
            "WHERE recovery.attempt_id=? OR source.provider_attempt_id=?",
            (reference, reference),
        ).fetchall()
    # Resolve uniqueness across both projections. The same attempt may have a
    # canonical projection and its recovery journal; distinct attempts sharing
    # a provider ID remain ambiguous regardless of which projection survived.
    by_attempt: dict[str, dict[str, sqlite3.Row]] = {}
    for row in rows:
        by_attempt.setdefault(row["attempt_id"], {})["output"] = row
    for row in recovery_rows:
        by_attempt.setdefault(row["attempt_id"], {})["recovery"] = row
    if not by_attempt:
        return None
    if len(by_attempt) != 1:
        raise ValueError("research_visible_reference_ambiguous")
    attempt_id, projections = next(iter(by_attempt.items()))
    source = _source(connection, attempt_id)
    saved = projections.get("output")
    recovery = projections.get("recovery")
    if saved is None:
        return _read_recovery(projections["recovery"], source)
    visible = _read_projected_output(saved, source)
    if recovery is not None and visible != _read_recovery(recovery, source):
        raise ValueError("research_visible_projection_recovery_mismatch")
    return visible


def _read_projected_output(row: sqlite3.Row, source: dict) -> dict:
    payload = json.loads(row["payload_json"])
    if not isinstance(payload, dict):
        raise ValueError("research_visible_output_provenance_mismatch")
    expected = _public_payload(
        row["attempt_id"], source, normalize_visible_output(payload.get("visible_output"))
    )
    if (
        payload != expected
        or source["receipt"].get("research_visible_output_sha256")
        != visible_json_sha256(canonical_visible_json(expected["visible_output"]))
        or row["schema_version"] != 1
        or row["payload_json"] != canonical_visible_json(payload)
        or row["payload_sha256"] != visible_json_sha256(row["payload_json"])
        or any(
            row[k] != expected[k]
            for k in (
                "provider_attempt_id",
                "receipt_sha256",
                "request_payload_sha256",
                "response_sha256",
                "actual_model",
            )
        )
    ):
        raise ValueError("research_visible_output_provenance_mismatch")
    return payload
