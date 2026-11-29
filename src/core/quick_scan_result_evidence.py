"""Project owner evidence through a read protocol with no execution dependencies."""

from __future__ import annotations

import copy
from typing import Any, Dict

from src.interfaces.quick_scan_result_proof import (
    QuickScanProofLedger,
    QuickScanResultProofPort,
)
from src.interfaces.quick_scan_work_values import (
    QuickScanWorkPersistenceError,
    canonical_native_events,
    sanitize_transport_receipt,
)


def project_original_search(
    metadata: dict,
    *,
    work_store: QuickScanProofLedger | None = None,
    work_item_id: str | None = None,
) -> dict:
    """Project exact search attribution through only the original evidence port."""
    if "external_context_use" not in metadata:
        return {
            "search_status": metadata.get("search_status"),
            "search_receipt_id": metadata.get("search_receipt_id"),
            "source_urls": metadata.get("source_urls", []),
        }
    try:
        if work_store is None or not isinstance(work_item_id, str):
            raise ValueError("external projection requires the actual work owner")
        transport = metadata.get("work_transport")
        if not isinstance(transport, dict) or not isinstance(transport.get("work_attempt_id"), str):
            raise ValueError("external projection has no actual work attempt")
        attempt_id = transport["work_attempt_id"]
        proof = metadata["external_context_use"]
        if not isinstance(proof, dict) or proof.get("work_item_id") != work_item_id:
            raise ValueError("external projection is bound to another work item")
        projection = work_store.read_external_checkpoint_search(
            attempt_id, sanitize_transport_receipt(transport.get("final_receipt")), proof
        )
        if projection is None:
            raise ValueError("external projection has no actual use proof")
        return {
            "search_status": "executed",
            "search_receipt_id": projection["search_receipt_id"],
            "source_urls": projection["source_urls"],
            "external_context_use": projection["proof"],
        }
    except Exception as error:
        raise QuickScanWorkPersistenceError(
            "external search projection could not verify its actual owner"
        ) from error


class QuickScanResultProofAdapter:
    """Read-only projection from the original work ledger to public results."""

    def __init__(self, work_store: QuickScanProofLedger | None = None) -> None:
        self._work_store = work_store

    def sanitize_transport_receipt(self, receipt: Any) -> Dict[str, Any]:
        return sanitize_transport_receipt(receipt)

    def project_checkpoint_search(
        self, execution_metadata: Dict[str, Any], *, work_item_id: Any = None
    ) -> Dict[str, Any]:
        return project_original_search(
            execution_metadata,
            work_store=self._work_store,
            work_item_id=work_item_id,
        )

    def project_external_result(
        self,
        execution_metadata: Dict[str, Any],
        *,
        entity_id: str,
        question_id: str,
    ) -> Dict[str, Any]:
        if not isinstance(execution_metadata, dict):
            raise ValueError("external_public_result_execution_metadata_required")
        if self._work_store is None:
            raise ValueError("external_public_result_owner_store_required")
        proof = execution_metadata.get("external_context_use")
        if not isinstance(proof, dict):
            raise ValueError("external_public_result_owner_proof_required")
        try:
            item = self._work_store.get_item(proof["work_item_id"])
            if item["entity_id"] != entity_id or item["question_id"] != question_id:
                raise ValueError("external public output identity differs from its actual owner")
            search_projection = project_original_search(
                execution_metadata,
                work_store=self._work_store,
                work_item_id=item["work_item_id"],
            )
            original = self._work_store.get_attempt_response(proof["work_attempt_id"])
            if original is None:
                raise ValueError("external public output has no actual final response")
            if sanitize_transport_receipt(execution_metadata) != original["receipt"]:
                raise ValueError("external public output original HTTP receipt drifted")
            native_events = original.get("native_search_events")
            if (
                native_events is None
                or canonical_native_events(execution_metadata.get("web_search_calls", []))
                != native_events
            ):
                raise ValueError(
                    "external public output native events differ from their actual owner"
                )
            attempts = []
            for attempt in self._work_store.list_attempts(item["work_item_id"]):
                saved = self._work_store.get_attempt_response(attempt["attempt_id"])
                if saved is not None:
                    attempts.append(copy.deepcopy(saved["receipt"]))
            search_binding = {
                "schema": "stockqa.search_binding/1.1.0",
                "entity_id": entity_id,
                "question_id": question_id,
                "identity_snapshot_sha256": item["identity_snapshot_sha256"],
                "external_context_use": copy.deepcopy(search_projection["external_context_use"]),
                "native_receipt": copy.deepcopy(original["receipt"]),
            }
            return {
                "search_projection": search_projection,
                "search_binding": search_binding,
                "public_original": copy.deepcopy(original["receipt"]),
                "public_recorded_at": original["recorded_at"],
                "attempts": attempts,
                "web_search_calls": copy.deepcopy(native_events),
            }
        except Exception as error:
            raise ValueError("external public output could not verify its actual owner") from error


def result_proof_port_for_store(work_store: QuickScanProofLedger) -> QuickScanResultProofPort:
    """Create the public proof adapter for a caller's already-owned store."""
    return QuickScanResultProofAdapter(work_store)


def result_proof_port(work_store: QuickScanProofLedger | None = None) -> QuickScanResultProofPort:
    """Create a proof adapter, optionally bound to a durable Quick Scan store."""
    return QuickScanResultProofAdapter(work_store)
