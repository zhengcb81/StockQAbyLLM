"""Immutable attempt evidence owned by the native ledger transaction."""

import hashlib
import json
import sqlite3
from typing import Optional

from src.interfaces.model_resolution import (
    model_resolution_allowed,
    model_resolution_sha256,
    normalize_model_resolution,
)
from src.interfaces.quick_scan_work_values import (
    WorkConflictError,
    canonical_native_events,
    quick_scan_receipt_sha256,
    sanitize_transport_receipt,
    validate_sha256,
    validate_transport_text,
)
from src.interfaces.sqlite_reader import SQLiteReadConnection


def freeze_resolution(
    connection: sqlite3.Connection,
    attempt_id: str,
    requested: str,
    policy: object,
    *,
    budget_only: bool,
    now: float,
) -> None:
    normalized = normalize_model_resolution(policy)
    encoded = json.dumps(normalized, sort_keys=True, separators=(",", ":"), ensure_ascii=True)
    connection.execute(
        "INSERT INTO quick_scan_attempt_resolution "
        "(attempt_id,work_attempt_id,budget_attempt_id,model_requested,policy_json,policy_sha256,prepared_at) "
        "VALUES (?,?,?,?,?,?,?)",
        (
            attempt_id,
            None if budget_only else attempt_id,
            attempt_id if budget_only else None,
            requested,
            encoded,
            model_resolution_sha256(normalized),
            now,
        ),
    )


def _persist_native_events(
    connection: sqlite3.Connection,
    attempt_id: str,
    receipt: object,
    *,
    new_response: bool = False,
) -> None:
    if not isinstance(receipt, dict) or "web_search_calls" not in receipt:
        return  # Historical receipts are never upgraded into invented events.
    canonical = json.dumps(
        canonical_native_events(receipt["web_search_calls"]),
        ensure_ascii=True,
        sort_keys=True,
        separators=(",", ":"),
    )
    previous = connection.execute(
        "SELECT events_json FROM quick_scan_native_search_events WHERE attempt_id=?",
        (attempt_id,),
    ).fetchone()
    if previous is not None:
        if previous["events_json"] != canonical:
            raise WorkConflictError("durable native events are immutable")
        return
    if not new_response:
        raise WorkConflictError(
            "historical response with absent native events cannot be backfilled"
        )
    connection.execute(
        "INSERT INTO quick_scan_native_search_events VALUES (?,?,?,?,?)",
        (
            attempt_id,
            quick_scan_receipt_sha256(receipt),
            receipt["response_sha256"],
            canonical,
            hashlib.sha256(canonical.encode()).hexdigest(),
        ),
    )


def persist_response(
    connection: sqlite3.Connection,
    attempt_id: str,
    receipt: object,
    *,
    receipt_sha256: Optional[str],
    now: float,
) -> None:
    safe = sanitize_transport_receipt(receipt)
    if safe.get("response_sha256") is None:
        return  # No decodable HTTP JSON, not a fabricated response.
    resolution = connection.execute(
        "SELECT * FROM quick_scan_attempt_resolution WHERE attempt_id=?",
        (attempt_id,),
    ).fetchone()
    if resolution is None:
        raise WorkConflictError("durable response requires a frozen dispatch")
    frozen = resolution_record(resolution)
    actual_hash = quick_scan_receipt_sha256(safe)
    if receipt_sha256 is not None and receipt_sha256 != actual_hash:
        raise WorkConflictError("durable response receipt hash mismatch")
    if (
        safe.get("requested_model") != frozen["model_requested"]
        or safe.get("model_resolution_sha256") != frozen["policy_sha256"]
    ):
        raise WorkConflictError("durable response does not match frozen request")
    validate_sha256(safe.get("response_sha256"), "HTTP canonical JSON hash")
    encoded = json.dumps(safe, sort_keys=True, separators=(",", ":"), ensure_ascii=True)
    previous = connection.execute(
        "SELECT * FROM quick_scan_attempt_response WHERE attempt_id=?",
        (attempt_id,),
    ).fetchone()
    if previous is not None:
        if previous["receipt_json"] != encoded:
            raise WorkConflictError("durable model response is immutable")
        _persist_native_events(connection, attempt_id, receipt)
        response_record(connection, previous)
        return
    connection.execute(
        "INSERT INTO quick_scan_attempt_response (attempt_id,receipt_json,receipt_sha256,response_sha256,provider,protocol,model_requested,model_resolved,response_id,provider_attempt_id,recorded_at) VALUES (?,?,?,?,?,?,?,?,?,?,?)",
        (
            attempt_id,
            encoded,
            actual_hash,
            safe["response_sha256"],
            safe.get("provider"),
            safe.get("search_protocol"),
            safe.get("requested_model"),
            safe.get("actual_model"),
            safe.get("response_id"),
            safe.get("attempt_id"),
            now,
        ),
    )
    row = connection.execute(
        "SELECT * FROM quick_scan_attempt_response WHERE attempt_id=?",
        (attempt_id,),
    ).fetchone()
    _persist_native_events(connection, attempt_id, receipt, new_response=True)
    response_record(connection, row)


def resolution_record(row: sqlite3.Row) -> dict:
    policy = normalize_model_resolution(json.loads(row["policy_json"]))
    encoded = json.dumps(policy, sort_keys=True, separators=(",", ":"), ensure_ascii=True)
    if encoded != row["policy_json"] or model_resolution_sha256(policy) != row["policy_sha256"]:
        raise ValueError("frozen model resolution hash mismatch")
    return {**dict(row), "policy": policy}


def response_record(connection: SQLiteReadConnection, row: sqlite3.Row) -> dict:
    receipt = json.loads(row["receipt_json"])
    encoded = json.dumps(
        sanitize_transport_receipt(receipt),
        sort_keys=True,
        separators=(",", ":"),
        ensure_ascii=True,
    )
    resolution = connection.execute(
        "SELECT * FROM quick_scan_attempt_resolution WHERE attempt_id=?",
        (row["attempt_id"],),
    ).fetchone()
    if resolution is None:
        raise ValueError("durable response has no frozen resolution")
    frozen = resolution_record(resolution)
    mapping = {
        "provider": "provider",
        "protocol": "search_protocol",
        "model_requested": "requested_model",
        "model_resolved": "actual_model",
        "response_id": "response_id",
        "provider_attempt_id": "attempt_id",
        "response_sha256": "response_sha256",
    }
    if (
        encoded != row["receipt_json"]
        or quick_scan_receipt_sha256(receipt) != row["receipt_sha256"]
        or any(row[field] != receipt.get(key) for field, key in mapping.items())
        or receipt.get("model_resolution_sha256") != frozen["policy_sha256"]
        or row["model_requested"] != frozen["model_requested"]
        or receipt.get("response_json_basis") not in {"strict_http_json", "parsed_payload"}
    ):
        raise ValueError("durable response provenance mismatch")
    validate_sha256(row["response_sha256"], "HTTP canonical JSON hash")
    validate_transport_text(row["provider_attempt_id"], "provider attempt", maximum=300)
    result = {**dict(row), "receipt": receipt, "model_resolution": frozen["policy"]}
    if connection.execute("PRAGMA user_version").fetchone()[0] >= 12:
        events = connection.execute(
            "SELECT * FROM quick_scan_native_search_events WHERE attempt_id=?",
            (row["attempt_id"],),
        ).fetchone()
        if events is not None:
            canonical = json.dumps(
                canonical_native_events(json.loads(events["events_json"])),
                ensure_ascii=True,
                sort_keys=True,
                separators=(",", ":"),
            )
            if (
                canonical != events["events_json"]
                or hashlib.sha256(canonical.encode()).hexdigest() != events["events_sha256"]
                or events["native_receipt_sha256"] != row["receipt_sha256"]
                or events["response_sha256"] != row["response_sha256"]
            ):
                raise ValueError("durable native event binding mismatch")
            result["native_search_events"] = json.loads(canonical)
    return result


def read_final_checkpoint_response(
    connection: SQLiteReadConnection, attempt: sqlite3.Row, receipt_sha256: str
) -> dict:

    final_attempt = connection.execute(
        "SELECT attempt_id FROM attempt WHERE work_item_id=? ORDER BY ordinal DESC LIMIT 1",
        (attempt["work_item_id"],),
    ).fetchone()
    if final_attempt is None or final_attempt["attempt_id"] != attempt["attempt_id"]:
        raise WorkConflictError("checkpoint requires the final attempt")
    row = connection.execute(
        "SELECT * FROM quick_scan_attempt_response WHERE attempt_id=?",
        (attempt["attempt_id"],),
    ).fetchone()
    if row is None:
        raise WorkConflictError("checkpoint requires the durable response")
    response = response_record(connection, row)
    if response["receipt_sha256"] != receipt_sha256 or not model_resolution_allowed(
        response["provider"],
        response["protocol"],
        attempt["model_requested"],
        response["model_resolved"],
        response["model_resolution"],
    ):
        raise WorkConflictError("checkpoint durable response model binding mismatch")
    return response


def read_attempt_response(connection: SQLiteReadConnection, attempt_id: str) -> dict | None:
    row = connection.execute(
        "SELECT * FROM quick_scan_attempt_response WHERE attempt_id=?",
        (attempt_id,),
    ).fetchone()
    return None if row is None else response_record(connection, row)
