"""Rebuild immutable execution evidence against one native read transaction."""

from typing import Protocol

from src.interfaces.execution_evidence import DurableExecution
from src.interfaces.sqlite_reader import SQLiteReadConnection


class LedgerExecutionQueries(Protocol):
    def get_item(self, work_item_id: str) -> dict: ...
    def get_answer_checkpoint(self, work_item_id: str) -> dict | None: ...
    def get_result_delivery(self, work_item_id: str) -> dict | None: ...
    def get_observation_context(self, work_item_id: str) -> dict | None: ...
    def get_subject_dispatch_receipt(self, attempt_id: str) -> dict | None: ...
    def get_attempt_response(self, attempt_id: str) -> dict | None: ...

    def assert_complete_observation_binding(
        self,
        connection: SQLiteReadConnection,
        *,
        work_item_id: str,
        item: dict,
        checkpoint: dict,
        package: dict,
    ) -> None: ...


class SQLiteExecutionEvidenceSnapshot:
    def __init__(self, queries: LedgerExecutionQueries, connection: SQLiteReadConnection) -> None:
        self.__queries = queries
        self.__connection = connection

    def read(self, work_item_id: str) -> DurableExecution:
        queries = self.__queries
        item = queries.get_item(work_item_id)
        checkpoint = queries.get_answer_checkpoint(work_item_id)
        delivery = queries.get_result_delivery(work_item_id)
        if (
            item["status"] not in {"result_ready", "delivered"}
            or checkpoint is None
            or delivery is None
            or delivery["package"] is None
            or delivery["state"] == "blocked"
        ):
            raise ValueError("execution_inspection_original_unavailable")

        original = delivery["package"]["items"][0]["observation"]
        context = queries.get_observation_context(work_item_id)
        if (
            original.get("schema_version") not in {"1.1.0", "1.2.0"}
            or context is None
            or context["context"].get("schema") != "stockqa.quick_scan_observation_context/2.0.0"
            or checkpoint["payload"]["provenance"].get("model_resolution_binding")
            != "durable-response-v1"
        ):
            raise ValueError("execution_inspection_original_mismatch")

        queries.assert_complete_observation_binding(
            self.__connection,
            work_item_id=work_item_id,
            item=item,
            checkpoint=checkpoint,
            package=delivery["package"],
        )
        pre_dispatch = queries.get_subject_dispatch_receipt(checkpoint["attempt_id"])
        response = queries.get_attempt_response(checkpoint["attempt_id"])
        if pre_dispatch is None or response is None:
            raise ValueError("execution_inspection_durable_receipt_missing")
        return DurableExecution(item, checkpoint, delivery, original, pre_dispatch, response)
