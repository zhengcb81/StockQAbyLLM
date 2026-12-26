#!/usr/bin/env python3
"""Fast pre-push CI preflight for StockQAbyLLM (~10s).

Usage:
    python -B scripts/ci_preflight.py
    python -B scripts/ci_preflight.py --install-hook
"""

from __future__ import annotations

import argparse
import ast
import re
import stat
import subprocess
import sys
import time
from pathlib import Path

REPO_ROOT = Path(__file__).resolve().parents[1]

_WORKFLOW_PATH_RE = re.compile(
    r"(?<![A-Za-z0-9_./-])("
    r"(?:tests|scripts|tools)/[A-Za-z0-9_./-]+\.(?:py|json|yaml|yml)"
    r"|requirements(?:-[a-z0-9]+)?\.txt"
    r")(?![A-Za-z0-9_./-])"
)
_MKDOCS_API_RE = re.compile(r"^:::\s+([A-Za-z_][A-Za-z0-9_.]*)\s*$")


def _module_exists(mod: str) -> bool:
    parts = mod.split(".")
    target = REPO_ROOT.joinpath(*parts)
    if target.with_suffix(".py").is_file():
        return True
    if target.is_dir() and ((target / "__init__.py").is_file() or any(target.glob("*.py"))):
        return True
    return False


def _iter_internal_imports(path: Path) -> list[str]:
    try:
        tree = ast.parse(path.read_text(encoding="utf-8-sig"))
    except SyntaxError:
        return []
    found: list[str] = []
    for node in ast.walk(tree):
        if isinstance(node, ast.Import):
            for alias in node.names:
                if alias.name == "src" or alias.name.startswith("src."):
                    found.append(alias.name)
        elif isinstance(node, ast.ImportFrom) and node.level == 0 and node.module:
            if node.module == "src" or node.module.startswith("src."):
                found.append(node.module)
    return found


def check_workflow_paths() -> list[str]:
    errors: list[str] = []
    wf_dir = REPO_ROOT / ".github" / "workflows"
    if not wf_dir.is_dir():
        return errors
    for wf in sorted(wf_dir.glob("*.y*ml")):
        rel = wf.relative_to(REPO_ROOT).as_posix()
        for lineno, line in enumerate(wf.read_text(encoding="utf-8").splitlines(), 1):
            if line.lstrip().startswith("#"):
                continue
            for match in _WORKFLOW_PATH_RE.finditer(line):
                candidate = match.group(1)
                if any(tok in candidate for tok in ("$", "*", "{", "}")):
                    continue
                if not (REPO_ROOT / candidate).exists():
                    errors.append(f"{rel}:{lineno}: missing path '{candidate}'")
    return errors


def check_docs_api_directives() -> list[str]:
    errors: list[str] = []
    api_dir = REPO_ROOT / "docs" / "api"
    if not api_dir.is_dir():
        return errors
    for doc in sorted(api_dir.rglob("*.md")):
        rel = doc.relative_to(REPO_ROOT).as_posix()
        for lineno, line in enumerate(doc.read_text(encoding="utf-8").splitlines(), 1):
            match = _MKDOCS_API_RE.match(line.strip())
            if match is None:
                continue
            dotted = match.group(1)
            if not _module_exists(dotted):
                # Also allow dotted references to a symbol inside an existing module.
                parent = dotted.rsplit(".", 1)[0] if "." in dotted else ""
                if not (parent and _module_exists(parent)):
                    errors.append(f"{rel}:{lineno}: missing mkdocstrings target '{dotted}'")
    return errors


def check_internal_imports() -> list[str]:
    errors: list[str] = []
    for root in (REPO_ROOT / "src", REPO_ROOT / "scripts", REPO_ROOT / "tests"):
        if not root.is_dir():
            continue
        for pf in sorted(root.rglob("*.py")):
            if "__pycache__" in pf.parts:
                continue
            for mod in _iter_internal_imports(pf):
                if not _module_exists(mod):
                    errors.append(f"{pf.relative_to(REPO_ROOT).as_posix()}: broken import '{mod}'")
    return errors


def run_step(label: str, cmd: list[str]) -> bool:
    t0 = time.monotonic()
    proc = subprocess.run(cmd, cwd=REPO_ROOT, check=False)
    dt = time.monotonic() - t0
    status = "PASS" if proc.returncode == 0 else f"FAIL (exit {proc.returncode})"
    print(f"[ci_preflight] {label}: {status} ({dt:.1f}s)", flush=True)
    return proc.returncode == 0


def install_hook() -> int:
    proc = subprocess.run(
        ["git", "rev-parse", "--git-path", "hooks/pre-push"],
        cwd=REPO_ROOT,
        capture_output=True,
        text=True,
        check=False,
    )
    hook_path = (
        Path(proc.stdout.strip())
        if proc.returncode == 0 and proc.stdout.strip()
        else REPO_ROOT / ".git" / "hooks" / "pre-push"
    )
    if not hook_path.is_absolute():
        hook_path = REPO_ROOT / hook_path
    hook_path.parent.mkdir(parents=True, exist_ok=True)
    fallback_py = sys.executable.replace("\\", "/")
    script = f"""#!/bin/sh
# Auto-installed by scripts/ci_preflight.py --install-hook
# Bypass in emergencies with: git push --no-verify
set -eu
ROOT="$(git rev-parse --show-toplevel)"
cd "$ROOT"

pick_python() {{
  for cand in \\
    "$ROOT/.venv/Scripts/python.exe" \\
    "$ROOT/.venv/bin/python" \\
    "$(command -v python 2>/dev/null || true)" \\
    "$(command -v python3 2>/dev/null || true)" \\
    "{fallback_py}"
  do
    if [ -n "$cand" ] && [ -f "$cand" ] && "$cand" -B -c "import ruff, mypy" >/dev/null 2>&1; then
      printf '%s' "$cand"
      return 0
    fi
  done
  return 1
}}

PY="$(pick_python || true)"
if [ -z "$PY" ]; then
  printf '%s\\n' '[ci_preflight] No Python with ruff and mypy found. Install requirements-lock.txt.' >&2
  exit 1
fi

exec "$PY" -B scripts/ci_preflight.py
"""
    hook_path.write_text(script, encoding="utf-8", newline="\n")
    try:
        mode = hook_path.stat().st_mode
        hook_path.chmod(mode | stat.S_IXUSR | stat.S_IXGRP | stat.S_IXOTH)
    except OSError:
        pass
    print(f"[ci_preflight] Installed pre-push hook at {hook_path}")
    return 0


def main(argv: list[str] | None = None) -> int:
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument(
        "--install-hook",
        action="store_true",
        help="Install local .git/hooks/pre-push hook pointing to this script.",
    )
    args = parser.parse_args(argv)
    if args.install_hook:
        return install_hook()

    ok = True
    for label, errs in (
        ("Workflow path integrity", check_workflow_paths()),
        ("Docs API directive integrity", check_docs_api_directives()),
        ("Internal import integrity", check_internal_imports()),
    ):
        if errs:
            print(f"[ci_preflight] {label}: FAIL", file=sys.stderr)
            for err in errs:
                print(f"  - {err}", file=sys.stderr)
            ok = False
        else:
            print(f"[ci_preflight] {label}: PASS", flush=True)

    py = sys.executable
    ok = (
        run_step(
            "ruff",
            [py, "-B", "-m", "ruff", "check", "src", "main.py", "main_with_llm.py", "scripts", "tests"],
        )
        and ok
    )
    ok = (
        run_step(
            "mypy (--platform linux)",
            [py, "-B", "-m", "mypy", "--platform", "linux", "src", "main.py", "main_with_llm.py", "scripts"],
        )
        and ok
    )
    ok = run_step("smoke check", [py, "-B", "scripts/checks.py", "--only", "smoke"]) and ok
    ok = (
        run_step(
            "tool pin parity",
            [py, "-B", "-m", "pytest", "-q", "-o", "addopts=", "tests/unit/test_check_tool_pins.py"],
        )
        and ok
    )
    return 0 if ok else 1


if __name__ == "__main__":
    raise SystemExit(main())
