"""Opt-in P3-01E installed acceptance: build, isolate, install, and prove.

The dedicated driver (``tools/installed_acceptance/driver.py``) builds the
published wheel from an isolated source archive, installs it into a fresh
environment resolved only from an offline wheelhouse, then runs every
published command from empty directories against real local ledgers and the
frozen original receipt fixture.

The full run needs network access to PyPI (dependency resolution and the
build toolchain), so it is opt-in via ``STOCKQA_INSTALLED_ACCEPTANCE=1`` and
otherwise skips with the exact reason. The master controller reruns the same
driver unchanged on the synthesized SHA.
"""

from __future__ import annotations

import json
import os
import subprocess
import sys
from pathlib import Path

import pytest

REPO_ROOT = Path(__file__).resolve().parents[2]
DRIVER_PATH = REPO_ROOT / "tools" / "installed_acceptance" / "driver.py"
OPT_IN_ENV = "STOCKQA_INSTALLED_ACCEPTANCE"


def _opt_in() -> bool:
    return os.environ.get(OPT_IN_ENV) == "1"


pytestmark = pytest.mark.skipif(
    not _opt_in(),
    reason=f"set {OPT_IN_ENV}=1 to run the full installed acceptance (builds a wheel, "
    "resolves dependencies from PyPI, and runs all published commands)",
)


def test_full_installed_acceptance_proves_every_published_command(tmp_path):
    completed = subprocess.run(
        [
            sys.executable,
            "-B",
            str(DRIVER_PATH),
            "--repo-root",
            str(REPO_ROOT),
            "--out-dir",
            str(tmp_path / "acc"),
            "--keep",
        ],
        capture_output=True,
        timeout=1800,
    )
    tail = completed.stdout.decode("utf-8", errors="replace")[-2000:]
    assert completed.returncode == 0, tail
    summary = json.loads(completed.stdout.decode("utf-8").strip().splitlines()[-1])
    receipt = json.loads(Path(summary["receipt"]).read_text(encoding="utf-8"))
    commands = receipt["published_commands"]
    assert len(commands) == 18
    for name in commands:
        assert receipt["command_cases"].get(name), f"{name} never launched"
    failed = [case for case in receipt["cases"] if not case["ok"]]
    assert failed == [], json.dumps(failed, ensure_ascii=False)[:2000]
    assert (
        receipt["source_sha"]
        == subprocess.run(
            ["git", "rev-parse", "HEAD"], cwd=str(REPO_ROOT), capture_output=True, text=True
        ).stdout.strip()
    )
    assert receipt["wheel"]["sha256"]
    verify = receipt["phase_outputs"]["verify"]
    assert verify["installed_version"] == "0.1.0"
    assert verify["record_hashes_verified"] is True
    # Every installed distribution must come from this run's wheelhouse.
    assert "distributions outside the install source" not in json.dumps(receipt)


def test_full_installed_acceptance_defect_inventory_is_reviewed(tmp_path):
    """Recorded defects must be explicit, not silent exceptions."""
    completed = subprocess.run(
        [
            sys.executable,
            "-B",
            str(DRIVER_PATH),
            "--repo-root",
            str(REPO_ROOT),
            "--out-dir",
            str(tmp_path / "acc"),
            "--keep",
        ],
        capture_output=True,
        timeout=1800,
    )
    assert completed.returncode == 0
    receipt = json.loads(
        Path(
            json.loads(completed.stdout.decode("utf-8").strip().splitlines()[-1])["receipt"]
        ).read_text(encoding="utf-8")
    )
    for defect in receipt["defects"]:
        assert defect["id"] and defect["severity"] and defect["evidence"]
