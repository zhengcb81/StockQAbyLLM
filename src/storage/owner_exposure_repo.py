"""Original owner continuation cells and exposure queries on the native budget ledger."""

import json
import sqlite3
from contextlib import contextmanager
from pathlib import Path
from typing import Iterator, cast

from src.interfaces.sqlite_reader import SQLiteReadConnection


@contextmanager
def historical_exposure_snapshot(path: str | Path) -> Iterator[sqlite3.Connection]:
    """Read the original pre-v24 ledger in one snapshot without changing its schema."""
    candidate = Path(path)
    if candidate.is_symlink() or any(parent.is_symlink() for parent in candidate.parents):
        raise ValueError("owner_exposure_ledger_redirected")
    connection = sqlite3.connect(candidate.resolve().as_uri() + "?mode=ro", uri=True)
    connection.row_factory = sqlite3.Row
    try:
        connection.execute("PRAGMA query_only=ON")
        connection.execute("BEGIN")
        yield connection
    finally:
        connection.rollback()
        connection.close()


def read_dispatch_only_totals(connection: SQLiteReadConnection, policy_id: str):
    non_dispatch = connection.execute(
        "SELECT COUNT(*), COALESCE(SUM(request_counted),0) "
        "FROM quick_scan_budget_attempt WHERE policy_id=? AND budget_attempt_id NOT LIKE 'DISPATCH_%'",
        (policy_id,),
    ).fetchone()
    spend = connection.execute(
        "SELECT COALESCE(SUM(reserved_cost_micros),0), COALESCE(SUM(actual_cost_micros),0) "
        "FROM quick_scan_budget_attempt WHERE policy_id=?",
        (policy_id,),
    ).fetchone()
    return non_dispatch, spend


def read_retained_money(connection: SQLiteReadConnection, policy_id: str):
    return connection.execute(
        "SELECT COALESCE(SUM(request_counted),0),"
        "COALESCE(SUM(CASE WHEN status!='settled' THEN reserved_cost_micros ELSE 0 END),0),"
        "COALESCE(SUM(CASE WHEN status='settled' THEN actual_cost_micros ELSE 0 END),0) "
        "FROM quick_scan_budget_attempt WHERE policy_id=?",
        (policy_id,),
    ).fetchone()


def read_exposure_attempt(connection: SQLiteReadConnection, policy_id: str, reference: str):
    return connection.execute(
        "SELECT * FROM quick_scan_budget_attempt WHERE budget_attempt_id=? AND policy_id=?",
        (reference, policy_id),
    ).fetchone()


def read_unsettled_exposures(connection: SQLiteReadConnection, policy_id: str):
    return connection.execute(
        "SELECT * FROM quick_scan_budget_attempt WHERE policy_id=? "
        "AND status IN ('response_unpriced','failure_unpriced','outcome_uncertain') "
        "ORDER BY budget_attempt_id",
        (policy_id,),
    ).fetchall()


def available_owner_linkage(connection: SQLiteReadConnection) -> frozenset[str]:
    return frozenset(
        row[0] for row in connection.execute("SELECT name FROM sqlite_master WHERE type='table'")
    )


def read_original_pack_send(connection: SQLiteReadConnection, reference: str):
    return connection.execute(
        "SELECT pack_id FROM quick_scan_question_pack_send WHERE budget_attempt_id=?", (reference,)
    ).fetchone()


def read_original_single_send(connection: SQLiteReadConnection, attempt_id: str):
    return connection.execute("SELECT * FROM attempt WHERE attempt_id=?", (attempt_id,)).fetchone()


def has_original_intent_link(connection: SQLiteReadConnection, reference: str) -> bool:
    return (
        connection.execute(
            "SELECT 1 FROM quick_scan_research_intent WHERE native_attempt_id=?", (reference,)
        ).fetchone()
        is not None
    )


def read_native_send_members(
    connection: SQLiteReadConnection, reference: str, attempt_id: str | None
):
    if attempt_id is not None:
        row = connection.execute(
            "SELECT work_item_id FROM attempt WHERE attempt_id=?", (attempt_id,)
        ).fetchone()
        return [] if row is None else [row[0]]
    if reference.startswith("PACK_BUDGET_"):
        pack_id = "PACK_" + reference.removeprefix("PACK_BUDGET_")
        return [
            row[0]
            for row in connection.execute(
                "SELECT work_item_id FROM quick_scan_question_pack_member "
                "WHERE pack_id=? ORDER BY ordinal",
                (pack_id,),
            )
        ]
    raise ValueError("owner_exposure_new_send_requires_original_work")


def read_physical_send_ids(connection: SQLiteReadConnection, members) -> set[str]:
    ids: set[str] = set()
    for member in members:
        ids.update(
            row[0]
            for row in connection.execute(
                "SELECT b.budget_attempt_id FROM quick_scan_budget_attempt b "
                "JOIN attempt a ON a.attempt_id=b.work_attempt_id WHERE a.work_item_id=?",
                (member,),
            )
        )
        ids.update(
            row[0]
            for row in connection.execute(
                "SELECT s.budget_attempt_id FROM quick_scan_question_pack_send s "
                "JOIN quick_scan_question_pack_member m USING(pack_id) WHERE m.work_item_id=?",
                (member,),
            )
        )
    return ids


def owner_ledger_path(connection: SQLiteReadConnection) -> str:
    return cast(
        str, next(row[2] for row in connection.execute("PRAGMA database_list") if row[1] == "main")
    )


def registered_cells_for_acceptance(
    connection: SQLiteReadConnection, policy_id: str, reference: str
):
    return connection.execute(
        "SELECT * FROM quick_scan_owner_continuation_cell WHERE policy_id=? AND acceptance_ref=?",
        (policy_id, reference),
    ).fetchall()


def registered_cells_for_confirmation(
    connection: SQLiteReadConnection, reference: str, confirmation_id: str
):
    return connection.execute(
        "SELECT * FROM quick_scan_owner_continuation_cell WHERE acceptance_ref=? AND confirmation_id=?",
        (reference, confirmation_id),
    ).fetchall()


def registered_cells_in_policy(connection: SQLiteReadConnection, policy_id: str):
    return connection.execute(
        "SELECT * FROM quick_scan_owner_continuation_cell WHERE policy_id=?", (policy_id,)
    ).fetchall()


def risk_hold_total(connection, policy_id, *, prospective_ref=None, prospective_control=None):
    """One conservative hold per immutable accepted exposure, never actual cash."""
    holds: dict[str, int] = {}
    for row in registered_cells_in_policy(connection, policy_id):
        amount = json.loads(row["control_json"])["additional_risk_hold_micros"]
        if type(amount) is not int or amount < 0:
            raise ValueError("owner_exposure_risk_hold_invalid")
        holds[row["acceptance_ref"]] = max(holds.get(row["acceptance_ref"], 0), amount)
    if prospective_ref is not None:
        amount = prospective_control["additional_risk_hold_micros"]
        if type(amount) is not int or amount < 0:
            raise ValueError("owner_exposure_risk_hold_invalid")
        holds[prospective_ref] = max(holds.get(prospective_ref, 0), amount)
    return sum(holds.values())


def register_allocation(connection: sqlite3.Connection, fields: tuple[str, ...]) -> None:
    previous = connection.execute(
        "SELECT * FROM quick_scan_owner_continuation_cell WHERE policy_id=? AND acceptance_ref=? AND cell_key=?",
        fields[:3],
    ).fetchone()
    if previous is not None:
        if tuple(previous) != fields:
            raise ValueError("owner_exposure_cell_already_allocated")
    else:
        connection.execute(
            "INSERT INTO quick_scan_owner_continuation_cell VALUES (?,?,?,?,?,?,?,?)", fields
        )


def prior_active_comparisons(connection: SQLiteReadConnection, subject: dict, question_id: str):
    return connection.execute(
        "SELECT w.* FROM work_item w WHERE w.entity_id=? AND w.question_id=? "
        "AND w.scope=? AND w.scope_id=? AND w.status NOT IN ('failed','result_ready','delivered') "
        "AND (EXISTS(SELECT 1 FROM attempt a WHERE a.work_item_id=w.work_item_id) "
        "OR EXISTS(SELECT 1 FROM quick_scan_question_pack_member m WHERE m.work_item_id=w.work_item_id))",
        (subject["entity_id"], question_id, subject["scope"], subject["scope_id"]),
    ).fetchall()


def registered_semantic_owner(connection: SQLiteReadConnection, policy_id: str, key: str):
    return connection.execute(
        "SELECT confirmation_id FROM quick_scan_owner_continuation_cell WHERE policy_id=? AND cell_key=?",
        (policy_id, key),
    ).fetchone()
