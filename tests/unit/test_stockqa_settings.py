"""Unit tests for SQA-02 typed validated StockQASettings and backward-compatible constants."""

from __future__ import annotations

import dataclasses
import math
import subprocess
import sys
from pathlib import Path

import pytest

from src.config import settings as settings_mod
from src.config.settings import (
    DEFAULT_SETTINGS,
    LogRolloverSettings,
    ProviderEndpoints,
    RuntimeLimits,
    StateFilenames,
    StockQASettings,
)

REPO_ROOT = Path(__file__).resolve().parents[2]


def test_default_settings_match_all_legacy_module_constants() -> None:
    assert settings_mod.DEFAULT_CONFIG_FILE == DEFAULT_SETTINGS.filenames.default_config_file
    assert settings_mod.DEFAULT_LLM_CONFIG_FILE == "llm_apis.json"
    assert settings_mod.DEFAULT_QUICK_SCAN_WORK_DB_FILENAME == "quick_scan_work.sqlite"
    assert settings_mod.DEFAULT_MAX_OUTPUT_TOKENS == 8192
    assert settings_mod.DEFAULT_WORK_LEASE_SECONDS == 600.0
    assert settings_mod.MAX_WORK_LEASE_SECONDS == 86400.0
    assert settings_mod.DEFAULT_LLM_BASE_URL == DEFAULT_SETTINGS.endpoints.default_llm_base_url
    assert settings_mod.MIMO_TOKEN_PLAN_BASE_URL == "https://token-plan-cn.xiaomimimo.com/"
    assert settings_mod.EXTERNAL_SEARCH_HTTP_TIMEOUT_SECONDS == 30.0
    assert settings_mod.SQLITE_READ_TIMEOUT_SECONDS == 5.0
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


def test_settings_dataclasses_and_endpoints_mapping_are_frozen() -> None:
    cfg = StockQASettings()
    with pytest.raises(dataclasses.FrozenInstanceError):
        cfg.json_indent = 2  # type: ignore[misc]
    with pytest.raises(dataclasses.FrozenInstanceError):
        cfg.endpoints.tavily_search = "https://example.test"  # type: ignore[misc]
    with pytest.raises(dataclasses.FrozenInstanceError):
        cfg.limits.max_output_tokens = 1024  # type: ignore[misc]
    with pytest.raises(dataclasses.FrozenInstanceError):
        cfg.filenames.llm_apis_config = "other.json"  # type: ignore[misc]
    with pytest.raises(dataclasses.FrozenInstanceError):
        cfg.logging.backup_count = 9  # type: ignore[misc]

    mapping = cfg.endpoints.external_search_endpoints()
    with pytest.raises(TypeError):
        mapping["brave"] = "https://example.test"  # type: ignore[index]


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
def test_runtime_limits_rejects_bool_as_int_or_float(kwargs: dict) -> None:
    with pytest.raises(ValueError, match="bool"):
        RuntimeLimits(**kwargs)


@pytest.mark.parametrize(
    ("kwargs",),
    [
        ({"temperature": math.nan},),
        ({"temperature": math.inf},),
        ({"temperature": -math.inf},),
        ({"external_search_http_timeout_seconds": math.nan},),
        ({"external_search_http_timeout_seconds": math.inf},),
        ({"default_work_lease_seconds": math.inf},),
        ({"sqlite_write_timeout_seconds": math.nan},),
        ({"atomic_replace_base_delay_seconds": math.nan},),
        ({"atomic_replace_max_delay_seconds": math.inf},),
    ],
)
def test_runtime_limits_rejects_nan_and_inf(kwargs: dict) -> None:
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
        RuntimeLimits(atomic_replace_base_delay_seconds=1.0, atomic_replace_max_delay_seconds=0.5)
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
        LogRolloverSettings(daily_log_max_bytes=True)  # type: ignore[arg-type]
    with pytest.raises(ValueError):
        LogRolloverSettings(file_lock_timeout_seconds=1.0, file_lock_min_timeout_seconds=2.0)
    with pytest.raises(ValueError):
        LogRolloverSettings(file_lock_poll_interval_seconds=math.nan)

    with pytest.raises(ValueError):
        StockQASettings(min_question_length=50, max_question_length=10)
    with pytest.raises(ValueError):
        StockQASettings(score_min=1, score_max=10, default_score=11)
    with pytest.raises(ValueError):
        StockQASettings(ensure_ascii=1)  # type: ignore[arg-type]


def test_from_env_parses_valid_ascii_overrides() -> None:
    parsed = StockQASettings.from_env(
        {
            "STOCKQA_MAX_OUTPUT_TOKENS": "4096",
            "STOCKQA_DEFAULT_TIMEOUT": "45",
            "STOCKQA_EXTERNAL_SEARCH_TIMEOUT": "15.5",
            "STOCKQA_WORK_LEASE_SECONDS": "300",
            "STOCKQA_SQLITE_READ_TIMEOUT": "7.5",
            "STOCKQA_SQLITE_BUSY_TIMEOUT_MS": "60000",
            "STOCKQA_LOG_LEVEL": "warning",
            "STOCKQA_LOG_BACKUP_COUNT": "8",
            "STOCKQA_LOG_LOCK_TIMEOUT": "12.5",
            "STOCKQA_LLM_CONFIG_FILE": "custom_apis.json",
            "STOCKQA_WORK_DB_FILENAME": "custom_work.sqlite",
            "STOCKQA_ENSURE_ASCII": "true",
        }
    )
    assert parsed.limits.max_output_tokens == 4096
    assert parsed.limits.default_timeout_seconds == 45
    assert parsed.limits.external_search_http_timeout_seconds == 15.5
    assert parsed.limits.default_work_lease_seconds == 300.0
    assert parsed.limits.sqlite_read_timeout_seconds == 7.5
    assert parsed.limits.sqlite_busy_timeout_ms == 60000
    assert parsed.logging.log_level == "WARNING"
    assert parsed.logging.backup_count == 8
    assert parsed.logging.file_lock_timeout_seconds == 12.5
    assert parsed.filenames.llm_apis_config == "custom_apis.json"
    assert parsed.filenames.quick_scan_work_db == "custom_work.sqlite"
    assert parsed.ensure_ascii is True


@pytest.mark.parametrize(
    ("env_key", "bad_value"),
    [
        ("STOCKQA_MAX_OUTPUT_TOKENS", "\uff18\uff11\uff19\uff12"),  # fullwidth ８１９２
        ("STOCKQA_MAX_OUTPUT_TOKENS", "\u0661\u0662\u0663"),  # Arabic-Indic ١٢٣
        ("STOCKQA_MAX_OUTPUT_TOKENS", "1_000"),
        ("STOCKQA_MAX_OUTPUT_TOKENS", "true"),
        ("STOCKQA_DEFAULT_TIMEOUT", "10.0"),
        ("STOCKQA_EXTERNAL_SEARCH_TIMEOUT", "\u0663.\u0665"),  # Arabic-Indic ٣.٥
        ("STOCKQA_EXTERNAL_SEARCH_TIMEOUT", "nan"),
        ("STOCKQA_EXTERNAL_SEARCH_TIMEOUT", "inf"),
        ("STOCKQA_EXTERNAL_SEARCH_TIMEOUT", "-inf"),
        ("STOCKQA_EXTERNAL_SEARCH_TIMEOUT", "Infinity"),
        ("STOCKQA_EXTERNAL_SEARCH_TIMEOUT", "1e400"),
        ("STOCKQA_WORK_LEASE_SECONDS", "1_00.5"),
        ("STOCKQA_ENSURE_ASCII", "\uff11"),  # fullwidth １
        ("STOCKQA_ENSURE_ASCII", "maybe"),
    ],
)
def test_from_env_rejects_unicode_digits_nan_inf_and_invalid_literals(
    env_key: str, bad_value: str
) -> None:
    with pytest.raises(ValueError):
        StockQASettings.from_env({env_key: bad_value})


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
