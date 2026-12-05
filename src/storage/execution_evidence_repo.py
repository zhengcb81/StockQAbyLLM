"""Rebuild immutable execution evidence against one native read transaction."""

from __future__ import annotations

from contextlib import AbstractContextManager, contextmanager
from pathlib import Path
from typing import Iterator

from src.interfaces.execution_evidence import (
    DurableExecution,
    ExecutionEvidenceSnapshot,
)
from src.interfaces.sqlite_reader import SQLiteReadConnection
from src.storage.attempt_repo import read_attempt_response
from src.storage.c06_observation_repo import (
    assert_complete_observation_binding,
    read_observation_context,
    read_subject_dispatch_receipt,
)
from src.storage.delivery_outbox_repo import read_result_delivery
from src.storage.sqlite_engine import ReadOnlySQLiteEngine
from src.storage.work_checkpoint_query import read_answer_checkpoint
from src.storage.work_item_repo import read_work_item
from src.storage.work_record_audit import verify_work_ledger_records
from src.storage.work_schema_base import SCHEMA_VERSION
from src.storage.work_schema_program import validate_read_only_layout


class SQLiteExecutionEvidenceSource:
    """Open an existing ledger with the storage owner's query-only capability."""

    def __init__(self, path: Path) -> None:
        self.__engine = ReadOnlySQLiteEngine(path, validate_read_only_layout)

    @property
    def ledger_ref(self) -> str:
        return str(self.__engine.path)

    def snapshot(self) -> AbstractContextManager[ExecutionEvidenceSnapshot]:
        return execution_snapshot(self.__engine)


@contextmanager
def execution_snapshot(engine: ReadOnlySQLiteEngine) -> Iterator[SQLiteExecutionEvidenceSnapshot]:
    """Inspect one physical snapshot with O(1) layout check; row integrity is verified per target."""
    with engine.snapshot() as connection:
        if connection.execute("PRAGMA user_version").fetchone()[0] != SCHEMA_VERSION:
            raise ValueError("execution_inspection_schema_unavailable")
        verify_work_ledger_records(connection, schema_version=SCHEMA_VERSION, audit_records=False)
        yield SQLiteExecutionEvidenceSnapshot(connection)


class SQLiteExecutionEvidenceSnapshot:
    def __init__(self, connection: SQLiteReadConnection) -> None:
        self.__connection = connection

    def read(self, work_item_id: str) -> DurableExecution:
        connection = self.__connection
        item = dict(read_work_item(connection, work_item_id))
        checkpoint = read_answer_checkpoint(connection, work_item_id)
        delivery = read_result_delivery(connection, work_item_id)
        if (
            item["status"] not in {"result_ready", "delivered"}
            or checkpoint is None
            or delivery is None
            or delivery["package"] is None
            or delivery["state"] == "blocked"
        ):
            raise ValueError("execution_inspection_original_unavailable")

        original = delivery["package"]["items"][0]["observation"]
        context = read_observation_context(connection, work_item_id)
        if (
            original.get("schema_version") not in {"1.1.0", "1.2.0"}
            or context is None
            or context["context"].get("schema") != "stockqa.quick_scan_observation_context/2.0.0"
            or checkpoint["payload"]["provenance"].get("model_resolution_binding")
            != "durable-response-v1"
        ):
            raise ValueError("execution_inspection_original_mismatch")

        assert_complete_observation_binding(
            connection,
            work_item_id=work_item_id,
            item=item,
            checkpoint=checkpoint,
            package=delivery["package"],
        )
        pre_dispatch = read_subject_dispatch_receipt(connection, checkpoint["attempt_id"])
        response = read_attempt_response(connection, checkpoint["attempt_id"])
        if pre_dispatch is None or response is None:
            raise ValueError("execution_inspection_durable_receipt_missing")
        return DurableExecution(item, checkpoint, delivery, original, pre_dispatch, response)
