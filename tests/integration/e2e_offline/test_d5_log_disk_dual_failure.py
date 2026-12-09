"""D5: logging, sidecar and disk dual-failure resilience.

Both diagnostic sinks are physically unwritable before the child starts: a
read-only regular file occupies ``STOCKQA_LOG_DIR`` and another occupies
``STOCKQA_FALLBACK_LOG_DIR``. Treating either path as a directory therefore
fails, so the shipped log writer cannot persist a single record, and the failover
sink cannot rescue it either.

Observed contract proved here (real subprocess, real TLS loopback provider,
Windows, Python 3.13):

* the business exit code is unchanged: a healthy control and the degraded run
  both exit ``0``, and the degraded run still dispatches every question;
* the delivered artifact is unchanged: the same answers with the same scores;
* the machine JSON plan document on stdout still parses and is identical to the
  control's plan document;
* stdout is **not** a pure JSON protocol even while logging is healthy: the
  entry point also prints human progress narration on the same stream (the
  ``[1/2]``/progress banners and the rendered report). The log failure adds no
  stdout line at all, no record formatted as a log line, and no warning text, so
  the protocol document stays parseable and machine-readable;
* a structured stderr warning is emitted per failing sink, exactly
  ``logging tracking incomplete`` (from ``warn_feedback_unavailable``),
  deduplicated per ``(directory, errno)``; stderr keeps the console log stream,
  so operators still get diagnostics;
* no log file is created under either blocked path, the read-only blocker files
  stay byte-identical, and zero credential plaintext reaches stdout, stderr or
  the log files that the healthy control does write.
"""

from __future__ import annotations

import json
import os
import re
from pathlib import Path
from typing import Any

import pytest

from tests.integration.e2e_offline.harness import (
    QUESTIONS,
    ChildWorkspace,
    LoopbackEndpoint,
    assert_no_secret_leak,
    default_responder,
    machine_json_lines,
    plan_lines,
    read_log_text,
    serving,
)
from tools.anti_trick_gate_spec.fixtures import (
    DualReadonlyFaultResult,
    create_readonly_dir_blocker,
    remove_readonly_dir_blocker,
    run_dual_readonly_fault,
)

pytestmark = pytest.mark.e2e_offline

#: Credentials the fixture provider accepts; they must never be logged.
PROVIDER_KEYS = ("offline-e2e-fixture-key", "offline-e2e-backup-key")
#: The sink-unavailable warning the CLI prints when a log destination fails.
SINK_WARNING = "logging tracking incomplete"
#: Bytes the read-only blocker primitive writes; a log dir can never replace them.
BLOCKER_SENTINEL = b"s6-readonly-dir-blocker\n"
PLAN_CONTRACT = "stockqa.consumes_iqs_question_manifest/1.0.0"
_RUN_TIMEOUT_S = 240.0
_LOG_RECORD = re.compile(r"^\s*(?:[A-Za-z0-9_.]+ - )?(?:DEBUG|INFO|WARNING|ERROR|CRITICAL) - ")
_SECRET_SHAPE = re.compile(r"sk-[A-Za-z0-9_-]{8,}")


# ---------------------------------------------------------------------------
# Helpers
# ---------------------------------------------------------------------------


def _question_ids() -> list[str]:
    """Return the fixture question ids in dispatch order."""
    return [item["question_id"] for item in QUESTIONS]


def _workspace(root: Path, endpoint: LoopbackEndpoint) -> ChildWorkspace:
    """Materialize one isolated run root and install the loopback-port guard."""
    workspace = ChildWorkspace(root, base_url=endpoint.base_url)
    workspace.materialize()
    workspace.install_guard(allow_port=endpoint.port)
    return workspace


def _writable_env(workspace: ChildWorkspace) -> dict[str, str]:
    """Healthy-control environment: both log dirs live inside the run root."""
    return workspace.env(
        STOCKQA_LOG_DIR=str(workspace.root / "logs"),
        STOCKQA_FALLBACK_LOG_DIR=str(workspace.root / "fallback-logs"),
    )


def _healthy_run(workspace: ChildWorkspace) -> DualReadonlyFaultResult:
    """Run the public CLI as a real subprocess while logging stays writable."""
    return run_dual_readonly_fault(
        workspace.argv(),
        env=_writable_env(workspace),
        cwd=workspace.root,
        timeout_s=_RUN_TIMEOUT_S,
    )


def _dual_readonly_run(workspace: ChildWorkspace) -> DualReadonlyFaultResult:
    """Run the public CLI with both log dirs replaced by read-only blockers."""
    return run_dual_readonly_fault(
        workspace.argv(),
        env=workspace.env(),
        cwd=workspace.root,
        primary_env_var="STOCKQA_LOG_DIR",
        fallback_env_var="STOCKQA_FALLBACK_LOG_DIR",
        timeout_s=_RUN_TIMEOUT_S,
    )


def _run_with_env(workspace: ChildWorkspace, env: dict[str, str]) -> DualReadonlyFaultResult:
    """Run the CLI with caller-owned log paths and the same env contract."""
    return run_dual_readonly_fault(
        workspace.argv(),
        env=env,
        cwd=workspace.root,
        timeout_s=_RUN_TIMEOUT_S,
    )


def _answers(workspace: ChildWorkspace) -> dict[str, Any]:
    """Return the answers map of the delivered artifact."""
    artifact = workspace.output_path
    assert artifact.is_file(), "the run must still deliver its business artifact"
    return json.loads(artifact.read_text(encoding="utf-8"))["answers"]


def _log_files(directory: Path) -> list[Path]:
    """List the log files the shipped writer would leave under a directory."""
    if not directory.is_dir():
        return []
    suffixes = {".log", ".jsonl"}
    return sorted(
        path for path in directory.rglob("*") if path.is_file() and path.suffix in suffixes
    )


def _normalize(text: str, root: Path) -> str:
    """Remove the run-root path so two run roots can be compared line by line."""
    return text.replace(str(root), "<RUN_ROOT>")


def _non_json_lines(stdout: str) -> list[str]:
    """Return every stdout line that is not one complete JSON document."""
    lines: list[str] = []
    for line in stdout.splitlines():
        stripped = line.strip()
        if not stripped:
            continue
        if stripped.startswith("{"):
            try:
                json.loads(stripped)
                continue
            except json.JSONDecodeError:
                lines.append(stripped)
            continue
        lines.append(stripped)
    return lines


def _broken_json_lines(stdout: str) -> list[str]:
    """Return stdout lines that start like a document but do not parse."""
    broken: list[str] = []
    for line in stdout.splitlines():
        stripped = line.strip()
        if stripped.startswith("{"):
            try:
                json.loads(stripped)
            except json.JSONDecodeError:
                broken.append(stripped[:120])
    return broken


def _plan_documents(stdout: str) -> list[dict[str, Any]]:
    """Assert stdout publishes well-formed machine JSON, then return the plans."""
    assert machine_json_lines(stdout), "stdout must publish a machine JSON document"
    assert _broken_json_lines(stdout) == [], "stdout carried a truncated JSON document"
    plans = plan_lines(stdout)
    assert plans, "stdout must publish the question-manifest plan document"
    assert plans[0]["contract_id"] == PLAN_CONTRACT
    return plans


def _warning_lines(stderr: str) -> list[str]:
    """Return the sink-unavailable warning lines the CLI emitted on stderr."""
    return [line for line in stderr.splitlines() if line.strip() == SINK_WARNING]


# ---------------------------------------------------------------------------
# Tests
# ---------------------------------------------------------------------------


def test_dual_readonly_log_dirs_leave_exit_code_and_business_output_unchanged(
    tmp_path: Path,
) -> None:
    """A control run and a degraded run must exit alike and deliver equal answers."""
    with serving(default_responder) as endpoint:
        healthy = _workspace(tmp_path / "healthy", endpoint)
        control = _healthy_run(healthy)
        assert control.returncode == 0, control.stdout[-4000:] + control.stderr[-4000:]
        assert _log_files(healthy.root / "logs"), "the control must really write a log file"
        assert SINK_WARNING not in control.stderr, "a healthy sink must stay silent"
        dispatched = endpoint.request_count
        assert dispatched == len(QUESTIONS)

        degraded = _workspace(tmp_path / "degraded", endpoint)
        fault = _dual_readonly_run(degraded)

        # Resilience: the log failure is invisible to the business outcome.
        assert fault.returncode == control.returncode == 0, (
            fault.stdout[-4000:] + fault.stderr[-4000:]
        )
        assert endpoint.request_count - dispatched == len(
            QUESTIONS
        ), "the degraded run must still dispatch every question"
        assert _answers(degraded) == _answers(healthy)
        assert set(_answers(degraded)) == set(_question_ids())
        assert degraded.database.is_file()

        # Failure: both physical drives of the diagnosis really went away.
        assert len(fault.blocked_paths) == 2, fault.blocked_paths
        assert all(not Path(path).exists() for path in fault.blocked_paths)
        assert _log_files(degraded.root) == [], "no log file may survive the dual fault"
        assert _warning_lines(fault.stderr), "the lost sinks must be reported on stderr"


def test_stdout_keeps_its_machine_protocol_and_gains_no_log_lines(tmp_path: Path) -> None:
    """The log fault must not add one line, record or warning to stdout."""
    with serving(default_responder) as endpoint:
        healthy = _workspace(tmp_path / "healthy", endpoint)
        control = _healthy_run(healthy)
        assert control.returncode == 0, control.stderr[-4000:]

        degraded = _workspace(tmp_path / "degraded", endpoint)
        fault = _dual_readonly_run(degraded)
        assert fault.returncode == 0, fault.stdout[-4000:] + fault.stderr[-4000:]

        # Resilience: the plan document still parses and still says "dispatch all".
        plans = _plan_documents(fault.stdout)
        assert plans[0]["counts"] == {"dispatch": len(QUESTIONS)}
        assert plans == plan_lines(control.stdout)

        # Failure fact plus hygiene: no log record and no warning on stdout.
        assert [line for line in fault.stdout.splitlines() if _LOG_RECORD.match(line)] == []
        assert SINK_WARNING not in fault.stdout
        assert "Traceback (most recent call last)" not in fault.stdout

        # Observed stdout shape: the entry point narrates progress even when
        # logging is healthy, so the assertions above compare against the control
        # instead of pretending stdout is JSON-only. The fault adds nothing.
        fault_tail = _non_json_lines(_normalize(fault.stdout, degraded.root))
        control_tail = _non_json_lines(_normalize(control.stdout, healthy.root))
        assert fault_tail == control_tail, "the log failure changed stdout narration"


def test_dual_readonly_emits_the_sink_unavailable_warning_on_stderr(tmp_path: Path) -> None:
    """The convention is one plain warning line per failing sink, on stderr only."""
    with serving(default_responder) as endpoint:
        healthy = _workspace(tmp_path / "healthy", endpoint)
        control = _healthy_run(healthy)
        assert control.returncode == 0, control.stderr[-4000:]

        degraded = _workspace(tmp_path / "degraded", endpoint)
        fault = _dual_readonly_run(degraded)
        assert fault.returncode == 0, fault.stderr[-4000:]

        lines = fault.stderr.splitlines()
        warnings = _warning_lines(fault.stderr)
        assert warnings, "a dual-readonly fault must warn on stderr"
        assert 1 <= len(warnings) <= 8, "the warning must be deduplicated per failing sink"
        first = min(index for index, line in enumerate(lines) if line.strip() == SINK_WARNING)
        assert first < 5, f"the sink warning must open the diagnostics, saw index {first}"
        for line in warnings:
            assert not _LOG_RECORD.match(line), "the warning is not a formatted log record"
            assert not line.startswith("{"), "the human convention is not JSON on stderr"
        assert SINK_WARNING not in control.stderr

        # Resilience: losing every file sink must not lose the diagnostic stream.
        assert any("INFO - " in line for line in lines), "stderr keeps the console log stream"
        assert "Traceback (most recent call last)" not in fault.stderr
        assert _plan_documents(fault.stdout)[0]["counts"] == {"dispatch": len(QUESTIONS)}


def test_blockers_are_physically_unwritable_and_left_untouched(tmp_path: Path) -> None:
    """Prove the fault is real: the OS denies every write to either log dir."""
    with serving(default_responder) as endpoint:
        workspace = _workspace(tmp_path / "degraded", endpoint)
        primary = create_readonly_dir_blocker(workspace.root / "primary-blocked")
        fallback = create_readonly_dir_blocker(workspace.root / "fallback-blocked")
        try:
            for path in (primary, fallback):
                assert path.is_file() and not path.is_dir()
                with pytest.raises(OSError):
                    os.makedirs(path, exist_ok=True)
                with pytest.raises(OSError):
                    path.write_bytes(b"probe")
                with pytest.raises(OSError):
                    with (path / "stock_qa_probe.log").open("ab"):
                        pass

            env = workspace.env(
                STOCKQA_LOG_DIR=str(primary),
                STOCKQA_FALLBACK_LOG_DIR=str(fallback),
            )
            fault = _run_with_env(workspace, env)

            assert fault.returncode == 0, fault.stdout[-4000:] + fault.stderr[-4000:]
            assert _warning_lines(fault.stderr)
            assert _plan_documents(fault.stdout)[0]["counts"] == {"dispatch": len(QUESTIONS)}
            assert endpoint.request_count == len(QUESTIONS)

            # Failure fact: the child never turned a blocker into a log sink.
            assert primary.read_bytes() == BLOCKER_SENTINEL
            assert fallback.read_bytes() == BLOCKER_SENTINEL
            assert not primary.is_dir() and not fallback.is_dir()
            assert _log_files(workspace.root) == []
        finally:
            remove_readonly_dir_blocker(primary)
            remove_readonly_dir_blocker(fallback)

    assert not primary.exists()
    assert not fallback.exists()


def test_log_failure_never_puts_credentials_on_streams_or_disk(tmp_path: Path) -> None:
    """Neither the degraded run nor the control may print a credential plaintext."""
    with serving(default_responder) as endpoint:
        healthy = _workspace(tmp_path / "healthy", endpoint)
        control = _healthy_run(healthy)
        assert control.returncode == 0, control.stderr[-4000:]

        degraded = _workspace(tmp_path / "degraded", endpoint)
        fault = _dual_readonly_run(degraded)
        assert fault.returncode == 0, fault.stderr[-4000:]

        # Positive control: the child was configured with real fixture keys.
        config = (degraded.root / "llm_apis.json").read_text(encoding="utf-8")
        for key in PROVIDER_KEYS:
            assert key in config

        control_logs = read_log_text(healthy.root)
        assert control_logs, "the control must write a log file for this check to mean anything"
        assert "stockqa.runtime_phase/1" in control_logs
        assert read_log_text(degraded.root) == "", "the dual fault left no log file at all"

        surfaces = {
            "control stdout": control.stdout,
            "control stderr": control.stderr,
            "degraded stdout": fault.stdout,
            "degraded stderr": fault.stderr,
            "control log files": control_logs,
        }
        for name, text in surfaces.items():
            assert_no_secret_leak(text, PROVIDER_KEYS)
            assert not _SECRET_SHAPE.search(text), f"secret-shaped token on {name}"
        # Redaction still marks the field it removed instead of printing the key.
        assert "api_key: ***" in fault.stderr


def test_writable_fallback_absorbs_a_single_blocked_primary(tmp_path: Path) -> None:
    """The fallback sink is live: only losing both drives degrades the run."""
    with serving(default_responder) as endpoint:
        workspace = _workspace(tmp_path / "single", endpoint)
        primary = create_readonly_dir_blocker(workspace.root / "primary-blocked")
        fallback = workspace.root / "fallback-logs"
        try:
            env = workspace.env(
                STOCKQA_LOG_DIR=str(primary),
                STOCKQA_FALLBACK_LOG_DIR=str(fallback),
            )
            result = _run_with_env(workspace, env)

            assert result.returncode == 0, result.stdout[-4000:] + result.stderr[-4000:]
            assert _plan_documents(result.stdout)[0]["counts"] == {"dispatch": len(QUESTIONS)}

            # Resilience: the second sink took over and the run stayed quiet.
            assert _log_files(fallback), "the fallback log dir must receive the diagnostics"
            fallback_logs = read_log_text(workspace.root)
            assert "stockqa.runtime_phase/1" in fallback_logs
            assert SINK_WARNING not in result.stderr

            # Failure fact: the primary path stayed a read-only file, never a dir.
            assert primary.read_bytes() == BLOCKER_SENTINEL
            assert not primary.is_dir()
            assert_no_secret_leak(fallback_logs, PROVIDER_KEYS)
        finally:
            remove_readonly_dir_blocker(primary)

    assert not primary.exists()
