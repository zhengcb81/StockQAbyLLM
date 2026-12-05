"""Compatibility exports for the versioned MCP control journal contract."""

from __future__ import annotations

from functools import partial
from typing import TYPE_CHECKING, Any, Callable

from src.core.quick_scan_mcp_protocol import (
    APPROVED_SEARCH_TOOLS,
    STAGES,
    SUPPORTED_PROTOCOLS,
    is_mcp_stage_ready,
    validate_control_response,
)
from src.interfaces.quick_scan_work_values import Lease
from src.interfaces.sqlite_reader import SQLiteReadConnection
from src.storage.mcp_stage_repo import (
    McpStageRepository,
)
from src.storage.mcp_stage_repo import (
    assert_no_pending_control as assert_no_unknown_scope,
)
from src.storage.mcp_stage_repo import (
    bind_search,
    read_mcp_search_binding,
    read_search_binding,
    validate_tables,
)
from src.storage.work_schema_external import DDL_V13_ADDITIONS

if TYPE_CHECKING:
    from src.storage.budget_ledger_repo import BudgetLedgerRepository
    from src.utils.quick_scan_work_store import QuickScanWorkStore


def begin(
    store: QuickScanWorkStore,
    work_item_id: str,
    lease: Lease,
    *,
    budget: BudgetLedgerRepository,
    build_external_request_context: Callable[..., dict],
    assert_scope_resolved: Callable[[SQLiteReadConnection, dict], None],
    stage: str,
    policy: dict,
    **request: Any,
) -> dict:
    return McpStageRepository.for_owner(store).begin(
        work_item_id,
        lease,
        budget=budget,
        build_context=partial(build_external_request_context, store),
        assert_scope_resolved=assert_scope_resolved,
        stage=stage,
        policy=policy,
        **request,
    )


def consume(store: QuickScanWorkStore, stage_id: str, *, budget_attempt_id: str) -> None:
    McpStageRepository.for_owner(store).consume(stage_id, budget_attempt_id=budget_attempt_id)


def get(store: QuickScanWorkStore, stage_id: str) -> dict:
    return McpStageRepository.for_owner(store).get(stage_id)


def record_result(
    store: QuickScanWorkStore,
    stage_id: str,
    *,
    receipt: dict,
    control: Any,
    actual_cost: Any = None,
    cost_source_ref: str | None = None,
) -> dict:
    return McpStageRepository.for_owner(store).record_result(
        stage_id,
        receipt=receipt,
        control=control,
        actual_cost=actual_cost,
        cost_source_ref=cost_source_ref,
    )


def get_binding(store: QuickScanWorkStore, sequence_key: str) -> dict:
    return McpStageRepository.for_owner(store).get_binding(sequence_key)


# Versioned cross-module contract. Consumers use these exports, never owner internals.
MODULE_API_PROTOCOL = "stockqa.mcp-journal-module/1.1.0"
MODULE_API_EXPORTS = frozenset(
    [
        "APPROVED_SEARCH_TOOLS",
        "DDL_V13_ADDITIONS",
        "STAGES",
        "SUPPORTED_PROTOCOLS",
        "assert_no_unknown_scope",
        "begin",
        "bind_search",
        "consume",
        "get",
        "get_binding",
        "is_mcp_stage_ready",
        "read_mcp_search_binding",
        "read_search_binding",
        "record_result",
        "validate_control_response",
        "validate_tables",
    ]
)

__all__ = [
    "APPROVED_SEARCH_TOOLS",
    "DDL_V13_ADDITIONS",
    "MODULE_API_EXPORTS",
    "MODULE_API_PROTOCOL",
    "STAGES",
    "SUPPORTED_PROTOCOLS",
    "assert_no_unknown_scope",
    "begin",
    "bind_search",
    "consume",
    "get",
    "get_binding",
    "is_mcp_stage_ready",
    "read_mcp_search_binding",
    "read_search_binding",
    "record_result",
    "validate_control_response",
    "validate_tables",
]
