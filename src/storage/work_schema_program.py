"""Native work-ledger migration program and cached physical-layout verifier."""

from __future__ import annotations

import sqlite3
from functools import partial

from src.interfaces.sqlite_reader import SQLiteReadConnection
from src.storage.uncertain_budget_repo import DDL_V20_ADDITIONS as DDL_V20_ADDITIONS
from src.storage.work_schema_base import (
    DDL_V1,
)
from src.storage.work_schema_base import DDL_V2_ADDITIONS as DDL_V2_ADDITIONS
from src.storage.work_schema_base import (
    DDL_V3_ADDITIONS,
    DDL_V4_ADDITIONS,
    DDL_V5_ADDITIONS,
    DDL_V6_ADDITIONS,
    DDL_V7_ADDITIONS,
    DDL_V8_ADDITIONS,
    READ_ONLY_SCHEMA_VERSIONS,
    SCHEMA_VERSION,
)
from src.storage.work_schema_control import DDL_V14_ADDITIONS as DDL_V14_ADDITIONS
from src.storage.work_schema_control import DDL_V15_ADDITIONS as DDL_V15_ADDITIONS
from src.storage.work_schema_control import DDL_V16_ADDITIONS as DDL_V16_ADDITIONS
from src.storage.work_schema_control import DDL_V17_ADDITIONS as DDL_V17_ADDITIONS
from src.storage.work_schema_control import DDL_V18_ADDITIONS as DDL_V18_ADDITIONS
from src.storage.work_schema_control import DDL_V19_ADDITIONS as DDL_V19_ADDITIONS
from src.storage.work_schema_control import DDL_V28_ADDITIONS as DDL_V28_ADDITIONS
from src.storage.work_schema_external import (
    DDL_V9_ADDITIONS,
    DDL_V10_ADDITIONS,
    DDL_V12_ADDITIONS,
    DDL_V13_ADDITIONS,
)
from src.storage.work_schema_external import DDL_V21_ADDITIONS as QUOTA_SCHEMA_V21
from src.storage.work_schema_external import DDL_V22_ADDITIONS as DDL_V22_ADDITIONS
from src.storage.work_schema_external import DDL_V24_ADDITIONS as DDL_V24_ADDITIONS
from src.storage.work_schema_migrations import (
    SchemaValidator,
    WorkSchemaLayout,
    WorkSchemaPlan,
    expand_checkpoint_schema,
    initialize_work_ledger,
    migrate_consumer_binding,
    migrate_initial_checkpoint,
    migrate_original_delivery_revisions,
    migrate_terminal_budget,
)
from src.storage.work_schema_research import DDL_V23_ADDITIONS as DDL_V23_ADDITIONS
from src.storage.work_schema_research import DDL_V27_ADDITIONS as DDL_V27_ADDITIONS

MCP_GUARD_OLD = next(
    s
    for s in DDL_V13_ADDITIONS
    if s.startswith("CREATE TRIGGER quick_scan_mcp_search_insert_guard ")
)


MCP_GUARD_V21 = MCP_GUARD_OLD.replace(
    "AND b.status='settled'",
    "AND (b.status='settled' OR EXISTS(SELECT 1 FROM quick_scan_quota_proof qp WHERE qp.budget_attempt_id=b.budget_attempt_id))",
)


DDL_V21_ADDITIONS = QUOTA_SCHEMA_V21 + (MCP_GUARD_V21,)

# Readiness depends on the received protocol result. An unpriced HTTP receipt
# continues to hold its full reservation in the existing cash ledger.
DDL_V29_ADDITIONS = (MCP_GUARD_OLD.replace("AND b.status='settled'", "AND r.control_json!='null'"),)


# Older policy rows can recover their route definitions from a matching
# configuration. Every new reservation uses this same active spending policy.
DDL_V30_ADDITIONS = (
    "ALTER TABLE quick_scan_budget_policy ADD COLUMN route_contracts_json TEXT "
    "CHECK(route_contracts_json IS NULL OR (json_valid(route_contracts_json) "
    "AND json_type(route_contracts_json)='object'))",
    """CREATE TRIGGER quick_scan_budget_route_revision BEFORE UPDATE OF route_contracts_json
       ON quick_scan_budget_policy WHEN OLD.route_contracts_json IS NOT NULL
       AND NEW.route_contracts_json IS NOT OLD.route_contracts_json
       AND NEW.policy_revision != OLD.policy_revision + 1
       BEGIN SELECT RAISE(ABORT,'budget route revision is stale'); END""",
)


# v25 is a table-copy migration, not an additive DDL release; the historical
# fixture helper still asks every later version for its additions tuple.
DDL_V25_ADDITIONS: tuple[str, ...] = ()


DDL_V26_ADDITIONS = (
    "ALTER TABLE quick_scan_research_intent ADD COLUMN provided_context_json TEXT",
)


DDL_CHECKPOINT_V11 = DDL_V2_ADDITIONS[0].replace(
    "CHECK (checkpoint_schema_version = 1)",
    "CHECK (checkpoint_schema_version IN (1,2))",
)


DDL_CHECKPOINT_V25 = DDL_CHECKPOINT_V11.replace("IN (1,2)", "IN (1,2,3)")


_FRESH_SCHEMA = (
    DDL_V1
    + (DDL_CHECKPOINT_V25,)
    + DDL_V2_ADDITIONS[1:]
    + DDL_V3_ADDITIONS
    + DDL_V4_ADDITIONS
    + DDL_V5_ADDITIONS
    + DDL_V6_ADDITIONS
    + DDL_V7_ADDITIONS
    + DDL_V8_ADDITIONS
    + DDL_V9_ADDITIONS
    + DDL_V10_ADDITIONS
    + DDL_V12_ADDITIONS
    + tuple(s for s in DDL_V13_ADDITIONS if s != MCP_GUARD_OLD)
    + DDL_V14_ADDITIONS
    + DDL_V15_ADDITIONS
    + DDL_V16_ADDITIONS
    + DDL_V17_ADDITIONS
    + DDL_V18_ADDITIONS
    + DDL_V19_ADDITIONS
    + DDL_V20_ADDITIONS
    + QUOTA_SCHEMA_V21
    + DDL_V22_ADDITIONS
    + DDL_V23_ADDITIONS
    + DDL_V24_ADDITIONS
    + DDL_V26_ADDITIONS
    + DDL_V27_ADDITIONS
    + DDL_V28_ADDITIONS
    + DDL_V29_ADDITIONS
    + DDL_V30_ADDITIONS
)


WORK_SCHEMA_PLAN = WorkSchemaPlan(
    version=SCHEMA_VERSION,
    original_schema=DDL_V1,
    fresh_schema=_FRESH_SCHEMA,
    steps={
        2: partial(migrate_initial_checkpoint, statements=DDL_V2_ADDITIONS),
        3: DDL_V3_ADDITIONS,
        4: partial(migrate_terminal_budget, statements=DDL_V4_ADDITIONS),
        5: DDL_V5_ADDITIONS,
        6: partial(migrate_original_delivery_revisions, statements=DDL_V6_ADDITIONS),
        7: partial(migrate_consumer_binding, statements=DDL_V7_ADDITIONS),
        8: DDL_V8_ADDITIONS,
        9: DDL_V9_ADDITIONS,
        10: DDL_V10_ADDITIONS,
        11: partial(
            expand_checkpoint_schema,
            checkpoint=DDL_CHECKPOINT_V11,
            remaining=DDL_V2_ADDITIONS[1:],
        ),
        12: DDL_V12_ADDITIONS,
        13: DDL_V13_ADDITIONS,
        14: DDL_V14_ADDITIONS,
        15: DDL_V15_ADDITIONS,
        16: DDL_V16_ADDITIONS,
        17: DDL_V17_ADDITIONS,
        18: DDL_V18_ADDITIONS,
        19: DDL_V19_ADDITIONS,
        20: DDL_V20_ADDITIONS,
        21: ("DROP TRIGGER quick_scan_mcp_search_insert_guard", *DDL_V21_ADDITIONS),
        22: DDL_V22_ADDITIONS,
        23: DDL_V23_ADDITIONS,
        24: DDL_V24_ADDITIONS,
        25: partial(
            expand_checkpoint_schema,
            checkpoint=DDL_CHECKPOINT_V25,
            remaining=DDL_V2_ADDITIONS[1:],
        ),
        26: DDL_V26_ADDITIONS,
        27: DDL_V27_ADDITIONS,
        28: DDL_V28_ADDITIONS,
        29: ("DROP TRIGGER quick_scan_mcp_search_insert_guard", *DDL_V29_ADDITIONS),
        30: DDL_V30_ADDITIONS,
    },
)


_WORK_SCHEMA_LAYOUT = WorkSchemaLayout(WORK_SCHEMA_PLAN)


def validate_read_only_layout(connection: SQLiteReadConnection) -> None:
    """Verify a supported existing ledger without migrating or initializing it."""
    version = connection.execute("PRAGMA user_version").fetchone()[0]
    if version not in READ_ONLY_SCHEMA_VERSIONS:
        raise ValueError("refresh_executor_schema_unavailable")
    verify_work_ledger_layout(connection, schema_version=version)


def verify_work_ledger_layout(connection: SQLiteReadConnection, *, schema_version: int) -> None:
    """Inspect the original native schema without importing the application."""
    _WORK_SCHEMA_LAYOUT.verify(connection, schema_version=schema_version)


def initialize_native_work_ledger(
    connection: sqlite3.Connection, validate: SchemaValidator
) -> None:
    """Create or advance the original SQLite schema in its writer transaction."""
    initialize_work_ledger(connection, WORK_SCHEMA_PLAN, validate)
