"""Unit tests for SQA-02 typed validated StockQASettings, PEP 562 config package, and live env wiring."""

from __future__ import annotations

import dataclasses
import errno
import json
import math
import operator
import os
import subprocess
import sys
from pathlib import Path
from typing import Any, Mapping, cast
from unittest.mock import Mock

import pytest

import src.config as config_pkg
from src.config import settings as settings_mod
from src.config.settings import (
    DEFAULT_SETTINGS,
    LogRolloverSettings,
    ProviderEndpoints,
    RuntimeLimits,
    StateFilenames,
    StockQASettings,
)
from src.storage import atomic_output
from src.utils import execution_feedback
from tests.unit.test_external_search_provider import _permit, _provider, _response

REPO_ROOT = Path(__file__).resolve().parents[2]


def test_default_settings_match_all_legacy_module_constants() -> None:
    assert settings_mod.PROJECT_ROOT.is_absolute()
    assert settings_mod.LOG_DIR.is_absolute()
    assert settings_mod.DEFAULT_CONFIG_FILE == DEFAULT_SETTINGS.filenames.default_config_file
    assert settings_mod.DEFAULT_LLM_CONFIG_FILE == "llm_apis.json"
    assert settings_mod.DEFAULT_QUICK_SCAN_WORK_DB_FILENAME == "quick_scan_work.sqlite"
    assert settings_mod.DEFAULT_MAX_OUTPUT_TOKENS == 8192
    assert settings_mod.DEFAULT_WORK_LEASE_SECONDS == 600.0
    assert settings_mod.MAX_WORK_LEASE_SECONDS == 86400.0
    assert settings_mod.DEFAULT_LLM_BASE_URL == DEFAULT_SETTINGS.endpoints.default_llm_base_url
    assert settings_mod.MIMO_TOKEN_PLAN_BASE_URL == "https://token-plan-cn.xiaomimimo.com/"
    assert settings_mod.EXTERNAL_SEARCH_HTTP_TIMEOUT_SECONDS == 30.0
    assert settings_mod.SQLITE_READ_TIMEOUT_SECONDS == 30.0
    assert settings_mod.SQLITE_ACTION_TIMEOUT_SECONDS == 30.0
    assert settings_mod.SQLITE_WRITE_TIMEOUT_SECONDS == 120.0
    assert settings_mod.SQLITE_BUSY_TIMEOUT_MS == 120000
    assert settings_mod.DEFAULT_TIMEOUT == 60
    assert settings_mod.DEFAULT_MAX_RETRIES == 3
    assert settings_mod.DEFAULT_RETRY_DELAY == 2
    assert settings_mod.DEFAULT_BATCH_SIZE == 10
    assert settings_mod.MAX_TOKENS == 2000
    assert settings_mod.TEMPERATURE == 0.7
    assert settings_mod.SCORE_MIN == 1
    assert settings_mod.SCORE_MAX == 10
    assert settings_mod.DEFAULT_SCORE == 5
    assert settings_mod.JSON_INDENT == 4
    assert settings_mod.ENSURE_ASCII is False
    assert settings_mod.LOG_LEVEL == "INFO"
    assert settings_mod.DAILY_LOG_MAX_BYTES == 2 * 1024 * 1024
    assert settings_mod.LOG_BACKUP_COUNT == 5
    assert settings_mod.LOG_RECORD_MAX_CHARS == 2000
    assert settings_mod.SUBPROCESS_STDERR_WINDOW_BYTES == 8192
    assert settings_mod.FILE_LOCK_TIMEOUT_SECONDS == 10.0
    assert settings_mod.FILE_LOCK_MIN_TIMEOUT_SECONDS == 2.0
    assert settings_mod.FILE_LOCK_POLL_INTERVAL_SECONDS == 0.01


def test_config_package_pep562_dir_and_unknown_attr() -> None:
    exported = dir(config_pkg)
    for name in (
        "ConfigManager",
        "ConfigProvider",
        "JSONConfigManager",
        "create_config_provider",
    ):
        assert name in exported
        assert getattr(config_pkg, name) is not None
    with pytest.raises(AttributeError):
        getattr(config_pkg, "definitely_nonexistent_config_symbol")


def test_settings_dataclasses_and_endpoints_mapping_are_frozen() -> None:
    cfg = StockQASettings()
    with pytest.raises(dataclasses.FrozenInstanceError):
        setattr(cfg, "json_indent", 2)
    with pytest.raises(dataclasses.FrozenInstanceError):
        setattr(cfg.endpoints, "tavily_search", "https://example.test")
    with pytest.raises(dataclasses.FrozenInstanceError):
        setattr(cfg.limits, "max_output_tokens", 1024)
    with pytest.raises(dataclasses.FrozenInstanceError):
        setattr(cfg.filenames, "llm_apis_config", "other.json")
    with pytest.raises(dataclasses.FrozenInstanceError):
        setattr(cfg.logging, "backup_count", 9)

    mapping = cast(Any, cfg.endpoints.external_search_endpoints())
    with pytest.raises(TypeError):
        operator.setitem(mapping, "brave", "https://example.test")


@pytest.mark.parametrize(
    ("kwargs",),
    [
        ({"default_timeout_seconds": True},),
        ({"default_timeout_seconds": False},),
        ({"max_output_tokens": True},),
        ({"external_search_http_timeout_seconds": True},),
        ({"temperature": False},),
        ({"default_work_lease_seconds": True},),
        ({"sqlite_read_timeout_seconds": True},),
        ({"sqlite_busy_timeout_ms": False},),
        ({"atomic_replace_max_attempts": True},),
    ],
)
def test_runtime_limits_rejects_bool_as_int_or_float(kwargs: dict[str, Any]) -> None:
    with pytest.raises(ValueError, match="bool"):
        RuntimeLimits(**kwargs)


@pytest.mark.parametrize(
    ("kwargs",),
    [
        ({"temperature": math.nan},),
        ({"temperature": math.inf},),
        ({"temperature": -math.inf},),
        ({"temperature": 10**400},),
        ({"external_search_http_timeout_seconds": math.nan},),
        ({"external_search_http_timeout_seconds": math.inf},),
        ({"external_search_http_timeout_seconds": 10**400},),
        ({"default_work_lease_seconds": math.inf},),
        ({"max_work_lease_seconds": 10**400},),
        ({"sqlite_write_timeout_seconds": math.nan},),
        ({"sqlite_read_timeout_seconds": 10**400},),
        ({"atomic_replace_base_delay_seconds": math.nan},),
        ({"atomic_replace_max_delay_seconds": math.inf},),
        ({"atomic_replace_max_delay_seconds": 10**400},),
    ],
)
def test_runtime_limits_rejects_nan_inf_and_overflow_ints(kwargs: dict[str, Any]) -> None:
    with pytest.raises(ValueError, match="finite"):
        RuntimeLimits(**kwargs)


def test_runtime_limits_enforces_range_and_cross_field_bounds() -> None:
    with pytest.raises(ValueError):
        RuntimeLimits(max_output_tokens=0)
    with pytest.raises(ValueError):
        RuntimeLimits(temperature=2.5)
    with pytest.raises(ValueError):
        RuntimeLimits(default_work_lease_seconds=90000.0, max_work_lease_seconds=86400.0)
    with pytest.raises(ValueError):
        RuntimeLimits(
            atomic_replace_base_delay_seconds=1.0,
            atomic_replace_max_delay_seconds=0.5,
        )
    with pytest.raises(ValueError):
        RuntimeLimits(max_json_unwrap_layers=17)
    with pytest.raises(ValueError):
        RuntimeLimits(max_in_memory_response_bytes=512)


def test_provider_endpoints_and_state_filenames_and_log_rollover_validation() -> None:
    with pytest.raises(ValueError):
        ProviderEndpoints(default_llm_base_url="ftp://example.com/api")
    with pytest.raises(ValueError):
        ProviderEndpoints(brave_search="https://example.com/path with spaces")
    with pytest.raises(ValueError):
        ProviderEndpoints(tavily_search="")

    with pytest.raises(ValueError):
        StateFilenames(llm_apis_config="../llm_apis.json")
    with pytest.raises(ValueError):
        StateFilenames(quick_scan_work_db="sub/quick_scan_work.sqlite")
    with pytest.raises(ValueError):
        StateFilenames(default_config_file="sub\\config.txt")

    with pytest.raises(ValueError):
        LogRolloverSettings(log_level="VERBOSE")
    with pytest.raises(ValueError):
        LogRolloverSettings(daily_log_max_bytes=cast(Any, True))
    with pytest.raises(ValueError):
        LogRolloverSettings(file_lock_timeout_seconds=1.0, file_lock_min_timeout_seconds=2.0)
    with pytest.raises(ValueError):
        LogRolloverSettings(file_lock_poll_interval_seconds=math.nan)
    with pytest.raises(ValueError, match="finite"):
        LogRolloverSettings(file_lock_timeout_seconds=cast(Any, 10**400))
    with pytest.raises(ValueError):
        LogRolloverSettings(fallback_log_dir=cast(Any, "/not/a/path/object"))

    with pytest.raises(ValueError):
        StockQASettings(min_question_length=50, max_question_length=10)
    with pytest.raises(ValueError):
        StockQASettings(score_min=1, score_max=10, default_score=11)
    with pytest.raises(ValueError):
        StockQASettings(ensure_ascii=cast(Any, 1))


def test_from_env_parses_all_live_wired_overrides(tmp_path: Path) -> None:
    primary = tmp_path / "primary_logs"
    fallback = tmp_path / "fallback_logs"
    parsed = StockQASettings.from_env(
        {
            "STOCKQA_LOG_DIR": str(primary),
            "STOCKQA_FALLBACK_LOG_DIR": str(fallback),
            "STOCKQA_ATOMIC_REPLACE_MAX_ATTEMPTS": "4",
            "STOCKQA_EXTERNAL_SEARCH_TIMEOUT": "15.5",
        }
    )
    assert parsed.log_dir == primary
    assert parsed.logging.fallback_log_dir == fallback
    assert parsed.limits.atomic_replace_max_attempts == 4
    assert parsed.limits.external_search_http_timeout_seconds == 15.5


@pytest.mark.parametrize(
    ("env_key", "bad_value"),
    [
        ("STOCKQA_ATOMIC_REPLACE_MAX_ATTEMPTS", "\uff14"),  # fullwidth ４
        ("STOCKQA_ATOMIC_REPLACE_MAX_ATTEMPTS", "\u0661\u0662"),  # Arabic-Indic ١٢
        ("STOCKQA_ATOMIC_REPLACE_MAX_ATTEMPTS", "1_0"),
        ("STOCKQA_ATOMIC_REPLACE_MAX_ATTEMPTS", "true"),
        ("STOCKQA_ATOMIC_REPLACE_MAX_ATTEMPTS", "0"),
        ("STOCKQA_ATOMIC_REPLACE_MAX_ATTEMPTS", "-2"),
        ("STOCKQA_ATOMIC_REPLACE_MAX_ATTEMPTS", "3.0"),
        ("STOCKQA_ATOMIC_REPLACE_MAX_ATTEMPTS", 123),
        ("STOCKQA_ATOMIC_REPLACE_MAX_ATTEMPTS", False),
        ("STOCKQA_EXTERNAL_SEARCH_TIMEOUT", "\u0663.\u0665"),  # Arabic-Indic ٣.٥
        ("STOCKQA_EXTERNAL_SEARCH_TIMEOUT", "nan"),
        ("STOCKQA_EXTERNAL_SEARCH_TIMEOUT", "inf"),
        ("STOCKQA_EXTERNAL_SEARCH_TIMEOUT", "-inf"),
        ("STOCKQA_EXTERNAL_SEARCH_TIMEOUT", "Infinity"),
        ("STOCKQA_EXTERNAL_SEARCH_TIMEOUT", "1e400"),
        ("STOCKQA_EXTERNAL_SEARCH_TIMEOUT", "0"),
        ("STOCKQA_EXTERNAL_SEARCH_TIMEOUT", "-5"),
        ("STOCKQA_EXTERNAL_SEARCH_TIMEOUT", "1_0.5"),
        ("STOCKQA_EXTERNAL_SEARCH_TIMEOUT", 30),
        ("STOCKQA_LOG_DIR", "   "),
        ("STOCKQA_LOG_DIR", "\t"),
        ("STOCKQA_LOG_DIR", "/tmp/bad\npath"),
        ("STOCKQA_LOG_DIR", "/tmp/bad\x00path"),
        ("STOCKQA_LOG_DIR", 123),
        ("STOCKQA_LOG_DIR", Path("/x")),
        ("STOCKQA_LOG_DIR", False),
        ("STOCKQA_FALLBACK_LOG_DIR", "   "),
        ("STOCKQA_FALLBACK_LOG_DIR", "/tmp/bad\rpath"),
        ("STOCKQA_FALLBACK_LOG_DIR", 456),
        ("STOCKQA_FALLBACK_LOG_DIR", Path("/y")),
    ],
)
def test_from_env_rejects_non_str_blank_paths_unicode_digits_and_nonfinite(
    env_key: str, bad_value: Any
) -> None:
    raw_env = cast(Mapping[str, str], {env_key: bad_value})
    with pytest.raises(ValueError):
        StockQASettings.from_env(raw_env)


def test_live_env_vars_are_dynamically_consumed_end_to_end(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    primary_logs = tmp_path / "dyn_primary"
    fallback_logs = tmp_path / "dyn_fallback"
    monkeypatch.setenv("STOCKQA_LOG_DIR", str(primary_logs))
    monkeypatch.setenv("STOCKQA_FALLBACK_LOG_DIR", str(fallback_logs))
    assert execution_feedback.resolve_log_dir() == primary_logs
    assert execution_feedback.resolve_fallback_log_dir() == fallback_logs

    # Dynamic STOCKQA_ATOMIC_REPLACE_MAX_ATTEMPTS controls live atomic_output retry ceiling
    monkeypatch.setenv("STOCKQA_ATOMIC_REPLACE_MAX_ATTEMPTS", "2")
    target = tmp_path / "dyn_atomic.json"
    attempts = 0
    sleeps: list[float] = []

    def always_win32(src: os.PathLike[str] | str, dst: os.PathLike[str] | str) -> None:
        nonlocal attempts
        attempts += 1
        err = PermissionError(errno.EACCES, "locked")
        setattr(err, "winerror", 32)
        raise err

    monkeypatch.setattr(atomic_output.os, "replace", always_win32)
    monkeypatch.setattr(atomic_output.time, "sleep", sleeps.append)
    with pytest.raises(PermissionError):
        atomic_output.atomic_write_bytes(target, b"body")
    assert attempts == 2
    assert len(sleeps) == 1

    # Dynamic STOCKQA_EXTERNAL_SEARCH_TIMEOUT flows to ExternalSearchProvider HTTP request
    monkeypatch.setenv("STOCKQA_EXTERNAL_SEARCH_TIMEOUT", "17.25")
    ext_dir = tmp_path / "ext"
    ext_dir.mkdir()
    provider = _provider(ext_dir, monkeypatch, "brave")
    permit = _permit(ext_dir, provider)
    session = Mock()
    payload = json.dumps(
        {
            "web": {
                "results": [
                    {
                        "title": "Fixture Corp",
                        "url": "https://fixture.example/ir",
                        "description": "Published margin",
                        "page_age": "2026-10-01",
                    }
                ]
            }
        }
    ).encode("utf-8")
    session.request.return_value = _response(payload)
    monkeypatch.setattr(
        "src.providers.external_search_provider.http_client_manager.get_metered_sync_session",
        lambda: session,
    )
    provider.fetch(permit, query="Fixture", top_k=2, locale="en-US")
    assert session.request.call_args.kwargs["timeout"] == 17.25


def test_invalid_external_search_timeout_fails_before_consuming_send_permit(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    ext_dir = tmp_path / "ext_bad_timeout"
    ext_dir.mkdir()
    provider = _provider(ext_dir, monkeypatch, "brave")
    permit = _permit(ext_dir, provider)
    consume_calls = 0
    real_consume = permit.consume_for_post

    def spy_consume() -> None:
        nonlocal consume_calls
        consume_calls += 1
        real_consume()

    monkeypatch.setattr(permit, "consume_for_post", spy_consume)
    session = Mock()
    monkeypatch.setattr(
        "src.providers.external_search_provider.http_client_manager.get_metered_sync_session",
        lambda: session,
    )
    monkeypatch.setenv("STOCKQA_EXTERNAL_SEARCH_TIMEOUT", "not-a-number")

    with pytest.raises(ValueError, match="STOCKQA_EXTERNAL_SEARCH_TIMEOUT") as exc_info:
        provider.fetch(permit, query="Fixture", top_k=2, locale="en-US")

    assert type(exc_info.value) is ValueError
    assert consume_calls == 0
    assert session.request.call_count == 0
    # Verify the underlying one-shot permit is genuinely still unconsumed.
    real_consume()


@pytest.mark.parametrize(
    "statement",
    [
        "import src.utils.logger; import src.config.settings",
        "import src.config.settings; import src.utils.logger",
        "import src.utils._execution_file_lock; import src.storage.atomic_output",
        (
            "from src.config import ConfigManager, ConfigProvider, "
            "JSONConfigManager, create_config_provider"
        ),
    ],
)
def test_fresh_process_import_order_has_no_circular_import(tmp_path: Path, statement: str) -> None:
    env = {
        "PYTHONPATH": str(REPO_ROOT),
        "PYTHONUTF8": "1",
        "STOCKQA_LOG_DIR": str(tmp_path / "logs"),
    }
    proc = subprocess.run(
        [sys.executable, "-B", "-c", statement],
        cwd=str(tmp_path),
        env=env,
        stdin=subprocess.DEVNULL,
        capture_output=True,
        text=True,
        encoding="utf-8",
        errors="replace",
        creationflags=getattr(subprocess, "CREATE_NO_WINDOW", 0),
        timeout=30,
    )
    assert proc.returncode == 0, proc.stderr
