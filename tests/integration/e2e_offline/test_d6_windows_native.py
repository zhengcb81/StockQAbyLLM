"""D6: Windows-native semantics proven by real processes on both platforms.

Four operator-visible Windows behaviours matter here: launching the CLI must
never flash a console window, a long run root containing ``#`` and ``%`` must
still reach SQLite and the published artifact, two independent OS processes
rotating one log must lose nothing, and the atomic publisher must never retry a
permanent ``WinError 5`` while it must retry a transient sharing violation.

Every test in this module executes on Linux and Windows. Windows-only
assertions are guarded by ``sys.platform`` *inside* the test, and the Linux
branch asserts the shipped classification contract for the equivalent errno, so
the module stays green on both platforms with zero skips and no platform-gated
markers.
"""

from __future__ import annotations

import errno
import json
import os
import sqlite3
import subprocess
import sys
import threading
from pathlib import Path

import pytest

from src.config.settings import (
    ATOMIC_REPLACE_MAX_ATTEMPTS,
    resolve_atomic_replace_max_attempts_from_env,
)
from src.storage import atomic_output
from src.utils import logger as stockqa_logger
from tests.integration.e2e_offline.harness import (
    QUESTIONS,
    ChildWorkspace,
    default_responder,
    serving,
)
from tools.anti_trick_gate_spec.fixtures import (
    assert_no_new_console_windows,
    run_multiprocess_rotation_race,
)

pytestmark = pytest.mark.e2e_offline

#: Rotation race shape. ``backup_count`` is far above the number of rollovers
#: the race can produce, so a missing event can only be a real race loss.
ROTATION_LOG_NAME = "events.jsonl"
ROTATION_MAX_BYTES = 4096
ROTATION_BACKUP_COUNT = 40
ROTATION_EVENTS_PER_WORKER = 200
ROTATION_WORKERS = 2
ROTATION_MIN_ARCHIVES = 5

#: A run root at least this long still keeps every child artifact below the
#: legacy ``MAX_PATH`` of 260: this runner reports ``LongPathsEnabled`` = 0, so
#: the production CLI itself cannot be handed a longer absolute path.
LONG_PATH_MIN = 200
LONG_PATH_SEGMENTS = 4

WORKER_SCRIPT = Path(__file__).with_name("_rotation_worker.py")
REPO_ROOT = Path(__file__).resolve().parents[3]

_ATOMIC_PROBE = """
import json
import sys

repo_root, target, max_attempts, base_delay = sys.argv[1:5]
sys.path.insert(0, repo_root)

from src.storage.atomic_output import atomic_write_bytes

attempts = []


def _hook(event, _args):
    if event == "os.rename":
        attempts.append(1)


sys.addaudithook(_hook)
print("READY", flush=True)
outcome, detail = "ok", None
try:
    atomic_write_bytes(
        target,
        b"probe-payload",
        max_attempts=int(max_attempts),
        base_delay=float(base_delay),
        max_delay=float(base_delay),
    )
except OSError as error:
    outcome = "raised"
    detail = {
        "type": type(error).__name__,
        "winerror": getattr(error, "winerror", None),
        "errno": error.errno,
    }
print(json.dumps({"attempts": len(attempts), "outcome": outcome, "error": detail}))
"""


def _hidden_console_kwargs() -> dict[str, int]:
    """Spawn helper processes without a console window on Windows."""
    return {"creationflags": int(getattr(subprocess, "CREATE_NO_WINDOW", 0))}


def _win_oserror(winerror: int) -> PermissionError:
    """Return an error that carries a Windows error code on either host OS.

    ``winerror`` is a native attribute on Windows and a plain instance
    attribute elsewhere; the shipped classifiers read it in both cases.
    """
    error = PermissionError(errno.EIO, f"synthetic winerror {winerror}")
    setattr(error, "winerror", winerror)
    return error


def _hash_percent_root(tmp_path: Path) -> Path:
    """Create a deep run root whose directory names contain ``#`` and ``%``."""
    root = tmp_path
    fixed = len(str(tmp_path)) + LONG_PATH_SEGMENTS
    width = max(16, min(44, (LONG_PATH_MIN - fixed) // LONG_PATH_SEGMENTS))
    for index in range(LONG_PATH_SEGMENTS):
        label = f"level{index}#pct%-"
        root = root / (label + "n" * max(1, width - len(label)) + "-z")
    if len(str(root)) < LONG_PATH_MIN:
        root = root / ("tail#pct%-" + "n" * 12)
    return root


def _probe_command(target: Path, *, max_attempts: int, base_delay: float) -> list[str]:
    """Command line running the shipped atomic publisher in a fresh process."""
    return [
        sys.executable,
        "-B",
        "-c",
        _ATOMIC_PROBE,
        str(REPO_ROOT),
        str(target),
        str(max_attempts),
        str(base_delay),
    ]


def _probe_payload(process: subprocess.Popen[str]) -> dict[str, object]:
    """Complete a probe child and return the verdict it printed."""
    output, errors = process.communicate(timeout=120.0)
    assert process.returncode == 0, errors[-2000:]
    payload = json.loads(output.strip().splitlines()[-1])
    assert isinstance(payload, dict), payload
    return payload


def _run_atomic_probe(target: Path, *, max_attempts: int, base_delay: float) -> dict[str, object]:
    """Run the shipped atomic publisher in a child process and report attempts."""
    completed = subprocess.run(
        _probe_command(target, max_attempts=max_attempts, base_delay=base_delay),
        cwd=str(REPO_ROOT),
        stdin=subprocess.DEVNULL,
        capture_output=True,
        text=True,
        encoding="utf-8",
        errors="replace",
        timeout=120.0,
        **_hidden_console_kwargs(),
    )
    assert completed.returncode == 0, completed.stderr[-2000:]
    payload = json.loads(completed.stdout.strip().splitlines()[-1])
    assert isinstance(payload, dict), payload
    return payload


def _start_atomic_probe(
    target: Path, *, max_attempts: int, base_delay: float
) -> subprocess.Popen[str]:
    """Start the atomic publisher in a child process and stop at its READY line."""
    return subprocess.Popen(
        _probe_command(target, max_attempts=max_attempts, base_delay=base_delay),
        cwd=str(REPO_ROOT),
        stdin=subprocess.DEVNULL,
        stdout=subprocess.PIPE,
        stderr=subprocess.PIPE,
        text=True,
        encoding="utf-8",
        errors="replace",
        **_hidden_console_kwargs(),
    )


def _real_replace_error(source: Path, target: Path) -> OSError:
    """Perform one real failing ``os.replace`` and return the OS error raised."""
    source.write_bytes(b"source-payload")
    with pytest.raises(OSError) as raised:
        os.replace(source, target)
    return raised.value


def _rotation_worker_command(index: int, log_dir: Path, events: int) -> list[str]:
    """Command line starting one independent rotation worker process."""
    return [
        sys.executable,
        "-B",
        str(WORKER_SCRIPT),
        "--log-dir",
        str(log_dir),
        "--worker",
        str(index),
        "--events",
        str(events),
        "--max-bytes",
        str(ROTATION_MAX_BYTES),
        "--backup-count",
        str(ROTATION_BACKUP_COUNT),
    ]


def test_real_cli_launch_creates_zero_new_visible_console_windows(tmp_path: Path) -> None:
    """A real CLI run must not create a single new visible window."""
    workspace = ChildWorkspace(tmp_path, base_url="https://127.0.0.1:0")
    with serving(default_responder) as endpoint:
        workspace.base_url = endpoint.base_url
        workspace.materialize()
        workspace.install_guard(allow_port=endpoint.port)

        observation = assert_no_new_console_windows(workspace.run)

        completed = observation["result"]
        assert isinstance(completed, subprocess.CompletedProcess)
        assert completed.returncode == 0, completed.stdout[-4000:] + completed.stderr[-4000:]
        assert endpoint.request_count == len(QUESTIONS), "the watched run must be the real one"
        assert workspace.output_path.exists()
        assert workspace.database.exists()

    assert observation["platform"] == sys.platform
    assert observation["new_visible_windows"] == 0
    if sys.platform == "win32":
        assert observation["checked"] is True, "Win32 EnumWindows polling must have run"
        assert int(observation["polls"]) >= 1, "the window poller must have sampled the run"
    else:
        # No Win32 window enumeration exists here; the same real run above is
        # the assertion, and it must not silently report a Windows-style check.
        assert observation["checked"] is False


def test_hash_percent_long_run_root_round_trips_sqlite_and_output(tmp_path: Path) -> None:
    """``#``/``%`` and a long nested root must not break SQLite or file IO."""
    run_root = _hash_percent_root(tmp_path)
    run_length = len(str(run_root))
    assert run_length >= LONG_PATH_MIN, run_root
    if sys.platform == "win32":
        assert run_length < 260, "the run root must leave room below the legacy MAX_PATH"

    workspace = ChildWorkspace(run_root, base_url="https://127.0.0.1:0")
    with serving(default_responder) as endpoint:
        workspace.base_url = endpoint.base_url
        workspace.materialize()
        workspace.install_guard(allow_port=endpoint.port)

        completed = workspace.run()
        assert completed.returncode == 0, completed.stdout[-4000:] + completed.stderr[-4000:]
        assert endpoint.request_count == len(QUESTIONS)
        assert "#" in str(workspace.database)
        assert "%" in str(workspace.database)

        document = json.loads(workspace.output_path.read_text(encoding="utf-8"))
        assert set(document["answers"]) == {item["question_id"] for item in QUESTIONS}

        with sqlite3.connect(workspace.database) as connection:
            assert connection.execute("PRAGMA integrity_check").fetchone()[0] == "ok"
            counted = connection.execute(
                "SELECT COUNT(*) FROM quick_scan_budget_attempt"
            ).fetchone()
        assert counted[0] == len(QUESTIONS)

        probe = run_root / "probe#%.txt"
        probe.write_text("hash and percent survive", encoding="utf-8", newline="\n")
        assert probe.read_text(encoding="utf-8") == "hash and percent survive"

        assert workspace.network_attempts == []
        assert workspace.real_home_accesses == []

    if sys.platform == "win32":
        longest = max(len(str(path)) for path in run_root.rglob("*"))
        assert longest < 260, "every child artifact must stay below the legacy MAX_PATH"


def test_two_real_processes_racing_rotation_lose_zero_events(tmp_path: Path) -> None:
    """Two OS processes rotating one log concurrently must lose no event."""
    log_dir = tmp_path / "rotation-race"
    result = run_multiprocess_rotation_race(
        _rotation_worker_command,
        log_dir,
        workers=ROTATION_WORKERS,
        events_per_worker=ROTATION_EVENTS_PER_WORKER,
        timeout_s=120.0,
    )

    expected_total = ROTATION_WORKERS * ROTATION_EVENTS_PER_WORKER
    expected_keys = {
        (pid, seq) for pid in result.worker_pids for seq in range(ROTATION_EVENTS_PER_WORKER)
    }
    observed_keys = [(record["pid"], record["seq"]) for record in result]

    assert len(observed_keys) == expected_total, "every written event must be cold-readable"
    assert set(observed_keys) == expected_keys, "cold read lost or invented an event"
    assert len(set(observed_keys)) == expected_total, "cold read observed duplicates"
    assert {record["pid"] for record in result} == set(result.worker_pids)
    assert result.corrupt_lines == (), "rotation must never emit a partial JSON line"
    assert result.primary_files == (ROTATION_LOG_NAME,)
    assert len(result.archive_files) >= ROTATION_MIN_ARCHIVES, result.archive_files
    assert (log_dir / f"{ROTATION_LOG_NAME}.lock").exists(), "no cross-process lock was used"

    if sys.platform == "win32":
        assert result.orphan_pids == (), "a rotation worker left a surviving child PID"
    else:
        for pid in result.worker_pids:
            assert not Path(f"/proc/{pid}").exists(), f"worker {pid} survived the race"


def test_winerror5_existing_directory_is_permanent_and_never_retried(tmp_path: Path) -> None:
    """A directory destination is a permanent fault: one attempt, no retry sleep."""
    occupied = tmp_path / "occupied-target"
    occupied.mkdir()

    payload = _run_atomic_probe(occupied, max_attempts=5, base_delay=0.2)

    assert payload["attempts"] == 1, "a permanent replacement fault must not be retried"
    assert payload["outcome"] == "raised"
    error = payload["error"]
    assert isinstance(error, dict)
    if sys.platform == "win32":
        assert error["winerror"] == 5
        assert error["type"] == "PermissionError"
    else:
        # The POSIX equivalent of the same refusal: replacing a file over a
        # directory. It carries no winerror, so the shipped classifier must
        # reach the same "permanent, do not retry" verdict by the other branch.
        assert error["winerror"] is None
        assert error["errno"] in {errno.EISDIR, errno.ENOTEMPTY, errno.EACCES}
    assert occupied.is_dir(), "a refused replacement must leave the destination untouched"
    assert list(tmp_path.glob(".stockqa-*.tmp")) == []

    real_error = _real_replace_error(tmp_path / "probe-source.bin", occupied)
    assert atomic_output._is_transient_windows_replace_error(real_error, occupied) is False
    assert atomic_output._is_transient_windows_replace_error(_win_oserror(5), occupied) is False
    plain_file = tmp_path / "plain-target.bin"
    assert atomic_output._is_transient_windows_replace_error(_win_oserror(5), plain_file) is True
    assert atomic_output._is_transient_windows_replace_error(_win_oserror(32), plain_file) is True
    assert atomic_output._is_transient_windows_replace_error(_win_oserror(33), plain_file) is True
    assert atomic_output._is_transient_windows_replace_error(_win_oserror(2), plain_file) is False

    assert ATOMIC_REPLACE_MAX_ATTEMPTS >= 1
    assert resolve_atomic_replace_max_attempts_from_env({}) == ATOMIC_REPLACE_MAX_ATTEMPTS
    override = {"STOCKQA_ATOMIC_REPLACE_MAX_ATTEMPTS": "3"}
    assert resolve_atomic_replace_max_attempts_from_env(override) == 3
    with pytest.raises(ValueError):
        resolve_atomic_replace_max_attempts_from_env({"STOCKQA_ATOMIC_REPLACE_MAX_ATTEMPTS": "0"})


def test_sharing_violation_is_transient_and_retried_within_bound(tmp_path: Path) -> None:
    """A real sharing violation is retried and bounded, never a permanent fault."""
    locked = tmp_path / "locked-target.bin"
    locked.write_bytes(b"original")

    # A share-denying handle in this process blocks the child publisher's
    # rename: real cross-process contention, not an injected fault.
    holder = locked.open("rb")
    try:
        # The handle survives every attempt of a two-attempt writer, so the
        # configured retry bound is what stops the publisher.
        payload = _run_atomic_probe(locked, max_attempts=2, base_delay=0.2)
    finally:
        holder.close()
    if sys.platform == "win32":
        assert payload["outcome"] == "raised"
        assert payload["attempts"] == 2, "the retry bound must bound the attempts"
        error = payload["error"]
        assert isinstance(error, dict)
        assert error["winerror"] in {5, 32, 33}, error
        assert locked.read_bytes() == b"original", "a failed publish changed the artifact"
        assert list(tmp_path.glob(".stockqa-*.tmp")) == []
    else:
        # Without Windows sharing semantics an open handle does not block a
        # replacement, so the very first attempt must succeed.
        assert payload["outcome"] == "ok"
        assert payload["attempts"] == 1

    transient_target = tmp_path / "transient-target.bin"
    transient_target.write_bytes(b"stale")
    transient_holder = transient_target.open("rb")
    process = _start_atomic_probe(transient_target, max_attempts=8, base_delay=1.0)
    try:
        assert process.stdout is not None
        assert process.stdout.readline().strip() == "READY"
        # Release the handle between the first and the second attempt, so a
        # real retry - not the bound - is what completes the publish.
        timer = threading.Timer(0.5, transient_holder.close)
        timer.start()
        try:
            retried = _probe_payload(process)
        finally:
            timer.join(timeout=10.0)
    finally:
        transient_holder.close()
        if process.poll() is None:
            process.kill()
            process.wait(timeout=30.0)
    assert retried["outcome"] == "ok"
    assert transient_target.read_bytes() == b"probe-payload"
    if sys.platform == "win32":
        assert retried["attempts"] >= 2, "a transient violation must be retried, not abandoned"
        assert retried["attempts"] <= 8
    else:
        assert retried["attempts"] == 1

    transient_errors = (
        [_win_oserror(5), _win_oserror(32), _win_oserror(33)]
        if sys.platform == "win32"
        else [OSError(errno.EBUSY, "device busy"), OSError(errno.EAGAIN, "try again")]
    )
    permanent_errors = (
        [_win_oserror(2), OSError(errno.ENOSPC, "disk full")]
        if sys.platform == "win32"
        else [OSError(errno.ENOSPC, "disk full"), FileNotFoundError(errno.ENOENT, "gone")]
    )
    for error in transient_errors:
        assert stockqa_logger._is_transient_rollover_error(error) is True
    for error in permanent_errors:
        assert stockqa_logger._is_transient_rollover_error(error) is False
    assert stockqa_logger._is_transient_rollover_error(PermissionError(errno.EACCES, "denied"))

    # The same real OS refusal seen by both shipped classifiers: the log writer
    # is winerror-first (so Windows sharing codes are transient for it), while
    # the atomic publisher additionally proves the target is not a directory.
    rollover_dir = tmp_path / "rollover-directory"
    rollover_dir.mkdir()
    rollover_error = _real_replace_error(tmp_path / "rollover-source.bin", rollover_dir)
    assert stockqa_logger._is_transient_rollover_error(rollover_error) is (sys.platform == "win32")
    assert atomic_output._is_transient_windows_replace_error(rollover_error, rollover_dir) is False
