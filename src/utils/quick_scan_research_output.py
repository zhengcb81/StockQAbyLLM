"""Compatibility imports for the versioned visible research output adapter."""

from src.interfaces.research_visible_output import normalize_visible_output as normalize
from src.interfaces.research_visible_output import (
    public_final_output as public_final_output,
)
from src.interfaces.research_visible_output import (
    visible_output_sha256 as visible_output_sha256,
)
from src.storage.research_output_repo import (
    persist_visible_output,
    read_visible_output,
    stage_visible_output,
)
from src.storage.work_schema_research import DDL_V23_ADDITIONS as DDL_V23_ADDITIONS
from src.storage.work_schema_research import DDL_V27_ADDITIONS as DDL_V27_ADDITIONS


def persist(store, connection, attempt_id, visible_output):
    return persist_visible_output(connection, attempt_id, visible_output, now=store.now())


def stage(store, connection, attempt_id, visible_output):
    return stage_visible_output(connection, attempt_id, visible_output, now=store.now())


def read(store, connection, reference):
    return read_visible_output(connection, reference)


# Versioned persistence-adapter API. These operations run inside the caller's
# original WorkStore transaction so a charged provider receipt and its safe
# visible projection commit or roll back together.
MODULE_API_PROTOCOL = "stockqa.quick-scan-research-output-adapter/1.1.0"
STORE_TRANSACTION_PROTOCOL = "stockqa.quick_scan_work_store/1.4.0"
# Historical transaction-adapter manifest retained for existing integrations.
STORE_TABLE_DEPENDENCIES = frozenset(
    {
        "quick_scan_attempt_response",
        "quick_scan_attempt_resolution",
        "quick_scan_native_search_events",
        "attempt",
        "quick_scan_budget_attempt",
        "quick_scan_budget_terminal",
        "quick_scan_research_visible_output",
        "quick_scan_research_visible_output_recovery",
        "quick_scan_research_session",
        "quick_scan_research_turn",
        "quick_scan_research_intent",
        "work_item",
    }
)
api_research_output_ddl_v23 = DDL_V23_ADDITIONS
api_research_output_ddl_v27 = DDL_V27_ADDITIONS
api_research_output_normalize = normalize
api_research_output_persist = persist
api_research_output_public_final = public_final_output
api_research_output_read = read
api_research_output_stage = stage
api_research_output_visible_sha256 = visible_output_sha256
MODULE_API_EXPORTS = frozenset(
    {
        "api_research_output_ddl_v23",
        "api_research_output_ddl_v27",
        "api_research_output_normalize",
        "api_research_output_persist",
        "api_research_output_public_final",
        "api_research_output_read",
        "api_research_output_stage",
        "api_research_output_visible_sha256",
    }
)
