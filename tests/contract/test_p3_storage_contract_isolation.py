import os
import subprocess
import sys
from pathlib import Path

import pytest


@pytest.mark.parametrize(
    "module",
    (
        "src.interfaces.dispatch_context",
        "src.interfaces.execution_evidence",
        "src.interfaces.model_resolution",
        "src.interfaces.quick_scan_owner_refresh",
        "src.interfaces.quick_scan_work_values",
        "src.interfaces.search_controls",
        "src.interfaces.search_provider",
        "src.interfaces.transport_outcome",
        "src.interfaces.work_store_ports",
    ),
)
def test_contract_loads_without_runtime_or_io_modules(tmp_path, module):
    env = dict(os.environ)
    env["PYTHONPATH"] = str(Path(__file__).resolve().parents[2])
    program = """
import importlib
import sys
class RejectRuntime:
    def find_spec(self, fullname, path=None, target=None):
        forbidden = ("src.storage", "src.providers", "src.utils", "src.runners",
                     "sqlite3", "requests", "urllib.request", "httpx", "aiohttp")
        if any(fullname == name or fullname.startswith(name + ".") for name in forbidden):
            raise RuntimeError("dependency crosses contract boundary: " + fullname)
sys.meta_path.insert(0, RejectRuntime())
importlib.import_module(sys.argv[1])
"""
    result = subprocess.run(
        [sys.executable, "-B", "-c", program, module],
        env=env,
        cwd=tmp_path,
        capture_output=True,
        stdin=subprocess.DEVNULL,
        creationflags=getattr(subprocess, "CREATE_NO_WINDOW", 0),
        timeout=20,
        check=False,
    )
    assert result.returncode == 0, result.stderr.decode(errors="replace")
