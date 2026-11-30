"""Read and verify original external operation rows in one native SQLite snapshot."""

from __future__ import annotations

import sqlite3
from collections.abc import Callable
from contextlib import closing
from pathlib import Path

from src.config.quick_scan_external_values import external_operation_cache_key
from src.interfaces.sqlite_reader import SQLiteReadConnection
from src.storage.sqlite_engine import open_owned_read_snapshot

RecordDecoder = Callable[[SQLiteReadConnection, sqlite3.Row], dict]


def operation_by_id(path: Path, operation_id: str, decode: RecordDecoder) -> dict:
    with closing(open_owned_read_snapshot(path)) as connection:
        row = connection.execute(
            "SELECT * FROM quick_scan_external_operation WHERE operation_id=?", (operation_id,)
        ).fetchone()
        if row is None:
            raise KeyError("unknown external operation")
        return decode(connection, row)


def operation_for_request(
    path: Path,
    *,
    build_context: Callable[[SQLiteReadConnection], dict],
    verify_scope: Callable[[SQLiteReadConnection, dict], None],
    decode: RecordDecoder,
) -> dict | None:
    with closing(open_owned_read_snapshot(path)) as connection:
        context = build_context(connection)
        row = connection.execute(
            "SELECT * FROM quick_scan_external_operation WHERE cache_key=?",
            (external_operation_cache_key(context),),
        ).fetchone()
        if row is not None:
            return decode(connection, row)
        verify_scope(connection, context)
        return None


def use_by_attempt(path: Path, attempt_id: str, decode: RecordDecoder) -> dict | None:
    with closing(open_owned_read_snapshot(path)) as connection:
        row = connection.execute(
            "SELECT * FROM quick_scan_external_use_intent WHERE attempt_id=?", (attempt_id,)
        ).fetchone()
        return None if row is None else decode(connection, row)
