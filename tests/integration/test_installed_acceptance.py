"""Deployment tests for the isolated StockQA wheel on Linux and Windows."""

import json
import os
import subprocess
import sys
from pathlib import Path

import pytest

from tools.installed_acceptance.capture import capture_run

REPO_ROOT = Path(__file__).resolve().parents[2]
DRIVER_PATH = REPO_ROOT / "tools" / "installed_acceptance" / "driver.py"
pytestmark = pytest.mark.installed_distribution


@pytest.fixture(scope="module")
def installed_receipt(tmp_path_factory):
    work = tmp_path_factory.mktemp("stockqa-wheel")
    options = {"creationflags": getattr(subprocess, "CREATE_NO_WINDOW", 0)}
    revision = subprocess.check_output(
        ["git", "rev-parse", "HEAD"], cwd=REPO_ROOT, text=True, **options
    ).strip()
    capture_run(
        [
            sys.executable,
            "-B",
            str(DRIVER_PATH),
            "--repo-root",
            str(REPO_ROOT),
            "--source-sha",
            revision,
            "--out-dir",
            str(work),
        ],
        cwd=REPO_ROOT,
        work=work,
        destination=os.environ.get("STOCKQA_INSTALL_RECEIPT"),
    )
    receipt = json.loads((work / "acceptance_receipt.json").read_bytes())
    assert receipt["source_sha"] == revision
    assert [item.name for item in work.iterdir()] == ["acceptance_receipt.json"]
    return receipt


def test_full_installed_acceptance_proves_every_published_command(installed_receipt):
    receipt = installed_receipt
    commands = receipt["published_commands"]
    assert commands
    assert set(receipt["command_cases"]) == set(commands)
    assert all(receipt["command_cases"][name] for name in commands)
    assert all(case["ok"] for case in receipt["cases"])
    assert (
        receipt["wheel"]["sha256"] and receipt["phase_outputs"]["verify"]["record_hashes_verified"]
    )
    assert receipt["phase_outputs"]["verify"]["installed_version"]
    assert "distributions outside the install source" not in json.dumps(receipt)


def test_full_installed_acceptance_defect_inventory_is_reviewed(installed_receipt):
    assert installed_receipt["defects"] == []
    assert installed_receipt["restored_dirs"]
