"""配置常量和默认设置。

该模块定义了系统的默认配置、强类型不可变设置对象与严格环境变量解析。
"""

from __future__ import annotations

import math
import os
import re
from dataclasses import dataclass, field
from pathlib import Path
from types import MappingProxyType
from typing import Any, Mapping
from urllib.parse import urlsplit

# 项目根目录
PROJECT_ROOT = Path(__file__).parent.parent.parent

_ASCII_INT_RE = re.compile(r"^[+-]?[0-9]+$")
_ASCII_FLOAT_RE = re.compile(r"^[+-]?(?:[0-9]+(?:\.[0-9]+)?|\.[0-9]+)(?:[eE][+-]?[0-9]+)?$")
_VALID_LOG_LEVELS = frozenset({"DEBUG", "INFO", "WARNING", "ERROR", "CRITICAL"})


def _validate_int(
    value: Any,
    name: str,
    *,
    min_value: int | None = None,
    max_value: int | None = None,
) -> int:
    if type(value) is not int:
        raise ValueError(f"{name} must be an int (bool is not allowed), got {type(value).__name__}")
    if min_value is not None and value < min_value:
        raise ValueError(f"{name} must be >= {min_value}, got {value}")
    if max_value is not None and value > max_value:
        raise ValueError(f"{name} must be <= {max_value}, got {value}")
    return value


def _validate_float(
    value: Any,
    name: str,
    *,
    min_value: float | None = None,
    max_value: float | None = None,
    strictly_positive: bool = False,
) -> float:
    if isinstance(value, bool) or not isinstance(value, (int, float)):
        raise ValueError(
            f"{name} must be a finite number (bool is not allowed), got {type(value).__name__}"
        )
    numeric = float(value)
    if not math.isfinite(numeric):
        raise ValueError(f"{name} must be finite, got {value!r}")
    if strictly_positive and numeric <= 0.0:
        raise ValueError(f"{name} must be > 0, got {numeric}")
    if min_value is not None and numeric < min_value:
        raise ValueError(f"{name} must be >= {min_value}, got {numeric}")
    if max_value is not None and numeric > max_value:
        raise ValueError(f"{name} must be <= {max_value}, got {numeric}")
    return numeric


def _validate_bool(value: Any, name: str) -> bool:
    if type(value) is not bool:
        raise ValueError(f"{name} must be a bool, got {type(value).__name__}")
    return value


def _validate_non_empty_str(value: Any, name: str) -> str:
    if type(value) is not str or not value.strip():
        raise ValueError(f"{name} must be a non-empty string")
    return value


def _validate_http_url(value: Any, name: str) -> str:
    text = _validate_non_empty_str(value, name)
    if text != text.strip() or any(ord(ch) < 32 or ch.isspace() for ch in text):
        raise ValueError(f"{name} must not contain whitespace or control characters")
    parsed = urlsplit(text)
    if parsed.scheme not in {"http", "https"} or not parsed.netloc:
        raise ValueError(f"{name} must be a valid http(s) URL, got {text!r}")
    return text


def _validate_filename(value: Any, name: str) -> str:
    text = _validate_non_empty_str(value, name)
    if (
        text != text.strip()
        or "/" in text
        or "\\" in text
        or text in {".", ".."}
        or ".." in Path(text).parts
        or any(ord(ch) < 32 for ch in text)
    ):
        raise ValueError(f"{name} must be a plain filename without path separators, got {text!r}")
    return text


def _validate_path(value: Any, name: str) -> Path:
    if isinstance(value, Path):
        return value
    raise ValueError(f"{name} must be a pathlib.Path, got {type(value).__name__}")


def _parse_env_int(
    raw: str,
    name: str,
    *,
    min_value: int | None = None,
    max_value: int | None = None,
) -> int:
    if type(raw) is not str:
        raise ValueError(f"{name} environment value must be a string")
    stripped = raw.strip()
    if not stripped or not stripped.isascii() or _ASCII_INT_RE.fullmatch(stripped) is None:
        raise ValueError(f"{name} must be an ASCII integer string, got {raw!r}")
    return _validate_int(int(stripped), name, min_value=min_value, max_value=max_value)


def _parse_env_float(
    raw: str,
    name: str,
    *,
    min_value: float | None = None,
    max_value: float | None = None,
    strictly_positive: bool = False,
) -> float:
    if type(raw) is not str:
        raise ValueError(f"{name} environment value must be a string")
    stripped = raw.strip()
    if not stripped or not stripped.isascii() or _ASCII_FLOAT_RE.fullmatch(stripped) is None:
        raise ValueError(f"{name} must be a finite ASCII number string, got {raw!r}")
    return _validate_float(
        float(stripped),
        name,
        min_value=min_value,
        max_value=max_value,
        strictly_positive=strictly_positive,
    )


def _parse_env_bool(raw: str, name: str) -> bool:
    if type(raw) is not str:
        raise ValueError(f"{name} environment value must be a string")
    stripped = raw.strip()
    if not stripped.isascii():
        raise ValueError(f"{name} must be an ASCII boolean string, got {raw!r}")
    lowered = stripped.lower()
    if lowered in {"1", "true", "yes"}:
        return True
    if lowered in {"0", "false", "no"}:
        return False
    raise ValueError(f"{name} must be a boolean string (true/false/1/0), got {raw!r}")


@dataclass(frozen=True, slots=True)
class ProviderEndpoints:
    """不可变、严格校验的默认 LLM 与外部搜索服务端点。"""

    default_llm_base_url: str = "https://api.deepseek.com/v1/chat/completions"
    deepseek_search: str = "https://api.deepseek.com/v1/tools/search"
    deepseek_fetch: str = "https://api.deepseek.com/v1/tools/fetch"
    brave_search: str = "https://api.search.brave.com/res/v1/web/search"
    tavily_search: str = "https://api.tavily.com/search"
    zai_rest_search: str = "https://api.z.ai/api/paas/v4/web_search"
    zai_mcp_streamable: str = "https://api.z.ai/api/mcp/web_search_prime/mcp"
    mimo_token_plan_base_url: str = "https://token-plan-cn.xiaomimimo.com/"

    def __post_init__(self) -> None:
        _validate_http_url(self.default_llm_base_url, "default_llm_base_url")
        _validate_http_url(self.deepseek_search, "deepseek_search")
        _validate_http_url(self.deepseek_fetch, "deepseek_fetch")
        _validate_http_url(self.brave_search, "brave_search")
        _validate_http_url(self.tavily_search, "tavily_search")
        _validate_http_url(self.zai_rest_search, "zai_rest_search")
        _validate_http_url(self.zai_mcp_streamable, "zai_mcp_streamable")
        _validate_http_url(self.mimo_token_plan_base_url, "mimo_token_plan_base_url")

    def external_search_endpoints(self) -> Mapping[str, str]:
        """Return an immutable mapping of canonical external search endpoints."""
        return MappingProxyType(
            {
                "deepseek_search": self.deepseek_search,
                "deepseek_fetch": self.deepseek_fetch,
                "brave": self.brave_search,
                "tavily": self.tavily_search,
                "zai_rest": self.zai_rest_search,
                "zai_mcp_streamable": self.zai_mcp_streamable,
            }
        )


@dataclass(frozen=True, slots=True)
class RuntimeLimits:
    """不可变、严格校验的运行时限制、租约与超时参数。"""

    default_timeout_seconds: int = 60
    external_search_http_timeout_seconds: float = 30.0
    default_max_retries: int = 3
    default_retry_delay_seconds: int = 2
    default_batch_size: int = 10
    max_tokens: int = 2000
    max_output_tokens: int = 8192
    temperature: float = 0.7
    default_work_lease_seconds: float = 600.0
    max_work_lease_seconds: float = 86400.0
    max_in_memory_response_bytes: int = 32 * 1024 * 1024
    max_json_unwrap_layers: int = 3
    sqlite_read_timeout_seconds: float = 5.0
    sqlite_action_timeout_seconds: float = 30.0
    sqlite_write_timeout_seconds: float = 120.0
    sqlite_busy_timeout_ms: int = 120000
    atomic_replace_max_attempts: int = 6
    atomic_replace_base_delay_seconds: float = 0.02
    atomic_replace_max_delay_seconds: float = 0.5

    def __post_init__(self) -> None:
        _validate_int(self.default_timeout_seconds, "default_timeout_seconds", min_value=1)
        external_timeout = _validate_float(
            self.external_search_http_timeout_seconds,
            "external_search_http_timeout_seconds",
            strictly_positive=True,
        )
        object.__setattr__(self, "external_search_http_timeout_seconds", external_timeout)
        _validate_int(self.default_max_retries, "default_max_retries", min_value=1)
        _validate_int(self.default_retry_delay_seconds, "default_retry_delay_seconds", min_value=0)
        _validate_int(self.default_batch_size, "default_batch_size", min_value=1)
        _validate_int(self.max_tokens, "max_tokens", min_value=1)
        _validate_int(self.max_output_tokens, "max_output_tokens", min_value=1)
        temp = _validate_float(self.temperature, "temperature", min_value=0.0, max_value=2.0)
        object.__setattr__(self, "temperature", temp)
        max_lease = _validate_float(
            self.max_work_lease_seconds,
            "max_work_lease_seconds",
            strictly_positive=True,
        )
        default_lease = _validate_float(
            self.default_work_lease_seconds,
            "default_work_lease_seconds",
            strictly_positive=True,
            max_value=max_lease,
        )
        object.__setattr__(self, "max_work_lease_seconds", max_lease)
        object.__setattr__(self, "default_work_lease_seconds", default_lease)
        _validate_int(
            self.max_in_memory_response_bytes,
            "max_in_memory_response_bytes",
            min_value=1024,
        )
        _validate_int(
            self.max_json_unwrap_layers,
            "max_json_unwrap_layers",
            min_value=1,
            max_value=16,
        )
        sqlite_read = _validate_float(
            self.sqlite_read_timeout_seconds,
            "sqlite_read_timeout_seconds",
            strictly_positive=True,
        )
        sqlite_action = _validate_float(
            self.sqlite_action_timeout_seconds,
            "sqlite_action_timeout_seconds",
            strictly_positive=True,
        )
        sqlite_write = _validate_float(
            self.sqlite_write_timeout_seconds,
            "sqlite_write_timeout_seconds",
            strictly_positive=True,
        )
        object.__setattr__(self, "sqlite_read_timeout_seconds", sqlite_read)
        object.__setattr__(self, "sqlite_action_timeout_seconds", sqlite_action)
        object.__setattr__(self, "sqlite_write_timeout_seconds", sqlite_write)
        _validate_int(self.sqlite_busy_timeout_ms, "sqlite_busy_timeout_ms", min_value=1)
        _validate_int(self.atomic_replace_max_attempts, "atomic_replace_max_attempts", min_value=1)
        base_delay = _validate_float(
            self.atomic_replace_base_delay_seconds,
            "atomic_replace_base_delay_seconds",
            strictly_positive=True,
        )
        max_delay = _validate_float(
            self.atomic_replace_max_delay_seconds,
            "atomic_replace_max_delay_seconds",
            min_value=base_delay,
        )
        object.__setattr__(self, "atomic_replace_base_delay_seconds", base_delay)
        object.__setattr__(self, "atomic_replace_max_delay_seconds", max_delay)


@dataclass(frozen=True, slots=True)
class StateFilenames:
    """不可变、严格校验的默认配置与状态文件名。"""

    default_config_file: str = "config.txt"
    llm_apis_config: str = "llm_apis.json"
    quick_scan_work_db: str = "quick_scan_work.sqlite"

    def __post_init__(self) -> None:
        _validate_filename(self.default_config_file, "default_config_file")
        _validate_filename(self.llm_apis_config, "llm_apis_config")
        _validate_filename(self.quick_scan_work_db, "quick_scan_work_db")


@dataclass(frozen=True, slots=True)
class LogRolloverSettings:
    """不可变、严格校验的日志轮转与文件锁设置。"""

    log_level: str = "INFO"
    log_format: str = "%(asctime)s - %(name)s - %(levelname)s - %(message)s"
    log_date_format: str = "%Y-%m-%d %H:%M:%S"
    daily_log_max_bytes: int = 2 * 1024 * 1024
    backup_count: int = 5
    record_max_chars: int = 2000
    subprocess_stderr_window_bytes: int = 8192
    file_lock_timeout_seconds: float = 10.0
    file_lock_min_timeout_seconds: float = 2.0
    file_lock_poll_interval_seconds: float = 0.01

    def __post_init__(self) -> None:
        level = _validate_non_empty_str(self.log_level, "log_level").strip().upper()
        if level not in _VALID_LOG_LEVELS:
            raise ValueError(f"log_level must be one of {sorted(_VALID_LOG_LEVELS)}, got {level!r}")
        object.__setattr__(self, "log_level", level)
        _validate_non_empty_str(self.log_format, "log_format")
        _validate_non_empty_str(self.log_date_format, "log_date_format")
        _validate_int(self.daily_log_max_bytes, "daily_log_max_bytes", min_value=1)
        _validate_int(self.backup_count, "backup_count", min_value=1)
        _validate_int(self.record_max_chars, "record_max_chars", min_value=512)
        _validate_int(
            self.subprocess_stderr_window_bytes,
            "subprocess_stderr_window_bytes",
            min_value=1024,
        )
        min_timeout = _validate_float(
            self.file_lock_min_timeout_seconds,
            "file_lock_min_timeout_seconds",
            strictly_positive=True,
        )
        lock_timeout = _validate_float(
            self.file_lock_timeout_seconds,
            "file_lock_timeout_seconds",
            min_value=min_timeout,
        )
        poll_interval = _validate_float(
            self.file_lock_poll_interval_seconds,
            "file_lock_poll_interval_seconds",
            strictly_positive=True,
        )
        object.__setattr__(self, "file_lock_min_timeout_seconds", min_timeout)
        object.__setattr__(self, "file_lock_timeout_seconds", lock_timeout)
        object.__setattr__(self, "file_lock_poll_interval_seconds", poll_interval)


@dataclass(frozen=True, slots=True)
class StockQASettings:
    """StockQAbyLLM 聚合配置快照（不可变、严格校验）。"""

    project_root: Path = PROJECT_ROOT
    log_dir: Path = PROJECT_ROOT / "logs"
    output_dir: Path = PROJECT_ROOT / "outputs"
    default_encoding: str = "utf-8"
    max_question_length: int = 1000
    min_question_length: int = 1
    json_indent: int = 4
    ensure_ascii: bool = False
    default_score: int = 5
    score_min: int = 1
    score_max: int = 10
    display_query_truncate: int = 50
    display_title_truncate: int = 30
    display_question_truncate: int = 50
    display_answer_truncate: int = 200
    display_line_width: int = 70
    endpoints: ProviderEndpoints = field(default_factory=ProviderEndpoints)
    limits: RuntimeLimits = field(default_factory=RuntimeLimits)
    filenames: StateFilenames = field(default_factory=StateFilenames)
    logging: LogRolloverSettings = field(default_factory=LogRolloverSettings)

    def __post_init__(self) -> None:
        _validate_path(self.project_root, "project_root")
        _validate_path(self.log_dir, "log_dir")
        _validate_path(self.output_dir, "output_dir")
        _validate_non_empty_str(self.default_encoding, "default_encoding")
        min_len = _validate_int(self.min_question_length, "min_question_length", min_value=1)
        _validate_int(self.max_question_length, "max_question_length", min_value=min_len)
        _validate_int(self.json_indent, "json_indent", min_value=0)
        _validate_bool(self.ensure_ascii, "ensure_ascii")
        score_min = _validate_int(self.score_min, "score_min", min_value=0)
        score_max = _validate_int(self.score_max, "score_max", min_value=score_min)
        _validate_int(
            self.default_score,
            "default_score",
            min_value=score_min,
            max_value=score_max,
        )
        _validate_int(self.display_query_truncate, "display_query_truncate", min_value=1)
        _validate_int(self.display_title_truncate, "display_title_truncate", min_value=1)
        _validate_int(self.display_question_truncate, "display_question_truncate", min_value=1)
        _validate_int(self.display_answer_truncate, "display_answer_truncate", min_value=1)
        _validate_int(self.display_line_width, "display_line_width", min_value=1)
        if not isinstance(self.endpoints, ProviderEndpoints):
            raise ValueError("endpoints must be a ProviderEndpoints instance")
        if not isinstance(self.limits, RuntimeLimits):
            raise ValueError("limits must be a RuntimeLimits instance")
        if not isinstance(self.filenames, StateFilenames):
            raise ValueError("filenames must be a StateFilenames instance")
        if not isinstance(self.logging, LogRolloverSettings):
            raise ValueError("logging must be a LogRolloverSettings instance")

    @classmethod
    def from_env(cls, environ: Mapping[str, str] | None = None) -> StockQASettings:
        """从环境变量构建并严格校验 StockQASettings（拒绝非 ASCII 数字/NaN/Inf）。"""
        env = os.environ if environ is None else environ
        defaults = cls()

        def _env_value(key: str) -> str | None:
            raw = env.get(key)
            if raw is None or raw == "":
                return None
            return raw

        endpoint_kwargs: dict[str, Any] = {}
        for env_key, field_name in (
            ("STOCKQA_DEFAULT_LLM_BASE_URL", "default_llm_base_url"),
            ("STOCKQA_DEEPSEEK_SEARCH_URL", "deepseek_search"),
            ("STOCKQA_DEEPSEEK_FETCH_URL", "deepseek_fetch"),
            ("STOCKQA_BRAVE_SEARCH_URL", "brave_search"),
            ("STOCKQA_TAVILY_SEARCH_URL", "tavily_search"),
            ("STOCKQA_ZAI_REST_SEARCH_URL", "zai_rest_search"),
            ("STOCKQA_ZAI_MCP_STREAMABLE_URL", "zai_mcp_streamable"),
            ("STOCKQA_MIMO_TOKEN_PLAN_BASE_URL", "mimo_token_plan_base_url"),
        ):
            raw = _env_value(env_key)
            if raw is not None:
                endpoint_kwargs[field_name] = raw

        limit_kwargs: dict[str, Any] = {}
        for env_key, field_name in (
            ("STOCKQA_DEFAULT_TIMEOUT", "default_timeout_seconds"),
            ("STOCKQA_DEFAULT_MAX_RETRIES", "default_max_retries"),
            ("STOCKQA_DEFAULT_RETRY_DELAY", "default_retry_delay_seconds"),
            ("STOCKQA_DEFAULT_BATCH_SIZE", "default_batch_size"),
            ("STOCKQA_MAX_TOKENS", "max_tokens"),
            ("STOCKQA_MAX_OUTPUT_TOKENS", "max_output_tokens"),
            ("STOCKQA_MAX_IN_MEMORY_RESPONSE_BYTES", "max_in_memory_response_bytes"),
            ("STOCKQA_MAX_JSON_UNWRAP_LAYERS", "max_json_unwrap_layers"),
            ("STOCKQA_SQLITE_BUSY_TIMEOUT_MS", "sqlite_busy_timeout_ms"),
            ("STOCKQA_ATOMIC_REPLACE_MAX_ATTEMPTS", "atomic_replace_max_attempts"),
        ):
            raw = _env_value(env_key)
            if raw is not None:
                limit_kwargs[field_name] = _parse_env_int(raw, env_key)

        for env_key, field_name in (
            ("STOCKQA_EXTERNAL_SEARCH_TIMEOUT", "external_search_http_timeout_seconds"),
            ("STOCKQA_TEMPERATURE", "temperature"),
            ("STOCKQA_WORK_LEASE_SECONDS", "default_work_lease_seconds"),
            ("STOCKQA_MAX_WORK_LEASE_SECONDS", "max_work_lease_seconds"),
            ("STOCKQA_SQLITE_READ_TIMEOUT", "sqlite_read_timeout_seconds"),
            ("STOCKQA_SQLITE_ACTION_TIMEOUT", "sqlite_action_timeout_seconds"),
            ("STOCKQA_SQLITE_WRITE_TIMEOUT", "sqlite_write_timeout_seconds"),
            ("STOCKQA_ATOMIC_REPLACE_BASE_DELAY", "atomic_replace_base_delay_seconds"),
            ("STOCKQA_ATOMIC_REPLACE_MAX_DELAY", "atomic_replace_max_delay_seconds"),
        ):
            raw = _env_value(env_key)
            if raw is not None:
                limit_kwargs[field_name] = _parse_env_float(raw, env_key)

        filename_kwargs: dict[str, Any] = {}
        for env_key, field_name in (
            ("STOCKQA_DEFAULT_CONFIG_FILE", "default_config_file"),
            ("STOCKQA_LLM_CONFIG_FILE", "llm_apis_config"),
            ("STOCKQA_WORK_DB_FILENAME", "quick_scan_work_db"),
        ):
            raw = _env_value(env_key)
            if raw is not None:
                filename_kwargs[field_name] = raw

        logging_kwargs: dict[str, Any] = {}
        raw_level = _env_value("STOCKQA_LOG_LEVEL")
        if raw_level is not None:
            logging_kwargs["log_level"] = raw_level
        for env_key, field_name in (
            ("STOCKQA_DAILY_LOG_MAX_BYTES", "daily_log_max_bytes"),
            ("STOCKQA_LOG_BACKUP_COUNT", "backup_count"),
            ("STOCKQA_LOG_RECORD_MAX_CHARS", "record_max_chars"),
            ("STOCKQA_SUBPROCESS_STDERR_WINDOW_BYTES", "subprocess_stderr_window_bytes"),
        ):
            raw = _env_value(env_key)
            if raw is not None:
                logging_kwargs[field_name] = _parse_env_int(raw, env_key)
        for env_key, field_name in (
            ("STOCKQA_LOG_LOCK_TIMEOUT", "file_lock_timeout_seconds"),
            ("STOCKQA_LOG_LOCK_MIN_TIMEOUT", "file_lock_min_timeout_seconds"),
            ("STOCKQA_LOG_LOCK_POLL_INTERVAL", "file_lock_poll_interval_seconds"),
        ):
            raw = _env_value(env_key)
            if raw is not None:
                logging_kwargs[field_name] = _parse_env_float(raw, env_key)

        top_kwargs: dict[str, Any] = {}
        raw_log_dir = _env_value("STOCKQA_LOG_DIR")
        if raw_log_dir is not None:
            top_kwargs["log_dir"] = Path(raw_log_dir)
        raw_output_dir = _env_value("STOCKQA_OUTPUT_DIR")
        if raw_output_dir is not None:
            top_kwargs["output_dir"] = Path(raw_output_dir)
        raw_ensure_ascii = _env_value("STOCKQA_ENSURE_ASCII")
        if raw_ensure_ascii is not None:
            top_kwargs["ensure_ascii"] = _parse_env_bool(raw_ensure_ascii, "STOCKQA_ENSURE_ASCII")
        raw_json_indent = _env_value("STOCKQA_JSON_INDENT")
        if raw_json_indent is not None:
            top_kwargs["json_indent"] = _parse_env_int(raw_json_indent, "STOCKQA_JSON_INDENT")

        return cls(
            endpoints=(
                ProviderEndpoints(**endpoint_kwargs) if endpoint_kwargs else defaults.endpoints
            ),
            limits=RuntimeLimits(**limit_kwargs) if limit_kwargs else defaults.limits,
            filenames=StateFilenames(**filename_kwargs) if filename_kwargs else defaults.filenames,
            logging=LogRolloverSettings(**logging_kwargs) if logging_kwargs else defaults.logging,
            **top_kwargs,
        )


DEFAULT_SETTINGS = StockQASettings()

# 默认配置文件路径与状态文件名（向后兼容常量）
DEFAULT_CONFIG_FILE = DEFAULT_SETTINGS.filenames.default_config_file
DEFAULT_LLM_CONFIG_FILE = DEFAULT_SETTINGS.filenames.llm_apis_config
DEFAULT_QUICK_SCAN_WORK_DB_FILENAME = DEFAULT_SETTINGS.filenames.quick_scan_work_db

# 日志与输出目录
LOG_DIR = DEFAULT_SETTINGS.log_dir
OUTPUT_DIR = DEFAULT_SETTINGS.output_dir

# 默认编码
DEFAULT_ENCODING = DEFAULT_SETTINGS.default_encoding

# 配置文件相关
MAX_QUESTION_LENGTH = DEFAULT_SETTINGS.max_question_length  # 最大问题长度（字符）
MIN_QUESTION_LENGTH = DEFAULT_SETTINGS.min_question_length  # 最小问题长度（字符）

# 输出格式
JSON_INDENT = DEFAULT_SETTINGS.json_indent  # JSON 缩进空格数
ENSURE_ASCII = DEFAULT_SETTINGS.ensure_ascii  # JSON 输出是否确保 ASCII（False 以支持中文）

# 日志与轮转设置
LOG_LEVEL = DEFAULT_SETTINGS.logging.log_level  # 默认日志级别
LOG_FORMAT = DEFAULT_SETTINGS.logging.log_format
LOG_DATE_FORMAT = DEFAULT_SETTINGS.logging.log_date_format
DAILY_LOG_MAX_BYTES = DEFAULT_SETTINGS.logging.daily_log_max_bytes
LOG_BACKUP_COUNT = DEFAULT_SETTINGS.logging.backup_count
LOG_RECORD_MAX_CHARS = DEFAULT_SETTINGS.logging.record_max_chars
SUBPROCESS_STDERR_WINDOW_BYTES = DEFAULT_SETTINGS.logging.subprocess_stderr_window_bytes
FILE_LOCK_TIMEOUT_SECONDS = DEFAULT_SETTINGS.logging.file_lock_timeout_seconds
FILE_LOCK_MIN_TIMEOUT_SECONDS = DEFAULT_SETTINGS.logging.file_lock_min_timeout_seconds
FILE_LOCK_POLL_INTERVAL_SECONDS = DEFAULT_SETTINGS.logging.file_lock_poll_interval_seconds

# LLM 与外部端点默认值
DEFAULT_LLM_BASE_URL = DEFAULT_SETTINGS.endpoints.default_llm_base_url  # 默认LLM API base URL
MIMO_TOKEN_PLAN_BASE_URL = DEFAULT_SETTINGS.endpoints.mimo_token_plan_base_url
DEFAULT_TIMEOUT = DEFAULT_SETTINGS.limits.default_timeout_seconds  # 默认超时时间（秒）
EXTERNAL_SEARCH_HTTP_TIMEOUT_SECONDS = DEFAULT_SETTINGS.limits.external_search_http_timeout_seconds
DEFAULT_MAX_RETRIES = DEFAULT_SETTINGS.limits.default_max_retries  # 默认最大重试次数
DEFAULT_RETRY_DELAY = DEFAULT_SETTINGS.limits.default_retry_delay_seconds  # 默认重试延迟基数（秒）
DEFAULT_SCORE = DEFAULT_SETTINGS.default_score  # 默认答案评分

# 批量处理与执行限制
DEFAULT_BATCH_SIZE = DEFAULT_SETTINGS.limits.default_batch_size  # 默认批量大小
DEFAULT_WORK_LEASE_SECONDS = DEFAULT_SETTINGS.limits.default_work_lease_seconds
MAX_WORK_LEASE_SECONDS = DEFAULT_SETTINGS.limits.max_work_lease_seconds
DEFAULT_MAX_IN_MEMORY_RESPONSE_BYTES = DEFAULT_SETTINGS.limits.max_in_memory_response_bytes
DEFAULT_MAX_JSON_UNWRAP_LAYERS = DEFAULT_SETTINGS.limits.max_json_unwrap_layers
SQLITE_READ_TIMEOUT_SECONDS = DEFAULT_SETTINGS.limits.sqlite_read_timeout_seconds
SQLITE_ACTION_TIMEOUT_SECONDS = DEFAULT_SETTINGS.limits.sqlite_action_timeout_seconds
SQLITE_WRITE_TIMEOUT_SECONDS = DEFAULT_SETTINGS.limits.sqlite_write_timeout_seconds
SQLITE_BUSY_TIMEOUT_MS = DEFAULT_SETTINGS.limits.sqlite_busy_timeout_ms
ATOMIC_REPLACE_MAX_ATTEMPTS = DEFAULT_SETTINGS.limits.atomic_replace_max_attempts
ATOMIC_REPLACE_BASE_DELAY_SECONDS = DEFAULT_SETTINGS.limits.atomic_replace_base_delay_seconds
ATOMIC_REPLACE_MAX_DELAY_SECONDS = DEFAULT_SETTINGS.limits.atomic_replace_max_delay_seconds

# LLM 模型参数
MAX_TOKENS = DEFAULT_SETTINGS.limits.max_tokens  # LLM 最大token数
DEFAULT_MAX_OUTPUT_TOKENS = DEFAULT_SETTINGS.limits.max_output_tokens
TEMPERATURE = DEFAULT_SETTINGS.limits.temperature  # LLM 温度参数

# 评分范围
SCORE_MIN = DEFAULT_SETTINGS.score_min  # 最小评分
SCORE_MAX = DEFAULT_SETTINGS.score_max  # 最大评分

# 显示截断长度
DISPLAY_QUERY_TRUNCATE = DEFAULT_SETTINGS.display_query_truncate  # 查询文本截断长度
DISPLAY_TITLE_TRUNCATE = DEFAULT_SETTINGS.display_title_truncate  # 标题截断长度
DISPLAY_QUESTION_TRUNCATE = DEFAULT_SETTINGS.display_question_truncate  # 问题截断长度
DISPLAY_ANSWER_TRUNCATE = DEFAULT_SETTINGS.display_answer_truncate  # 答案截断长度
DISPLAY_LINE_WIDTH = DEFAULT_SETTINGS.display_line_width  # 显示分隔线宽度
