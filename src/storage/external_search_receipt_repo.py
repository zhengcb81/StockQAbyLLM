"""Find registered native external operations in one read of their original ledger."""

from pathlib import Path
from typing import Sequence

from src.storage.sqlite_engine import ReadOnlySQLiteEngine
from src.storage.work_schema_program import validate_read_only_layout


def read_external_operation_presence(work_store: Path, operation_ids: Sequence[str]) -> list[bool]:
    """Project the receipt index for these IDs, without loading a search runner."""
    engine = ReadOnlySQLiteEngine(work_store, validate_read_only_layout)
    with engine.snapshot() as connection:
        return [
            connection.execute(
                "SELECT 1 FROM quick_scan_external_operation WHERE operation_id=?", (operation_id,)
            ).fetchone()
            is not None
            for operation_id in operation_ids
        ]
