"""Standalone read-only deep diagnostics for the Quick-Scan SQLite work ledger.

Opening QuickScanWorkStore performs only an O(1) schema/layout check so a single
corrupt historical record in Company A never blocks opening or scanning Company B.
Use this read-only doctor to inspect every historical table with per-row isolation.
"""

from __future__ import annotations

import argparse
import json
import sqlite3
import sys
from contextlib import closing
from pathlib import Path
from typing import Sequence

from src.storage.work_record_audit import audit_work_ledger_isolated


def diagnose_work_ledger(ledger_path: Path | str) -> dict:
    """Inspect every table in an existing work ledger without writing or creating files."""
    path = Path(ledger_path).resolve()
    if not path.is_file():
        raise FileNotFoundError(f"work ledger not found: {path}")
    uri = f"{path.as_uri()}?mode=ro"
    with closing(sqlite3.connect(uri, uri=True, isolation_level=None)) as connection:
        connection.row_factory = sqlite3.Row
        connection.execute("PRAGMA query_only=ON")
        connection.execute("BEGIN")
        try:
            report = audit_work_ledger_isolated(connection)
        finally:
            if connection.in_transaction:
                connection.execute("ROLLBACK")
    return {
        "protocol": "stockqa.quick_scan_ledger_doctor/1.0.0",
        "ledger_path": str(path),
        **report,
    }


def main(argv: Sequence[str] | None = None) -> int:
    parser = argparse.ArgumentParser(
        description="Read-only deep integrity doctor for the Quick-Scan SQLite work ledger."
    )
    parser.add_argument("--ledger", required=True, help="Path to SQLite work ledger")
    args = parser.parse_args(argv)
    report = diagnose_work_ledger(args.ledger)
    sys.stdout.write(json.dumps(report, ensure_ascii=False, indent=2) + "\n")
    return 0 if report["ok"] else 1


if __name__ == "__main__":
    raise SystemExit(main())
