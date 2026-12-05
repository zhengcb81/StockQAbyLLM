"""Standalone read-only deep diagnostics CLI for the Quick-Scan SQLite work ledger.

Opening QuickScanWorkStore performs only an O(1) schema/layout check so a single
corrupt historical record in Company A never blocks opening or scanning Company B.
Use this read-only doctor to inspect every historical table with per-row isolation.
"""

from __future__ import annotations

import json
import sys
from typing import Sequence

from src.storage.work_record_audit import diagnose_work_ledger as diagnose_work_ledger
from src.utils.logger import ObservedArgumentParser, cli_bootstrap, observed_command


@observed_command
def main(argv: Sequence[str] | None = None) -> int:
    parser = ObservedArgumentParser(
        description="Read-only deep integrity doctor for the Quick-Scan SQLite work ledger."
    )
    parser.add_argument("--ledger", required=True, help="Path to SQLite work ledger")
    args = parser.parse_args(argv)
    report = diagnose_work_ledger(args.ledger)
    sys.stdout.write(json.dumps(report, ensure_ascii=False, indent=2) + "\n")
    return 0 if report["ok"] else 1


if __name__ == "__main__":
    raise SystemExit(cli_bootstrap(main, entry_file="quick_scan_ledger_doctor.py"))
