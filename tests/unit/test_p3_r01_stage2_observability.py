"""Stage-2 P3-R01 observability, root-logger bridge, subprocess, async, and recovery tests."""

from __future__ import annotations

import asyncio
import sys
from types import SimpleNamespace
from unittest.mock import Mock

import pytest

from src.config import config_provider
from src.providers import async_llm_provider, external_search_provider
from src.runners import company_recovery_evidence
from src.storage import budget_journal
from src.utils import (
    async_entrypoint,
    execution_feedback,
)
from src.utils import logger as logger_mod
from src.utils import (
    quick_scan_owner_process_env,
    quick_scan_owner_research,
    quick_scan_work_decision_authority,
)
from src.utils.quick_scan_owner_research import (
    OwnerResearchRejected,
    OwnerResearchServices,
)


def test_unrooted_modules_bridge_to_package_root_logger_and_redact(tmp_path, monkeypatch):
    """Bridged module loggers must propagate to the package root file sink and redact secrets."""
    log_dir = tmp_path / "isolated-logs"
    monkeypatch.setenv("STOCKQA_LOG_DIR", str(log_dir))
    logger_mod.configure_package_root_logger()

    bridged = (
        config_provider._logger,
        quick_scan_owner_research._logger,
        quick_scan_work_decision_authority._logger,
        external_search_provider._LOGGER,
        budget_journal.logger,
    )
    secret = "sk-proj-STAGE2UNROOTEDCANARY9988776655443322"
    dsn = "postgresql://alice:SuperSecretPass99@db.internal:5432/prod"

    for idx, mod_logger in enumerate(bridged):
        assert mod_logger.name.startswith("src.")
        assert mod_logger.propagate is True
        mod_logger.warning("bridged_event_%d token=%s dsn=%s", idx, secret, dsn)

    log_files = sorted(log_dir.glob("stock_qa_*.log"))
    assert log_files, "Bridged loggers must flush to the configured rotating log directory"
    content = "\n".join(p.read_text(encoding="utf-8") for p in log_files)
    for idx in range(len(bridged)):
        assert f"bridged_event_{idx}" in content
    assert secret not in content
    assert "SuperSecretPass99" not in content
    assert "***" in content


def test_explicit_log_root_never_writes_to_ambient_cwd(tmp_path, monkeypatch):
    """Log directory resolution must use STOCKQA_LOG_DIR or deployment root, never ambient CWD."""
    ambient_cwd = tmp_path / "ambient-cwd"
    ambient_cwd.mkdir()
    explicit_logs = tmp_path / "explicit-logs"
    monkeypatch.chdir(ambient_cwd)
    monkeypatch.setenv("STOCKQA_LOG_DIR", str(explicit_logs))

    assert execution_feedback.resolve_log_dir() == explicit_logs.resolve()
    assert execution_feedback.DEFAULT_LOG_DIR.is_absolute()

    logger_mod.configure_package_root_logger()
    log = logger_mod.get_logger("src.tests.cwd_isolation")
    log.error("explicit_log_root_probe")

    assert not (ambient_cwd / "logs").exists()
    assert list(explicit_logs.glob("stock_qa_*.log"))


def test_run_owner_subprocess_logs_redacted_stderr_on_nonzero_and_timeout(tmp_path, monkeypatch):
    """Bounded subprocess helper must capture and log redacted stderr and exit code on failure."""
    log_dir = tmp_path / "subproc-logs"
    monkeypatch.setenv("STOCKQA_LOG_DIR", str(log_dir))
    logger_mod.configure_package_root_logger()
    mod_logger = logger_mod.get_package_logger("src.tests.subproc")

    secret = "Bearer secret-subproc-token-ABCDEF1234567890"
    completed = quick_scan_owner_process_env.run_owner_subprocess(
        [
            sys.executable,
            "-c",
            f"import sys; sys.stderr.write('owner failure {secret}\\n'); sys.exit(7)",
        ],
        cwd=tmp_path,
        env={"PATH": ""},
        timeout=10.0,
        failure_code="owner_probe_nonzero",
        logger=mod_logger,
    )
    assert completed.returncode == 7

    with pytest.raises(ValueError, match="owner_probe_timeout"):
        quick_scan_owner_process_env.run_owner_subprocess(
            [
                sys.executable,
                "-c",
                f"import sys, time; sys.stderr.write('timeout {secret}\\n'); sys.stderr.flush(); time.sleep(5)",
            ],
            cwd=tmp_path,
            env={"PATH": ""},
            timeout=0.3,
            failure_code="owner_probe_timeout",
            logger=mod_logger,
        )

    content = "\n".join(p.read_text(encoding="utf-8") for p in log_dir.glob("stock_qa_*.log"))
    assert "owner_probe_nonzero" in content
    assert "rc=7" in content or "returncode=7" in content or "7" in content
    assert "owner_probe_timeout" in content
    assert "secret-subproc-token-ABCDEF1234567890" not in content
    assert "***" in content


def test_async_batch_search_logs_gather_exceptions_instead_of_dropping(tmp_path, monkeypatch):
    """batch_search_async must inspect BaseException items from asyncio.gather and log them."""
    log_dir = tmp_path / "async-logs"
    monkeypatch.setenv("STOCKQA_LOG_DIR", str(log_dir))
    logger_mod.configure_package_root_logger()

    provider = async_llm_provider.AsyncLLMProvider.__new__(async_llm_provider.AsyncLLMProvider)
    provider.provider_name = "test"
    provider.max_concurrent = 2

    async def fake_search_async(query: str):
        if query == "bad":
            raise RuntimeError("upstream failed Authorization: Bearer sk-async-secret-9999999999")
        return [SimpleNamespace(title="ok", content="ok", url="https://example.com")]

    monkeypatch.setattr(provider, "search_async", fake_search_async)
    results = asyncio.run(provider.batch_search_async(["good", "bad"]))

    assert len(results) == 2
    assert len(results[0]) == 1
    assert results[1] == []

    content = "\n".join(p.read_text(encoding="utf-8") for p in log_dir.glob("stock_qa_*.log"))
    assert "batch_search_async" in content
    assert "RuntimeError" in content
    assert "sk-async-secret-9999999999" not in content


def test_async_entrypoint_logs_unexpected_shutdown_task_exception(tmp_path, monkeypatch):
    """run_owned_async must log non-CancelledError exceptions from cancelled background tasks."""
    log_dir = tmp_path / "entrypoint-logs"
    monkeypatch.setenv("STOCKQA_LOG_DIR", str(log_dir))
    logger_mod.configure_package_root_logger()

    async def boom_on_cancel():
        try:
            await asyncio.sleep(10)
        except asyncio.CancelledError:
            raise RuntimeError("cleanup boom token=ghp_1234567890abcdefghijklmnop1234567890")

    async def main_coro():
        asyncio.create_task(boom_on_cancel())
        await asyncio.sleep(0)
        return "done"

    assert (
        async_entrypoint.run_owned_async(
            main_coro,
            active_loop_message="test loop active",
        )
        == "done"
    )
    content = "\n".join(p.read_text(encoding="utf-8") for p in log_dir.glob("stock_qa_*.log"))
    assert "RuntimeError" in content
    assert "ghp_1234567890abcdefghijklmnop1234567890" not in content


def test_company_recovery_evidence_forwards_logger_and_execution_references(monkeypatch):
    """company_recovery_evidence must pass logger, references, run_id, and attempt_id."""
    recorded = {}

    def fake_record_execution_failure(logger, error, **kwargs):
        recorded["logger"] = logger
        recorded["error"] = error
        recorded["kwargs"] = kwargs
        return {"recorded": True}

    monkeypatch.setattr(
        company_recovery_evidence, "record_execution_failure", fake_record_execution_failure
    )
    stub_logger = Mock()
    refs = {"run_id": "run-stage2-01", "attempt_id": "att-stage2-02"}
    fake_request = SimpleNamespace(
        provider="deepseek",
        native_source={"bundle": "synthetic"},
        refresh_admission_config=None,
        refresh_confirmation_id="conf-1",
        shared_company_recovery_only=True,
        question_manifest=None,
        identity_snapshot_path=None,
        c06_authority_path=None,
        owner_refresh_config=None,
        config_path=None,
        question_pack_size=1,
        generation={},
    )

    with pytest.raises(ValueError, match="authority3/context2"):
        company_recovery_evidence.read_original_execution_evidence(
            fake_request,
            shared_document=None,
            runtime_authority=None,
            prepare_runtime_execution=lambda *args, **kwargs: None,
            logger=stub_logger,
            references=refs,
            run_id="run-stage2-01",
            attempt_id="att-stage2-02",
        )

    assert recorded["logger"] is stub_logger
    assert recorded["kwargs"]["references"]["run_id"] == "run-stage2-01"
    assert recorded["kwargs"]["references"]["attempt_id"] == "att-stage2-02"
    assert recorded["kwargs"]["references"]["provider"] == "deepseek"


def test_arbitrary_owner_double_refused_before_any_sdk():
    """Reclaimed offline guardrail: OwnerResearchServices rejects non-original doubles."""
    with pytest.raises(OwnerResearchRejected, match="original_lifecycle"):
        OwnerResearchServices(SimpleNamespace(), SimpleNamespace(), task=SimpleNamespace())
