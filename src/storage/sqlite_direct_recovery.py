"""SQLite owner queries for direct crash recovery of persisted paid answers."""

from __future__ import annotations

import sqlite3
from contextlib import contextmanager
from typing import Iterator, Optional


def is_storage_error(error: BaseException) -> bool:
    """Return True when *error* is a native SQLite storage exception."""
    return isinstance(error, sqlite3.Error)


@contextmanager
def recovery_member_transaction(store) -> Iterator[None]:
    """Run one crash-recovery unit inside the owner's write transaction."""
    with store.transaction():
        yield


def list_recoverable_work_items(
    store,
    *,
    entity_id: Optional[str] = None,
    work_item_ids: Optional[set[str]] = None,
) -> list[dict]:
    """Read work items ordered deterministically for SQLite-direct paid recovery."""
    with store.transaction() as con:
        rows = con.execute(
            "SELECT work_item_id, entity_id, question_id, status "
            "FROM work_item ORDER BY created_at, work_item_id"
        ).fetchall()
    result = []
    for row in rows:
        if entity_id is not None and row["entity_id"] != entity_id:
            continue
        if work_item_ids is not None and row["work_item_id"] not in work_item_ids:
            continue
        result.append(dict(row))
    return result


def find_question_pack_for_attempt(store, attempt_id: str) -> Optional[str]:
    """Return the question pack ID owning an attempt, or None for single-question attempts."""
    with store.transaction() as con:
        row = con.execute(
            "SELECT pack_id FROM quick_scan_question_pack_member WHERE attempt_id=?",
            (attempt_id,),
        ).fetchone()
    return None if row is None else str(row["pack_id"])
