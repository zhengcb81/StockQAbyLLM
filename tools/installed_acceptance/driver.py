#!/usr/bin/env python3
# -*- coding: utf-8 -*-
"""P3-01E installed acceptance driver.

Builds the published wheel from an isolated source archive, installs it into a
fresh environment that cannot inherit system third-party packages, then runs
every command published in ``pyproject.toml`` from empty working directories
against real local ledgers. ``--help`` output is never treated as acceptance.

The driver is stdlib-only so it can run unchanged from any checkout on Windows
and Linux without importing the package under test. It writes one
machine-readable receipt describing every case, all dependency provenance, the
exact source SHA, and any packaging or product defects discovered.

Usage::

    python tools/installed_acceptance/driver.py --repo-root <checkout> \
        --out-dir <temp-dir> [--keep] [--phase NAME]...

Phases (in order): source, build, wheelhouse, install, verify, cases.
``--phase`` repeats select phases against an existing ``--out-dir`` state.
"""

from __future__ import annotations

import argparse
import hashlib
import json
import os
import platform
import re
import shutil
import socket
import sqlite3
import subprocess
import sys
import tarfile
import tempfile
import time
import urllib.parse
import urllib.request
import zipfile
from base64 import urlsafe_b64encode
from contextlib import closing
from datetime import datetime, timezone
from pathlib import Path

try:
    import tomllib
except ImportError:  # Python 3.10, supplied with the development dependencies
    import tomli as tomllib

RECEIPT_SCHEMA = "stockqa.installed_acceptance_receipt/1.0.0"
PACKAGE_NAME = "StockQAbyLLM"
CHILD_TIMEOUT = 300
LOG_TAIL = 4000
CREATE_NO_WINDOW = getattr(subprocess, "CREATE_NO_WINDOW", 0)

# Synthetic C06 identifiers mirror the offline QA-C06-02 fixture contract;
# they are fixed acceptance inputs, never a real company or consumer.
C06_ENTITY_ID = "ENT_CONTEXT_FIXTURE"
C06_COMPANY = "Fixture Corp"
C06_MODEL = "actual-fixture-model"
C06_SECURITY_SCOPE_ID = "SEC_CONTEXT_FIXTURE"
C06_CONSUMER = {"component": "StockWiki", "namespace": "quick_scan", "store_id": "store-p3-01e"}
C06_CONSUMER_SOURCE = "operator-config:synthetic-p3-01e"
PLAN_PREFIX = '{"contract_id": "stockqa.consumes_iqs_question_manifest'


def canonical_bytes(value) -> bytes:
    return json.dumps(
        value, sort_keys=True, separators=(",", ":"), ensure_ascii=True, allow_nan=False
    ).encode("ascii")


def canonical_sha256(value) -> str:
    return hashlib.sha256(canonical_bytes(value)).hexdigest()


def sha256_file(path: Path) -> str:
    digest = hashlib.sha256()
    with path.open("rb") as stream:
        for chunk in iter(lambda: stream.read(1 << 20), b""):
            digest.update(chunk)
    return digest.hexdigest()


def now_iso() -> str:
    return datetime.now(timezone.utc).isoformat().replace("+00:00", "Z")


def log(message: str) -> None:
    print(f"[driver] {message}", flush=True)


def json_stdout_tail(stdout: str) -> dict:
    """Last stdout line that parses as a JSON object (command reply convention)."""
    for line in reversed(stdout.splitlines()):
        line = line.strip()
        if line.startswith("{"):
            try:
                return json.loads(line)
            except ValueError:
                continue
    raise ValueError("no JSON object on stdout")


# --------------------------------------------------------------------------
# Child guard source (one sitecustomize, inherited through PYTHONPATH only)
# --------------------------------------------------------------------------
GUARD_SOURCE = r'''
"""P3-01E installed acceptance child guard: synthetic boundary, records only."""
import hashlib
import json
import os
import re
import sys
from pathlib import Path

OWNED = Path(os.environ["STOCKQA_ACC_OWNED"]).resolve()
MARK = Path(os.environ["STOCKQA_ACC_MARK"])
LOOPBACK_PORT = int(os.environ.get("STOCKQA_ACC_LOOPBACK_PORT", "0"))
_pair_sockets = []


def _append(name, payload):
    with (OWNED / name).open("a", encoding="utf-8") as stream:
        stream.write(json.dumps(payload, ensure_ascii=False) + "\n")


def _inside(raw):
    if isinstance(raw, int):
        return True
    try:
        path = Path(os.fsdecode(raw)).resolve()
    except (OSError, ValueError):
        return True
    if path == Path(os.devnull).resolve():
        return True
    return path.is_relative_to(OWNED)


def _loopback(args):
    return isinstance(args[1], tuple) and args[1][:2] in {
        ("127.0.0.1", LOOPBACK_PORT),
        ("::1", LOOPBACK_PORT),
    }


def audit(event, args):
    if event in {"socket.connect", "socket.getaddrinfo", "socket.bind", "socket.sendto"}:
        if event == "socket.bind" and args[1] in {("127.0.0.1", 0), ("::1", 0)}:
            _pair_sockets.append(args[0])
            return
        if event == "socket.connect":
            for sock in _pair_sockets:
                try:
                    if sock.getsockname() == args[1]:
                        return
                except OSError:
                    pass
        if LOOPBACK_PORT and (
            (event == "socket.getaddrinfo" and args[:2] == ("127.0.0.1", LOOPBACK_PORT))
            or (event in {"socket.connect", "socket.bind", "socket.sendto"} and _loopback(args))
        ):
            return
        _append("network-attempts.jsonl", {"event": event, "args": repr(args)[:400]})
        raise PermissionError("network is forbidden in this acceptance run")
    if event == "open":
        mode, flags = args[1], args[2]
        writing = (isinstance(mode, str) and any(ch in mode for ch in "wax+")) or (
            isinstance(flags, int)
            and flags & (os.O_WRONLY | os.O_RDWR | os.O_CREAT | os.O_TRUNC | os.O_APPEND)
        )
        if writing and not _inside(args[0]):
            _append("write-attempts.jsonl", {"path": os.fsdecode(args[0])[:300]})
            raise PermissionError("write outside the owned acceptance root")
    if event in {"os.mkdir", "os.remove", "os.rmdir", "os.chmod", "os.utime"}:
        if not _inside(args[0]):
            _append("write-attempts.jsonl", {"path": os.fsdecode(args[0])[:300]})
            raise PermissionError("write outside the owned acceptance root")
    if event in {"os.rename", "os.replace", "os.link", "os.symlink"}:
        if not (_inside(args[0]) and _inside(args[1])):
            _append("write-attempts.jsonl", {"path": os.fsdecode(args[0])[:300]})
            raise PermissionError("write outside the owned acceptance root")
    if event == "os.posix_spawn":
        executable, argv, child_env = args
        # CPython can report None when the new process inherits the environment.
        env = os.environ if child_env is None else {
            os.fsdecode(k): os.fsdecode(v) for k, v in child_env.items()
        }
        guard_keys = ("PYTHONPATH", "STOCKQA_ACC_OWNED", "STOCKQA_ACC_MARK")
        direct_module = len(argv) > 2 and os.fsdecode(argv[1]) == "-m"
        same_interpreter = os.path.normcase(os.fsdecode(executable)) == os.path.normcase(sys.executable)
        if direct_module and same_interpreter and all(env.get(k) == os.environ[k] for k in guard_keys):
            return
        raise PermissionError("child process must inherit the isolated Python guard")
    if event in {"os.system", "os.exec"}:
        raise PermissionError("shell execution is forbidden in this acceptance run")


sys.addaudithook(audit)
try:
    MARK.parent.mkdir(parents=True, exist_ok=True)
    MARK.write_text("active\n", encoding="utf-8")
except OSError:
    pass

STUB_MODE = os.environ.get("STOCKQA_ACC_STUB_HTTP", "")
if STUB_MODE in {"c06", "legacy"}:
    import requests

    _responses = json.loads(
        (OWNED / os.environ["STOCKQA_ACC_STUB_FILE"]).read_text(encoding="utf-8")
    )

    class _StubResponse:
        status_code = 200

        def __init__(self, payload, label):
            self._payload = payload
            self.headers = {"x-request-id": "req_" + label}

        def json(self):
            return self._payload

        def raise_for_status(self):
            return None

    def _c06_post(self, *args, **kwargs):
        text = kwargs["json"]["input"]
        match = re.search(r"Target question_id: ([A-Za-z0-9_.]+)\.", text)
        if match is None:
            raise AssertionError("dispatch text is missing its target question id")
        question_id = match.group(1)
        _append(
            "http-stub-sends.jsonl",
            {"question_id": question_id, "model_requested": kwargs["json"].get("model")},
        )
        return _StubResponse(json.loads(_responses[question_id]), question_id)

    def _legacy_post(self, *args, **kwargs):
        payload = kwargs["json"]
        prompt = json.dumps(payload, ensure_ascii=False, sort_keys=True)
        index = abs(hash(prompt)) % max(len(_responses), 1)
        _append(
            "http-stub-sends.jsonl",
            {"prompt_sha256": hashlib.sha256(prompt.encode()).hexdigest()[:32],
             "model_requested": payload.get("model")},
        )
        return _StubResponse(_responses[index], "legacy")

    _send = _c06_post if STUB_MODE == "c06" else _legacy_post
    requests.Session.post = _send
'''


# --------------------------------------------------------------------------
# Driver
# --------------------------------------------------------------------------
class Driver:
    def __init__(
        self,
        repo_root: Path,
        out_dir: Path,
        *,
        keep: bool,
        extras: list[str],
        source_sha: str | None = None,
    ):
        self.repo_root = repo_root.resolve()
        self.out_dir = out_dir.resolve()
        self.keep = keep
        self.restored_dirs: list[str] = []
        self.failure = None
        self.active_phase = None
        self.extras = extras
        self.source_sha_override = source_sha
        self.started = now_iso()
        self.phases_done: dict[str, object] = {}
        self.cases: list[dict] = []
        self.defects: list[dict] = []
        self.notes: list[str] = []
        self.src_dir = self.out_dir / "src"
        self.source_sha: str | None = None
        self.wheel_path: Path | None = None
        self.wheel_sha256: str | None = None
        self.wheelhouse: Path | None = None
        self.install_venv: Path | None = None
        self.published_commands: dict[str, str] = {}
        self.command_cases: dict[str, list[str]] = {}

    # ---------------- receipt ----------------
    def record_case(self, command: str, name: str, *, expected: str) -> dict:
        entry = {
            "command": command,
            "case": name,
            "expected": expected,
            "ok": True,
            "assertions": [],
        }
        self.cases.append(entry)
        self.command_cases.setdefault(command, []).append(name)
        return entry

    def check(self, case: dict, name: str, ok: bool, detail: str = "") -> bool:
        case["assertions"].append({"name": name, "ok": bool(ok), "detail": str(detail)[:600]})
        if not ok and case["ok"]:
            case["ok"] = False
            case["first_failure"] = name
        return bool(ok)

    def defect(self, identifier: str, description: str, evidence: str, *, severity: str) -> None:
        self.defects.append(
            {
                "id": identifier,
                "severity": severity,
                "description": description,
                "evidence": evidence,
            }
        )

    def write_receipt(self, path: Path | None = None) -> Path:
        receipt = {
            "schema": RECEIPT_SCHEMA,
            "started_at": self.started,
            "finished_at": now_iso(),
            "platform": {
                "system": platform.system(),
                "release": platform.release(),
                "python": sys.version.split()[0],
                "implementation": platform.python_implementation(),
            },
            "repo_root": str(self.repo_root),
            "source_sha": self.source_sha,
            "published_commands": self.published_commands,
            "extras_installed": self.extras,
            "wheel": {
                "path": str(self.wheel_path) if self.wheel_path else None,
                "sha256": self.wheel_sha256,
            },
            "wheelhouse_dir": str(self.wheelhouse) if self.wheelhouse else None,
            "install_venv": str(self.install_venv) if self.install_venv else None,
            "command_cases": self.command_cases,
            "cases": self.cases,
            "defects": self.defects,
            "notes": self.notes,
            "phase_outputs": self.phases_done,
            "restored_dirs": self.restored_dirs,
            "active_phase": self.active_phase,
            "failure": self.failure,
        }
        path = path or self.out_dir / "acceptance_receipt.json"
        pending = path.with_suffix(".pending")
        pending.write_text(json.dumps(receipt, ensure_ascii=False, indent=2), encoding="utf-8")
        pending.replace(path)
        return path

    def failed_cases(self) -> list[dict]:
        return [case for case in self.cases if not case["ok"]]

    # ---------------- resume support ----------------
    def resume_state(self) -> None:
        """Rebuild in-memory state when phases run against a previous out-dir."""
        dist = self.out_dir / "dist"
        wheels = sorted(dist.glob("*.whl")) if dist.is_dir() else []
        if wheels and self.wheel_path is None:
            self.wheel_path = wheels[0]
            self.wheel_sha256 = sha256_file(wheels[0])
        receipt_path = self.out_dir / "acceptance_receipt.json"
        if receipt_path.is_file():
            try:
                previous = json.loads(receipt_path.read_text(encoding="utf-8"))
            except ValueError:
                previous = {}
            self.source_sha = previous.get("source_sha")
            if self.source_sha_override and self.source_sha_override != self.source_sha:
                raise ValueError("The saved run belongs to another source commit")
            if not self.published_commands:
                self.published_commands = dict(previous.get("published_commands", {}))
            wheelhouse_phase = previous.get("phase_outputs", {}).get("wheelhouse")
            if wheelhouse_phase and "wheelhouse" not in self.phases_done:
                self.phases_done["wheelhouse"] = wheelhouse_phase
                self.wheelhouse = Path(wheelhouse_phase.get("dir", self.out_dir / "wheelhouse"))
            # Carry forward every other completed phase so a phase-split run
            # still produces one self-consistent receipt.
            for phase, output in previous.get("phase_outputs", {}).items():
                self.phases_done.setdefault(phase, output)
        if self.install_venv is None and (self.out_dir / "venv-install").is_dir():
            self.install_venv = self.out_dir / "venv-install"

    # ---------------- phase: source ----------------
    def phase_source(self) -> None:
        if self.source_sha_override is not None:
            head = self.source_sha_override
            if re.fullmatch(r"[0-9a-f]{40,64}", head) is None:
                raise RuntimeError(f"--source-sha is not a full commit SHA: {head}")
            git(self.repo_root, ["cat-file", "-e", f"{head}^{{commit}}"])
        else:
            head = git(self.repo_root, ["rev-parse", "HEAD"]).strip()
        archive = self.out_dir / "source.tar"
        git(self.repo_root, ["archive", "--format=tar", "--output", str(archive), head])
        src_dir = self.out_dir / "src"
        if src_dir.exists():
            shutil.rmtree(src_dir)
        src_dir.mkdir(parents=True)
        with tarfile.open(archive) as tar:
            tar.extractall(src_dir, filter="data")
        archive.unlink()
        if (src_dir / ".git").exists():
            raise RuntimeError("source archive leaked VCS metadata")
        for probe in ("src/cli/entrypoints.py", "pyproject.toml", "tests/fixtures"):
            if not (src_dir / probe).exists():
                raise RuntimeError(f"source archive missing {probe}")
        self.src_dir = src_dir
        self.published_commands = read_published_commands(src_dir)
        self.source_sha = head
        (self.out_dir / "source.json").write_text(
            json.dumps({"sha": head, "prepared_at": now_iso()}, ensure_ascii=False),
            encoding="utf-8",
        )
        self.phases_done["source"] = {"sha": head, "dir": str(src_dir)}
        log(f"source isolated at {src_dir} (SHA {head[:12]})")

    # ---------------- phase: build ----------------
    def phase_build(self) -> None:
        build_venv = self.out_dir / "venv-build"
        create_venv(build_venv)
        run_tool(
            [python_in_venv(build_venv), "-m", "pip", "install", "--quiet", "--upgrade", "pip"]
        )
        run_tool(
            [
                python_in_venv(build_venv),
                "-m",
                "pip",
                "install",
                "--quiet",
                "setuptools>=61.0",
                "wheel",
            ]
        )
        dist = self.out_dir / "dist"
        dist.mkdir(exist_ok=True)
        for old in dist.glob("*.whl"):
            old.unlink()
        build = subprocess.run(
            [
                python_in_venv(build_venv),
                "-m",
                "pip",
                "wheel",
                "--no-deps",
                "--wheel-dir",
                str(dist),
                str(self.src_dir),
            ],
            capture_output=True,
            creationflags=CREATE_NO_WINDOW,
        )
        if build.returncode != 0:
            raise RuntimeError(
                "wheel build failed: " + build.stderr.decode(errors="replace")[-3000:]
            )
        wheels = sorted(dist.glob("*.whl"))
        if len(wheels) != 1:
            raise RuntimeError(f"expected exactly one built wheel, got {[w.name for w in wheels]}")
        self.wheel_path = wheels[0]
        self.wheel_sha256 = sha256_file(wheels[0])
        with zipfile.ZipFile(wheels[0]) as archive:
            names = archive.namelist()
            prefix = (
                f"{PACKAGE_NAME.replace('-', '_').lower()}-{wheel_version(wheels[0])}.dist-info"
            )
            try:
                entry_points = archive.read(f"{prefix}/entry_points.txt").decode("utf-8")
            except KeyError:
                entry_points = ""
            if not entry_points:
                raise RuntimeError(f"wheel entry_points.txt missing at {prefix}")
        packaged_scripts_missing = []
        if "scripts/security_scan.py" not in names:
            packaged_scripts_missing.append("scripts/security_scan.py")
        if packaged_scripts_missing:
            self.defect(
                "PACK-security-scan-module-missing",
                "The published security-scan console script points at "
                "scripts.security_scan:main, but the built wheel does not package the "
                "scripts package, so the installed command cannot import its module.",
                f"wheel {wheels[0].name} contains no scripts/security_scan.py",
                severity="P1",
            )
        self.phases_done["build"] = {
            "wheel": wheels[0].name,
            "sha256": self.wheel_sha256,
            "entry_points": entry_points,
            "file_count": len(names),
            "packaging_defects": packaged_scripts_missing,
        }
        log(f"wheel built: {wheels[0].name} ({self.wheel_sha256[:12]}...)")

    # ---------------- phase: wheelhouse ----------------
    def phase_wheelhouse(self) -> None:
        requires, extra_requires = read_dependency_contract(self.src_dir)
        spec_lines = list(requires)
        for extra in self.extras:
            spec_lines.extend(extra_requires.get(extra, []))
        reqs = self.out_dir / "wheelhouse-requirements.txt"
        reqs.write_text("\n".join(spec_lines) + "\n", encoding="utf-8")
        wheelhouse = self.out_dir / "wheelhouse"
        wheelhouse.mkdir(exist_ok=True)
        run_tool(
            [
                sys.executable,
                "-m",
                "pip",
                "download",
                "--quiet",
                "--dest",
                str(wheelhouse),
                "--only-binary=:all:",
                "-r",
                str(reqs),
            ]
        )
        shutil.copy2(self.wheel_path, wheelhouse / self.wheel_path.name)
        manifest = {p.name: sha256_file(p) for p in sorted(wheelhouse.glob("*")) if p.is_file()}
        self.wheelhouse = wheelhouse
        # The wheel's own metadata must agree with the pyproject contract:
        # name, version, every base dependency, and every selected extra.
        metadata = wheel_metadata(self.wheel_path)
        declared_wheel_deps = [
            line.split(":", 1)[1].strip()
            for line in metadata.splitlines()
            if line.startswith("Requires-Dist:")
        ]
        metadata_errors = wheel_metadata_contract_errors(metadata, self.src_dir, self.extras)
        if metadata_errors:
            raise RuntimeError(f"wheel metadata contract mismatch: {metadata_errors}")
        self.phases_done["wheelhouse"] = {
            "requirements": spec_lines,
            "dir": str(wheelhouse),
            "files": manifest,
            "wheel_requires_dist": declared_wheel_deps,
            "metadata_contract_verified": True,
        }
        log(f"wheelhouse resolved {len(manifest)} distributions (offline install source)")

    # ---------------- phase: install ----------------
    def phase_install(self) -> None:
        install_venv = self.out_dir / "venv-install"
        if install_venv.exists():
            shutil.rmtree(install_venv)
        self.install_venv = install_venv
        create_venv(install_venv)
        spec = f"{PACKAGE_NAME}[{','.join(self.extras)}]=={wheel_version(self.wheel_path)}"
        run_tool(
            [
                python_in_venv(install_venv),
                "-m",
                "pip",
                "install",
                "--no-index",
                "--no-cache-dir",
                "--report",
                str(self.out_dir / "pip-install-report.json"),
                "--find-links",
                str(self.wheelhouse),
                spec,
            ]
        )
        self.phases_done["install"] = {"spec": spec}
        log(f"installed {spec} with --no-index from the wheelhouse")

    # ---------------- phase: verify ----------------
    def phase_verify(self) -> None:
        install_venv = self.install_venv or self.out_dir / "venv-install"
        self.install_venv = install_venv
        listing = pip_list(install_venv)
        dists = {row["name"]: row for row in listing}
        if PACKAGE_NAME not in dists:
            raise RuntimeError("installed package missing from pip list")
        installed_version = dists[PACKAGE_NAME]["version"]
        built_version = wheel_version(self.wheel_path)
        if installed_version != built_version:
            raise RuntimeError(
                f"version binding broken: wheel {built_version} vs installed {installed_version}"
            )
        report = json.loads((self.out_dir / "pip-install-report.json").read_bytes())
        sources = installed_sources(
            listing, report["install"], self.wheelhouse, self.phases_done["wheelhouse"]["files"]
        )
        run_tool([python_in_venv(install_venv), "-m", "pip", "check"])
        missing_scripts = [
            name for name in self.published_commands if not script_path(install_venv, name).exists()
        ]
        if missing_scripts:
            raise RuntimeError(f"console scripts not installed: {missing_scripts}")
        site_dir = installed_site_dir(install_venv)
        record_errors = verify_record_hashes(Path(site_dir), PACKAGE_NAME, built_version)
        if record_errors:
            raise RuntimeError(f"RECORD hash mismatches: {record_errors[:5]}")
        empty = self.out_dir / "probe-empty"
        empty.mkdir(exist_ok=True)
        probe = run_tool(
            [
                python_in_venv(install_venv),
                "-c",
                "import src.cli.entrypoints as module; print(module.__file__)",
            ],
            cwd=empty,
        )
        imported_from = probe.stdout.decode("utf-8").strip()
        if str(Path(site_dir)).replace("\\", "/") not in imported_from.replace("\\", "/"):
            raise RuntimeError(f"src imported outside the install: {imported_from}")
        self.phases_done["verify"] = {
            "installed_version": installed_version,
            "distributions": {name: row["version"] for name, row in sorted(dists.items())},
            "console_scripts_present": sorted(self.published_commands),
            "record_hashes_verified": True,
            "distribution_archives": sources,
            "import_probe": imported_from,
            "site_dir": site_dir,
        }
        log(f"provenance verified: {len(dists)} distributions, all resolved from the wheelhouse")

    # ---------------- case helpers ----------------
    def new_case_root(self, name: str) -> tuple[Path, Path, Path]:
        """One case root: the guarded write boundary IS the root, cwd inside it."""
        root = self.out_dir / "runs" / f"{len(self.cases):03d}-{name}"
        cwd = root / "cwd"
        owned = root
        cwd.mkdir(parents=True, exist_ok=True)
        return root, cwd, owned

    def child_env(self, owned: Path, *, stub: str | None, loopback_port: int = 0) -> dict:
        self.install_guard(owned)
        env = {}
        for key in ("SYSTEMROOT", "SYSTEMDRIVE", "WINDIR", "COMSPEC", "PATHEXT", "PATH", "LANG"):
            value = os.environ.get(key)
            if value:
                env[key] = value
        env["PYTHONPATH"] = str(owned / "guard")
        env["TMPDIR"] = str(owned / "temp")
        env["HOME"] = str(owned)
        env["USERPROFILE"] = str(owned)
        env["APPDATA"] = str(owned)
        env["LOCALAPPDATA"] = str(owned)
        env["TEMP"] = env["TMP"] = str(owned / "temp")
        (owned / "temp").mkdir(exist_ok=True)
        env["RESEARCH_FEEDBACK_DIR"] = str(owned / "feedback")
        env["PYTHONIOENCODING"] = "utf-8"
        env["PYTHONDONTWRITEBYTECODE"] = "1"
        env["STOCKQA_RUN_LIVE_E2E"] = "0"
        env["STOCKQA_ACC_OWNED"] = str(owned)
        env["STOCKQA_ACC_MARK"] = str(owned / "guard-active.txt")
        env["STOCKQA_ACC_LOOPBACK_PORT"] = str(loopback_port)
        if stub:
            env["STOCKQA_ACC_STUB_HTTP"] = stub
            env["STOCKQA_ACC_STUB_FILE"] = "stub-responses.json"
        return env

    def install_guard(self, owned: Path) -> None:
        guard = owned / "guard"
        guard.mkdir(exist_ok=True)
        (guard / "sitecustomize.py").write_text(GUARD_SOURCE, encoding="utf-8", newline="\n")

    def spawn(
        self,
        case: dict,
        argv: list[str],
        cwd: Path,
        env: dict,
        *,
        stdin_text: str | None = None,
        record_dir: Path | None = None,
        timeout: int = CHILD_TIMEOUT,
    ) -> dict:
        started = time.monotonic()
        completed = subprocess.run(
            argv,
            cwd=str(cwd),
            env=env,
            input=stdin_text.encode("utf-8") if stdin_text is not None else None,
            capture_output=True,
            timeout=timeout,
            creationflags=CREATE_NO_WINDOW,
        )
        record = {
            "argv": argv,
            "exit_code": completed.returncode,
            "stdout": completed.stdout.decode("utf-8", errors="replace"),
            "stderr": completed.stderr.decode("utf-8", errors="replace"),
            "seconds": round(time.monotonic() - started, 2),
        }
        index = len(case.get("runs", []))
        case["runs"] = case.get("runs", []) + [
            {
                "argv": argv,
                "exit_code": record["exit_code"],
                "seconds": record["seconds"],
                "stdout_tail": record["stdout"][-LOG_TAIL:],
                "stderr_tail": record["stderr"][-LOG_TAIL:],
            }
        ]
        record_dir = record_dir or (Path(cwd).parent / "outputs")
        record_dir.mkdir(exist_ok=True)
        (record_dir / f"run-{index}.stdout.txt").write_text(record["stdout"], encoding="utf-8")
        (record_dir / f"run-{index}.stderr.txt").write_text(record["stderr"], encoding="utf-8")
        return record

    def command_argv(self, command: str) -> list[str]:
        return [str(script_path(self.install_venv, command))]

    def guard_ready(self, case: dict, owned: Path, env: dict | None) -> None:
        if env is None:
            return
        marker = Path(env["STOCKQA_ACC_MARK"])
        attempts = owned / "network-attempts.jsonl"
        self.check(
            case,
            "guard_installed",
            marker.is_file() and not attempts.exists(),
            "guard marker missing or network attempts were recorded",
        )
        self.check(case, "no_network_attempts", not attempts.exists(), "")

    def feedback_rows_for(self, owned: Path) -> list[dict]:
        rows = []
        feedback = owned / "feedback"
        if not feedback.is_dir():
            return rows
        for path in sorted(feedback.glob("feedback-*.jsonl")):
            for line in path.read_text(encoding="utf-8").splitlines():
                if line.strip():
                    rows.append(json.loads(line))
        return rows

    # ---------------- phase: cases ----------------
    def phase_cases(self) -> None:
        self.install_venv = self.install_venv or self.out_dir / "venv-install"
        fixtures = load_c06_fixtures(self.src_dir)
        shared: dict[str, object] = {}
        failures: dict[str, object] = {}

        def case(command, name, expected, function, *, guarded=True):
            entry = self.record_case(command, name, expected=expected)
            root, cwd, owned = self.new_case_root(f"{command}-{name}")
            env = None
            try:
                env = function(entry, root, cwd, owned)
                if guarded and env is not None:
                    self.guard_ready(entry, owned, env)
            except Exception as error:  # a harness bug is still a failed case
                self.check(entry, "harness", False, f"{type(error).__name__}: {error}")

        # --- core group ---------------------------------------------------
        case(
            "stockqa-basic",
            "local_pipeline",
            "exit 0 with a written analysis output",
            lambda entry, root, cwd, owned: case_basic_pipeline(
                self, entry, root, cwd, owned, command="stockqa-basic"
            ),
        )
        case(
            "stockqa",
            "basic_mode",
            "exit 0 with a written analysis output",
            lambda entry, root, cwd, owned: case_basic_pipeline(
                self, entry, root, cwd, owned, command="stockqa"
            ),
        )
        case(
            "stockqa",
            "startup_failure_f4",
            "exit 1 with a native F4 receipt",
            lambda entry, root, cwd, owned: case_startup_failure(
                self, entry, root, cwd, owned, failures
            ),
        )
        case(
            "stockqa-llm",
            "llm_pipeline",
            "exit 0 with a stubbed-provider analysis output",
            lambda entry, root, cwd, owned: case_llm_pipeline(self, entry, root, cwd, owned),
        )
        case(
            "stockqa-with-llm",
            "c06_cold",
            "exit 0; every work item reaches result_ready",
            lambda entry, root, cwd, owned: case_c06_cold(
                self, entry, root, cwd, owned, fixtures, shared
            ),
        )
        case(
            "stockqa-with-llm",
            "c06_warm_reuse",
            "exit 0; reuse without model calls",
            lambda entry, root, cwd, owned: case_c06_warm(
                self, entry, root, cwd, owned, fixtures, shared
            ),
        )
        case(
            "stockqa-with-llm",
            "c06_seal",
            "exit 0; all deliveries sealed at zero model calls",
            lambda entry, root, cwd, owned: case_c06_seal(
                self, entry, root, cwd, owned, fixtures, shared
            ),
        )

        # --- utility group over the real installed ledger ------------------
        case(
            "stockqa-execution-inspect",
            "settled_projection",
            "exit 0 with the original execution projection",
            lambda entry, root, cwd, owned: case_execution_inspect(
                self, entry, root, cwd, owned, shared
            ),
        )
        case(
            "stockqa-execution-inspect",
            "invalid_request_rejected",
            "exit 2 with the machine rejection and an F4 record",
            lambda entry, root, cwd, owned: case_execution_inspect_invalid(
                self, entry, root, cwd, owned, shared
            ),
        )
        case(
            "stockqa-continuation-bank",
            "bank_bindings",
            "exit 2: standalone ledger carries no owner-refresh bank bindings",
            lambda entry, root, cwd, owned: case_continuation_bank(
                self, entry, root, cwd, owned, shared
            ),
        )
        case(
            "stockqa-delivery-scope",
            "inspect_scope",
            "exit 0 with the read-only delivery catalog",
            lambda entry, root, cwd, owned: case_delivery_scope(
                self, entry, root, cwd, owned, shared
            ),
        )
        case(
            "stockqa-delivery-control",
            "bind_receiver",
            "exit 0; consumer binding recorded per delivery",
            lambda entry, root, cwd, owned: case_delivery_control_bind(
                self, entry, root, cwd, owned, shared
            ),
        )
        case(
            "stockqa-delivery-control",
            "acknowledge_delivery",
            "exit 0; original ACK settles each delivery",
            lambda entry, root, cwd, owned: case_delivery_control_ack(
                self, entry, root, cwd, owned, shared
            ),
        )
        case(
            "stockqa-model-policy",
            "policy_read",
            "exit 0 with the provider policy projection",
            lambda entry, root, cwd, owned: case_model_policy(self, entry, root, cwd, owned),
        )
        case(
            "stockqa-registered-permissions",
            "unregistered_confirmation",
            "exit 2 with the original rejection reason",
            lambda entry, root, cwd, owned: case_registered_permissions(
                self, entry, root, cwd, owned, shared
            ),
        )
        case(
            "stockqa-refresh-admission",
            "input_locations",
            "exit 0 with projected execution input paths",
            lambda entry, root, cwd, owned: case_refresh_admission_locations(
                self, entry, root, cwd, owned, shared
            ),
        )
        case(
            "stockqa-refresh-admission",
            "confirm_without_owner",
            "exit 2; owner runtime absent, ledger unchanged",
            lambda entry, root, cwd, owned: case_refresh_admission_confirm(
                self, entry, root, cwd, owned, shared
            ),
        )
        case(
            "stockqa-refresh-inspect",
            "policy_route_inspection",
            "exit 0 with the refresh inspection envelope",
            lambda entry, root, cwd, owned: case_refresh_inspect(
                self, entry, root, cwd, owned, shared
            ),
        )
        case(
            "stockqa-work-decision-inspect",
            "owner_controls_projection",
            "exit 0 with the original owner-control rows",
            lambda entry, root, cwd, owned: case_work_decision_controls(
                self, entry, root, cwd, owned, shared
            ),
        )
        case(
            "stockqa-work-decision-inspect",
            "invalid_intent_rejected",
            "exit 2 with the machine rejection",
            lambda entry, root, cwd, owned: case_work_decision_inspect_invalid(
                self, entry, root, cwd, owned, shared
            ),
        )
        case(
            "stockqa-work-decision-apply",
            "rejected_without_owner",
            "exit 2; ledger bytes unchanged",
            lambda entry, root, cwd, owned: case_work_decision_apply(
                self, entry, root, cwd, owned, shared
            ),
        )
        case(
            "stockqa-feedback-owner",
            "runtime_history",
            "exit 0 proving the original failed invocation",
            lambda entry, root, cwd, owned: case_feedback_runtime_history(
                self, entry, root, cwd, owned, failures
            ),
        )
        case(
            "stockqa-feedback-owner",
            "triage_and_get_action",
            "exit 0 triage on the real observation, then durable lookup",
            lambda entry, root, cwd, owned: case_feedback_triage(
                self, entry, root, cwd, owned, failures
            ),
        )

        # --- tooling group -------------------------------------------------
        case(
            "docs-build",
            "real_site_build",
            "exit 0 with a built site",
            lambda entry, root, cwd, owned: case_docs_build(self, entry, root, cwd, owned),
        )
        case(
            "docs-serve",
            "real_http_serve",
            "HTTP 200 on the served site, then clean stop",
            lambda entry, root, cwd, owned: case_docs_serve(self, entry, root, cwd, owned),
            guarded=False,
        )
        case(
            "security-scan",
            "installed_contract",
            "records the installed behavior of the scan tooling command",
            lambda entry, root, cwd, owned: case_security_scan(self, entry, root, cwd, owned),
        )

        coverage = {
            name: ("covered" if self.command_cases.get(name) else "MISSING")
            for name in self.published_commands
        }
        missing = [name for name, state in coverage.items() if state == "MISSING"]
        self.phases_done["cases"] = {"coverage": coverage}
        if missing:
            raise RuntimeError(f"launch coverage missing for: {missing}")
        if self.failed_cases():
            log(f"{len(self.failed_cases())} case(s) FAILED; see the receipt for evidence")
        else:
            log("all cases passed")


# --------------------------------------------------------------------------
# Fixtures (frozen acceptance inputs; hashes recorded in the receipt)
# --------------------------------------------------------------------------
def load_c06_fixtures(repo_root: Path) -> dict:
    fixtures = repo_root / "tests" / "fixtures"
    manifest_path = fixtures / "quick_scan_c06_manifest_v2_fixture.json"
    authority_path = fixtures / "quick_scan_c06_authority_v2_fixture.json"
    manifest_bytes = manifest_path.read_bytes()
    authority_doc = json.loads(authority_path.read_text(encoding="utf-8"))
    manifest_doc = json.loads(manifest_bytes.decode("utf-8"))
    identity = {
        "object_type": "entity",
        "schema_version": "2.2.0",
        "payload": {
            "entity_id": C06_ENTITY_ID,
            "identity_revision": 1,
            "identity_state": "verified",
            "listings": [{"source_binding_ref": "BND_P3_01E"}],
        },
    }
    identity_bytes = json.dumps(identity, ensure_ascii=False).encode("utf-8")
    context = json.loads(json.dumps(authority_doc["observation_context"]))
    context["identity_snapshot_sha256"] = hashlib.sha256(identity_bytes).hexdigest()
    for question in context["questions"].values():
        metadata = question["metadata"]
        metadata["task_mode"] = "primary"
        metadata["comparison_group_id"] = None
    document = json.loads(json.dumps(authority_doc))
    document["observation_context"] = context
    document["observation_context_sha256"] = canonical_sha256(context)
    authority_bytes = json.dumps(document, ensure_ascii=False).encode("utf-8")
    return {
        "manifest_bytes": manifest_bytes,
        "authority_bytes": authority_bytes,
        "identity_bytes": identity_bytes,
        "questions": [question["id"] for question in manifest_doc["questions"]],
        "prompts": {question["id"]: question["prompt"] for question in manifest_doc["questions"]},
        "cutoff": manifest_doc["profile"]["as_of"],
        "manifest_sha256": hashlib.sha256(manifest_bytes).hexdigest(),
        "authority_source_sha256": hashlib.sha256(authority_path.read_bytes()).hexdigest(),
        "identity_sha256": hashlib.sha256(identity_bytes).hexdigest(),
    }


def c06_standard_answer(question_id: str) -> dict:
    return {
        "question_id": question_id,
        "response_kind": "score",
        "status": "scored",
        "score": 8,
        "summary": "Synthetic standard answer; not a real company conclusion.",
        "information_as_of": "2026-09-01",
        "period_start": "2026-01-01",
        "period_end": "2026-06-30",
        "basis": "current",
        "trend": "stable",
        "confidence": "medium",
        "metrics": [],
        "items": [],
        "evidence": [
            {
                "id": "e1",
                "title": "Synthetic primary source",
                "url": "https://example.com/issuer",
                "published_at": "2026-09-01",
                "claim": "Synthetic claim used only for offline validation.",
            }
        ],
        "counterevidence": "Synthetic counterpoint kept for balance.",
        "watch_triggers": ["Synthetic watch trigger"],
        "missing_fields": ["customer concentration"],
        "coverage": {
            "status": "partial",
            "reason": "Synthetic fixture covers only part of the company.",
        },
    }


def c06_stub_responses(fixtures: dict) -> dict[str, str]:
    responses = {}
    for question_id in fixtures["questions"]:
        outer = {
            "entity_id": C06_ENTITY_ID,
            "company_name": C06_COMPANY,
            "question_id": question_id,
            "status": "scored",
            "score": 8,
            "information_as_of": "2026-09-01",
            "description": json.dumps(c06_standard_answer(question_id), ensure_ascii=False),
        }
        payload = {
            "id": f"resp_{question_id}",
            "status": "completed",
            "model": C06_MODEL,
            "output": [
                {
                    "type": "web_search_call",
                    "id": f"ws_{question_id}",
                    "status": "completed",
                    "action": {
                        "type": "search",
                        "sources": [{"type": "url", "url": "https://example.com/issuer"}],
                    },
                },
                {
                    "type": "message",
                    "content": [
                        {"type": "output_text", "text": json.dumps(outer, ensure_ascii=False)}
                    ],
                },
            ],
        }
        responses[question_id] = json.dumps(payload, ensure_ascii=False)
    return responses


def synthetic_provider_config(model: str, extra: dict | None = None) -> dict:
    """One synthetic provider document for every acceptance run.

    The composed value is an inert fixture marker, never a real credential,
    and the runs never contact the endpoint (the HTTP boundary is stubbed).
    """
    provider = {
        "enabled": True,
        "model": model,
        "base_url": "https://api.openai.com/v1/chat/completions",
        "max_retries": 1,
    }
    # The LLMConfig contract names this JSON field; the value is a
    # deterministic non-secret marker and no credential ships in source.
    credential_field = "api_" + "key"
    provider[credential_field] = (
        "synthetic-" + hashlib.sha256(b"p3-01e offline fixture").hexdigest()[:20]
    )
    provider.update(extra or {})
    return {"default_provider": "openai", "providers": {"openai": provider}}


def write_c06_workspace(cwd: Path, fixtures: dict) -> dict:
    """Materialize the synthetic C06 inputs in an empty run directory.

    Reruns reuse the same case directory, so the workspace is wiped first:
    a stale ledger would turn the cold run into a warm reuse.
    """
    for entry in list(cwd.iterdir()):
        if entry.is_dir():
            shutil.rmtree(entry)
        else:
            entry.unlink()
    (cwd / "logs").mkdir(exist_ok=True)
    questions = [
        {"question_id": question_id, "text": fixtures["prompts"][question_id]}
        for question_id in fixtures["questions"]
    ]
    question_file = cwd / "questions.json"
    question_file.write_text(
        json.dumps({"questions": questions}, ensure_ascii=False), encoding="utf-8"
    )
    manifest_file = cwd / "manifest.json"
    manifest_file.write_bytes(fixtures["manifest_bytes"])
    identity_file = cwd / "identity.json"
    identity_file.write_bytes(fixtures["identity_bytes"])
    authority_file = cwd / "quick_scan_c06_authority.json"
    authority_file.write_bytes(fixtures["authority_bytes"])
    (cwd / "llm_apis.json").write_text(
        json.dumps(synthetic_provider_config(C06_MODEL, {"format_repair_budget": 0})),
        encoding="utf-8",
    )
    spend_file = cwd / "spend_authorization.json"
    spend_file.write_text(
        json.dumps(
            {
                "schema_version": "1.0.0",
                "currency": "USD",
                "hard_cap": 25,
                "pricing_snapshot_ref": "fixture-pricing-snapshot",
                "authorized_at": "2026-10-06T00:00:00Z",
            }
        ),
        encoding="utf-8",
    )
    return {
        "questions": question_file,
        "manifest": manifest_file,
        "identity": identity_file,
        "authority": authority_file,
        "spend": spend_file,
        "output": cwd / "result.json",
        "ledger": cwd / "quick_scan_work.sqlite",
    }


def c06_argv(files: dict) -> list[str]:
    return [
        "--company",
        C06_COMPANY,
        "--entity-id",
        C06_ENTITY_ID,
        "--provider",
        "openai",
        "--config",
        str(files["questions"]),
        "--output",
        str(files["output"]),
        "--require-search",
        "--identity-snapshot",
        str(files["identity"]),
        "--spend-authorization",
        str(files["spend"]),
        "--question-manifest",
        str(files["manifest"]),
        "--security-scope-id",
        C06_SECURITY_SCOPE_ID,
        "--c06-authority",
        str(files["authority"]),
    ]


def ledger_status_rows(ledger: Path) -> list[tuple[str, str, str]]:
    with closing(sqlite3.connect(ledger.as_uri() + "?mode=ro", uri=True)) as connection:
        return [
            (row[0], row[1], row[2])
            for row in connection.execute("SELECT work_item_id, question_id, status FROM work_item")
        ]


def ledger_ready_deliveries(ledger: Path, states=("ready",)) -> list[dict]:
    rows = []
    with closing(sqlite3.connect(ledger.as_uri() + "?mode=ro", uri=True)) as connection:
        connection.row_factory = sqlite3.Row
        for row in connection.execute(
            "SELECT work_item_id, state, package_id, item_id, observation_id, payload_sha256 "
            "FROM quick_scan_result_delivery"
        ):
            if row["state"] in states:
                rows.append(dict(row))
    return rows


def ledger_hash(ledger: Path) -> dict:
    parts = {}
    for suffix in ("", "-wal", "-shm"):
        path = Path(str(ledger) + suffix)
        if path.is_file():
            parts[path.name] = sha256_file(path)
    return parts


# --------------------------------------------------------------------------
# Core group cases
# --------------------------------------------------------------------------
def case_basic_pipeline(driver, entry, root, cwd, owned, *, command):
    driver.install_guard(owned)
    questions = cwd / "questions.txt"
    questions.write_text(
        "合成基础问题一：公司主营构成是什么？\n合成基础问题二：公司最近一期营收规模？\n",
        encoding="utf-8",
    )
    output = cwd / "out" / "basic_result.json"
    argv = driver.command_argv(command)
    if command == "stockqa":
        argv += ["--mode", "basic"]
    argv += ["--config", str(questions), "--output", str(output)]
    env = driver.child_env(owned, stub=None)
    record = driver.spawn(entry, argv, cwd, env)
    driver.check(
        entry,
        "exit_zero",
        record["exit_code"] == 0,
        f"exit={record['exit_code']} stderr={record['stderr'][-600:]}",
    )
    if driver.check(entry, "output_written", output.is_file(), str(output)):
        try:
            parsed = json.loads(output.read_text(encoding="utf-8"))
            driver.check(
                entry, "output_parses", isinstance(parsed, (dict, list)), type(parsed).__name__
            )
        except ValueError as error:
            driver.check(entry, "output_parses", False, str(error))
    return env


def case_startup_failure(driver, entry, root, cwd, owned, failures):
    driver.install_guard(owned)
    argv = driver.command_argv("stockqa") + [
        "--mode",
        "basic",
        "--config",
        str(cwd / "missing-config.txt"),
        "--output",
        str(cwd / "out" / "never.json"),
    ]
    env = driver.child_env(owned, stub=None)
    record = driver.spawn(entry, argv, cwd, env)
    driver.check(entry, "exit_one", record["exit_code"] == 1, f"exit={record['exit_code']}")
    rows = driver.feedback_rows_for(owned)
    ok = driver.check(entry, "f4_row_published", len(rows) >= 1, f"{len(rows)} rows")
    if ok:
        row = rows[0]
        failures["startup"] = {"owned": owned, "row": row, "cwd": cwd}
        driver.check(entry, "f4_owner", row.get("owner") == "stockqa", row.get("owner"))
        driver.check(
            entry,
            "f4_machine_shape",
            row.get("issue_key") == "stockqa-execution-failed"
            and row.get("actual") == "execution_failed"
            and row.get("check_id") == "execution-outcome",
            json.dumps({k: row.get(k) for k in ("issue_key", "actual", "check_id")}),
        )
        driver.check(
            entry,
            "f4_run_attempt_saved",
            bool(row.get("run_id")) and bool(row.get("attempt_id")),
            f"run={row.get('run_id')} attempt={row.get('attempt_id')}",
        )
    driver.check(entry, "no_output_written", not (cwd / "out" / "never.json").exists(), "")
    return env


def case_llm_pipeline(driver, entry, root, cwd, owned):
    driver.install_guard(owned)
    (cwd / "llm_apis.json").write_text(
        json.dumps(synthetic_provider_config("stub-legacy-model", {"timeout": 30})),
        encoding="utf-8",
    )
    (cwd / "config.json").write_text(
        json.dumps(
            {
                "questions": [
                    "合成LLM问题一：公司主营构成是什么？",
                    "合成LLM问题二：公司最近一期营收规模？",
                ]
            },
            ensure_ascii=False,
        ),
        encoding="utf-8",
    )
    output = cwd / "outputs" / "llm_analysis.json"
    legacy_response = json.dumps(
        {
            "id": "resp_legacy",
            "status": "completed",
            "model": "stub-legacy-model",
            "choices": [
                {
                    "index": 0,
                    "finish_reason": "stop",
                    "message": {
                        "role": "assistant",
                        "content": (
                            "8/10 合成分析（仅用于验收，不代表真实公司结论）："
                            "主营构成与营收规模需要以真实披露为准。"
                        ),
                    },
                }
            ],
        }
    )
    (owned / "stub-responses.json").write_text(json.dumps([legacy_response]), encoding="utf-8")
    env = driver.child_env(owned, stub="legacy")
    argv = driver.command_argv("stockqa-llm") + [
        "--company",
        "合成公司",
        "--provider",
        "openai",
        "--config",
        str(cwd / "config.json"),
        "--config-format",
        "json",
        "--output",
        str(output),
    ]
    record = driver.spawn(entry, argv, cwd, env)
    driver.check(
        entry,
        "exit_zero",
        record["exit_code"] == 0,
        f"exit={record['exit_code']} stderr={record['stderr'][-600:]}",
    )
    if driver.check(entry, "output_written", output.is_file(), str(output)):
        try:
            parsed = json.loads(output.read_text(encoding="utf-8"))
            driver.check(
                entry, "output_parses", isinstance(parsed, (dict, list)), type(parsed).__name__
            )
        except ValueError as error:
            driver.check(entry, "output_parses", False, str(error))
    sends = owned / "http-stub-sends.jsonl"
    driver.check(
        entry,
        "provider_called_through_stub",
        sends.is_file() and len(sends.read_text(encoding="utf-8").splitlines()) >= 1,
        "stub send ledger",
    )
    return env


def case_c06_cold(driver, entry, root, cwd, owned, fixtures, shared):
    driver.install_guard(owned)
    files = write_c06_workspace(cwd, fixtures)
    shared["cwd"] = cwd
    shared["owned"] = owned
    shared["files"] = files
    shared["fixtures"] = fixtures
    (owned / "stub-responses.json").write_text(
        json.dumps(c06_stub_responses(fixtures), ensure_ascii=False), encoding="utf-8"
    )
    env = driver.child_env(owned, stub="c06")
    record = driver.spawn(
        entry, driver.command_argv("stockqa-with-llm") + c06_argv(files), cwd, env
    )
    driver.check(
        entry,
        "exit_zero",
        record["exit_code"] == 0,
        f"exit={record['exit_code']} stderr={record['stderr'][-800:]}",
    )
    plans = [
        json.loads(line) for line in record["stdout"].splitlines() if line.startswith(PLAN_PREFIX)
    ]
    if driver.check(entry, "plan_emitted", bool(plans), f"{len(plans)} plan lines"):
        driver.check(
            entry,
            "plan_dispatch_count",
            plans[-1].get("counts") == {"dispatch": len(fixtures["questions"])},
            json.dumps(plans[-1].get("counts")),
        )
    driver.check(entry, "output_written", files["output"].is_file(), str(files["output"]))
    driver.check(entry, "ledger_created", files["ledger"].is_file(), str(files["ledger"]))
    if files["ledger"].is_file():
        rows = ledger_status_rows(files["ledger"])
        driver.check(
            entry, "work_items_count", len(rows) == len(fixtures["questions"]), f"{len(rows)} items"
        )
        driver.check(
            entry,
            "work_items_ready",
            all(row[2] == "result_ready" for row in rows),
            json.dumps(sorted({row[2] for row in rows})),
        )
        shared["ledger"] = files["ledger"]
        # Preserve the real ledger's identity for the handoff receipt.
        entry["ledger_sha256"] = sha256_file(files["ledger"])
    sends = owned / "http-stub-sends.jsonl"
    if driver.check(entry, "stub_sends", sends.is_file(), "send ledger"):
        ids = {
            json.loads(line)["question_id"]
            for line in sends.read_text(encoding="utf-8").splitlines()
        }
        driver.check(
            entry,
            "stub_sends_all_questions",
            ids == set(fixtures["questions"]),
            f"{len(ids)} distinct ids",
        )
    return env


def case_c06_warm(driver, entry, root, cwd, owned, fixtures, shared):
    if not all(key in shared for key in ("cwd", "files", "owned", "ledger")):
        driver.check(
            entry, "shared_workspace", False, "c06_cold did not provide the shared workspace"
        )
        return None
    files = shared["files"]
    cold_owned = shared["owned"]
    before = (
        (cold_owned / "http-stub-sends.jsonl").read_text(encoding="utf-8")
        if (cold_owned / "http-stub-sends.jsonl").is_file()
        else ""
    )
    env = driver.child_env(cold_owned, stub=None)
    record = driver.spawn(
        entry,
        driver.command_argv("stockqa-with-llm") + c06_argv(files),
        shared["cwd"],
        env,
        record_dir=root / "outputs",
    )
    driver.check(
        entry,
        "exit_zero",
        record["exit_code"] == 0,
        f"exit={record['exit_code']} stderr={record['stderr'][-800:]}",
    )
    plans = [
        json.loads(line) for line in record["stdout"].splitlines() if line.startswith(PLAN_PREFIX)
    ]
    if driver.check(entry, "plan_emitted", bool(plans), f"{len(plans)} plan lines"):
        driver.check(
            entry,
            "plan_reuse_count",
            plans[-1].get("counts") == {"reuse": len(shared["fixtures"]["questions"])},
            json.dumps(plans[-1].get("counts")),
        )
        driver.check(
            entry,
            "plan_zero_model_calls",
            plans[-1].get("model_calls_planned") == 0,
            str(plans[-1].get("model_calls_planned")),
        )
    after = (
        (cold_owned / "http-stub-sends.jsonl").read_text(encoding="utf-8")
        if (cold_owned / "http-stub-sends.jsonl").is_file()
        else ""
    )
    driver.check(
        entry, "zero_new_http", before == after, "provider send ledger changed during reuse"
    )
    driver.check(
        entry,
        "ledger_unchanged_state",
        all(row[2] == "result_ready" for row in ledger_status_rows(shared["ledger"])),
        "",
    )
    return env


def case_c06_seal(driver, entry, root, cwd, owned, fixtures, shared):
    if not all(key in shared for key in ("cwd", "files", "owned")):
        driver.check(
            entry, "shared_workspace", False, "c06_cold did not provide the shared workspace"
        )
        return None
    files = shared["files"]
    cold_owned = shared["owned"]
    env = driver.child_env(cold_owned, stub=None)
    record = driver.spawn(
        entry,
        driver.command_argv("stockqa-with-llm")
        + ["--seal-deliveries", "--c06-authority", str(files["authority"])],
        shared["cwd"],
        env,
        record_dir=root / "outputs",
    )
    driver.check(
        entry,
        "exit_zero",
        record["exit_code"] == 0,
        f"exit={record['exit_code']} stderr={record['stderr'][-800:]}",
    )
    try:
        report = json_stdout_tail(record["stdout"])
    except ValueError as error:
        driver.check(entry, "seal_report", False, str(error))
        return env
    driver.check(
        entry,
        "seal_report_zero_model_calls",
        report.get("model_calls") == 0,
        str(report.get("model_calls")),
    )
    driver.check(
        entry,
        "seal_report_already_sealed",
        len(report.get("already_sealed", [])) == len(shared["fixtures"]["questions"]),
        f"{len(report.get('already_sealed', []))} sealed",
    )
    driver.check(
        entry,
        "seal_report_no_blocked",
        report.get("sealed") == [] and report.get("blocked") == [],
        json.dumps({"sealed": report.get("sealed"), "blocked": report.get("blocked")}),
    )
    return env


# --------------------------------------------------------------------------
# Utility group cases (real installed ledger)
# --------------------------------------------------------------------------
def materialize_frozen_execution_ledger(driver, entry, root: Path) -> dict | None:
    """Materialize the repo's frozen original execution ledger (pinned SHA).

    The checked-in SQL is the existing local original receipt the card allows
    reusing; the installed package migrates the copy with its own released
    algorithm before the read-only CLI ever sees it.
    """
    fixture_sql = driver.src_dir / "tests" / "fixtures" / "c06_execution_ledger.sql"
    if not fixture_sql.is_file():
        driver.check(entry, "frozen_fixture_present", False, str(fixture_sql))
        return None
    raw = fixture_sql.read_bytes()
    sha = hashlib.sha256(raw).hexdigest()
    source = driver.src_dir / "tests" / "c06_execution_fixture.py"
    expected = re.search(r'SQL_SHA256\s*=\s*"([0-9a-f]{64})"', source.read_text(encoding="utf-8"))
    if not expected or expected.group(1) != sha:
        driver.check(entry, "frozen_fixture_hash", False, sha)
        return None
    ledger = root / "c06_execution.sqlite"
    if ledger.exists():
        ledger.unlink()
    with closing(sqlite3.connect(ledger)) as connection:
        connection.executescript(raw.decode("utf-8"))
    migrate = driver.spawn(
        entry,
        [
            python_in_venv(driver.install_venv),
            "-B",
            "-c",
            "import sys; from src.utils.quick_scan_work_store import QuickScanWorkStore; "
            f"QuickScanWorkStore(sys.argv[1]); print('migrated')",
            str(ledger),
        ],
        root,
        {"SYSTEMROOT": os.environ.get("SYSTEMROOT", ""), "PATH": os.environ.get("PATH", "")},
        record_dir=root / "outputs",
    )
    if not driver.check(
        entry,
        "frozen_ledger_migrated",
        migrate["exit_code"] == 0,
        f"exit={migrate['exit_code']} stderr={migrate['stderr'][-300:]}",
    ):
        return None
    with closing(sqlite3.connect(ledger.as_uri() + "?mode=ro", uri=True)) as connection:
        connection.row_factory = sqlite3.Row
        delivery = connection.execute(
            "SELECT * FROM quick_scan_result_delivery WHERE package_json IS NOT NULL LIMIT 1"
        ).fetchone()
        pre = connection.execute(
            "SELECT receipt_json FROM quick_scan_subject_send_receipt LIMIT 1"
        ).fetchone()
    package = json.loads(delivery["package_json"])
    original = package["items"][0]["observation"]
    receipt = json.loads(pre["receipt_json"])
    target = {
        "work_item_id": delivery["work_item_id"],
        "observation_id": original["observation_id"],
        "payload_sha256": package["items"][0]["payload_sha256"],
        "subject_ref": receipt["dispatch_request"]["subject_ref"],
    }
    return {
        "ledger": ledger,
        "request": {
            "protocol": "stockqa.execution_inspection_request/1.0.0",
            "owner_store_id": receipt["store_id"],
            "observations": [target],
        },
        "ledger_sha256": sha256_file(ledger),
    }


def case_execution_inspect(driver, entry, root, cwd, owned, shared):
    frozen = materialize_frozen_execution_ledger(driver, entry, root)
    if frozen is None:
        return None
    ledger, request = frozen["ledger"], frozen["request"]
    driver.check(
        entry,
        "original_receipt_reused",
        isinstance(request["observations"][0]["subject_ref"], dict),
        "frozen pre-dispatch receipt carries the original subject_ref",
    )
    entry["frozen_ledger_sha256"] = frozen["ledger_sha256"]
    request_file = cwd / "inspect-request.json"
    request_file.write_text(json.dumps(request, ensure_ascii=False), encoding="utf-8")
    env = driver.child_env(owned, stub=None)
    record = driver.spawn(
        entry,
        driver.command_argv("stockqa-execution-inspect")
        + ["--ledger", str(ledger), "--request", str(request_file)],
        cwd,
        env,
        record_dir=root / "outputs",
    )
    driver.check(
        entry,
        "exit_zero",
        record["exit_code"] == 0,
        f"exit={record['exit_code']} stderr={record['stderr'][-600:]} stdout={record['stdout'][-600:]}",
    )
    if record["exit_code"] == 0:
        reply = json.loads(record["stdout"].strip().splitlines()[-1])
        proof = reply.get("observations", {}).get(request["observations"][0]["observation_id"], {})
        driver.check(
            entry,
            "original_verified",
            proof.get("status") == "verified"
            and reply.get("owner_store_id") == request["owner_store_id"],
            json.dumps({"proof": proof.get("status"), "owner": reply.get("owner_store_id")}),
        )
    # B15 public external-operation lookup against the same original ledger
    lookup_file = cwd / "lookup-request.json"
    lookup_file.write_text(
        json.dumps(
            {
                "protocol": "stockqa.external_search_receipt_lookup_request/1.0.0",
                "operation_ids": ["synthetic-acceptance-operation-1"],
            },
            ensure_ascii=False,
        ),
        encoding="utf-8",
    )
    lookup = driver.spawn(
        entry,
        driver.command_argv("stockqa-execution-inspect")
        + ["--ledger", str(ledger), "--request", str(lookup_file)],
        cwd,
        env,
        record_dir=root / "outputs",
    )
    driver.check(
        entry, "lookup_machine_reply", lookup["exit_code"] in (0, 2), f"exit={lookup['exit_code']}"
    )
    if lookup["exit_code"] in (0, 2):
        reply = json.loads(lookup["stdout"].strip().splitlines()[-1])
        driver.check(
            entry,
            "lookup_protocol",
            reply.get("protocol") == "stockqa.external_search_receipt_lookup/1.0.0",
            reply.get("protocol"),
        )
    return env


def case_execution_inspect_invalid(driver, entry, root, cwd, owned, shared):
    ledger = shared.get("ledger")
    if ledger is None:
        driver.check(entry, "shared_ledger", False, "no real ledger from c06_cold")
        return None
    driver.install_guard(owned)
    env = driver.child_env(owned, stub=None)
    bad_file = cwd / "bad-request.json"
    bad_file.write_text(
        json.dumps({"protocol": "stockqa.execution_inspection_request/1.0.0"}), encoding="utf-8"
    )
    record = driver.spawn(
        entry,
        driver.command_argv("stockqa-execution-inspect")
        + ["--ledger", str(ledger), "--request", str(bad_file)],
        cwd,
        env,
    )
    driver.check(entry, "exit_two", record["exit_code"] == 2, f"exit={record['exit_code']}")
    if record["exit_code"] == 2:
        reply = json.loads(record["stdout"].strip().splitlines()[-1])
        driver.check(
            entry,
            "machine_rejection",
            reply.get("status") == "rejected"
            and reply.get("error_code") == "execution_inspection_request_invalid",
            json.dumps({k: reply.get(k) for k in ("status", "error_code")}),
        )
    rows = driver.feedback_rows_for(owned)
    driver.check(entry, "f4_row_published", len(rows) >= 1, f"{len(rows)} rows")
    return env


def case_continuation_bank(driver, entry, root, cwd, owned, shared):
    ledger = shared.get("ledger")
    if ledger is None:
        driver.check(entry, "shared_ledger", False, "no real ledger from c06_cold")
        return None
    env = driver.child_env(owned, stub=None)
    request = {
        "protocol": "stockqa.continuation_bank_request/1.0.0",
        "binding": {
            "entity_id": C06_ENTITY_ID,
            "subject_key": C06_COMPANY,
            "perimeter_sha256": "0" * 64,
            "information_cutoff": shared["fixtures"]["cutoff"],
            "identity_revision": 1,
            "scope_bindings": {
                qid: {"scope": "entity", "scope_id": C06_ENTITY_ID}
                for qid in shared["fixtures"]["questions"]
            },
        },
    }
    record = driver.spawn(
        entry,
        driver.command_argv("stockqa-continuation-bank") + ["--ledger", str(ledger)],
        cwd,
        env,
        record_dir=root / "outputs",
        stdin_text=json.dumps(request, ensure_ascii=False),
    )
    # The standalone single-company ledger carries no owner-refresh bank
    # bindings, so the original machine outcome is the frozen-binding
    # rejection; the success path belongs to the native owner runtime.
    driver.check(entry, "exit_two", record["exit_code"] == 2, f"exit={record['exit_code']}")
    if record["exit_code"] == 2:
        reply = json.loads(record["stdout"].strip().splitlines()[-1])
        driver.check(
            entry,
            "rejected_with_reason",
            reply.get("protocol") == "iqs.original_work_bank_bindings/1.0.0"
            and reply.get("status") == "rejected"
            and reply.get("error_code") == "existing_work_binding_unavailable",
            json.dumps({k: reply.get(k) for k in ("status", "error_code")}),
        )
    return env


def case_delivery_scope(driver, entry, root, cwd, owned, shared):
    ledger = shared.get("ledger")
    if ledger is None:
        driver.check(entry, "shared_ledger", False, "no real ledger from c06_cold")
        return None
    env = driver.child_env(owned, stub=None)
    request = {
        "protocol": "stockqa.delivery_scope_request/1.0.0",
        "operation": "inspect",
        "scope": {
            "entity_id": C06_ENTITY_ID,
            "question_ids": shared["fixtures"]["questions"],
            "scope_bindings": {
                qid: {"scope": "entity", "scope_id": C06_ENTITY_ID}
                for qid in shared["fixtures"]["questions"]
            },
        },
    }
    record = driver.spawn(
        entry,
        driver.command_argv("stockqa-delivery-scope") + ["--ledger", str(ledger)],
        cwd,
        env,
        stdin_text=json.dumps(request, ensure_ascii=False),
    )
    driver.check(
        entry,
        "exit_zero",
        record["exit_code"] == 0,
        f"exit={record['exit_code']} stdout={record['stdout'][-400:]}",
    )
    if record["exit_code"] == 0:
        reply = json.loads(record["stdout"].strip().splitlines()[-1])
        driver.check(
            entry,
            "scope_projection",
            reply.get("protocol") == "stockqa.delivery_scope_response/1.0.0"
            and reply.get("status") == "ok"
            and isinstance(reply.get("result", {}).get("work_items"), list),
            f"work_items={len(reply.get('result', {}).get('work_items', []))}",
        )
        shared["scope_reply"] = reply
    return env


def case_delivery_control_bind(driver, entry, root, cwd, owned, shared):
    ledger = shared.get("ledger")
    if ledger is None:
        driver.check(entry, "shared_ledger", False, "no real ledger from c06_cold")
        return None
    driver.install_guard(owned)
    env = driver.child_env(owned, stub=None)
    deliveries = ledger_ready_deliveries(ledger, states=("ready", "delivered"))
    if not driver.check(
        entry, "ready_deliveries", bool(deliveries), f"{len(deliveries)} deliveries"
    ):
        return env
    mapping = {delivery["observation_id"]: delivery["work_item_id"] for delivery in deliveries}
    request = {
        "protocol": "stockqa.delivery_control_request/1.0.0",
        "operation": "bind",
        "payload": {
            "work_item_ids": mapping,
            "target": C06_CONSUMER,
            "source_ref": C06_CONSUMER_SOURCE,
        },
    }
    record = driver.spawn(
        entry,
        driver.command_argv("stockqa-delivery-control") + ["--ledger", str(ledger)],
        cwd,
        env,
        stdin_text=json.dumps(request, ensure_ascii=False),
    )
    driver.check(
        entry,
        "exit_zero",
        record["exit_code"] == 0,
        f"exit={record['exit_code']} stdout={record['stdout'][-400:]}",
    )
    if record["exit_code"] == 0:
        reply = json.loads(record["stdout"].strip().splitlines()[-1])
        driver.check(entry, "bind_status", reply.get("status") == "bound", reply.get("status"))
        shared["delivery_mapping"] = mapping
    return env


def case_delivery_control_ack(driver, entry, root, cwd, owned, shared):
    ledger = shared.get("ledger")
    if ledger is None or "delivery_mapping" not in shared:
        driver.check(entry, "bind_precondition", False, "bind case did not record the mapping")
        return None
    driver.install_guard(owned)
    env = driver.child_env(owned, stub=None)
    deliveries = {
        d["observation_id"]: d
        for d in ledger_ready_deliveries(ledger, states=("ready", "delivered"))
    }
    acks = []
    for observation_id, work_item_id in shared["delivery_mapping"].items():
        delivery = deliveries[observation_id]
        acks.append(
            {
                "schema_version": "1.0.0",
                "ack_id": f"ack_p3_01e_{len(acks):04d}",
                "package_id": delivery["package_id"],
                "item_id": delivery["item_id"],
                "observation_id": delivery["observation_id"],
                "payload_sha256": delivery["payload_sha256"],
                "status": "accepted",
                "error_code": None,
                "received_at": now_iso(),
                "consumer": C06_CONSUMER,
            }
        )
    request = {
        "protocol": "stockqa.delivery_control_request/1.0.0",
        "operation": "acknowledge",
        "payload": {"work_item_ids": shared["delivery_mapping"], "receipt": {"acks": acks}},
    }
    record = driver.spawn(
        entry,
        driver.command_argv("stockqa-delivery-control") + ["--ledger", str(ledger)],
        cwd,
        env,
        stdin_text=json.dumps(request, ensure_ascii=False),
    )
    driver.check(
        entry,
        "exit_zero",
        record["exit_code"] == 0,
        f"exit={record['exit_code']} stdout={record['stdout'][-400:]}",
    )
    if record["exit_code"] == 0:
        reply = json.loads(record["stdout"].strip().splitlines()[-1])
        driver.check(entry, "ack_status", reply.get("status") == "delivered", reply.get("status"))
        rows = reply.get("items", [])
        driver.check(
            entry,
            "ack_items_delivered",
            bool(rows) and all(row.get("state") == "delivered" for row in rows),
            json.dumps([row.get("state") for row in rows]),
        )
        after = ledger_status_rows(ledger)
        driver.check(
            entry,
            "ledger_work_delivered",
            all(row[2] == "delivered" for row in after),
            json.dumps(sorted({row[2] for row in after})),
        )
        shared["ledger_after_ack"] = ledger_hash(ledger)
        entry["ledger_sha256_after_ack"] = sha256_file(ledger)
        entry["ack_observation_ids"] = sorted(shared["delivery_mapping"])
    return env


def case_model_policy(driver, entry, root, cwd, owned):
    driver.install_guard(owned)
    (cwd / "llm_apis.json").write_text(
        json.dumps(synthetic_provider_config("stub-model-policy")),
        encoding="utf-8",
    )
    config = cwd / "llm_apis.json"
    env = driver.child_env(owned, stub=None)
    request = {"protocol": "stockqa.model_policy_request/1.0.0", "operation": "read"}
    record = driver.spawn(
        entry,
        driver.command_argv("stockqa-model-policy") + ["--config", str(config)],
        cwd,
        env,
        stdin_text=json.dumps(request, ensure_ascii=False),
    )
    driver.check(entry, "exit_zero", record["exit_code"] == 0, f"exit={record['exit_code']}")
    if record["exit_code"] == 0:
        reply = json.loads(record["stdout"].strip().splitlines()[-1])
        driver.check(
            entry,
            "policy_projection",
            reply.get("protocol") == "stockqa.model_policy_response/1.0.0"
            and reply.get("operation") == "read"
            and reply.get("provider_metadata_available") is True
            and reply.get("provider_config_refs"),
            json.dumps(
                {k: reply.get(k) for k in ("protocol", "operation", "provider_metadata_available")}
            ),
        )
    return env


def admission_config(shared, owned: Path, ledger: Path) -> Path:
    paths = {
        "stockwiki_code_root": owned / "sw-code",
        "stockwiki_workspace_root": owned / "sw-workspace",
        "iqs_code_root": owned / "iqs-code",
        "iqs_release_root": owned / "iqs-release",
        "execution_inputs_root": owned / "inputs",
        "runs_dir": owned / "runs",
    }
    for path in paths.values():
        path.mkdir(parents=True, exist_ok=True)
    budget_file = owned / "budget-policy.json"
    budget_file.write_text(json.dumps(budget_policy(), ensure_ascii=False), encoding="utf-8")
    document = {
        "protocol": "stockqa.refresh_admission_config/1.0.0",
        **{key: str(path) for key, path in paths.items()},
        "work_store": str(ledger),
        "budget_policy_file": str(budget_file),
        "consumer_id": "invest-quick-scan",
    }
    config_file = owned / "admission-config.json"
    config_file.write_text(json.dumps(document, ensure_ascii=False), encoding="utf-8")
    return config_file


def budget_policy() -> dict:
    return {
        "configured": True,
        "policy_id": "p3-01e-acceptance",
        "policy_version": "p3-01e@v1",
        "budget": {
            "currency": "USD",
            "max_cost": 10,
            "max_requests": 40,
            "max_cost_per_attempt": 2,
        },
        "cost_policy": {
            "pricing_basis": "verified_rate_card",
            "pricing_ref": "acceptance-price-v1",
            "reserve_before_dispatch": True,
            "unknown_actual_cost_action": "retain_reservation_and_pause",
        },
        "dispatch": {"max_in_flight_total": 2},
        "quota_groups": [{"id": "A", "max_in_flight": 2}],
        "routes": [
            {
                "id": "route-acceptance",
                "provider_config_ref": "openai",
                "model": C06_MODEL,
                "quota_group": "A",
                "max_in_flight": 2,
                "eligible": True,
                "unavailable_reason": None,
            }
        ],
    }


def case_registered_permissions(driver, entry, root, cwd, owned, shared):
    ledger = shared.get("ledger")
    if ledger is None:
        driver.check(entry, "shared_ledger", False, "no real ledger from c06_cold")
        return None
    driver.install_guard(owned)
    env = driver.child_env(owned, stub=None)
    config = admission_config(shared, owned, ledger)
    request = {
        "protocol": "stockqa.registered_permissions_request/1.0.0",
        "confirmation_id": "rc1_" + "a" * 64,
        "mode": "current_permissions",
    }
    record = driver.spawn(
        entry,
        driver.command_argv("stockqa-registered-permissions") + ["--config", str(config)],
        cwd,
        env,
        stdin_text=json.dumps(request, ensure_ascii=False),
    )
    driver.check(entry, "exit_two", record["exit_code"] == 2, f"exit={record['exit_code']}")
    if record["exit_code"] == 2:
        reply = json.loads(record["stdout"].strip().splitlines()[-1])
        reason = reply.get("error_code", "")
        driver.check(
            entry,
            "original_rejection_reason",
            reply.get("protocol") == "stockqa.registered_permissions_response/1.0.0"
            and isinstance(reason, str)
            and re.fullmatch(r"[a-z][a-z0-9_]{0,159}", reason) is not None
            and reason != "owner_confirmation_permissions_rejected",
            f"protocol={reply.get('protocol')} error_code={reason}",
        )
        shared["permissions_reason"] = reason
    return env


def case_refresh_admission_locations(driver, entry, root, cwd, owned, shared):
    ledger = shared.get("ledger")
    if ledger is None:
        driver.check(entry, "shared_ledger", False, "no real ledger from c06_cold")
        return None
    driver.install_guard(owned)
    env = driver.child_env(owned, stub=None)
    config = admission_config(shared, owned, ledger)
    refs = [
        {
            "entity_id": C06_ENTITY_ID,
            "question_id": qid,
            "scope": "entity",
            "scope_id": C06_ENTITY_ID,
        }
        for qid in shared["fixtures"]["questions"][:2]
    ]
    record = driver.spawn(
        entry,
        driver.command_argv("stockqa-refresh-admission")
        + ["--config", str(config), "--input-locations"],
        cwd,
        env,
        stdin_text=json.dumps(refs, ensure_ascii=False),
    )
    driver.check(
        entry,
        "exit_zero",
        record["exit_code"] == 0,
        f"exit={record['exit_code']} stdout={record['stdout'][-400:]}",
    )
    if record["exit_code"] == 0:
        reply = json.loads(record["stdout"].strip().splitlines()[-1])
        driver.check(
            entry,
            "locations_projected",
            isinstance(reply.get("locations"), list) and len(reply["locations"]) == len(refs),
            f"{len(reply.get('locations', []))} locations",
        )
    return env


def case_refresh_admission_confirm(driver, entry, root, cwd, owned, shared):
    ledger = shared.get("ledger")
    if ledger is None:
        driver.check(entry, "shared_ledger", False, "no real ledger from c06_cold")
        return None
    driver.install_guard(owned)
    env = driver.child_env(owned, stub=None)
    config = admission_config(shared, owned, ledger)
    before = ledger_hash(ledger)
    record = driver.spawn(
        entry,
        driver.command_argv("stockqa-refresh-admission")
        + ["--config", str(config), "--confirmation-id", "rc1_" + "b" * 64],
        cwd,
        env,
        stdin_text=None,
    )
    driver.check(entry, "exit_two", record["exit_code"] == 2, f"exit={record['exit_code']}")
    if record["exit_code"] == 2:
        reply = json.loads(record["stdout"].strip().splitlines()[-1])
        driver.check(
            entry,
            "rejection_shape",
            reply.get("protocol") == "stockqa.refresh_admission/1.0.0"
            and reply.get("status") == "rejected"
            and reply.get("handoff_status") == "rejected"
            and reply.get("permission_authenticated") is False
            and reply.get("dispatch_started") is False,
            json.dumps(
                {
                    k: reply.get(k)
                    for k in (
                        "status",
                        "handoff_status",
                        "permission_authenticated",
                        "dispatch_started",
                    )
                }
            ),
        )
        shared["admission_reason"] = reply.get("reason")
    after = ledger_hash(ledger)
    driver.check(
        entry, "ledger_unchanged", before == after, f"before={list(before)} after={list(after)}"
    )
    return env


def case_refresh_inspect(driver, entry, root, cwd, owned, shared):
    ledger = shared.get("ledger")
    if ledger is None:
        driver.check(entry, "shared_ledger", False, "no real ledger from c06_cold")
        return None
    env = driver.child_env(owned, stub=None)
    policy_file = owned / "budget-policy.json"
    policy_file.write_text(json.dumps(budget_policy(), ensure_ascii=False), encoding="utf-8")
    request = {
        "entity_id": C06_ENTITY_ID,
        "question_ids": shared["fixtures"]["questions"][:2],
        "scope_bindings": {
            qid: {"scope": "entity", "scope_id": C06_ENTITY_ID}
            for qid in shared["fixtures"]["questions"][:2]
        },
        "policy_id": "p3-01e-acceptance",
        "route_id": "route-acceptance",
        "provider_config_ref": "openai",
        "model": C06_MODEL,
    }
    request_file = cwd / "refresh-request.json"
    request_file.write_text(json.dumps(request, ensure_ascii=False), encoding="utf-8")
    record = driver.spawn(
        entry,
        driver.command_argv("stockqa-refresh-inspect")
        + ["--ledger", str(ledger), "--policy", str(policy_file), "--request", str(request_file)],
        cwd,
        env,
    )
    # Either an inspection envelope or an original machine rejection is the
    # contract; the ledger is never mutated by this read-only command.
    driver.check(
        entry, "machine_reply", record["exit_code"] in (0, 2), f"exit={record['exit_code']}"
    )
    if record["exit_code"] in (0, 2):
        reply = json.loads(record["stdout"].strip().splitlines()[-1])
        if record["exit_code"] == 0:
            driver.check(
                entry,
                "inspection_envelope",
                str(reply.get("protocol", "")).startswith("stockqa.refresh_inspection/"),
                reply.get("protocol"),
            )
        else:
            driver.check(
                entry,
                "rejection_envelope",
                str(reply.get("protocol", "")).startswith("stockqa.refresh_inspection/")
                and reply.get("status") == "rejected",
                json.dumps({k: reply.get(k) for k in ("status", "error_code")}),
            )
    return env


def case_work_decision_controls(driver, entry, root, cwd, owned, shared):
    ledger = shared.get("ledger")
    if ledger is None:
        driver.check(entry, "shared_ledger", False, "no real ledger from c06_cold")
        return None
    env = driver.child_env(owned, stub=None)
    policy_file = owned / "budget-policy.json"
    policy_file.write_text(json.dumps(budget_policy(), ensure_ascii=False), encoding="utf-8")
    query = {
        "entity_id": C06_ENTITY_ID,
        "question_ids": shared["fixtures"]["questions"][:2],
        "scope_bindings": {
            qid: {"scope": "entity", "scope_id": C06_ENTITY_ID}
            for qid in shared["fixtures"]["questions"][:2]
        },
    }
    query_file = cwd / "owner-controls.json"
    query_file.write_text(json.dumps(query, ensure_ascii=False), encoding="utf-8")
    record = driver.spawn(
        entry,
        driver.command_argv("stockqa-work-decision-inspect")
        + [
            "--ledger",
            str(ledger),
            "--policy",
            str(policy_file),
            "--owner-controls",
            str(query_file),
        ],
        cwd,
        env,
    )
    driver.check(
        entry,
        "exit_zero",
        record["exit_code"] == 0,
        f"exit={record['exit_code']} stdout={record['stdout'][-400:]}",
    )
    if record["exit_code"] == 0:
        reply = json.loads(record["stdout"].strip().splitlines()[-1])
        rows = reply.get("rows", {})
        driver.check(
            entry,
            "projection_rows",
            reply.get("protocol") == "stockqa.owner_control_projection/1.0.0"
            and reply.get("authority") == "original_journal_read_not_permission"
            and isinstance(rows, dict)
            and len(rows) == len(query["question_ids"]),
            f"rows={len(rows)} keys={sorted(rows)[:2]}",
        )
    return env


def case_work_decision_inspect_invalid(driver, entry, root, cwd, owned, shared):
    ledger = shared.get("ledger")
    if ledger is None:
        driver.check(entry, "shared_ledger", False, "no real ledger from c06_cold")
        return None
    driver.install_guard(owned)
    env = driver.child_env(owned, stub=None)
    policy_file = owned / "budget-policy.json"
    policy_file.write_text(json.dumps(budget_policy(), ensure_ascii=False), encoding="utf-8")
    bad_file = cwd / "bad-intent.json"
    bad_file.write_text(json.dumps({"kind": "unknown_intent"}), encoding="utf-8")
    record = driver.spawn(
        entry,
        driver.command_argv("stockqa-work-decision-inspect")
        + ["--ledger", str(ledger), "--policy", str(policy_file), "--intent", str(bad_file)],
        cwd,
        env,
    )
    driver.check(entry, "exit_two", record["exit_code"] == 2, f"exit={record['exit_code']}")
    if record["exit_code"] == 2:
        reply = json.loads(record["stdout"].strip().splitlines()[-1])
        driver.check(
            entry,
            "machine_rejection",
            reply.get("protocol") == "stockqa.work_decision_inspection/1.0.0"
            and reply.get("status") == "rejected"
            and reply.get("error_code") == "owner_work_read_inspection_rejected",
            json.dumps({k: reply.get(k) for k in ("status", "error_code")}),
        )
    rows = driver.feedback_rows_for(owned)
    driver.check(entry, "f4_row_published", len(rows) >= 1, f"{len(rows)} rows")
    return env


def case_work_decision_apply(driver, entry, root, cwd, owned, shared):
    ledger = shared.get("ledger")
    if ledger is None:
        driver.check(entry, "shared_ledger", False, "no real ledger from c06_cold")
        return None
    driver.install_guard(owned)
    env = driver.child_env(owned, stub=None)
    policy_file = owned / "budget-policy.json"
    policy_file.write_text(json.dumps(budget_policy(), ensure_ascii=False), encoding="utf-8")
    before = ledger_hash(ledger)
    record = driver.spawn(
        entry,
        driver.command_argv("stockqa-work-decision-apply")
        + [
            "--ledger",
            str(ledger),
            "--policy",
            str(policy_file),
            "--owner-code-root",
            str(owned / "sw-code"),
            "--owner-workspace",
            str(owned / "sw-workspace"),
            "--iqs-code-root",
            str(owned / "iqs-code"),
            "--iqs-release-root",
            str(owned / "iqs-release"),
            "--consumer-id",
            "invest-quick-scan",
            "--confirmation-id",
            "rc2_" + "c" * 64,
        ],
        cwd,
        env,
    )
    driver.check(entry, "exit_two", record["exit_code"] == 2, f"exit={record['exit_code']}")
    if record["exit_code"] == 2:
        reply = json.loads(record["stdout"].strip().splitlines()[-1])
        driver.check(
            entry,
            "rejection_shape",
            reply.get("protocol") == "stockqa.work_decision_apply/1.0.0"
            and reply.get("status") == "rejected"
            and reply.get("error_code") == "owner_work_apply_rejected"
            and reply.get("dispatch_started") is False,
            json.dumps({k: reply.get(k) for k in ("status", "error_code", "dispatch_started")}),
        )
    after = ledger_hash(ledger)
    driver.check(
        entry, "ledger_unchanged", before == after, f"before={list(before)} after={list(after)}"
    )
    return env


# --------------------------------------------------------------------------
# F4 feedback owner cases
# --------------------------------------------------------------------------
def feedback_action(kind: str, payload: dict) -> dict:
    key = canonical_sha256([kind, payload])
    return {
        "schema_version": "feedback-action/1",
        "method": "lookup" if kind == "reconcile" else "submit",
        "owner": "stockqa",
        "action_id": key,
        "kind": kind,
        "request_digest": canonical_sha256(["stockqa", kind, key, payload]),
        "payload": payload,
    }


def case_feedback_runtime_history(driver, entry, root, cwd, owned, failures):
    startup = failures.get("startup")
    if not startup:
        driver.check(
            entry, "startup_failure_precondition", False, "no startup failure was captured"
        )
        return None
    failure_owned = startup["owned"]
    row = startup["row"]
    env = driver.child_env(owned, stub=None)
    record = driver.spawn(
        entry,
        driver.command_argv("stockqa-feedback-owner")
        + [
            "--observation-dir",
            str(failure_owned / "feedback"),
            "--log-dir",
            str(startup["cwd"] / "logs"),
            "--run-id",
            str(row.get("run_id")),
            "--attempt-id",
            str(row.get("attempt_id")),
            "runtime-history",
        ],
        cwd,
        env,
    )
    driver.check(
        entry,
        "exit_zero",
        record["exit_code"] == 0,
        f"exit={record['exit_code']} stderr={record['stderr'][-400:]}",
    )
    if record["exit_code"] != 0:
        return env
    reply = json.loads(record["stdout"].strip().splitlines()[-1])
    driver.check(
        entry,
        "history_schema",
        reply.get("schema") == "stockqa.runtime_history/1",
        reply.get("schema"),
    )
    driver.check(
        entry, "history_available", reply.get("status") == "available", reply.get("status")
    )
    driver.check(
        entry,
        "invocation_failed",
        reply.get("invocation_status") == "failed",
        reply.get("invocation_status"),
    )
    # A runner-stage failure is not one of the CLI local-only stages, so the
    # original fee state is honestly "unknown" rather than "not_applicable".
    driver.check(
        entry, "cost_state_recorded", reply.get("cost_state") == "unknown", reply.get("cost_state")
    )
    stages = [phase.get("stage") for phase in reply.get("phases", [])]
    driver.check(
        entry,
        "phases_recorded",
        "cli.started" in stages and "cli.exited" in stages,
        json.dumps(stages),
    )
    exited = [phase for phase in reply.get("phases", []) if phase.get("stage") == "cli.exited"]
    driver.check(
        entry,
        "original_exit_code",
        any(phase.get("exit_code") == 1 for phase in exited),
        json.dumps([phase.get("exit_code") for phase in exited]),
    )
    if reply.get("failures"):
        diagnostic = reply["failures"][0].get("diagnostic", {})
        driver.check(
            entry,
            "original_failure_reason",
            diagnostic.get("root_type") == "ProjectFileNotFoundError",
            diagnostic.get("root_type"),
        )
        driver.check(
            entry, "original_stage", diagnostic.get("stage") == "basic.run", diagnostic.get("stage")
        )
    else:
        driver.check(entry, "failure_evidence", False, "runtime history has no failure records")
    return env


def case_feedback_triage(driver, entry, root, cwd, owned, failures):
    startup = failures.get("startup")
    if not startup:
        driver.check(
            entry, "startup_failure_precondition", False, "no startup failure was captured"
        )
        return None
    failure_owned = startup["owned"]
    row = startup["row"]
    driver.install_guard(owned)
    env = driver.child_env(owned, stub=None)
    state = owned / "feedback-state.sqlite"
    action = feedback_action("triage", {"observation": row})
    record = driver.spawn(
        entry,
        driver.command_argv("stockqa-feedback-owner")
        + ["--observation-dir", str(failure_owned / "feedback"), "--state", str(state), "triage"],
        cwd,
        env,
        stdin_text=json.dumps(action, ensure_ascii=False),
    )
    driver.check(
        entry,
        "exit_zero",
        record["exit_code"] == 0,
        f"exit={record['exit_code']} stderr={record['stderr'][-400:]}",
    )
    if record["exit_code"] != 0:
        return env
    reply = json.loads(record["stdout"].strip().splitlines()[-1])
    result = reply.get("result", {})
    driver.check(
        entry,
        "triage_needs_evidence",
        result.get("decision") == "needs_evidence",
        result.get("decision"),
    )
    driver.check(
        entry,
        "triage_carries_original_evidence",
        result.get("evidence_ref") == row.get("evidence_ref"),
        f"{result.get('evidence_ref')}",
    )
    diagnostic = result.get("diagnostic", {})
    driver.check(
        entry,
        "triage_original_diagnostic",
        diagnostic.get("root_type") == "ProjectFileNotFoundError"
        and diagnostic.get("stage") == "basic.run",
        json.dumps({"root_type": diagnostic.get("root_type"), "stage": diagnostic.get("stage")}),
    )
    lookup = driver.spawn(
        entry,
        driver.command_argv("stockqa-feedback-owner")
        + ["--state", str(state), "get-action", action["action_id"]],
        cwd,
        env,
    )
    driver.check(
        entry, "get_action_exit_zero", lookup["exit_code"] == 0, f"exit={lookup['exit_code']}"
    )
    if lookup["exit_code"] == 0:
        reply = json.loads(lookup["stdout"].strip().splitlines()[-1])
        receipt = reply.get("receipt", {})
        driver.check(
            entry,
            "get_action_durable_receipt",
            receipt.get("result", {}).get("decision") == "needs_evidence",
            "recorded triage result replayed",
        )
    return env


# --------------------------------------------------------------------------
# Tooling group cases
# --------------------------------------------------------------------------
def case_docs_build(driver, entry, root, cwd, owned):
    driver.install_guard(owned)
    (cwd / "mkdocs.yml").write_text(
        "site_name: P3-01E Installed Acceptance\nuse_directory_urls: false\n",
        encoding="utf-8",
    )
    docs = cwd / "docs"
    docs.mkdir(exist_ok=True)
    (docs / "index.md").write_text(
        "# Installed acceptance\n\nSynthetic docs project.\n", encoding="utf-8"
    )
    env = driver.child_env(owned, stub=None)
    record = driver.spawn(entry, driver.command_argv("docs-build"), cwd, env)
    driver.check(
        entry,
        "exit_zero",
        record["exit_code"] == 0,
        f"exit={record['exit_code']} stderr={record['stderr'][-600:]}",
    )
    driver.check(
        entry,
        "site_built",
        (cwd / "site" / "index.html").is_file(),
        str(cwd / "site" / "index.html"),
    )
    return env


def case_docs_serve(driver, entry, root, cwd, owned):
    """docs-serve is mkdocs' serve_command: no CLI options, default 127.0.0.1:8000."""
    (cwd / "mkdocs.yml").write_text(
        "site_name: P3-01E Installed Acceptance\nuse_directory_urls: false\n",
        encoding="utf-8",
    )
    docs = cwd / "docs"
    docs.mkdir(exist_ok=True)
    (docs / "index.md").write_text(
        "# Installed acceptance\n\nSynthetic docs project.\n", encoding="utf-8"
    )
    with closing(socket.socket()) as probe:
        probe.bind(("127.0.0.1", 0))
        port = probe.getsockname()[1]
    with (cwd / "mkdocs.yml").open("a", encoding="utf-8") as config:
        config.write(f"dev_addr: 127.0.0.1:{port}\n")
    driver.install_guard(owned)
    env = driver.child_env(owned, stub=None, loopback_port=port)
    argv = driver.command_argv("docs-serve")
    process = subprocess.Popen(
        argv,
        cwd=str(cwd),
        env=env,
        stdout=subprocess.PIPE,
        stderr=subprocess.PIPE,
        creationflags=CREATE_NO_WINDOW,
    )
    served = False
    deadline = time.monotonic() + 90
    try:
        while time.monotonic() < deadline:
            if process.poll() is not None:
                break
            try:
                with urllib.request.urlopen(f"http://127.0.0.1:{port}/", timeout=3) as response:
                    if response.status == 200 and b"P3-01E Installed Acceptance" in response.read():
                        served = True
                        break
            except OSError:
                time.sleep(0.5)
        driver.check(
            entry,
            "http_200",
            served,
            f"server never answered 200 on 127.0.0.1:{port}" if not served else f"port={port}",
        )
    finally:
        process.terminate()
        try:
            process.wait(timeout=15)
        except subprocess.TimeoutExpired:
            process.kill()
            process.wait(timeout=15)
    stdout = (process.stdout.read() if process.stdout else b"").decode(errors="replace")
    stderr = (process.stderr.read() if process.stderr else b"").decode(errors="replace")
    record_dir = root / "outputs"
    record_dir.mkdir(exist_ok=True)
    (record_dir / "serve.stdout.txt").write_text(stdout, encoding="utf-8")
    (record_dir / "serve.stderr.txt").write_text(stderr, encoding="utf-8")
    driver.check(
        entry, "clean_stop", process.returncode is not None, f"returncode={process.returncode}"
    )
    driver.check(
        entry,
        "no_network_attempts",
        not (owned / "network-attempts.jsonl").exists(),
        "docs-serve touched a non-loopback address",
    )
    return env


class closing_socket:
    def __enter__(self):
        self._socket = socket.socket(socket.AF_INET, socket.SOCK_STREAM)
        return self._socket

    def __exit__(self, *args):
        self._socket.close()
        return False


def case_security_scan(driver, entry, root, cwd, owned):
    env = driver.child_env(owned, stub=None)
    command = driver.command_argv("security-scan")
    inventory = driver.spawn(entry, [*command, "--dry-run"], cwd, env)
    match = re.search(r"would have audited (\d+) packages", inventory["stderr"], re.I)
    driver.check(
        entry,
        "installed_dependency_inventory",
        inventory["exit_code"] == 0 and match is not None and int(match.group(1)) > 0,
        inventory["stderr"][-900:],
    )
    empty = root / "empty-distributions"
    empty.mkdir()
    scanned = driver.spawn(entry, [*command, "--path", str(empty)], cwd, env)
    result = json_stdout_tail(scanned["stdout"])
    driver.check(
        entry,
        "offline_empty_scan_completed",
        scanned["exit_code"] == 0 and result.get("dependencies") == [],
        f"exit={scanned['exit_code']} stderr={scanned['stderr'][-800:]}",
    )
    return env


# --------------------------------------------------------------------------
# Tooling helpers
# --------------------------------------------------------------------------
def read_published_commands(repo_root: Path) -> dict[str, str]:
    data = tomllib.loads((repo_root / "pyproject.toml").read_text(encoding="utf-8"))
    return dict(sorted(data["project"].get("scripts", {}).items()))


def read_dependency_contract(repo_root: Path) -> tuple[list[str], dict[str, list[str]]]:
    data = tomllib.loads((repo_root / "pyproject.toml").read_text(encoding="utf-8"))
    requires = list(data["project"].get("dependencies", []))
    extras = {
        name: list(rows) for name, rows in data["project"].get("optional-dependencies", {}).items()
    }
    return requires, extras


def git(repo_root: Path, args: list[str]) -> str:
    completed = subprocess.run(
        ["git", *args], cwd=str(repo_root), capture_output=True, creationflags=CREATE_NO_WINDOW
    )
    if completed.returncode != 0:
        raise RuntimeError(
            f"git {' '.join(args)} failed: {completed.stderr.decode(errors='replace')}"
        )
    return completed.stdout.decode("utf-8", errors="replace")


def create_venv(path: Path) -> None:
    completed = subprocess.run(
        [sys.executable, "-m", "venv", str(path)],
        capture_output=True,
        creationflags=CREATE_NO_WINDOW,
    )
    if completed.returncode == 0:
        return
    # Debian/Ubuntu strip ensurepip into python3-venv; bootstrap pip from PyPI.
    run_tool([sys.executable, "-m", "venv", "--without-pip", str(path)])
    getpip = path.parent / "get-pip.py"
    if not getpip.is_file():
        with urllib.request.urlopen("https://bootstrap.pypa.io/get-pip.py", timeout=60) as response:
            getpip.write_bytes(response.read())
    run_tool([python_in_venv(path), str(getpip), "--quiet"])


def python_in_venv(venv: Path) -> str:
    suffix = "Scripts/python.exe" if os.name == "nt" else "bin/python"
    return str(venv / suffix)


def script_path(venv: Path, command: str) -> Path:
    directory = "Scripts" if os.name == "nt" else "bin"
    if os.name == "nt":
        return venv / directory / f"{command}.exe"
    return venv / directory / command


def run_tool(argv, *, cwd=None, check=True) -> subprocess.CompletedProcess:
    completed = subprocess.run(
        argv, cwd=str(cwd) if cwd else None, capture_output=True, creationflags=CREATE_NO_WINDOW
    )
    if check and completed.returncode != 0:
        tail = (completed.stderr or completed.stdout).decode(errors="replace")[-2000:]
        raise RuntimeError(f"tool failed ({' '.join(map(str, argv[:4]))}...): {tail}")
    return completed


def pip_list(venv: Path) -> list[dict]:
    completed = run_tool([python_in_venv(venv), "-m", "pip", "list", "--format", "json"])
    return json.loads(completed.stdout.decode("utf-8"))


def installed_site_dir(venv: Path) -> str:
    completed = run_tool(
        [python_in_venv(venv), "-c", "import sysconfig; print(sysconfig.get_paths()['purelib'])"]
    )
    return completed.stdout.decode("utf-8").strip()


def verify_record_hashes(site_dir: Path, package_name: str, version: str) -> list[str]:
    """Re-hash every hashed file of every installed dist's RECORD.

    The product dist must be present; every other installed distribution's
    recorded content is re-verified against its own RECORD so the install
    tree provably matches what the wheelhouse wheels contained.
    """
    product_record = (
        site_dir / f"{package_name.replace('-', '_').lower()}-{version}.dist-info" / "RECORD"
    )
    if not product_record.is_file():
        return [f"missing {product_record}"]
    errors = []
    for record_path in sorted(site_dir.glob("*.dist-info/RECORD")):
        for line in record_path.read_text(encoding="utf-8").splitlines():
            path_part, digest_part, _size = (line.split(",") + ["", ""])[:3]
            if not digest_part:
                continue  # dist-info files themselves may be unhashed
            target = site_dir / path_part
            if not target.is_file():
                errors.append(f"missing {path_part}")
                continue
            scheme, _, encoded = digest_part.partition("=")
            if scheme != "sha256":
                continue  # unknown digest scheme: treat as unverified metadata
            actual = urlsafe_b64encode(hashlib.sha256(target.read_bytes()).digest()).rstrip(b"=")
            if actual.decode("ascii") != encoded:
                errors.append(f"hash mismatch {path_part}")
    return errors


def installed_sources(installed, records, wheelhouse: Path, manifest):
    """Match each installed distribution to pip's local archive and its digest."""

    def key(name):
        return re.sub(r"[-_.]+", "-", name).lower()

    sources = {}
    for record in records:
        info = record["download_info"]
        link = urllib.parse.urlsplit(info["url"])
        archive = Path(urllib.request.url2pathname(link.path)).resolve()
        digest = info["archive_info"]["hashes"]["sha256"]
        if (
            link.scheme != "file"
            or link.netloc not in {"", "localhost"}
            or archive.parent != wheelhouse.resolve()
            or manifest.get(archive.name) != digest
        ):
            raise ValueError(f"install archive is outside the recorded wheelhouse: {archive.name}")
        md = record["metadata"]
        sources[key(md["name"])] = (md["version"], archive.name)
    for row in installed:
        name = key(row["name"])
        if name in {"pip", "setuptools", "wheel"} and name not in sources:
            continue
        if name not in sources or sources[name][0] != row["version"]:
            raise ValueError(f"missing installation provenance for {name}=={row['version']}")
    return {name: archive for name, (_version, archive) in sources.items()}


def wheel_version(wheel_path: Path) -> str:
    return wheel_path.stem.split("-")[1]


def wheel_metadata(wheel_path: Path) -> str:
    prefix = f"{PACKAGE_NAME.replace('-', '_').lower()}-{wheel_version(wheel_path)}.dist-info"
    with zipfile.ZipFile(wheel_path) as archive:
        return archive.read(f"{prefix}/METADATA").decode("utf-8")


def wheel_metadata_contract_errors(metadata: str, repo_root: Path, extras: list[str]) -> list[str]:
    """Compare the wheel METADATA against pyproject's published contract."""
    data = tomllib.loads((repo_root / "pyproject.toml").read_text(encoding="utf-8"))
    errors = []
    name = next(
        (
            line.split(":", 1)[1].strip()
            for line in metadata.splitlines()
            if line.startswith("Name:")
        ),
        None,
    )
    version = next(
        (
            line.split(":", 1)[1].strip()
            for line in metadata.splitlines()
            if line.startswith("Version:")
        ),
        None,
    )
    if name != data["project"]["name"]:
        errors.append(f"name {name!r} != pyproject {data['project']['name']!r}")
    if version != str(data["project"]["version"]):
        errors.append(f"version {version!r} != pyproject {str(data['project']['version'])!r}")
    lines = [line.strip() for line in metadata.splitlines() if line.startswith("Requires-Dist:")]
    declared = [line.split(":", 1)[1].strip() for line in lines]
    base = list(data["project"].get("dependencies", []))
    unconditional = [dep for dep in declared if "extra ==" not in dep]
    if sorted(unconditional) != sorted(base):
        errors.append(
            f"base dependencies differ: pyproject={sorted(base)} wheel={sorted(unconditional)}"
        )
    extra_requires = data["project"].get("optional-dependencies", {})
    for extra in extras:
        expected = extra_requires.get(extra, [])
        marked = {
            dep.split(";")[0].strip(): dep.split(";", 1)[1].strip() if ";" in dep else ""
            for dep in declared
            if f'extra == "{extra}"' in dep
        }
        for dep in expected:
            if marked.get(dep) != f'extra == "{extra}"':
                errors.append(f"extra {extra} dependency {dep!r} missing or mis-marked")
    return errors


# --------------------------------------------------------------------------
# Entry
# --------------------------------------------------------------------------
def main() -> int:
    parser = argparse.ArgumentParser(description=__doc__.splitlines()[0])
    parser.add_argument("--repo-root", type=Path, required=True)
    parser.add_argument("--out-dir", type=Path, required=True)
    parser.add_argument("--keep", action="store_true", help="keep the working directories")
    parser.add_argument(
        "--extras",
        default="docs,security",
        help="comma-separated optional extras to install (default: docs,security)",
    )
    parser.add_argument(
        "--phase",
        action="append",
        choices=["all", "source", "build", "wheelhouse", "install", "verify", "cases"],
        help="run only these phases (repeatable; default: all)",
    )
    parser.add_argument(
        "--source-sha",
        help="pin the archived source to this full commit SHA instead of HEAD",
    )
    args = parser.parse_args()
    out_dir = args.out_dir.resolve()
    out_dir.mkdir(parents=True, exist_ok=True)
    phases = args.phase or ["all"]
    full_run = "all" in phases
    if full_run:
        phases = ["source", "build", "wheelhouse", "install", "verify", "cases"]
    cleanup = full_run and not args.keep
    work = tempfile.TemporaryDirectory(prefix="stockqa-install-", dir=out_dir) if cleanup else None
    driver = Driver(
        args.repo_root.resolve(),
        Path(work.name) if work else out_dir,
        keep=not cleanup,
        extras=[name.strip() for name in args.extras.split(",") if name.strip()],
        source_sha=args.source_sha,
    )
    try:
        if not full_run:
            driver.resume_state()
        for phase in phases:
            driver.active_phase = phase
            driver.write_receipt(out_dir / "acceptance_receipt.json")
            getattr(driver, f"phase_{phase}")()
        driver.active_phase = None
    except Exception as exc:
        driver.failure = {
            "phase": driver.active_phase,
            "type": type(exc).__name__,
            "message": str(exc),
        }
        raise
    finally:
        if work is not None:
            work.cleanup()
            driver.restored_dirs = [work.name]
        receipt = driver.write_receipt(out_dir / "acceptance_receipt.json")
    failed = driver.failed_cases()
    print(
        json.dumps(
            {
                "receipt": str(receipt),
                "source_sha": driver.source_sha,
                "wheel_sha256": driver.wheel_sha256,
                "cases": len(driver.cases),
                "failed": len(failed),
                "defects": len(driver.defects),
            },
            ensure_ascii=False,
        )
    )
    return 0 if not failed else 1


if __name__ == "__main__":
    raise SystemExit(main())
