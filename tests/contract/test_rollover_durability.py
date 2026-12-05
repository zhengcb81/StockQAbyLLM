"""Physical rollover durability compliance (R01..R05) and B-04 Win32 zero-window check."""

from __future__ import annotations

import os
import sys
from pathlib import Path

from src.utils.logger import DurableRotatingSink, get_package_logger
from src.utils.quick_scan_owner_process_env import run_owner_subprocess
from tools.anti_trick_gate_spec.compliance_rollover import assert_rollover_durability
from tools.anti_trick_gate_spec.fixtures import assert_no_new_console_windows

REPO_ROOT = Path(__file__).resolve().parents[2]


def _worker_env() -> dict[str, str]:
    env = dict(os.environ)
    existing = env.get("PYTHONPATH", "")
    root_str = str(REPO_ROOT)
    env["PYTHONPATH"] = f"{root_str}{os.pathsep}{existing}" if existing else root_str
    env["PYTHONUTF8"] = "1"
    return env


def test_rollover_durability_r01_through_r05(tmp_path):
    """Run all 5 physical rollover/persistence scenarios against StockQA's real log sink & CLI."""
    obs_dir = tmp_path / "feedback_obs"
    obs_dir.mkdir(parents=True, exist_ok=True)
    state_db = tmp_path / "feedback_state.sqlite"

    def writer_factory(log_path: Path, max_bytes: int):
        sink = DurableRotatingSink(
            path=log_path,
            max_bytes=max_bytes,
            backup_count=50,
            line_sep="\n",
            lock_timeout=10.0,
        )
        return sink.write_json_record

    def worker_cmd_factory(worker_idx: int, log_dir: Path, events_per_worker: int):
        worker_code = (
            "import os, sys; from pathlib import Path; "
            "from src.utils.logger import DurableRotatingSink; "
            "log_dir = Path(sys.argv[1]); worker = int(sys.argv[2]); count = int(sys.argv[3]); "
            "sink = DurableRotatingSink(path=log_dir / 'runtime.jsonl', max_bytes=2048, "
            "backup_count=50, line_sep='\\n', lock_timeout=10.0); "
            "pid = os.getpid(); pad = 'p' * 80; "
            "[sink.write_json_record({'pid': pid, 'seq': seq, 'worker': worker, 'pad': pad}) "
            "for seq in range(count)]"
        )
        cmd = [
            sys.executable,
            "-B",
            "-c",
            worker_code,
            str(log_dir),
            str(worker_idx),
            str(events_per_worker),
        ]
        return cmd, _worker_env()

    base_env = _worker_env()
    report = assert_rollover_durability(
        writer_factory=writer_factory,
        worker_cmd_factory=worker_cmd_factory,
        r05_success_cmd=[
            sys.executable,
            "-B",
            "-m",
            "src.utils.quick_scan_feedback_owner",
            "--observation-dir",
            str(obs_dir),
            "--log-dir",
            str(obs_dir),
            "--run-id",
            "probe-run-1",
            "--attempt-id",
            "probe-attempt-1",
            "runtime-history",
        ],
        r05_failure_cmd=[
            sys.executable,
            "-B",
            "-m",
            "src.utils.quick_scan_feedback_owner",
            "--state",
            str(state_db),
            "triage",
        ],
        r05_primary_env_var="STOCKQA_LOG_DIR",
        r05_fallback_env_var="STOCKQA_FALLBACK_LOG_DIR",
        r05_base_env=base_env,
        r05_cwd=REPO_ROOT,
        r05_stderr_mode="human",
        work_dir=tmp_path / "rollover_suite",
        max_bytes=2048,
        workers=2,
        events_per_worker=200,
        min_rotations=5,
    )
    assert report["passed"] is True


def test_b04_owner_subprocess_spawns_zero_visible_console_windows(tmp_path):
    """Exercise StockQA's bounded subprocess helper under B-04 Win32 zero-window monitoring."""
    obs_dir = tmp_path / "b04_obs"
    obs_dir.mkdir(parents=True, exist_ok=True)
    mod_logger = get_package_logger("src.tests.b04_window")

    def _run_children():
        completed = run_owner_subprocess(
            [
                sys.executable,
                "-B",
                "-m",
                "src.utils.quick_scan_feedback_owner",
                "--observation-dir",
                str(obs_dir),
                "--log-dir",
                str(obs_dir),
                "--run-id",
                "probe-run-1",
                "--attempt-id",
                "probe-attempt-1",
                "runtime-history",
            ],
            cwd=REPO_ROOT,
            env=_worker_env(),
            timeout=20.0,
            failure_code="b04_feedback_owner_failed",
            logger=mod_logger,
        )
        assert completed.returncode == 0
        return completed.returncode

    outcome = assert_no_new_console_windows(_run_children)
    assert outcome["new_visible_windows"] == 0
    if sys.platform == "win32":
        assert outcome["checked"] is True
