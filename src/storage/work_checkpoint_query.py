"""Select and verify a work checkpoint using its owner's existing read transaction."""

import sqlite3

from src.interfaces.quick_scan_work_values import (
    NativeCheckpointReadError,
    WorkConflictError,
    validate_safe_identifier,
)
from src.interfaces.sqlite_reader import SQLiteReadConnection
from src.storage.checkpoint_repo import read_native_checkpoint
from src.storage.research_checkpoint_repo import validate_saved_research_checkpoint
from src.storage.work_item_repo import read_work_item
from src.utils.quick_scan_provided_context import api_provided_context_read_sources


def read_verified_checkpoint(
    connection: SQLiteReadConnection, row: sqlite3.Row, *, validate_status: bool = True
) -> dict:
    return read_native_checkpoint(
        connection,
        row,
        read_provided_sources=api_provided_context_read_sources,
        validate_research=validate_saved_research_checkpoint,
        validate_status=validate_status,
    )


def read_answer_checkpoint(
    connection: SQLiteReadConnection,
    work_item_id: str,
    *,
    allow_research: bool = False,
    for_recovery: bool = False,
) -> dict | None:
    """Read the original checkpoint through the same validation for both callers.

    Recovery retains the failed row's identity for the authoritative cold result.
    Direct readers continue to receive the store's original validation error.
    """
    validate_safe_identifier(work_item_id, "work_item_id")
    read_work_item(connection, work_item_id)
    row = connection.execute(
        "SELECT c.*,w.*,a.attempt_id AS bound_attempt_id "
        "FROM answer_checkpoint c JOIN work_item w ON w.work_item_id=c.work_item_id "
        "LEFT JOIN attempt a ON a.attempt_id=c.attempt_id WHERE c.work_item_id=?",
        (work_item_id,),
    ).fetchone()
    if row is None:
        return None
    if row["checkpoint_schema_version"] == 3 and not allow_research:
        raise WorkConflictError("research_only_checkpoint_does_not_satisfy_verified_search")
    try:
        return read_verified_checkpoint(connection, row)
    except (ValueError, KeyError, sqlite3.Error) as error:
        if not for_recovery:
            raise
        raise NativeCheckpointReadError(work_item_id, row["attempt_id"]) from error
