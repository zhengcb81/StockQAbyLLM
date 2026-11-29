"""Queries and event updates for durable work item state."""

from __future__ import annotations

import sqlite3
from typing import Optional

from src.interfaces.quick_scan_work_values import WorkConflictError
from src.interfaces.sqlite_reader import SQLiteReadConnection


def read_work_item(connection: SQLiteReadConnection, work_item_id: str) -> sqlite3.Row:
    row: Optional[sqlite3.Row] = connection.execute(
        "SELECT * FROM work_item WHERE work_item_id=?", (work_item_id,)
    ).fetchone()
    if row is None:
        raise KeyError("unknown work item")
    return row


def append_work_event(
    connection: sqlite3.Connection,
    work_item_id: str,
    kind: str,
    epoch: int,
    now: float,
    *,
    attempt_id: Optional[str] = None,
    old: Optional[str] = None,
    new: Optional[str] = None,
) -> None:
    connection.execute(
        "INSERT INTO work_event "
        "(work_item_id,attempt_id,event_type,from_status,to_status,lease_epoch,occurred_at) "
        "VALUES (?,?,?,?,?,?,?)",
        (work_item_id, attempt_id, kind, old, new, epoch, now),
    )


def mark_work_delivered(connection: sqlite3.Connection, work_item_id: str, now: float) -> None:
    """Retire the work as part of its durable delivery ACK transaction."""
    item = read_work_item(connection, work_item_id)
    if item["status"] != "result_ready":
        raise WorkConflictError("ACK work item is not result-ready")
    changed = connection.execute(
        "UPDATE work_item SET status='delivered',updated_at=? "
        "WHERE work_item_id=? AND status='result_ready'",
        (now, work_item_id),
    ).rowcount
    if changed != 1:
        raise WorkConflictError("ACK work item changed before delivery commit")
    append_work_event(
        connection,
        work_item_id,
        "result_delivered",
        item["lease_epoch"],
        now,
        old="result_ready",
        new="delivered",
    )
