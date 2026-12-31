"""Fixed local owner registration bridge, configured by the existing owner client."""

from __future__ import annotations

import atexit
import json
import queue

# The configured first-party OS CLI uses argv, never shell commands.
import subprocess  # nosec B404
import sys
import threading
import weakref
from pathlib import Path
from tempfile import TemporaryDirectory
from typing import Any

from src.utils.logger import get_package_logger, log_native_refusal

from .quick_scan_owner_process_env import route_subprocess_env, run_owner_subprocess
from .quick_scan_result_outbox import canonical_bytes, strict_json_loads

_logger = get_package_logger(__name__)
_REAL_SUBPROCESS_RUN = subprocess.run
_REAL_SUBPROCESS_POPEN = subprocess.Popen
_ORIG_RUN_OWNER_SUBPROCESS = run_owner_subprocess
_MAX_DISPATCH_BYTES = 128 * 1024


def _validate_registration_output(returncode: int, output: Any, stderr: bytes = b"") -> dict:
    if (
        returncode != 0
        or not isinstance(output, dict)
        or set(output) != {"protocol", "status", "paid_dispatch_started", "receipt"}
        or output["protocol"] != "stockwiki.subject_dispatch_cli/1.0.0"
        or output["status"] != "registered"
        or output["paid_dispatch_started"] is not False
    ):
        if returncode == 0:
            log_native_refusal(_logger, "subject_dispatch_owner_rejected", returncode, stderr)
        raise ValueError("subject_dispatch_owner_rejected")
    receipt = output["receipt"]
    if not isinstance(receipt, dict):
        raise ValueError("subject_dispatch_owner_receipt_invalid")
    return receipt


def register(config, current, request, *, process_env=None) -> dict:
    env = route_subprocess_env(config["stockwiki_code_root"], process_env)
    runs = Path(config["runs_dir"])
    runs.mkdir(parents=True, exist_ok=True)
    raw = canonical_bytes(request)
    if len(raw) > _MAX_DISPATCH_BYTES:
        raise ValueError("subject_dispatch_request_too_large")
    with TemporaryDirectory(prefix="subject-dispatch-", dir=runs) as temp:
        path = Path(temp) / "request.json"
        path.write_bytes(raw)
        command = [
            sys.executable,
            "-B",
            "-X",
            "utf8",
            "-m",
            "stockwiki.quick_scan_subject_dispatch_cli",
            "--root",
            config["stockwiki_workspace_root"],
            "--iqs-code-root",
            config["iqs_code_root"],
            "--iqs-release-root",
            config["iqs_release_root"],
            "--subject-key",
            config["subject_key"],
            "--scope",
            config["scope"],
            "--scope-id",
            config["scope_id"],
            "--request",
            str(path),
            "--expected-decision-id",
            current["expected_decision_id"],
            "--expected-anchor-version",
            str(current["anchor_version"]),
        ]
        completed = run_owner_subprocess(
            command,
            cwd=config["stockwiki_code_root"],
            env=env,
            timeout=120,
            failure_code="subject_dispatch_owner_rejected",
            logger=_logger,
            max_stdout_bytes=_MAX_DISPATCH_BYTES,
            unavailable_exc=ValueError,
            unavailable_code="subject_dispatch_owner_unavailable",
            runner=subprocess.run,
        )
    if len(completed.stdout) > _MAX_DISPATCH_BYTES:
        raise ValueError("subject_dispatch_owner_output_too_large")
    output = strict_json_loads(completed.stdout.decode("utf-8"))
    return _validate_registration_output(
        completed.returncode, output, getattr(completed, "stderr", b"")
    )


_ORIG_REGISTER = register


def _stop_proc(proc: subprocess.Popen[bytes] | None) -> None:
    if proc is None:
        return
    try:
        if proc.stdin is not None and not proc.stdin.closed:
            proc.stdin.close()
    except OSError:
        pass
    try:
        if proc.poll() is None:
            proc.wait(timeout=2.0)
    except (OSError, subprocess.TimeoutExpired):
        try:
            proc.terminate()
            proc.wait(timeout=2.0)
        except (OSError, subprocess.TimeoutExpired):
            try:
                proc.kill()
                proc.wait(timeout=1.0)
            except OSError:
                pass
    for stream in (proc.stdout, proc.stderr):
        try:
            if stream is not None and not stream.closed:
                stream.close()
        except OSError:
            pass


class SubjectDispatchSession:
    """Persistent NDJSON worker session for subject dispatch registration.

    Keeps one warm ``stockwiki.quick_scan_subject_dispatch_cli --serve-ndjson``
    child per company run so repeated questions do not spawn 4 cold Python
    interpreters (~11s) before every LLM call. Falls back transparently to
    single-shot ``register()`` whenever subprocess primitives are monkeypatched
    or the target CLI does not support ``--serve-ndjson``.
    """

    def __init__(self, config: dict[str, Any], *, process_env=None, timeout: float = 120.0) -> None:
        self._config = config
        self._process_env = process_env
        self._timeout = float(timeout)
        self._lock = threading.Lock()
        self._proc: subprocess.Popen[bytes] | None = None
        self._lines: queue.Queue[bytes | None] | None = None
        self._stderr_chunks: list[bytes] = []
        self._finalizer: weakref.finalize | None = None
        self._disabled = False
        _LIVE_SESSIONS.add(self)

    def __deepcopy__(self, memo: dict[int, Any]) -> SubjectDispatchSession:
        memo[id(self)] = self
        return self

    def _start_locked(self) -> None:
        if self._proc is not None and self._proc.poll() is None:
            return
        self._stop_locked()
        self._stderr_chunks = []
        env = route_subprocess_env(self._config["stockwiki_code_root"], self._process_env)
        command = [
            sys.executable,
            "-B",
            "-X",
            "utf8",
            "-m",
            "stockwiki.quick_scan_subject_dispatch_cli",
            "--serve-ndjson",
            "--root",
            self._config["stockwiki_workspace_root"],
            "--iqs-code-root",
            self._config["iqs_code_root"],
            "--iqs-release-root",
            self._config["iqs_release_root"],
            "--subject-key",
            self._config["subject_key"],
            "--scope",
            self._config["scope"],
            "--scope-id",
            self._config["scope_id"],
        ]
        # Configured first-party CLI, fixed argv, shell=False.
        proc = subprocess.Popen(  # nosec B603
            command,
            cwd=self._config["stockwiki_code_root"],
            env=env,
            stdin=subprocess.PIPE,
            stdout=subprocess.PIPE,
            stderr=subprocess.PIPE,
            creationflags=getattr(subprocess, "CREATE_NO_WINDOW", 0),
        )
        lines: queue.Queue[bytes | None] = queue.Queue()

        def _read_stdout() -> None:
            assert proc.stdout is not None
            try:
                while True:
                    line = proc.stdout.readline()
                    if not line:
                        break
                    lines.put(line)
            except OSError:
                pass
            finally:
                lines.put(None)

        def _read_stderr() -> None:
            assert proc.stderr is not None
            total = 0
            try:
                while True:
                    chunk = proc.stderr.read(4096)
                    if not chunk:
                        break
                    if total < 65536:
                        self._stderr_chunks.append(chunk)
                        total += len(chunk)
            except OSError:
                pass

        threading.Thread(target=_read_stdout, daemon=True).start()
        threading.Thread(target=_read_stderr, daemon=True).start()
        self._proc = proc
        self._lines = lines
        self._finalizer = weakref.finalize(self, _stop_proc, proc)

    def _stop_locked(self) -> None:
        proc = self._proc
        self._proc = None
        self._lines = None
        if self._finalizer is not None:
            self._finalizer.detach()
            self._finalizer = None
        _stop_proc(proc)

    def close(self) -> None:
        with self._lock:
            self._stop_locked()

    def register(self, current: dict, request: dict) -> dict:
        if (
            self._disabled
            or register is not _ORIG_REGISTER
            or run_owner_subprocess is not _ORIG_RUN_OWNER_SUBPROCESS
            or subprocess.run is not _REAL_SUBPROCESS_RUN
            or subprocess.Popen is not _REAL_SUBPROCESS_POPEN
        ):
            return register(self._config, current, request, process_env=self._process_env)
        raw_req = canonical_bytes(request)
        if len(raw_req) > _MAX_DISPATCH_BYTES:
            raise ValueError("subject_dispatch_request_too_large")
        payload_bytes = (
            json.dumps(
                {
                    "request": request,
                    "expected_decision_id": current["expected_decision_id"],
                    "expected_anchor_version": current["anchor_version"],
                },
                ensure_ascii=False,
                separators=(",", ":"),
                allow_nan=False,
            ).encode("utf-8")
            + b"\n"
        )
        if len(payload_bytes) > _MAX_DISPATCH_BYTES:
            return register(self._config, current, request, process_env=self._process_env)
        with self._lock:
            try:
                self._start_locked()
                proc = self._proc
                lines = self._lines
                assert proc is not None and proc.stdin is not None and lines is not None
                proc.stdin.write(payload_bytes)
                proc.stdin.flush()
                raw_line = lines.get(timeout=self._timeout)
            except (OSError, queue.Empty):
                stderr_bytes = b"".join(self._stderr_chunks)
                self._stop_locked()
                if any(
                    tok in stderr_bytes
                    for tok in (
                        b"--serve-ndjson",
                        b"unrecognized arguments",
                        b"the following arguments are required",
                    )
                ):
                    self._disabled = True
                return register(self._config, current, request, process_env=self._process_env)
            if raw_line is None:
                stderr_bytes = b"".join(self._stderr_chunks)
                self._stop_locked()
                if any(
                    tok in stderr_bytes
                    for tok in (
                        b"--serve-ndjson",
                        b"unrecognized arguments",
                        b"the following arguments are required",
                    )
                ):
                    self._disabled = True
                return register(self._config, current, request, process_env=self._process_env)
            if len(raw_line) > _MAX_DISPATCH_BYTES:
                self._stop_locked()
                raise ValueError("subject_dispatch_owner_output_too_large")
            try:
                envelope = strict_json_loads(raw_line.decode("utf-8"))
            except (UnicodeDecodeError, ValueError):
                self._stop_locked()
                return register(self._config, current, request, process_env=self._process_env)
            if (
                not isinstance(envelope, dict)
                or type(envelope.get("returncode")) is not int
                or not isinstance(envelope.get("output"), dict)
            ):
                self._stop_locked()
                return register(self._config, current, request, process_env=self._process_env)
            return _validate_registration_output(
                envelope["returncode"], envelope["output"], b"".join(self._stderr_chunks)
            )


_LIVE_SESSIONS: weakref.WeakSet[SubjectDispatchSession] = weakref.WeakSet()


@atexit.register
def _close_all_sessions() -> None:
    for session in list(_LIVE_SESSIONS):
        try:
            session.close()
        except Exception:
            pass
