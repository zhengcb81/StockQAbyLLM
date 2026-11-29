"""The native schema can verify an actual historical ledger without the application."""

import json
import os
import subprocess
import sys
from pathlib import Path

from tests.unit.test_readonly_legacy_budget_capabilities import uncertain

ROOT = Path(__file__).resolve().parents[2]


def test_frozen_native_schema_reads_original_ledger_from_a_detached_process(tmp_path):
    original, policy = uncertain(tmp_path)
    before = original.path.read_bytes()
    native = """
import json
from contextlib import closing
from pathlib import Path
import sys
from src.storage.sqlite_engine import open_owned_read_connection
from src.storage.work_schema_program import verify_work_ledger_layout
with closing(open_owned_read_connection(Path(sys.argv[1]))) as connection:
    version = connection.execute('PRAGMA user_version').fetchone()[0]
    verify_work_ledger_layout(connection, schema_version=version)
    recorded = connection.execute(
        'SELECT status, reserved_cost_micros, request_counted FROM quick_scan_budget_attempt '
        'WHERE budget_attempt_id=?', ('DISPATCH_legacy_unknown',)
    ).fetchone()
    assert recorded is not None
    print(json.dumps(dict(recorded)))
assert not any(name.startswith('src.utils.quick_scan_') for name in sys.modules)
"""
    result = subprocess.run(
        [sys.executable, "-B", "-c", native, str(original.path)],
        cwd=tmp_path,
        env={**os.environ, "PYTHONPATH": str(ROOT)},
        stdin=subprocess.DEVNULL,
        capture_output=True,
        text=True,
        timeout=30,
        creationflags=getattr(subprocess, "CREATE_NO_WINDOW", 0),
    )
    assert result.returncode == 0, result.stderr
    record = json.loads(result.stdout)
    status = original.get_quick_scan_budget_status(policy["policy_id"])
    assert record == {
        "status": "outcome_uncertain",
        "reserved_cost_micros": status["reserved_micros"],
        "request_counted": status["requests"],
    }
    assert original.path.read_bytes() == before
