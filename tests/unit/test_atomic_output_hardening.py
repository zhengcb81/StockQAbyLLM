"""Unit tests for SQA-01 atomic output hardening, output validator atomicity, and LLMProviderError."""

from __future__ import annotations

import errno
import json
import math
import os
import stat
import tempfile
from pathlib import Path
from types import SimpleNamespace
from typing import Any, cast
from unittest.mock import MagicMock

import pytest
import requests

from src.config.settings import (
    ATOMIC_REPLACE_BASE_DELAY_SECONDS,
    ATOMIC_REPLACE_MAX_ATTEMPTS,
    ATOMIC_REPLACE_MAX_DELAY_SECONDS,
)
from src.providers.llm_provider import LLMProvider, LLMProviderError
from src.storage import atomic_output
from src.utils.output_validator import OutputValidator


def _win_oserror(winerror: int, message: str = "transient lock") -> PermissionError:
    error = PermissionError(errno.EACCES, message)
    setattr(error, "winerror", winerror)
    return error


@pytest.mark.parametrize("winerror", [5, 32, 33])
def test_atomic_write_retries_windows_transient_winerrors_and_succeeds(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch, winerror: int
) -> None:
    target = tmp_path / "result.json"
    target.write_text("old-content", encoding="utf-8")

    real_replace = os.replace
    attempts = 0
    sleeps: list[float] = []

    def flaky_replace(src: os.PathLike[str] | str, dst: os.PathLike[str] | str) -> None:
        nonlocal attempts
        attempts += 1
        if attempts < 3:
            raise _win_oserror(winerror, f"simulated WinError {winerror}")
        real_replace(src, dst)

    monkeypatch.setattr(atomic_output.os, "replace", flaky_replace)
    monkeypatch.setattr(atomic_output.time, "sleep", sleeps.append)

    atomic_output.atomic_write_text(target, "new-content", newline="\n")

    assert attempts == 3
    assert sleeps == [
        ATOMIC_REPLACE_BASE_DELAY_SECONDS,
        min(ATOMIC_REPLACE_BASE_DELAY_SECONDS * 2, ATOMIC_REPLACE_MAX_DELAY_SECONDS),
    ]
    assert target.read_text(encoding="utf-8") == "new-content"
    assert list(tmp_path.glob(".stockqa-*.tmp")) == []


def test_atomic_write_exhausts_bounded_exponential_retries_and_cleans_temp(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    target = tmp_path / "result.json"
    target.write_text("original", encoding="utf-8")

    attempts = 0
    sleeps: list[float] = []

    def always_locked(src: os.PathLike[str] | str, dst: os.PathLike[str] | str) -> None:
        nonlocal attempts
        attempts += 1
        raise _win_oserror(32, "sharing violation")

    monkeypatch.setattr(atomic_output.os, "replace", always_locked)
    monkeypatch.setattr(atomic_output.time, "sleep", sleeps.append)

    with pytest.raises(PermissionError):
        atomic_output.atomic_write_bytes(target, b"updated")

    assert attempts == ATOMIC_REPLACE_MAX_ATTEMPTS
    assert len(sleeps) == ATOMIC_REPLACE_MAX_ATTEMPTS - 1
    assert all(0 < delay <= ATOMIC_REPLACE_MAX_DELAY_SECONDS for delay in sleeps)
    assert sleeps == sorted(sleeps)
    assert target.read_text(encoding="utf-8") == "original"
    assert list(tmp_path.glob(".stockqa-*.tmp")) == []


def test_atomic_write_winerror_5_on_existing_directory_fails_immediately_without_sleep(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    target_dir = tmp_path / "existing_dir"
    target_dir.mkdir()

    attempts = 0
    sleeps: list[float] = []

    def deny_dir_replace(src: os.PathLike[str] | str, dst: os.PathLike[str] | str) -> None:
        nonlocal attempts
        attempts += 1
        raise _win_oserror(5, "access denied replacing directory")

    monkeypatch.setattr(atomic_output.os, "replace", deny_dir_replace)
    monkeypatch.setattr(atomic_output.time, "sleep", sleeps.append)

    with pytest.raises(PermissionError):
        atomic_output.atomic_write_bytes(target_dir, b"payload")

    assert attempts == 1
    assert sleeps == []
    assert target_dir.is_dir()
    assert list(tmp_path.glob(".stockqa-*.tmp")) == []


def test_atomic_write_winerror_5_uses_lstat_without_following_symlinks(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    target = tmp_path / "link_target.json"
    real_replace = os.replace
    attempts = 0
    sleeps: list[float] = []
    lstat_calls: list[Path] = []

    def fake_lstat_symlink(path: os.PathLike[str] | str) -> SimpleNamespace:
        lstat_calls.append(Path(path))
        return SimpleNamespace(st_mode=stat.S_IFLNK | 0o777)

    def flaky_replace(src: os.PathLike[str] | str, dst: os.PathLike[str] | str) -> None:
        nonlocal attempts
        attempts += 1
        if attempts == 1:
            raise _win_oserror(5, "transient access denied on symlink target")
        real_replace(src, dst)

    monkeypatch.setattr(atomic_output.os, "lstat", fake_lstat_symlink)
    monkeypatch.setattr(atomic_output.os, "replace", flaky_replace)
    monkeypatch.setattr(atomic_output.time, "sleep", sleeps.append)

    atomic_output.atomic_write_bytes(target, b"after-retry")
    assert attempts == 2
    assert len(sleeps) == 1
    assert lstat_calls == [target]
    assert target.read_bytes() == b"after-retry"

    dir_attempts = 0
    dir_sleeps: list[float] = []

    def fake_lstat_dir(path: os.PathLike[str] | str) -> SimpleNamespace:
        return SimpleNamespace(st_mode=stat.S_IFDIR | 0o755)

    def always_deny(src: os.PathLike[str] | str, dst: os.PathLike[str] | str) -> None:
        nonlocal dir_attempts
        dir_attempts += 1
        raise _win_oserror(5, "access denied on directory")

    monkeypatch.setattr(atomic_output.os, "lstat", fake_lstat_dir)
    monkeypatch.setattr(atomic_output.os, "replace", always_deny)
    monkeypatch.setattr(atomic_output.time, "sleep", dir_sleeps.append)

    with pytest.raises(PermissionError):
        atomic_output.atomic_write_bytes(target, b"blocked")

    assert dir_attempts == 1
    assert dir_sleeps == []
    assert list(tmp_path.glob(".stockqa-*.tmp")) == []


@pytest.mark.parametrize(
    "error_factory",
    [
        lambda: PermissionError(errno.EACCES, "posix permission denied"),
        lambda: OSError(errno.ENOSPC, "no space left on device"),
        lambda: _win_oserror(2, "file not found"),
        lambda: _win_oserror(183, "cannot create existing file"),
    ],
)
def test_atomic_write_posix_or_non_transient_error_fails_immediately_without_sleep(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch, error_factory
) -> None:
    target = tmp_path / "result.json"
    target.write_text("intact", encoding="utf-8")

    attempts = 0
    sleeps: list[float] = []

    def fail_replace(src: os.PathLike[str] | str, dst: os.PathLike[str] | str) -> None:
        nonlocal attempts
        attempts += 1
        err = error_factory()
        if not hasattr(err, "winerror"):
            assert getattr(err, "winerror", None) is None
        raise err

    monkeypatch.setattr(atomic_output.os, "replace", fail_replace)
    monkeypatch.setattr(atomic_output.time, "sleep", sleeps.append)

    with pytest.raises(OSError):
        atomic_output.atomic_write_bytes(target, b"replacement")

    assert attempts == 1
    assert sleeps == []
    assert target.read_text(encoding="utf-8") == "intact"
    assert list(tmp_path.glob(".stockqa-*.tmp")) == []


@pytest.mark.parametrize(
    "kwargs",
    [
        {"max_attempts": True},
        {"max_attempts": False},
        {"max_attempts": 1.5},
        {"max_attempts": 0},
        {"max_attempts": -1},
        {"base_delay": True},
        {"base_delay": False},
        {"base_delay": 0.0},
        {"base_delay": -0.1},
        {"base_delay": math.nan},
        {"base_delay": math.inf},
        {"base_delay": -math.inf},
        {"base_delay": 10**400},
        {"max_delay": True},
        {"max_delay": math.nan},
        {"max_delay": math.inf},
        {"max_delay": 10**400},
        {"base_delay": 0.5, "max_delay": 0.1},
    ],
)
def test_atomic_write_rejects_invalid_retry_bounds_before_touching_disk(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch, kwargs: dict[str, Any]
) -> None:
    target = tmp_path / "result.json"
    target.write_bytes(b"untouched")
    temp_calls = 0
    replace_calls = 0

    def forbid_temp(*args: Any, **kw: Any) -> Any:
        nonlocal temp_calls
        temp_calls += 1
        raise AssertionError("NamedTemporaryFile must not be called for invalid retry bounds")

    def forbid_replace(src: os.PathLike[str] | str, dst: os.PathLike[str] | str) -> None:
        nonlocal replace_calls
        replace_calls += 1
        raise AssertionError("os.replace must not be called for invalid retry bounds")

    monkeypatch.setattr(atomic_output.tempfile, "NamedTemporaryFile", forbid_temp)
    monkeypatch.setattr(atomic_output.os, "replace", forbid_replace)

    with pytest.raises(ValueError):
        atomic_output.atomic_write_bytes(target, b"new", **kwargs)
    with pytest.raises(ValueError):
        atomic_output._replace_with_retry(tmp_path / "src.tmp", target, **kwargs)

    assert temp_calls == 0
    assert replace_calls == 0
    assert list(tmp_path.glob(".stockqa-*.tmp")) == []
    assert target.read_bytes() == b"untouched"


def test_atomic_write_large_max_attempts_never_overflows_exponential_backoff(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    target = tmp_path / "large_retry.json"
    real_replace = os.replace
    attempts = 0
    sleeps: list[float] = []

    def succeed_on_1030th(src: os.PathLike[str] | str, dst: os.PathLike[str] | str) -> None:
        nonlocal attempts
        attempts += 1
        if attempts < 1030:
            raise _win_oserror(32, "long transient lock")
        real_replace(src, dst)

    monkeypatch.setattr(atomic_output.os, "replace", succeed_on_1030th)
    monkeypatch.setattr(atomic_output.time, "sleep", sleeps.append)

    atomic_output.atomic_write_bytes(
        target, b"eventual-success", max_attempts=1030, base_delay=0.02, max_delay=0.5
    )

    assert attempts == 1030
    assert len(sleeps) == 1029
    assert sleeps[0] == 0.02
    assert sleeps[-1] == 0.5
    assert all(math.isfinite(delay) and 0.0 < delay <= 0.5 for delay in sleeps)
    assert target.read_bytes() == b"eventual-success"
    assert list(tmp_path.glob(".stockqa-*.tmp")) == []


def test_atomic_write_fsync_precedes_replace_and_fsync_failure_cleans_temp(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    target = tmp_path / "ordered.json"
    target.write_bytes(b"v0")

    timeline: list[str] = []
    real_fsync = os.fsync
    real_replace = os.replace

    def tracked_fsync(fd: int) -> None:
        timeline.append("fsync")
        real_fsync(fd)

    def tracked_replace(src: os.PathLike[str] | str, dst: os.PathLike[str] | str) -> None:
        timeline.append("replace")
        real_replace(src, dst)

    monkeypatch.setattr(atomic_output.os, "fsync", tracked_fsync)
    monkeypatch.setattr(atomic_output.os, "replace", tracked_replace)

    atomic_output.atomic_write_bytes(target, b"v1")
    assert timeline == ["fsync", "replace"]
    assert target.read_bytes() == b"v1"

    replace_after_fsync_fail = 0

    def failing_fsync(fd: int) -> None:
        raise OSError(errno.EIO, "fsync I/O error")

    def count_replace(src: os.PathLike[str] | str, dst: os.PathLike[str] | str) -> None:
        nonlocal replace_after_fsync_fail
        replace_after_fsync_fail += 1

    monkeypatch.setattr(atomic_output.os, "fsync", failing_fsync)
    monkeypatch.setattr(atomic_output.os, "replace", count_replace)

    with pytest.raises(OSError, match="fsync I/O error"):
        atomic_output.atomic_write_bytes(target, b"v2")

    assert replace_after_fsync_fail == 0
    assert target.read_bytes() == b"v1"
    assert list(tmp_path.glob(".stockqa-*.tmp")) == []


def test_atomic_write_mid_write_exception_cleans_temp_with_zero_fsync_and_zero_replace(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    target = tmp_path / "result.json"
    target.write_bytes(b"original-bytes")

    fsync_calls = 0
    replace_calls = 0
    real_named_temp = tempfile.NamedTemporaryFile

    class _FailingWriteStream:
        def __init__(self, inner: Any) -> None:
            self._inner = inner
            self.name = inner.name

        def __enter__(self) -> _FailingWriteStream:
            self._inner.__enter__()
            return self

        def __exit__(self, exc_type: Any, exc: Any, tb: Any) -> Any:
            return self._inner.__exit__(exc_type, exc, tb)

        def write(self, data: bytes) -> int:
            self._inner.write(data[:3])
            raise OSError(errno.ENOSPC, "disk full mid-write")

        def flush(self) -> None:
            self._inner.flush()

        def fileno(self) -> int:
            return int(self._inner.fileno())

    def failing_named_temp(*args: Any, **kwargs: Any) -> _FailingWriteStream:
        return _FailingWriteStream(real_named_temp(*args, **kwargs))

    def track_fsync(fd: int) -> None:
        nonlocal fsync_calls
        fsync_calls += 1

    def track_replace(src: os.PathLike[str] | str, dst: os.PathLike[str] | str) -> None:
        nonlocal replace_calls
        replace_calls += 1

    monkeypatch.setattr(atomic_output.tempfile, "NamedTemporaryFile", failing_named_temp)
    monkeypatch.setattr(atomic_output.os, "fsync", track_fsync)
    monkeypatch.setattr(atomic_output.os, "replace", track_replace)

    with pytest.raises(OSError, match="disk full mid-write"):
        atomic_output.atomic_write_bytes(target, b"partial-new-bytes")

    assert fsync_calls == 0
    assert replace_calls == 0
    assert list(tmp_path.glob(".stockqa-*.tmp")) == []
    assert target.read_bytes() == b"original-bytes"


def test_output_validator_remove_extra_and_repair_missing_use_atomic_writes(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    output_path = tmp_path / "qa_output.json"
    initial = {
        "Q1": {"score": 8, "description": "good"},
        "EXTRA": {"score": 5, "description": "stale"},
    }
    output_path.write_text(json.dumps(initial, ensure_ascii=False, indent=4), encoding="utf-8")

    write_calls: list[Path] = []
    real_atomic_write_text = atomic_output.atomic_write_text

    def spy_atomic_write_text(path: Path, body: str, *, newline: str | None = None) -> None:
        write_calls.append(Path(path))
        real_atomic_write_text(path, body, newline=newline)

    monkeypatch.setattr("src.utils.output_validator.atomic_write_text", spy_atomic_write_text)

    qa_engine = MagicMock()
    repaired_item = MagicMock()
    repaired_item.to_dict.return_value = {"Q2": {"score": 9, "description": "repaired"}}
    qa_engine.process_question.return_value = repaired_item

    validator = OutputValidator()
    validation = validator.validate(output_path, ["Q1", "Q2"])
    repair = validator.repair(validation, qa_engine, max_retries=1)

    assert repair.repaired_questions == ["Q2"]
    assert repair.failed_questions == []
    assert write_calls == [output_path, output_path]
    final_data = json.loads(output_path.read_text(encoding="utf-8"))
    assert final_data == {
        "Q1": {"score": 8, "description": "good"},
        "Q2": {"score": 9, "description": "repaired"},
    }
    assert list(tmp_path.glob(".stockqa-*.tmp")) == []


def test_output_validator_preserves_original_file_when_atomic_write_fails(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    output_path = tmp_path / "qa_output.json"
    original_text = json.dumps(
        {"Q1": {"score": 7, "description": "orig"}, "EXTRA": {"score": 3, "description": "x"}},
        ensure_ascii=False,
        indent=4,
    )
    output_path.write_text(original_text, encoding="utf-8")

    def boom(path: Path, body: str, *, newline: str | None = None) -> None:
        raise OSError(errno.ENOSPC, "simulated atomic write failure")

    monkeypatch.setattr("src.utils.output_validator.atomic_write_text", boom)

    validator = OutputValidator()
    assert validator._remove_extra_questions(output_path, ["EXTRA"]) is False
    assert output_path.read_text(encoding="utf-8") == original_text

    qa_engine = MagicMock()
    repaired_item = MagicMock()
    repaired_item.to_dict.return_value = {"Q2": {"score": 8, "description": "new"}}
    qa_engine.process_question.return_value = repaired_item

    with pytest.raises(OSError, match="simulated atomic write failure"):
        validator._repair_missing_questions(output_path, ["Q2"], qa_engine, max_retries=1)
    assert output_path.read_text(encoding="utf-8") == original_text


class _RequestFailSyncProvider(LLMProvider):
    provider_name = "sqa01-test"

    def __init__(self) -> None:
        self.api_key = "test-key"
        self.require_search = False
        self.max_retries = 2
        self.format_repair_budget = 0
        self.retry_strategy = type("_R", (), {"get_wait_time": staticmethod(lambda _: 0.0)})()

        class _Client:
            supports_web_search = False

            def send_request(self, prompt: str, **kwargs: Any) -> Any:
                raise requests.ConnectionError("network down")

        self.client = cast(Any, _Client())


def test_llm_provider_raises_typed_error_instead_of_bare_exception() -> None:
    provider = _RequestFailSyncProvider()

    with pytest.raises(LLMProviderError, match="API请求失败") as exc_info:
        provider._call_llm_api("prompt", max_retries=2)
    assert isinstance(exc_info.value, RuntimeError)
    assert isinstance(exc_info.value.__cause__, requests.ConnectionError)

    with pytest.raises(LLMProviderError, match="API调用失败：未知错误") as zero_exc:
        provider._call_llm_api("prompt", max_retries=0)
    assert type(zero_exc.value) is LLMProviderError
