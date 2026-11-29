"""Verify the original C06 observation in its native SQLite snapshot."""

import json

from src.interfaces.quick_scan_work_values import (
    WorkConflictError,
    send_intent_iso,
    unmapped_run_scan_pairs,
)
from src.interfaces.sqlite_reader import SQLiteReadConnection
from src.storage.attempt_repo import read_final_checkpoint_response
from src.utils.quick_scan_observation_context import (
    bind_context_to_work_item,
    build_observation,
    frozen_question_contract,
)
from src.utils.quick_scan_result_outbox import canonical_sha256
from src.utils.quick_scan_subject_journal import receipt_record

#: The exact field set of the historical COMPACT v1 observation. A package
#: whose observation carries anything else claims to be a complete C06
#: Observation and must be rebuilt byte-for-byte from the durable side tables.
_COMPACT_OBSERVATION_FIELDS = frozenset(
    {
        "observation_id",
        "entity_id",
        "question_id",
        "scope",
        "security_id",
        "segment_id",
        "answer",
        "execution",
    }
)


def read_subject_dispatch_receipt(connection: SQLiteReadConnection, attempt_id: str) -> dict | None:
    row = connection.execute(
        "SELECT * FROM quick_scan_subject_send_receipt WHERE attempt_id=?",
        (attempt_id,),
    ).fetchone()
    return None if row is None else receipt_record(connection, row)


def read_observation_context(connection: SQLiteReadConnection, work_item_id: str) -> dict | None:
    """Read the original frozen context for the selected work item."""
    row = connection.execute(
        "SELECT c.context_json,c.context_sha256 FROM quick_scan_work_context w "
        "JOIN quick_scan_observation_context c USING (context_sha256) "
        "WHERE w.work_item_id=?",
        (work_item_id,),
    ).fetchone()
    if row is None:
        return None
    return {"context": json.loads(row["context_json"]), "context_sha256": row["context_sha256"]}


def assert_complete_observation_binding(
    connection: SQLiteReadConnection,
    *,
    work_item_id: str,
    item: dict,
    checkpoint: dict,
    package: dict,
) -> None:
    """Rebuild from the exact original context, answer, runs and attempt.

    This check is used before sealing and during read-only inspection.
    Both callers supply the transaction which selected the original rows.
    """
    observation = package["items"][0]["observation"]
    compact = set(observation) == _COMPACT_OBSERVATION_FIELDS
    if compact and (
        observation["answer"]["response_kind"] != "score" or observation["answer"].get("items")
    ):
        raise WorkConflictError("fact delivery requires the complete original")
    frozen_context = read_observation_context(connection, work_item_id)
    answer_row = connection.execute(
        "SELECT answer_json FROM quick_scan_standard_answer WHERE work_item_id=?",
        (work_item_id,),
    ).fetchone()
    context_document = frozen_context["context"] if frozen_context is not None else None
    standard_answer = json.loads(answer_row["answer_json"]) if answer_row else None
    if compact:
        question_context = (
            context_document["questions"].get(item["question_id"], {}) if context_document else {}
        )
        if (
            frozen_question_contract(question_context).get("response_kind") == "fact"
            or (standard_answer or {}).get("response_kind") == "fact"
        ):
            raise WorkConflictError("fact delivery requires the complete original")
        return
    if context_document is None or standard_answer is None:
        # QR4B: a new complete write without durable complete inputs is
        # refused outright — it can never be re-derived or verified.
        raise WorkConflictError(
            "complete observation write requires the durable context and standard answer"
        )
    refs = {
        (row["run_id"], row["scan_id"])
        for row in connection.execute(
            "SELECT run_id,scan_id FROM work_run_ref WHERE work_item_id=?",
            (work_item_id,),
        )
    }
    if unmapped_run_scan_pairs(context_document, refs):
        # QR2B: prepare/supersede share the seal-time run/scan gate.
        raise WorkConflictError(
            "complete observation run/scan is not mapped to this work's attempts"
        )
    attempt_row = connection.execute(
        "SELECT send_intent_at FROM attempt WHERE attempt_id=? AND work_item_id=?",
        (checkpoint["attempt_id"], work_item_id),
    ).fetchone()
    started_at = (
        send_intent_iso(
            attempt_row["send_intent_at"],
            preserve_precision=context_document["schema"]
            == "stockqa.quick_scan_observation_context/2.0.0",
        )
        if attempt_row is not None
        else None
    )
    if started_at is None:
        raise WorkConflictError("complete observation requires the original successful attempt")
    bound = bind_context_to_work_item(
        context_document,
        work_item=item,
        question_id=item["question_id"],
    )
    response = None
    if bound["metadata"]["schema_version"] == "1.2.0":
        # Same transaction, actual owner record; an adapter-supplied hash is not proof.
        actual_attempt = connection.execute(
            "SELECT * FROM attempt WHERE attempt_id=? AND work_item_id=?",
            (checkpoint["attempt_id"], work_item_id),
        ).fetchone()
        if actual_attempt is None:
            raise WorkConflictError("complete vendor observation has no actual attempt")
        response = read_final_checkpoint_response(
            connection,
            actual_attempt,
            checkpoint["payload"]["provenance"]["receipt_sha256"],
        )
    expected = build_observation(
        checkpoint["payload"],
        context=bound,
        standard_answer=standard_answer,
        started_at=started_at,
        durable_response=response,
        answer_source_urls=list(
            dict.fromkeys(
                list(checkpoint["payload"]["provenance"].get("source_urls") or [])
                + [
                    r["source_url"]
                    for r in checkpoint["payload"]["provenance"].get("provided_context_sources", [])
                ]
            )
        ),
    )
    if canonical_sha256(expected) != canonical_sha256(observation):
        raise WorkConflictError(
            "complete observation differs from the durable body/context/original attempt"
        )
