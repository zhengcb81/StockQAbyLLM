"""Registered v14 immutable owner refresh bindings in the existing work ledger.

This is request lineage, not a second fee ledger or source authentication.
Only a configured first-party owner transport may construct a binding for run.
"""

from __future__ import annotations

import sqlite3

from src.interfaces.quick_scan_work_values import (
    WorkConflictError,
)
from src.interfaces.sqlite_reader import SQLiteReadConnection
from src.storage.owner_decision_history_repo import (
    checkpoint_successor as checkpoint_successor,
)
from src.storage.owner_decision_history_repo import (
    delivered_checkpoint_successor,
    projected_checkpoint_successor,
)
from src.storage.owner_decision_history_repo import read_original_binding as read
from src.storage.owner_decision_history_repo import (
    validate_refresh_records as validate_tables,
)
from src.storage.owner_decision_history_repo import (
    verify_original_native_control as native_control,
)
from src.storage.owner_refresh_binding_repo import canonical as canonical
from src.storage.owner_refresh_binding_repo import normalize as normalize
from src.storage.owner_refresh_binding_repo import (
    ordered_targets,
)
from src.storage.owner_refresh_binding_repo import sha as sha
from src.storage.work_item_repo import read_work_item
from src.storage.work_schema_control import DDL_V14_ADDITIONS as DDL_V14_ADDITIONS


def guard_unresolved(
    connection: sqlite3.Connection,
    item: dict,
    *,
    exclude_work_id: str | None = None,
    binding: dict | None = None,
    now=None,
) -> None:
    # No LIMIT and no dependency on a read-only planner or current generation.
    # Legacy rows have no subject attestation: conservatively reconcile them
    # rather than guessing they belong to another reporting perimeter.
    comparison_source = None
    source = None
    if binding is not None and binding["protocol"] in {
        "stockqa.owner_refresh_binding/3.0.0",
        "stockqa.owner_refresh_binding/4.0.0",
    }:
        source = native_control(connection, item, binding, now=now, require_ready=True)
        if binding["owner_control"]["purpose"] in {"comparison", "retry_unusable_checkpoint"}:
            comparison_source = source["work_item_id"]
    rows = connection.execute(
        "SELECT * FROM work_item WHERE entity_id=? AND question_id=? AND scope=? AND scope_id=? "
        "AND status IN ('pending','leased','uncertain','result_ready') AND (? IS NULL OR work_item_id!=?)",
        (
            item["entity_id"],
            item["question_id"],
            item["scope"],
            item["scope_id"],
            exclude_work_id,
            exclude_work_id,
        ),
    ).fetchall()
    for row in rows:
        if row["work_item_id"] == comparison_source and row["status"] == "result_ready":
            continue
        if (
            binding is not None
            and binding["protocol"] == "stockqa.owner_refresh_binding/3.0.0"
            and binding["owner_control"]["purpose"] == "retry_unusable_answer"
            and source is not None
            and source["status"] == "failed"
        ):
            predecessor = checkpoint_successor(
                connection, row, before_generation=item["generation"]
            )
            if predecessor is not None and predecessor["work_item_id"] == source["work_item_id"]:
                # The current owner's exact retry of this failed descendant
                # resolves only its own immutable checkpoint ancestor.
                continue
        if binding is not None:
            successor = delivered_checkpoint_successor(connection, row)
            if successor is not None and item["generation"] > successor["generation"]:
                # Preserve the source forever; its exact, genuinely ACKed native
                # successor resolved this one historical block. Current owner
                # consent, freshness, budgets and all other work still apply.
                continue
        raise WorkConflictError("owner_refresh_prior_work_unresolved")


def bind(
    connection: sqlite3.Connection,
    item: dict,
    binding: dict,
    *,
    new_item: bool,
    now=None,
) -> None:
    text, digest = normalize(binding, item)
    old = read(connection, item["work_item_id"])
    if old is not None:
        if old["binding_sha256"] != digest:
            raise WorkConflictError("owner_refresh_binding_conflict")
        return
    # Do not attach owner authority to a previously created legacy work item.
    if not new_item:
        raise WorkConflictError("owner_refresh_legacy_work_requires_reconciliation")
    guard_unresolved(
        connection, item, exclude_work_id=item["work_item_id"], binding=binding, now=now
    )
    connection.execute(
        "INSERT INTO quick_scan_owner_refresh_binding VALUES (?,?,?,?)",
        (item["work_item_id"], "ORF_" + digest, text, digest),
    )


def guard_send(connection: sqlite3.Connection, item: dict, *, now=None) -> None:
    bound = read(connection, item["work_item_id"])
    if bound is not None:
        guard_unresolved(
            connection,
            item,
            exclude_work_id=item["work_item_id"],
            binding=bound["binding"],
            now=now,
        )
    else:
        # A legacy worker must not undercut a bound owner's send in the same
        # logical scope. Legacy-only databases retain their historical behavior.
        bound = connection.execute(
            "SELECT 1 FROM quick_scan_owner_refresh_binding b JOIN work_item w USING(work_item_id) "
            "WHERE w.entity_id=? AND w.question_id=? AND w.scope=? AND w.scope_id=? "
            "AND w.work_item_id!=? AND w.status IN ('pending','leased','uncertain','result_ready') LIMIT 1",
            (
                item["entity_id"],
                item["question_id"],
                item["scope"],
                item["scope_id"],
                item["work_item_id"],
            ),
        ).fetchone()
        if bound is not None:
            raise WorkConflictError("owner_refresh_prior_work_unresolved")


# The journal is a persistence owner. Other transaction adapters use only this
# versioned surface; the SQL helpers above remain implementation details.
MODULE_API_PROTOCOL = "stockqa.owner-refresh-journal-module/1.0.0"
api_owner_refresh_journal_bind = bind
api_owner_refresh_journal_checkpoint_successor = checkpoint_successor
api_owner_refresh_journal_ddl_v14 = DDL_V14_ADDITIONS
api_owner_refresh_journal_guard_send = guard_send
api_owner_refresh_journal_native_control = native_control
api_owner_refresh_journal_ordered_targets = ordered_targets
api_owner_refresh_journal_read = read
api_owner_refresh_journal_projected_checkpoint_successor = projected_checkpoint_successor
api_owner_refresh_journal_validate_tables = validate_tables
MODULE_API_EXPORTS = frozenset(
    {
        "api_owner_refresh_journal_bind",
        "api_owner_refresh_journal_checkpoint_successor",
        "api_owner_refresh_journal_ddl_v14",
        "api_owner_refresh_journal_guard_send",
        "api_owner_refresh_journal_native_control",
        "api_owner_refresh_journal_ordered_targets",
        "api_owner_refresh_journal_projected_checkpoint_successor",
        "api_owner_refresh_journal_read",
        "api_owner_refresh_journal_validate_tables",
    }
)
