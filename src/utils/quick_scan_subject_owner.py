"""Fixed local owner registration bridge, configured by the existing owner client."""

from __future__ import annotations

# The configured first-party OS CLI uses argv, never shell commands.
import subprocess  # nosec B404
import sys
from pathlib import Path
from tempfile import TemporaryDirectory

from src.utils.logger import get_package_logger, log_native_refusal

from .quick_scan_owner_process_env import route_subprocess_env, run_owner_subprocess
from .quick_scan_result_outbox import canonical_bytes, strict_json_loads

_logger = get_package_logger(__name__)


def register(config, current, request, *, process_env=None) -> dict:
    env = route_subprocess_env(config["stockwiki_code_root"], process_env)
    runs = Path(config["runs_dir"])
    runs.mkdir(parents=True, exist_ok=True)
    raw = canonical_bytes(request)
    if len(raw) > 128 * 1024:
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
            max_stdout_bytes=128 * 1024,
            unavailable_exc=ValueError,
            unavailable_code="subject_dispatch_owner_unavailable",
            runner=subprocess.run,
        )
    if len(completed.stdout) > 128 * 1024:
        raise ValueError("subject_dispatch_owner_output_too_large")
    output = strict_json_loads(completed.stdout.decode("utf-8"))
    if (
        completed.returncode != 0
        or not isinstance(output, dict)
        or set(output) != {"protocol", "status", "paid_dispatch_started", "receipt"}
        or output["protocol"] != "stockwiki.subject_dispatch_cli/1.0.0"
        or output["status"] != "registered"
        or output["paid_dispatch_started"] is not False
    ):
        if completed.returncode == 0:
            log_native_refusal(
                _logger, "subject_dispatch_owner_rejected", completed.returncode, completed.stderr
            )
        raise ValueError("subject_dispatch_owner_rejected")
    receipt = output["receipt"]
    if not isinstance(receipt, dict):
        raise ValueError("subject_dispatch_owner_receipt_invalid")
    return receipt
