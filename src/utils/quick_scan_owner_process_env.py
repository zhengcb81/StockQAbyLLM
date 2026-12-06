"""Environment policy for fixed StockWiki CLI subprocesses."""

from __future__ import annotations

import logging
import os

# Fixed first-party owner CLIs use argv lists, never shell=True.
import subprocess  # nosec B404
from collections.abc import Callable, Mapping, Sequence
from pathlib import Path
from typing import Any

from src.utils.logger import log_native_refusal

_OS_KEYS = {
    "SYSTEMROOT",
    "WINDIR",
    "PATH",
    "PATHEXT",
    "COMSPEC",
    "USERPROFILE",
    "APPDATA",
    "LOCALAPPDATA",
    "SYSTEMDRIVE",
}
_PYTHON_DEFAULTS = {
    "PYTHONDONTWRITEBYTECODE": "1",
    "PYTHONUTF8": "1",
    "PYTHONIOENCODING": "utf-8",
}


def system_subprocess_env(source: Mapping[str, str]) -> dict[str, str]:
    """Build the OS-only environment used for read-only native subprocesses."""
    return {
        key: value
        for key, value in source.items()
        if isinstance(key, str) and key.upper() in _OS_KEYS and isinstance(value, str)
    }


def route_subprocess_env(code_root: str, process_env: Mapping[str, str] | None) -> dict[str, str]:
    """Accept a trusted route override or inherit only the ambient OS keys."""
    env = system_subprocess_env(os.environ) if process_env is None else dict(process_env)
    env.update(_PYTHON_DEFAULTS)
    env["PYTHONPATH"] = os.pathsep.join((code_root, env.get("PYTHONPATH", "")))
    return env


def consent_subprocess_env(
    code_root: str,
    process_env: Mapping[str, str] | None,
    python_path: str | None = None,
) -> dict[str, str]:
    """Keep read-only consent subprocesses independent of caller credentials."""
    source = os.environ if process_env is None else process_env
    env = system_subprocess_env(source)
    env.update(_PYTHON_DEFAULTS)
    env["PYTHONPATH"] = python_path or code_root
    if source.get("IQS_C06_RUN_INTEGRATION") == "1":
        owned = Path(source["IQS_C06_OWN"]).resolve()
        env.update(IQS_C06_RUN_INTEGRATION="1", IQS_C06_OWN=str(owned))
        env["PYTHONPATH"] = os.pathsep.join((str(owned / "guard"), env["PYTHONPATH"]))
        scratch = str(owned / "tmp")
        env.update(TEMP=scratch, TMP=scratch, TMPDIR=scratch)
    return env


def run_owner_subprocess(
    command: Sequence[str],
    *,
    cwd: str | Path,
    env: Mapping[str, str],
    timeout: float,
    failure_code: str,
    logger: logging.Logger,
    input_bytes: bytes | None = None,
    max_stdout_bytes: int | None = None,
    unavailable_exc: Callable[[str], Exception] = ValueError,
    unavailable_code: str | None = None,
    runner: Callable[..., Any] | None = None,
) -> subprocess.CompletedProcess[bytes]:
    """Run a fixed owner CLI with bounded timeout, no console window, and redacted stderr logging."""
    exec_fn = subprocess.run if runner is None else runner
    kwargs: dict[str, Any] = {
        "cwd": str(cwd),
        "env": dict(env),
        "capture_output": True,
        "timeout": timeout,
        "check": False,
        "creationflags": getattr(subprocess, "CREATE_NO_WINDOW", 0),
    }
    if input_bytes is None:
        kwargs["stdin"] = subprocess.DEVNULL
    else:
        kwargs["input"] = input_bytes
    try:
        # Validated roots, fixed argv, shell=False.
        completed = exec_fn(list(command), **kwargs)  # nosec B603
    except subprocess.TimeoutExpired as error:
        code = unavailable_code or failure_code
        log_native_refusal(logger, code, -1, error.stderr)
        raise unavailable_exc(code) from error
    except OSError as error:
        code = unavailable_code or failure_code
        log_native_refusal(logger, code, -1, type(error).__name__)
        raise unavailable_exc(code) from error
    stderr_payload = getattr(completed, "stderr", None)
    stdout_payload = getattr(completed, "stdout", b"") or b""
    if completed.returncode != 0 or (
        max_stdout_bytes is not None and len(stdout_payload) > max_stdout_bytes
    ):
        log_native_refusal(logger, failure_code, completed.returncode, stderr_payload)
    return completed
