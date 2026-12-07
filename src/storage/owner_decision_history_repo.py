"""One native read of a recorded decision and any strictly older owner proof.

Binding and physical row repositories call back only through this existing transaction.
The generation fence is checked before reading each predecessor; no permission is issued.
"""

import logging
import sqlite3
from contextlib import closing
from pathlib import Path
from typing import NoReturn, cast

from src.interfaces.owner_work_decision_values import format_decision_time as _utc
from src.interfaces.owner_work_decision_values import validate_comparison_target
from src.interfaces.quick_scan_work_values import WorkConflictError
from src.interfaces.sqlite_reader import SQLiteReadConnection
from src.storage.attempt_repo import read_attempt_response
from src.storage.checkpoint_repo import read_compact_checkpoint
from src.storage.delivery_outbox_repo import (
    DeliveryBlockProof,
    read_delivery_block_proof,
    read_delivery_record,
    read_delivery_row,
)
from src.storage.owner_physical_response_repo import (
    derive_original_physical_receipt as read_physical,
)
from src.storage.owner_refresh_binding_repo import (
    read_owner_binding,
    verify_native_control,
)
from src.storage.provided_context_repo import read_provided_sources as read_provided
from src.storage.sqlite_engine import open_owned_read_snapshot
from src.storage.work_item_repo import read_work_item
from src.utils.logger import get_logger, log_caught_failure
from src.utils.quick_scan_result_outbox import (
    canonical_bytes,
    canonical_sha256,
    strict_json_loads,
)


def read_original_binding(connection: SQLiteReadConnection, work_item_id: str) -> dict | None:
    return read_owner_binding(
        connection, work_item_id, read_original_decision=read_native_owner_work_decision
    )


def verify_original_native_control(connection, item, binding, *, now=None, require_ready=False):
    return verify_native_control(
        connection,
        item,
        binding,
        read_original_decision=read_native_owner_work_decision,
        now=now,
        require_ready=require_ready,
    )


def derive_original_physical_receipt(connection: SQLiteReadConnection, item, attempt):
    return read_physical(connection, item, attempt, read_original_binding=read_original_binding)


def read_provided_sources(connection: SQLiteReadConnection, *, work_item_id, attempt_id, receipt):
    return read_provided(
        connection,
        work_item_id=work_item_id,
        attempt_id=attempt_id,
        receipt=receipt,
        read_original_binding=read_original_binding,
    )


def read_verified_provided_sources(
    path: Path, *, work_item_id: str, attempt_id: str, original_receipt: dict
) -> list[dict]:
    """Read provided sources bound to the original, already recorded attempt."""
    with closing(open_owned_read_snapshot(path)) as connection:
        original = read_attempt_response(connection, attempt_id)
        if original is None or original["receipt"] != original_receipt:
            raise WorkConflictError("provided_context_original_receipt_mismatch")
        sources: list[dict] = read_provided_sources(
            connection,
            work_item_id=work_item_id,
            attempt_id=attempt_id,
            receipt=original["receipt"],
        )
        return sources


def read_unusable_checkpoint_proof(
    con: SQLiteReadConnection, item, attempt, *, historical: dict | None = None
):
    """Pure exact proof of a paid checkpoint that never formed a deliverable.

    Only metadata/hashes enter authority. No old artifact is modified or promoted.
    """

    def reject() -> NoReturn:
        raise WorkConflictError("owner_work_unusable_checkpoint_required")

    statuses = {"result_ready"} if historical is None else {"result_ready", "delivered"}
    if item["status"] not in statuses or attempt["phase"] != "response_available":
        reject()
    row = con.execute(
        "SELECT * FROM answer_checkpoint WHERE work_item_id=?", (item["work_item_id"],)
    ).fetchone()
    if row is None or row["attempt_id"] != attempt["attempt_id"]:
        reject()
    if (
        historical is None
        and con.execute(
            "SELECT 1 FROM quick_scan_standard_answer WHERE work_item_id=?", (item["work_item_id"],)
        ).fetchone()
        is not None
    ):
        reject()
    previous = (
        None
        if historical is None
        else DeliveryBlockProof(historical["outbox_sha256"], historical["outbox_events_sha256"])
    )
    block_code = "c06_standard_answer_unavailable"
    outbox = read_delivery_block_proof(con, item["work_item_id"], block_code, historical=previous)
    if outbox is None:
        reject()
    record = con.execute(
        "SELECT c.*,w.*,a.attempt_id AS bound_attempt_id FROM answer_checkpoint c JOIN work_item w USING(work_item_id) JOIN attempt a ON a.attempt_id=c.attempt_id WHERE c.work_item_id=?",
        (item["work_item_id"],),
    ).fetchone()
    # A published v3 research checkpoint requires a durable standard answer.
    # This recovery proof is for the opposite case: a native compact answer
    # that reached its original blocked outbox without a standard body.
    checkpoint = read_compact_checkpoint(con, record, read_provided_sources=read_provided_sources)
    context_row = con.execute(
        "SELECT c.context_json,c.context_sha256 FROM quick_scan_work_context w JOIN quick_scan_observation_context c USING(context_sha256) WHERE w.work_item_id=?",
        (item["work_item_id"],),
    ).fetchone()
    context = (
        None
        if context_row is None
        else {
            "context": strict_json_loads(context_row["context_json"]),
            "context_sha256": context_row["context_sha256"],
        }
    )
    if (
        checkpoint is None
        or checkpoint["attempt_id"] != attempt["attempt_id"]
        or checkpoint["payload_sha256"] != row["payload_sha256"]
        or context is None
        or canonical_sha256(context["context"]) != context["context_sha256"]
    ):
        reject()
    return dict(
        protocol="stockqa.unusable_checkpoint_proof/1.0.0",
        checkpoint_sha256=row["payload_sha256"],
        context_sha256=context["context_sha256"],
        outbox_sha256=outbox.outbox_sha256,
        outbox_events_sha256=outbox.outbox_events_sha256,
        block_code=block_code,
        standard_answer_absent=True,
    )


def read_native_owner_work_decision(con: SQLiteReadConnection, row: sqlite3.Row) -> dict:
    """Verify the original recorded decision and its native evidence in one snapshot."""
    document = strict_json_loads(row["document_json"])
    protocol = document.get("protocol")
    target = document.get("grant", {}).get("comparison_target")
    if protocol == "stockqa.owner_work_decision/1.2.0":
        if document["request"].get(
            "purpose"
        ) != "retry_unusable_checkpoint" or "comparison_target" in document.get("grant", {}):
            raise WorkConflictError("owner_work_document_version_mismatch")
    elif document["request"].get("purpose") == "retry_unusable_checkpoint":
        raise WorkConflictError("owner_work_document_version_mismatch")
    elif protocol == "stockqa.owner_work_decision/1.1.0":
        validate_comparison_target(target, document["request"])
    elif protocol != "stockqa.owner_work_decision/1.0.0" or "comparison_target" in document.get(
        "grant", {}
    ):
        raise WorkConflictError("owner_work_document_version_mismatch")
    if (
        canonical_bytes(document).decode() != row["document_json"]
        or canonical_sha256(document) != row["document_sha256"]
        or document["decision_id"] != row["decision_id"]
        or document["request"]["kind"] != row["kind"]
        or document["request"]["work_item_id"] != row["work_item_id"]
        or document["request"]["idempotency_key"] != row["idempotency_key"]
        or document["request"]["attempt_id"] != row["attempt_id"]
        or document["decided_at"] != _utc(row["decided_at"])
        or document["grant"]["request_sha256"] != canonical_sha256(document["request"])
        or document["decision_id"]
        != "owd1_" + canonical_sha256({k: v for k, v in document.items() if k != "decision_id"})
    ):
        raise WorkConflictError("owner_work_durable_decision_mismatch")
    item = read_work_item(con, row["work_item_id"])
    attempt = con.execute(
        "SELECT * FROM attempt WHERE attempt_id=?", (row["attempt_id"],)
    ).fetchone()
    if (
        attempt is None
        or derive_original_physical_receipt(con, item, attempt) != document["request"]["physical"]
    ):
        raise WorkConflictError("owner_work_original_proof_changed")
    if document["request"].get("purpose") == "retry_unusable_checkpoint":
        original = document["request"]["unusable_checkpoint"]
        if read_unusable_checkpoint_proof(con, item, attempt, historical=original) != original:
            raise WorkConflictError("owner_work_original_checkpoint_changed")
    return cast(dict, document)


def read_existing_owner_resolution(con: SQLiteReadConnection, work_id, key, request):
    row = con.execute(
        "SELECT * FROM quick_scan_owner_work_decision WHERE work_item_id=? AND idempotency_key=?",
        (work_id, key),
    ).fetchone()
    if row is None:
        return None
    old = read_native_owner_work_decision(con, row)
    if old["request"] != request:
        raise WorkConflictError("owner_work_idempotency_conflict")
    return old


def read_owner_retry_projection(
    con: SQLiteReadConnection, work_item_id: str, *, decision_id: str | None = None
) -> dict | None:
    row = con.execute(
        "SELECT * FROM quick_scan_owner_work_decision "
        "WHERE work_item_id=? AND kind='retry_decision' AND (? IS NULL OR decision_id=?) "
        "ORDER BY decided_at DESC,rowid DESC LIMIT 1",
        (work_item_id, decision_id, decision_id),
    ).fetchone()
    return None if row is None else read_native_owner_work_decision(con, row)


def validate_decision_records(connection: SQLiteReadConnection) -> None:
    for row in connection.execute("SELECT * FROM quick_scan_owner_work_decision"):
        read_native_owner_work_decision(connection, row)


# These published v1 call shapes remain usable by existing installed peers.
def checkpoint_successor(
    connection: SQLiteReadConnection, source, *, before_generation: int | None = None
) -> dict | None:
    """Follow only an exact native checkpoint-retry and failed-answer-retry chain.

    Each hop verifies the original immutable decision and target binding. A
    failed target is not delivery; exact package/consumer ACK remains separate.
    The write guard may stop before its incoming not-yet-bound generation.
    """
    if source["status"] != "result_ready":
        return None
    target = _native_retry_successor(connection, source, "retry_unusable_checkpoint")
    if target is None or (
        before_generation is not None and target["generation"] >= before_generation
    ):
        return None
    while target["status"] == "failed":
        successor = _native_retry_successor(connection, target, "retry_unusable_answer")
        if successor is None or (
            before_generation is not None and successor["generation"] >= before_generation
        ):
            break
        target = successor
    return target


def projected_checkpoint_successor(connection: SQLiteReadConnection, source) -> dict | None:
    """Keep the original result visible when its successor proof cannot be read."""
    try:
        return checkpoint_successor(connection, source)
    except (ValueError, TypeError, KeyError) as error:
        log_caught_failure(
            get_logger(__name__),
            error,
            logging.WARNING,
            "original checkpoint successor binding is invalid",
        )
        return None


def _native_retry_successor(connection: SQLiteReadConnection, source, purpose: str) -> dict | None:
    """Read the exact native successor of an immutable unusable checkpoint.

    Shared by read projection and write/send guards. This does not claim a
    delivery or grant authority; the caller must separately require exact ACK.
    """
    if connection.execute("PRAGMA user_version").fetchone()[0] < 19:
        return None
    target = connection.execute(
        "SELECT * FROM work_item WHERE entity_id=? AND question_id=? AND scope=? AND scope_id=? AND generation=?",
        (
            source["entity_id"],
            source["question_id"],
            source["scope"],
            source["scope_id"],
            source["generation"] + 1,
        ),
    ).fetchone()
    if target is None:
        return None
    # read() authenticates the exact decision id, canonical hash, confirmation
    # and scope in the target's immutable binding. Later retry decisions for the
    # same source do not inherit that binding or supersede this historical hop.
    original = read_original_binding(connection, target["work_item_id"])
    if original is None:
        return None
    control = original["binding"].get("owner_control")
    if (
        not isinstance(control, dict)
        or control["source_work_item_id"] != source["work_item_id"]
        or control["source_generation"] != source["generation"]
        or control["target_generation"] != target["generation"]
        or control["purpose"] != purpose
    ):
        return None
    return dict(target)


def delivered_checkpoint_successor(connection: sqlite3.Connection, source) -> dict | None:
    """A status label alone cannot retire the old source's unresolved guard."""
    target = checkpoint_successor(connection, source)
    if target is None or target["status"] != "delivered":
        return None
    row = read_delivery_row(connection, target["work_item_id"])
    if row is None:
        return None
    delivery = read_delivery_record(row, connection=connection)
    if (
        delivery["state"] != "delivered"
        or delivery["ack"] is None
        or delivery["consumer_binding"] is None
        or delivery["package"] is None
    ):
        return None
    return target


def validate_refresh_records(connection: SQLiteReadConnection) -> None:
    for row in connection.execute("SELECT work_item_id FROM quick_scan_owner_refresh_binding"):
        read_original_binding(connection, row["work_item_id"])
