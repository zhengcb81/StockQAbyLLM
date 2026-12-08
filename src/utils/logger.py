"""日志配置工具。

该模块提供统一的日志配置和获取功能。
支持文件和控制台双输出，使用结构化格式。

Q05（LLM-08）内容边界：所有处理器经过 :class:`ContentBoundaryFormatter`，
落盘/输出前对凭据类内容脱敏并限制单条记录长度；调用方只应传入允许的
结构化字段与短依据（问题/答案文本按既有约定截断）。
"""

import argparse
import errno
import hashlib
import json
import logging
import os
import re
import stat
import sys
from collections import deque
from contextlib import contextmanager, suppress
from contextvars import ContextVar
from datetime import datetime
from functools import partial, wraps
from pathlib import Path
from typing import Any, Protocol

from src.config.settings import (
    DAILY_LOG_MAX_BYTES,
    DEFAULT_SETTINGS,
    FILE_LOCK_MIN_TIMEOUT_SECONDS,
    FILE_LOCK_TIMEOUT_SECONDS,
    LOG_BACKUP_COUNT,
    SUBPROCESS_STDERR_WINDOW_BYTES,
)
from src.interfaces.quick_scan_work_values import (
    AdmissionRejected,
    BudgetAdmissionError,
)
from src.interfaces.transport_outcome import (
    is_sqlite_error,
    validate_sqlite_error_code,
)
from src.utils._execution_file_lock import owner_file_lock
from src.utils.execution_feedback import (
    DEFAULT_LOG_DIR,
    FOLDED_AUTH_VALUE,
    PHASE_MESSAGE,
    RECEIPT_MESSAGE,
    emit_execution_observation,
    execution_phase,
    execution_references,
    public_coordinate,
    redact_diagnostic_content,
    resolve_fallback_log_dir,
    resolve_log_dir,
    warn_feedback_unavailable,
)

_FAILURE_CONTEXT: ContextVar[dict[str, Any]] = ContextVar("stockqa_failure_context", default={})
_REFERENCE_FIELDS = frozenset(
    {
        "question_id",
        "work_item_id",
        "work_attempt_id",
        "attempt_id",
        "run_id",
        "invocation_id",
        "request_id",
        "provider_attempt_id",
        "provider",
        "model",
    }
)


def _failure_references(values):
    references = {}
    for key, value in values.items():
        if key not in _REFERENCE_FIELDS or type(value) is not str or not value:
            continue
        if key in {"run_id", "attempt_id"}:
            value = public_coordinate(value)
        if (
            re.fullmatch(r"[A-Za-z0-9_.:/@-]{1,200}", value)
            and "://" not in value
            and sanitize_log_text(value, truncate=False) == value
        ):
            references[key] = value
        elif key in {"request_id", "provider_attempt_id"}:
            # A provider header can be arbitrary text. Keep a correlation hash
            # when its value cannot safely be published as an opaque identifier.
            references[key] = (
                "sha256-" + hashlib.sha256(value.encode("utf8", "surrogatepass")).hexdigest()
            )
    return references


def configure_failure_diagnostics(*, output):
    """Associate this real CLI invocation with its existing output, not an HTTP attempt."""
    context = execution_references({}, os.environ)
    try:
        if output is not None and not os.environ.get("RESEARCH_FEEDBACK_RUN_ID"):
            path = Path(output).absolute()
            context["run_id"] = (
                "cli-output-" + hashlib.sha256(str(path).encode("utf8")).hexdigest()[:24]
            )
    except Exception:
        # Output validation still belongs to the normal runner. Keep this
        # invocation observable under its independent ID.
        warn_feedback_unavailable("execution invocation output reference unavailable")
    return _FAILURE_CONTEXT.set(context)


def reset_failure_diagnostics(token):
    _FAILURE_CONTEXT.reset(token)


def current_execution_references():
    return execution_references(_FAILURE_CONTEXT.get(), os.environ)


@contextmanager
def execution_scope(entry):
    """Create one attempt for a public non-CLI operation or inherit its caller."""
    if _FAILURE_CONTEXT.get():
        yield
        return
    token = configure_failure_diagnostics(output=None)
    try:
        _FAILURE_CONTEXT.get()["entry"] = entry
        yield
    finally:
        reset_failure_diagnostics(token)


def build_failure_diagnostic(error, *, stage, references=None):
    """Inspect native exception slots. Never format messages, locals or arguments."""
    pending: deque[tuple[BaseException | None, str, int | None, int]] = deque(
        [(error, "raised", None, 0)]
    )
    seen = set()
    chain: list[dict[str, Any]] = []
    root_type = type(error).__name__
    deepest = -1
    while pending:
        current, relation, parent, depth = pending.popleft()
        if not isinstance(current, BaseException) or id(current) in seen:
            continue
        seen.add(id(current))
        kind = type(current)
        node: dict[str, Any] = {
            "type": kind.__name__,
            "module": kind.__module__,
            "relation": relation,
            "parent": parent,
            "frames": [],
        }
        traceback = BaseException.__dict__["__traceback__"].__get__(current)
        while traceback is not None:
            frame_code = traceback.tb_frame.f_code
            node["frames"].append(
                {
                    "file": Path(frame_code.co_filename).name,
                    "function": frame_code.co_name,
                    "line": traceback.tb_lineno,
                }
            )
            traceback = traceback.tb_next
        if kind is BudgetAdmissionError:
            fields = BaseException.__dict__["__dict__"].__get__(current)
            code = fields.get("public_code")
            if type(code) is str and re.fullmatch(r"[a-z][a-z0-9_]*", code):
                node["code"] = code
        # Bypass user-defined __getattribute__ and descriptors, and only consult
        # native instance data for the two owner-approved diagnostic vocabularies.
        sqlite_error = is_sqlite_error(current)
        if sqlite_error or kind is AdmissionRejected:
            attributes = BaseException.__dict__["__dict__"].__get__(current)
            if sqlite_error:
                code, name = validate_sqlite_error_code(
                    attributes.get("sqlite_errorcode"), attributes.get("sqlite_errorname")
                )
                if code is not None and name is not None:
                    node.update(sqlite_errorcode=code, sqlite_errorname=name)
            else:
                reason = attributes.get("reason")
                code = reason.partition(":")[0] if type(reason) is str else ""
                if re.fullmatch(
                    r"(?:refresh_admission|refresh_execution|paid_recovery)_[a-z0-9_]+", code
                ):
                    node["code"] = code
        index = len(chain)
        chain.append(node)
        if depth > deepest:
            deepest, root_type = depth, node["type"]
        context = BaseException.__dict__["__context__"].__get__(current)
        cause = BaseException.__dict__["__cause__"].__get__(current)
        suppressed = BaseException.__dict__["__suppress_context__"].__get__(current)
        pending.append((cause, "cause", index, depth + 1))
        pending.append(
            (context, "suppressed_context" if suppressed else "context", index, depth + 1)
        )
    refs = _failure_references({**_FAILURE_CONTEXT.get(), **(references or {})})
    return {
        "error_type": type(error).__name__,
        "root_type": root_type,
        "stage": stage,
        "references": refs,
        "chain": chain,
    }


def _tracking_incomplete():
    warn_feedback_unavailable("execution failure tracking incomplete")


def record_execution_failure(
    logger, error, *, stage, references=None, refusal_code=None, explains_invocation=True
):
    """A defective observer cannot replace the business outcome or its cleanup."""
    _begin_cli(include_control=True, failed=True)
    context = _FAILURE_CONTEXT.get()
    identity = context
    try:
        identity = execution_references(
            context or _failure_references(references or {}), os.environ
        )
        references = {**identity, **(references or {})}
        if error is None:
            diagnostic = {
                "stage": stage,
                "outcome_source": "returned_status",
                "chain": [],
                "error_type": "WorkClaimRefused",
                "root_type": "WorkClaimRefused",
                "references": _failure_references({**_FAILURE_CONTEXT.get(), **(references or {})}),
            }
        else:
            diagnostic = build_failure_diagnostic(error, stage=stage, references=references)
    except Exception:
        warn_feedback_unavailable("execution failure tracking incomplete")
        diagnostic = {
            "error_type": type(error).__name__,
            "root_type": type(error).__name__,
            "stage": stage,
            "references": {},
            "chain": [],
            "tracking_incomplete": True,
        }
    if refusal_code is not None:
        diagnostic["refusal_code"] = refusal_code
    if context:
        diagnostic["entry"] = context.get("entry")
        diagnostic["options"] = context.get("options", [])
    if logger is not None:
        try:
            logger.error(
                "execution_failure %s",
                json.dumps(diagnostic, ensure_ascii=False, sort_keys=True),
                extra={"_stockqa_structural_failure": True},
            )
        except Exception:
            warn_feedback_unavailable("execution failure tracking incomplete")
    try:
        if context and explains_invocation:
            context["has_failure"] = True
        feedback_context = {**identity, "feedback_control": context.get("feedback_control", False)}
        emit_execution_observation(
            diagnostic, context=feedback_context, fallback=_log_failure_receipt
        )
    except Exception:
        warn_feedback_unavailable("execution failure tracking incomplete")
    return diagnostic


def log_caught_failure(logger, error, level, message, *args):
    """Keep a recoverable error chain locally without creating a second F4 job."""
    try:
        safe_args = tuple(
            type(arg).__name__ if isinstance(arg, BaseException) else arg for arg in args
        )
        cause = build_failure_diagnostic(error, stage="owner.caught")
        cause["logger"] = logger.name
        _log_execution_record("execution_cause", cause, level)
        safe = sanitize_log_text(message % safe_args if safe_args else message)
        logger.log(level, "%s", safe, stacklevel=2)
    except Exception:
        warn_feedback_unavailable("execution failure tracking incomplete")


def _log_failure_receipt(receipt):
    _log_execution_record(RECEIPT_MESSAGE, receipt, logging.ERROR)


def _log_execution_record(kind, body, level):
    # The existing journal rotation and formatter also serve machine-safe history.
    get_logger("stockqa.execution", log_to_console=False).log(
        level,
        "%s %s",
        kind,
        json.dumps(body, ensure_ascii=True, sort_keys=True),
        extra={"_stockqa_structural_failure": True},
    )


def record_execution_phase(stage, *, references=None, exit_code=None):
    context = _FAILURE_CONTEXT.get()
    if not context.get("record_lifecycle"):
        return
    try:
        phase = execution_phase(
            stage, context, _failure_references(references or {}), exit_code=exit_code
        )
        _log_execution_record(PHASE_MESSAGE, phase, logging.INFO)
    except Exception:
        warn_feedback_unavailable("execution failure tracking incomplete")


def observe_arguments(parser, argv=None):
    """Keep enough public argument shape to reproduce a refusal without a secret-bearing argv."""
    context = _FAILURE_CONTEXT.get()
    if not context:
        return
    args = sys.argv[1:] if argv is None else list(argv)
    try:
        shapes = []
        for index, argument in enumerate(args):
            name, joined, inline = argument.partition("=")
            action = parser._option_string_actions.get(name)
            if action is None:
                continue
            item = {"option": action.option_strings[0]}
            value = inline if joined else (args[index + 1] if index + 1 < len(args) else "")
            if action.dest in {"work_lease_seconds", "question_pack_size", "max_output_tokens"}:
                item["number"] = (
                    value
                    if re.fullmatch(r"[-+]?\d{1,10}(?:\.\d{1,6})?", value)
                    else "invalid_or_absent"
                )
            elif action.choices:
                item["choice"] = value if value in action.choices else "invalid_or_absent"
            elif action.dest in {
                "batch",
                "config",
                "question_manifest",
                "native_work_selection",
                "identity_snapshot",
                "policy",
                "request",
                "ledger",
            }:
                # Fingerprint the supplied role without opening a path (including remote UNC paths).
                if value and not value.startswith("--"):
                    item["input_ref"] = hashlib.sha256(value.encode("utf8")).hexdigest()
            shapes.append(item)
        context["options"] = shapes
        _begin_cli()
    except Exception:
        warn_feedback_unavailable("execution failure tracking incomplete")


def _begin_cli(*, include_control=False, failed=False):
    context = _FAILURE_CONTEXT.get()
    if (
        not context.get("is_cli")
        or context.get("record_lifecycle")
        or (context.get("help_requested") and not failed)
        or context.get("feedback_control")
        and not include_control
    ):
        return
    context["record_lifecycle"] = True
    record_execution_phase("cli.started")


class ObservedArgumentParser(argparse.ArgumentParser):
    """Protect reflected args and bind the original lifecycle before argparse runs."""

    def parse_args(self, args=None, namespace=None):
        observe_arguments(self, args)
        return super().parse_args(args, namespace)

    def error(self, message):
        super().error(redact_diagnostic_content(message))


def observed_command(function=None, *, feedback_control=False, entry_file=None):
    """Pair CLI exits and early argument failure with the invocation they belong to."""
    if function is None:
        return partial(observed_command, feedback_control=feedback_control, entry_file=entry_file)

    @wraps(function)
    def observed(*args, **kwargs):
        if _FAILURE_CONTEXT.get():
            return function(*args, **kwargs)
        token = configure_failure_diagnostics(output=None)
        context = _FAILURE_CONTEXT.get()
        context["entry"] = Path(entry_file or function.__code__.co_filename).name
        context["is_cli"] = True
        context["feedback_control"] = feedback_control
        argv = kwargs.get("argv", args[0] if args else None)
        context["help_requested"] = bool(
            {"--help", "-h"}.intersection(sys.argv[1:] if argv is None else argv)
        )
        try:
            try:
                result = function(*args, **kwargs)
            except SystemExit as error:
                if error.code not in (None, 0):
                    _begin_cli(include_control=True)
                    if not context.get("has_failure"):
                        record_execution_failure(None, error, stage="cli.arguments")
                record_execution_phase(
                    "cli.exited", exit_code=error.code if type(error.code) is int else 1
                )
                raise
            except KeyboardInterrupt as error:
                _begin_cli(include_control=True)
                record_execution_failure(None, error, stage="cli.cancelled")
                record_execution_phase("cli.exited", exit_code=130)
                raise
            except Exception as error:
                _begin_cli(include_control=True)
                if not context.get("has_failure"):
                    record_execution_failure(None, error, stage="cli.run")
                record_execution_phase("cli.exited", exit_code=1)
                raise
            if result:
                _begin_cli(include_control=True)
                if not context.get("has_failure"):
                    record_execution_failure(None, SystemExit(result), stage="cli.return")
            else:
                _begin_cli()
            if type(result) is int:
                record_execution_phase("cli.exited", exit_code=result)
            return result
        finally:
            reset_failure_diagnostics(token)

    return observed


def native_cli_exit(command):
    try:
        return command()
    except Exception as error:
        if sys.stderr is not None:
            sys.stderr.write(f"StockQA command failed ({type(error).__name__})\n")
        return 1


def cli_bootstrap(
    command: Any, *, entry_file: str | None = None, feedback_control: bool = False
) -> int:
    """Unified pre-import diagnostic bootstrap for published commands and __main__ entrypoints."""
    return int(
        native_cli_exit(
            observed_command(command, feedback_control=feedback_control, entry_file=entry_file)
        )
    )


# 日志目录
LOG_DIR = DEFAULT_LOG_DIR
_DAILY_LOG_MAX_BYTES = DAILY_LOG_MAX_BYTES

# Q05（LLM-08）单条日志记录最大长度（含 traceback），超出即截断。
LOG_RECORD_MAX_CHARS = DEFAULT_SETTINGS.logging.record_max_chars

_SUBPROCESS_STDERR_WINDOW = SUBPROCESS_STDERR_WINDOW_BYTES
# Leave space for the logging prefix without losing the exception at the end.
_SUBPROCESS_STDERR_CHARS = LOG_RECORD_MAX_CHARS - 256


def sanitize_log_text(text: str, *, truncate: bool = True) -> str:
    """对日志文本执行凭据脱敏与限长（Q05 / LLM-08）。"""
    text = redact_diagnostic_content(text)
    if truncate and len(text) > LOG_RECORD_MAX_CHARS:
        marker = "...[truncated]\n"
        text = marker + text[-(LOG_RECORD_MAX_CHARS - len(marker)) :]
    return text


class _StderrStream(Protocol):
    def seek(self, offset: int, whence: int = 0, /) -> int: ...

    def read(self, size: int = -1, /) -> bytes: ...


def subprocess_stderr_excerpt(stderr: bytes | str | _StderrStream | None) -> str:
    """Return a short, redacted stderr tail from an owner subprocess."""
    if stderr is None:
        return "<empty>"
    if isinstance(stderr, (bytes, str)):
        cropped = len(stderr) > _SUBPROCESS_STDERR_WINDOW
        raw = stderr[-_SUBPROCESS_STDERR_WINDOW:]
    else:
        try:
            size = stderr.seek(0, 2)
            cropped = size > _SUBPROCESS_STDERR_WINDOW
            stderr.seek(max(0, size - _SUBPROCESS_STDERR_WINDOW))
            raw = stderr.read(_SUBPROCESS_STDERR_WINDOW)
        except (OSError, ValueError):
            return "<unavailable>"

    text = raw.decode("utf-8", errors="replace") if isinstance(raw, bytes) else raw
    if cropped:
        # A window may start inside a credential or its folded continuation.
        # Skip that partial line and any leading continuation lines.
        text = text.partition("\n")[2]
        lines = text.splitlines(keepends=True)
        first_complete = next(
            (index for index, line in enumerate(lines) if line.strip() and not line[0].isspace()),
            len(lines),
        )
        if first_complete < len(lines) and FOLDED_AUTH_VALUE.fullmatch(
            lines[first_complete].strip()
        ):
            # A malformed fold may start with an unindented credential after
            # a header that was truncated at the start of the window.
            lines[first_complete] = "***\n"
        text = "".join(lines[first_complete:])
    safe = sanitize_log_text(text, truncate=False).strip()
    return safe[-_SUBPROCESS_STDERR_CHARS:] or "<empty>"


def log_native_refusal(logger, code, returncode, stderr):
    """Preserve a fixed owner refusal and a redacted stderr tail in both views."""
    try:
        tail = subprocess_stderr_excerpt(stderr)
        _log_execution_record(
            "owner_process_failure",
            {
                "code": code,
                "exit_code": returncode,
                "stderr_tail": tail,
                "references": _failure_references(_FAILURE_CONTEXT.get()),
            },
            logging.ERROR,
        )
        logger.error("%s exit_code=%d stderr=%s", code, returncode, tail)
    except Exception:
        warn_feedback_unavailable("execution failure tracking incomplete")


PACKAGE_ROOT_LOGGER_NAME = "src"


def _effective_log_dir() -> Path:
    if LOG_DIR != DEFAULT_LOG_DIR:
        return Path(LOG_DIR)
    return resolve_log_dir()


def _daily_log_filename() -> str:
    return f"stock_qa_{datetime.now().strftime('%Y%m%d')}.log"


def _is_transient_rollover_error(error: OSError) -> bool:
    """Distinguish transient sharing/lock contention from permanent filesystem errors."""
    winerr = getattr(error, "winerror", None)
    if sys.platform == "win32":
        return winerr in (5, 32, 33) or error.errno in (errno.EACCES, errno.EAGAIN)
    return error.errno in (errno.EAGAIN, errno.EACCES, errno.EBUSY)


class ContentBoundaryFormatter(logging.Formatter):
    """落盘/控制台内容边界：先按常规格式化，再脱敏与限长。"""

    def format(self, record: logging.LogRecord) -> str:
        return sanitize_log_text(
            super().format(record),
            truncate=not record.__dict__.get("_stockqa_structural_failure", False),
        )


class DurableRotatingSink:
    """Cross-process locked rotating writer with os.fsync, deferred rollover, and recovery."""

    def __init__(
        self,
        path: Path | None = None,
        *,
        max_bytes: int = _DAILY_LOG_MAX_BYTES,
        backup_count: int = LOG_BACKUP_COUNT,
        line_sep: str = "\n",
        lock_timeout: float = FILE_LOCK_TIMEOUT_SECONDS,
    ) -> None:
        self._fixed_path = Path(path).absolute() if path is not None else None
        self._max_bytes = max(1, int(max_bytes))
        self._backup_count = max(1, int(backup_count))
        self._line_sep = line_sep
        self._line_sep_bytes = line_sep.encode("ascii")
        self._lock_timeout = max(FILE_LOCK_MIN_TIMEOUT_SECONDS, float(lock_timeout))
        self._warned_permanent: set[tuple[str, str, int | None]] = set()

    @staticmethod
    def _archive_path(active: Path, index: int) -> Path:
        return active.with_name(f"{active.name}.{index}")

    @staticmethod
    def _staging_path(active: Path) -> Path:
        return active.with_name(f"{active.name}.rotating")

    @staticmethod
    def _lock_path(active: Path) -> Path:
        return active.with_name(f"{active.name}.lock")

    def _candidate_paths(self) -> list[Path]:
        if self._fixed_path is not None:
            return [self._fixed_path]
        filename = _daily_log_filename()
        primary = _effective_log_dir().absolute() / filename
        candidates = [primary]
        fallback_dir = resolve_fallback_log_dir()
        if fallback_dir is not None:
            fallback = fallback_dir.absolute() / filename
            if fallback != primary:
                candidates.append(fallback)
        return candidates

    def _warn_permanent_once(self, target: Path, error: OSError) -> None:
        key = (str(target.parent), type(error).__name__, error.errno)
        if key not in self._warned_permanent:
            self._warned_permanent.add(key)
            warn_feedback_unavailable("logging tracking incomplete")

    def _shift_archives(self, active: Path, staging: Path) -> None:
        for idx in range(self._backup_count - 1, 0, -1):
            src = self._archive_path(active, idx)
            dst = self._archive_path(active, idx + 1)
            if src.exists():
                os.replace(str(src), str(dst))
        os.replace(str(staging), str(self._archive_path(active, 1)))

    def _maybe_rotate(self, active: Path, incoming_bytes: int) -> None:
        staging = self._staging_path(active)
        if staging.exists():
            try:
                self._shift_archives(active, staging)
            except OSError as error:
                if _is_transient_rollover_error(error):
                    return
                raise
        try:
            current = active.lstat()
        except FileNotFoundError:
            return
        if not (
            stat.S_ISREG(current.st_mode)
            and current.st_size > 0
            and current.st_size + incoming_bytes > self._max_bytes
        ):
            return
        try:
            os.replace(str(active), str(staging))
        except OSError as error:
            if _is_transient_rollover_error(error):
                # Reader holds a Windows shared read lock: keep both files and append.
                return
            raise
        try:
            self._shift_archives(active, staging)
        except OSError as error:
            if _is_transient_rollover_error(error):
                with suppress(OSError):
                    if not active.exists() and staging.exists():
                        os.replace(str(staging), str(active))
                return
            raise

    def _append_to_path(self, active: Path, body: bytes) -> None:
        active.parent.mkdir(parents=True, exist_ok=True)
        with owner_file_lock(self._lock_path(active), timeout=self._lock_timeout):
            self._maybe_rotate(active, len(body))
            with active.open("a+b") as sink:
                if sink.seek(0, os.SEEK_END):
                    sink.seek(-1, os.SEEK_END)
                    if sink.read(1) != b"\n":
                        sink.write(self._line_sep_bytes)
                sink.write(body)
                sink.flush()
                os.fsync(sink.fileno())

    def probe(self) -> bool:
        """Verify at least one candidate log path is writable; create empty file if absent."""
        last_error: tuple[Path, OSError] | None = None
        for active in self._candidate_paths():
            try:
                active.parent.mkdir(parents=True, exist_ok=True)
                with owner_file_lock(self._lock_path(active), timeout=self._lock_timeout):
                    with active.open("ab"):
                        pass
                self._warned_permanent.clear()
                return True
            except (OSError, ValueError) as error:
                if isinstance(error, OSError):
                    last_error = (active, error)
                else:
                    last_error = (active, OSError(str(error)))
        if last_error is not None:
            self._warn_permanent_once(last_error[0], last_error[1])
        return False

    def write_text(self, text: str) -> bool:
        body = (text + "\n").replace("\n", self._line_sep).encode("utf-8")
        last_error: tuple[Path, OSError] | None = None
        for active in self._candidate_paths():
            try:
                self._append_to_path(active, body)
                self._warned_permanent.clear()
                return True
            except OSError as error:
                last_error = (active, error)
        if last_error is not None:
            self._warn_permanent_once(last_error[0], last_error[1])
        return False

    def write_json_record(self, payload: dict[str, Any]) -> bool:
        """Redact and durably append one JSONL object with fsync and safe rotation."""
        raw = json.dumps(payload, ensure_ascii=False, sort_keys=True)
        safe = redact_diagnostic_content(raw)
        return self.write_text(safe)


class _DailyFileHandler(logging.Handler):
    """Keep the active daily log and rotated segments with fsync and deferred rollover."""

    def __init__(
        self,
        path: Path | None = None,
        *,
        max_bytes: int = _DAILY_LOG_MAX_BYTES,
        backup_count: int = LOG_BACKUP_COUNT,
        probe: bool = True,
    ) -> None:
        super().__init__()
        self._sink = DurableRotatingSink(
            path=path,
            max_bytes=max_bytes,
            backup_count=backup_count,
            line_sep=os.linesep,
        )
        if probe and not self._sink.probe():
            raise OSError("daily log sink unavailable")

    def emit(self, record: logging.LogRecord) -> None:
        if record.__dict__.get("_stockqa_no_file"):
            return
        try:
            rendered = self.format(record)
            self._sink.write_text(rendered)
        except Exception:
            # Logging's default error handler can echo the original, unredacted record.
            warn_feedback_unavailable("logging tracking incomplete")


class _DynamicStderrHandler(logging.Handler):
    """Emit redacted logs to the active sys.stderr without caching a stale stream."""

    def emit(self, record: logging.LogRecord) -> None:
        if record.__dict__.get("_stockqa_structural_failure") or record.__dict__.get(
            "_stockqa_no_console"
        ):
            return
        stream = sys.stderr
        if stream is None:
            return
        try:
            rendered = self.format(record)
            stream.write(rendered + "\n")
            stream.flush()
        except Exception:
            warn_feedback_unavailable("logging tracking incomplete")


class _MarkRecordFilter(logging.Filter):
    """Annotate child records without detaching propagation from the package root logger."""

    def __init__(self, *, no_console: bool = False, no_file: bool = False) -> None:
        super().__init__()
        self._no_console = no_console
        self._no_file = no_file

    def filter(self, record: logging.LogRecord) -> bool:
        if self._no_console:
            record._stockqa_no_console = True
        if self._no_file:
            record._stockqa_no_file = True
        return True


def _build_formatters() -> tuple[ContentBoundaryFormatter, ContentBoundaryFormatter]:
    file_formatter = ContentBoundaryFormatter(
        fmt="%(asctime)s - %(name)s - %(levelname)s - %(funcName)s:%(lineno)d - %(message)s",
        datefmt="%Y-%m-%d %H:%M:%S",
    )
    console_formatter = ContentBoundaryFormatter(
        fmt="%(levelname)s - %(message)s", datefmt="%H:%M:%S"
    )
    return file_formatter, console_formatter


def configure_package_root_logger() -> logging.Logger:
    """Bind the unified 'src' package root logger without blocking propagation or doing import I/O."""
    root = logging.getLogger(PACKAGE_ROOT_LOGGER_NAME)
    if any(getattr(h, "_stockqa_package_root", False) for h in root.handlers):
        return root
    root.setLevel(logging.DEBUG)
    file_formatter, console_formatter = _build_formatters()

    file_handler = _DailyFileHandler(path=None, probe=False)
    file_handler.setLevel(logging.DEBUG)
    file_handler.setFormatter(file_formatter)
    setattr(file_handler, "_stockqa_package_root", True)
    root.addHandler(file_handler)

    console_handler = _DynamicStderrHandler()
    console_handler.setLevel(logging.DEBUG)
    console_handler.setFormatter(console_formatter)
    setattr(console_handler, "_stockqa_package_root", True)
    root.addHandler(console_handler)
    return root


def get_package_logger(name: str, *, level: int = logging.INFO) -> logging.Logger:
    """Return a module logger bridged through the unified package root logger."""
    configure_package_root_logger()
    logger = logging.getLogger(name)
    if logger.level == logging.NOTSET:
        logger.setLevel(level)
    return logger


def get_logger(
    name: str,
    level: int = logging.INFO,
    log_to_file: bool = True,
    log_to_console: bool = True,
    verbose: bool = False,
) -> logging.Logger:
    """获取配置好的日志记录器。

    Args:
        name: 日志记录器名称，通常使用 __name__
        level: 日志级别（默认为 INFO）
        log_to_file: 是否输出到文件（默认为 True）
        log_to_console: 是否输出到控制台（默认为 True）
        verbose: 是否启用详细模式（DEBUG 级别）

    Returns:
        配置好的日志记录器实例

    Example:
        >>> logger = get_logger(__name__)
        >>> logger.info("处理开始")
        >>> logger.error("处理失败")
    """
    if verbose:
        level = logging.DEBUG

    configure_package_root_logger()
    logger = logging.getLogger(name)

    if name == PACKAGE_ROOT_LOGGER_NAME or name.startswith(PACKAGE_ROOT_LOGGER_NAME + "."):
        if name != PACKAGE_ROOT_LOGGER_NAME:
            logger.setLevel(level)
            if not log_to_console or not log_to_file:
                logger.addFilter(
                    _MarkRecordFilter(
                        no_console=not log_to_console,
                        no_file=not log_to_file,
                    )
                )
        return logger

    if logger.handlers:
        return logger

    logger.setLevel(level)
    file_formatter, console_formatter = _build_formatters()

    file_unavailable = False
    if log_to_file:
        try:
            file_handler = _DailyFileHandler(path=None, probe=True)
            file_handler.setLevel(level)
            file_handler.setFormatter(file_formatter)
            logger.addHandler(file_handler)
        except (OSError, ValueError):
            file_unavailable = True

    if log_to_console or file_unavailable:
        console_handler = _DynamicStderrHandler()
        console_handler.setLevel(level)
        console_handler.setFormatter(console_formatter)
        logger.addHandler(console_handler)

    return logger


def set_log_level(logger: logging.Logger, level: int) -> None:
    """动态设置日志级别。

    Args:
        logger: 日志记录器实例
        level: 新的日志级别
    """
    logger.setLevel(level)
    for handler in logger.handlers:
        handler.setLevel(level)


def close_logger(logger: logging.Logger) -> None:
    """关闭日志记录器及其所有处理器。

    Args:
        logger: 要关闭的日志记录器
    """
    for handler in logger.handlers[:]:
        handler.close()
        logger.removeHandler(handler)


configure_package_root_logger()
