"""Capture an isolated install attempt without changing its failure semantics."""

import json
import shutil
import subprocess
import sys
from pathlib import Path


def capture_run(command, *, cwd, work, destination=None, timeout=1800):
    receipt = Path(work) / "acceptance_receipt.json"
    target = Path(destination) if destination else None

    def save():
        if target and receipt.is_file():
            shutil.copyfile(receipt, target)

    try:
        completed = subprocess.run(
            command,
            cwd=cwd,
            capture_output=True,
            text=True,
            encoding="utf-8",
            errors="replace",
            timeout=timeout,
            check=True,
            creationflags=getattr(subprocess, "CREATE_NO_WINDOW", 0),
        )
    except (subprocess.CalledProcessError, subprocess.TimeoutExpired, OSError) as exc:

        def text(value):
            return value.decode("utf-8", errors="replace") if isinstance(value, bytes) else value

        diagnostic = {
            "command": list(map(str, command)),
            "error": type(exc).__name__,
            "detail": str(exc),
            "exit_code": getattr(exc, "returncode", None),
            "timeout_s": getattr(exc, "timeout", None),
            "stdout": text(getattr(exc, "stdout", None)),
            "stderr": text(getattr(exc, "stderr", None)),
        }
        try:
            save()
            evidence_dir = target.parent if target else Path(work)
            path = evidence_dir / "stockqa-installed-failure.json"
            path.write_text(json.dumps(diagnostic, ensure_ascii=False, indent=2), encoding="utf-8")
        except OSError as capture_error:
            print(f"Could not persist install diagnostic: {capture_error}", file=sys.stderr)
        print(diagnostic["stdout"] or "", file=sys.stderr)
        print(diagnostic["stderr"] or "", file=sys.stderr)
        if receipt.is_file():
            try:
                data = json.loads(receipt.read_bytes())
                summary = [c for c in data.get("cases", []) if not c["ok"]]
                print(
                    json.dumps(data.get("failure") or summary, ensure_ascii=True), file=sys.stderr
                )
            except (OSError, ValueError, KeyError) as capture_error:
                print(f"Could not read install receipt: {capture_error}", file=sys.stderr)
        raise
    save()
    return completed
