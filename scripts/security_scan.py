"""Run pip-audit with the Python environment that owns this command."""

import argparse
import subprocess
import sys
from importlib.util import find_spec
from pathlib import Path
from typing import Any

try:
    from src.utils.logger import cli_bootstrap
except ModuleNotFoundError:

    def cli_bootstrap(
        command: Any, *, entry_file: str | None = None, feedback_control: bool = False
    ) -> int:
        _ = (entry_file, feedback_control)
        try:
            return int(command())
        except Exception as error:
            if sys.stderr is not None:
                sys.stderr.write(f"StockQA command failed ({type(error).__name__})\n")
            return 1


def run_pip_audit(strict: bool = False, *, dry_run: bool = False, path: Path | None = None) -> int:
    """Pass the auditor's output and finding/failure status through unchanged."""
    if find_spec("pip_audit") is None:
        print("Install the audit tool with: pip install StockQAbyLLM[security]", file=sys.stderr)
        return 1
    command = [sys.executable, "-m", "pip_audit", "--format", "json", "--desc"]
    if strict:
        command.append("--strict")
    if dry_run:
        command.extend(["--dry-run", "--verbose"])
    if path is not None:
        command.extend(["--path", str(path)])
    result = subprocess.run(
        command,
        stdout=sys.stdout,
        stderr=sys.stderr,
        creationflags=getattr(subprocess, "CREATE_NO_WINDOW", 0),
    )
    return result.returncode


def _run_cli() -> int:
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument(
        "--strict", action="store_true", help="Fail on incomplete dependency collection."
    )
    parser.add_argument(
        "--dry-run", action="store_true", help="Collect packages without querying advisories."
    )
    parser.add_argument(
        "--path", type=Path, help="Inspect installed distributions under this directory."
    )
    args = parser.parse_args()
    return run_pip_audit(strict=args.strict, dry_run=args.dry_run, path=args.path)


def main() -> int:
    return cli_bootstrap(_run_cli, entry_file="security_scan.py")


if __name__ == "__main__":
    raise SystemExit(main())
