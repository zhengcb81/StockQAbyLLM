"""Native owner and subject pre-send checks on the original work transaction."""

import sqlite3

from src.interfaces.quick_scan_work_values import WorkConflictError
from src.storage.owner_decision_history_repo import (
    checkpoint_successor,
    delivered_checkpoint_successor,
    read_original_binding,
    verify_original_native_control,
)
from src.storage.owner_refresh_binding_repo import normalize
from src.storage.subject_dispatch_repo import bound_context, receipt_record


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
        source = verify_original_native_control(
            connection, item, binding, now=now, require_ready=True
        )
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


def bind_owner_refresh(
    connection: sqlite3.Connection,
    item: dict,
    binding: dict,
    *,
    new_item: bool,
    now=None,
) -> None:
    text, digest = normalize(binding, item)
    old = read_original_binding(connection, item["work_item_id"])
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


def guard_owner_refresh_send(connection: sqlite3.Connection, item: dict, *, now=None) -> None:
    bound = read_original_binding(connection, item["work_item_id"])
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


def guard_subject_send(connection: sqlite3.Connection, item, attempt_id: str) -> None:
    context = bound_context(connection, item)
    owner_bound = read_original_binding(connection, item["work_item_id"])
    if context is None:
        if owner_bound is not None and owner_bound["binding"]["protocol"] in {
            "stockqa.owner_refresh_binding/2.0.0",
            "stockqa.owner_refresh_binding/3.0.0",
            "stockqa.owner_refresh_binding/4.0.0",
        }:
            raise WorkConflictError("subject_dispatch_context2_required")
        return
    row = connection.execute(
        "SELECT * FROM quick_scan_subject_send_receipt WHERE attempt_id=?",
        (attempt_id,),
    ).fetchone()
    if row is None:
        raise WorkConflictError("subject_dispatch_receipt_required")
    receipt_record(connection, row)
