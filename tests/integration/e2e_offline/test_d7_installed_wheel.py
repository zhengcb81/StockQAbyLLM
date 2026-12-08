"""D7: a clean installed wheel runs every published entrypoint outside the repo.

This dimension deploys StockQA the way an operator deploys it. One wheel is
built from this checkout, installed into a fresh venv, and then every
``[project.scripts]`` command declared in ``pyproject.toml`` is launched as its
own operating-system process:

* the working directory is a fresh, empty temporary directory (never the
  checkout), so ``sys.path[0]`` cannot be the repository,
* ``PYTHONPATH`` is exactly ``""`` and the rest of the environment is rebuilt
  from operating-system variables only, so no harness or developer path leaks in,
* the only StockQA code reachable is the wheel's copy under the venv's
  ``site-packages``.

The suite is deliberately offline: the wheel is built with
``--no-build-isolation``/``--no-index`` when the ambient interpreter already
carries the build backend (the normal repository development environment), and
pip's isolated backend is used otherwise so the dimension still runs on a bare
Python 3.13 interpreter. Installing the distribution uses a local wheel path
with ``--no-index --no-deps``, so no index is contacted.

``docs-serve`` must never be started (it would block on a socket), so it is
probed with ``--help`` and its launcher is inspected instead. ``docs-build`` is
also executed for real, and a clean fail-fast is accepted when the optional
``docs`` extra is not installed in the ambient interpreter.
"""

from __future__ import annotations

import json
import os
import shutil
import sqlite3
import subprocess
import sys
from dataclasses import dataclass
from pathlib import Path

import pytest

from tests.integration.e2e_offline.harness import (
    POLICY_ID,
    QUESTIONS,
    REPO_ROOT,
    SYSTEM_VARIABLES,
    TLS_CERT,
    ChildWorkspace,
    default_responder,
    plan_lines,
    policy_document,
    serving,
)

pytestmark = pytest.mark.e2e_offline

PYPROJECT_PATH = REPO_ROOT / "pyproject.toml"
RUN_TIMEOUT_SECONDS = 240.0
DOCS_COMMANDS = frozenset({"docs-build", "docs-serve"})

#: Import probe run by the venv interpreter from the empty working directory.
_SITE_PROBE = """
import importlib.metadata
import json
import os
import sys

import scripts
import scripts.security_scan
import src

print(
    json.dumps(
        {
            "cwd": os.getcwd(),
            "prefix": sys.prefix,
            "version": importlib.metadata.version("StockQAbyLLM"),
            "src_file": str(src.__file__),
            "src_paths": [str(entry) for entry in list(src.__path__)],
            "scripts_paths": [str(entry) for entry in list(scripts.__path__)],
            "scripts_module": str(scripts.security_scan.__file__),
            "site_packages": [entry for entry in sys.path if entry.endswith("site-packages")],
            "sys_path": [entry for entry in sys.path if entry],
        },
        ensure_ascii=False,
    )
)
"""


# ---------------------------------------------------------------------------
# Installed distribution under test
# ---------------------------------------------------------------------------


@dataclass(frozen=True)
class InstalledWheel:
    """One offline wheel built from this checkout and installed into a venv."""

    root: Path
    venv: Path
    python: Path
    script_dir: Path
    wheel: Path
    wheelhouse: Path
    empty: Path


def _venv_paths(venv: Path) -> tuple[Path, Path]:
    """Return the venv interpreter and the directory pip puts launchers in."""
    if os.name == "nt":
        return venv / "Scripts" / "python.exe", venv / "Scripts"
    return venv / "bin" / "python", venv / "bin"


def _launcher(installed: InstalledWheel, name: str) -> Path:
    """The physical console-script launcher a user would type."""
    suffix = ".exe" if os.name == "nt" else ""
    return installed.script_dir / f"{name}{suffix}"


def _child_env(root: Path) -> dict[str, str]:
    """Build a child environment from system variables only, PYTHONPATH empty.

    Every developer, harness, proxy or credential variable is dropped; only the
    variables a process needs to start on this operating system survive. The
    result is then pointed at the run root so no write can reach a real user
    profile.
    """
    temp = root / "temp"
    temp.mkdir(parents=True, exist_ok=True)
    env = {name: value for name, value in os.environ.items() if name.upper() in SYSTEM_VARIABLES}
    env.update(
        PYTHONPATH="",
        PYTHONUTF8="1",
        PYTHONIOENCODING="utf-8",
        PYTHONDONTWRITEBYTECODE="1",
        NO_PROXY="*",
        REQUESTS_CA_BUNDLE=str(TLS_CERT),
        SSL_CERT_FILE=str(TLS_CERT),
        HOME=str(root),
        USERPROFILE=str(root),
        APPDATA=str(root),
        LOCALAPPDATA=str(root),
        TEMP=str(temp),
        TMP=str(temp),
        TMPDIR=str(temp),
    )
    return env


def _run(
    argv: list[str],
    *,
    cwd: Path,
    env: dict[str, str],
    stdin_text: str | None = None,
) -> subprocess.CompletedProcess[str]:
    """Run one real child process and capture its text output."""
    options: dict[str, object] = {
        "cwd": str(cwd),
        "env": env,
        "capture_output": True,
        "text": True,
        "encoding": "utf-8",
        "errors": "replace",
        "timeout": RUN_TIMEOUT_SECONDS,
        "creationflags": getattr(subprocess, "CREATE_NO_WINDOW", 0),
    }
    if stdin_text is None:
        options["stdin"] = subprocess.DEVNULL
    else:
        options["input"] = stdin_text
    return subprocess.run(argv, **options)


def _project_metadata() -> tuple[str, str, dict[str, str]]:
    """Read the distribution name, version and console scripts from pyproject."""
    # ``tomllib`` is a 3.11+ standard-library module while this project targets
    # 3.10, so importing it locally keeps both isort and ruff's py310 stdlib
    # classification out of the module-level import block.
    import tomllib

    document = tomllib.loads(PYPROJECT_PATH.read_text(encoding="utf-8"))
    project = document["project"]
    scripts = {str(name): str(target) for name, target in project["scripts"].items()}
    assert scripts, "pyproject.toml must declare [project.scripts]"
    return str(project["name"]), str(project["version"]), scripts


def _build_wheel(root: Path, wheelhouse: Path, env: dict[str, str]) -> Path:
    """Build this checkout into exactly one wheel without touching the tree.

    The offline attempt (``--no-build-isolation --no-index``) is the normal
    path: a repository development environment already carries the build
    backend. A bare interpreter has no ``setuptools``, so pip's isolated
    backend is used as the fallback; only that fallback may reach an index.

    setuptools still runs in place, so a git-ignored ``build/`` and
    ``*.egg-info/`` may appear at the repository root. No tracked file is
    written, and every artefact the test owns lives under ``root``.
    """
    base = [
        sys.executable,
        "-m",
        "pip",
        "wheel",
        str(REPO_ROOT),
        "--no-deps",
        "--wheel-dir",
        str(wheelhouse),
        "--disable-pip-version-check",
    ]
    result = _run([*base, "--no-build-isolation", "--no-index"], cwd=root, env=env)
    if result.returncode != 0:
        result = _run(base, cwd=root, env=env)
    assert result.returncode == 0, result.stdout[-3000:] + result.stderr[-3000:]
    wheels = sorted(wheelhouse.glob("*.whl"))
    assert len(wheels) == 1, f"expected one wheel, built {[wheel.name for wheel in wheels]}"
    return wheels[0]


def _repo_build_artifacts() -> set[str]:
    """Names of the in-place build artefacts setuptools may create at the root."""
    names = {"build", "dist"}
    names.update(path.name for path in REPO_ROOT.glob("*.egg-info"))
    return {name for name in names if (REPO_ROOT / name).exists()}


def _remove_build_artifacts(created: set[str]) -> None:
    for name in sorted(created):
        target = REPO_ROOT / name
        if target.is_dir():
            shutil.rmtree(target, ignore_errors=True)
        else:
            target.unlink(missing_ok=True)


@pytest.fixture(scope="module")
def installed(tmp_path_factory: pytest.TempPathFactory) -> InstalledWheel:
    """Build the wheel once and install it into a fresh isolated venv."""
    root = tmp_path_factory.mktemp("d7_installed_wheel")
    wheelhouse = root / "wheelhouse"
    wheelhouse.mkdir()
    empty = root / "empty"
    empty.mkdir()
    assert list(empty.iterdir()) == []
    env = _child_env(root)

    preexisting_artifacts = _repo_build_artifacts()
    try:
        wheel = _build_wheel(root, wheelhouse, env)

        venv = root / "venv"
        created = _run(
            [sys.executable, "-m", "venv", "--system-site-packages", str(venv)],
            cwd=root,
            env=env,
        )
        assert created.returncode == 0, created.stdout[-3000:] + created.stderr[-3000:]
        python, script_dir = _venv_paths(venv)
        assert python.is_file(), f"venv interpreter missing at {python}"

        install = _run(
            [
                str(python),
                "-m",
                "pip",
                "install",
                "--no-index",
                "--no-deps",
                "--no-build-isolation",
                "--disable-pip-version-check",
                str(wheel),
            ],
            cwd=root,
            env=env,
        )
        assert install.returncode == 0, install.stdout[-3000:] + install.stderr[-3000:]
    finally:
        # The suite must leave the checkout exactly as it found it.
        _remove_build_artifacts(_repo_build_artifacts() - preexisting_artifacts)

    return InstalledWheel(
        root=root,
        venv=venv,
        python=python,
        script_dir=script_dir,
        wheel=wheel,
        wheelhouse=wheelhouse,
        empty=empty,
    )


# ---------------------------------------------------------------------------
# Small readers shared by the dimensions below
# ---------------------------------------------------------------------------


def _venv_has_module(installed: InstalledWheel, name: str) -> bool:
    """Whether the venv interpreter can import one optional dependency."""
    code = (
        "import importlib.util, sys; " "sys.exit(0 if importlib.util.find_spec(sys.argv[1]) else 1)"
    )
    result = _run(
        [str(installed.python), "-c", code, name],
        cwd=installed.empty,
        env=_child_env(installed.root),
    )
    return result.returncode == 0


def _site_report(installed: InstalledWheel, env: dict[str, str]) -> dict[str, object]:
    """Ask the venv interpreter where the installed distributions resolve."""
    result = _run([str(installed.python), "-c", _SITE_PROBE], cwd=installed.empty, env=env)
    assert result.returncode == 0, result.stdout[-2000:] + result.stderr[-3000:]
    report = json.loads(result.stdout.strip().splitlines()[-1])
    assert isinstance(report, dict)
    return report


def _entry_point_targets(dist_info: Path) -> dict[str, str]:
    """Read the installed wheel's console-script targets from its metadata."""
    targets: dict[str, str] = {}
    entry_points = dist_info / "entry_points.txt"
    if entry_points.is_file():
        section = ""
        for raw in entry_points.read_text(encoding="utf-8").splitlines():
            line = raw.strip()
            if not line or line.startswith("#"):
                continue
            if line.startswith("[") and line.endswith("]"):
                section = line[1:-1]
                continue
            if section != "console_scripts" or "=" not in line:
                continue
            name, _, target = line.partition("=")
            targets[name.strip()] = target.strip()
    return targets


def _json_envelope(result: subprocess.CompletedProcess[str]) -> dict[str, object]:
    """The single JSON protocol document a command is allowed to publish."""
    lines = [line for line in result.stdout.splitlines() if line.strip()]
    assert len(lines) == 1, "protocol stdout must be one JSON line: " + result.stdout[-2000:]
    envelope = json.loads(lines[0])
    assert isinstance(envelope, dict)
    return envelope


def _budget_rows(database: Path) -> list[tuple[str, int, int]]:
    """Every booked budget attempt row in the installed run's SQLite ledger."""
    assert database.is_file(), f"the run booked no work ledger at {database}"
    with sqlite3.connect(database) as connection:
        return [
            (str(status), int(in_flight), int(cost))
            for status, in_flight, cost in connection.execute(
                "SELECT status, in_flight, COALESCE(actual_cost_micros, -1)"
                " FROM quick_scan_budget_attempt ORDER BY created_at, budget_attempt_id"
            )
        ]


# ---------------------------------------------------------------------------
# D7 dimensions
# ---------------------------------------------------------------------------


def test_offline_wheel_installs_into_fresh_venv_without_repository_source(
    installed: InstalledWheel,
) -> None:
    """The wheel installs into the venv and every repository import resolves there."""
    name, version, scripts = _project_metadata()

    assert installed.wheel.name.startswith(f"{name.lower().replace('-', '_')}-{version}-")

    env = _child_env(installed.root)
    assert env["PYTHONPATH"] == ""
    report = _site_report(installed, env)
    venv_root = installed.venv.resolve()
    repo_root = REPO_ROOT.resolve()

    assert Path(str(report["prefix"])).resolve() == venv_root
    assert report["version"] == version

    site_dirs = [Path(str(entry)).resolve() for entry in report["site_packages"]]
    venv_sites = [index for index, entry in enumerate(site_dirs) if entry.is_relative_to(venv_root)]
    assert venv_sites, "the wheel must install into the venv's own site-packages"
    other_sites = [
        index for index, entry in enumerate(site_dirs) if not entry.is_relative_to(venv_root)
    ]
    assert not other_sites or venv_sites[0] < other_sites[0], site_dirs
    venv_site = site_dirs[venv_sites[0]]

    src_file = Path(str(report["src_file"])).resolve()
    assert src_file.is_relative_to(venv_site), f"src resolved to {src_file}"
    assert not src_file.is_relative_to(repo_root)
    for entry in report["src_paths"]:
        assert Path(str(entry)).resolve().is_relative_to(venv_site)
    assert Path(str(report["scripts_module"])).resolve().is_relative_to(venv_site)
    scripts_portions = {Path(str(entry)).resolve() for entry in report["scripts_paths"]}
    assert (
        venv_site / "scripts"
    ).resolve() in scripts_portions, "the wheel must ship the top-level scripts package"

    # The child's own working directory is the empty one, so a relative sys.path
    # entry can only ever point there, never back into the checkout.
    child_cwd = Path(str(report["cwd"])).resolve()
    assert child_cwd == installed.empty.resolve()
    for entry in report["sys_path"]:
        candidate = Path(str(entry))
        anchored = candidate if candidate.is_absolute() else child_cwd / candidate
        assert not anchored.resolve().is_relative_to(
            repo_root
        ), f"the repository is still importable from {entry}"

    dist_info = venv_site / f"{name.lower().replace('-', '_')}-{version}.dist-info"
    assert dist_info.is_dir(), f"no installed metadata at {dist_info}"
    assert _entry_point_targets(dist_info) == scripts
    record = (dist_info / "RECORD").read_text(encoding="utf-8")
    assert str(repo_root) not in record.lower()
    for module in ("main.py", "main_with_llm.py"):
        assert (venv_site / module).is_file(), f"{module} is missing from the wheel"

    interpreter = str(installed.python).lower()
    repo_text = str(repo_root).lower()
    for script in sorted(scripts):
        launcher = _launcher(installed, script)
        assert launcher.is_file(), f"{script} has no launcher at {launcher}"
        payload = launcher.read_bytes().decode("utf-8", errors="replace").lower()
        assert interpreter in payload, f"{script} does not bind the venv interpreter"
        assert repo_text not in payload, f"{script} still points at the checkout"


def test_every_published_console_script_launches_from_empty_working_directory(
    installed: InstalledWheel,
) -> None:
    """Every published command starts the installed code with an empty CWD."""
    _, _, scripts = _project_metadata()
    env = _child_env(installed.root)
    assert env["PYTHONPATH"] == ""
    # Only the system variables that exist on this platform are carried over;
    # the Windows-only names are simply absent on POSIX.
    platform_variables = {name for name in os.environ if name.upper() in SYSTEM_VARIABLES}
    assert platform_variables <= set(env)
    assert env["PATH"] == os.environ["PATH"]
    docs_available = _venv_has_module(installed, "mkdocs")
    repo_text = str(REPO_ROOT.resolve()).lower()
    launched: list[str] = []

    for script in sorted(scripts):
        launcher = _launcher(installed, script)
        assert launcher.is_file(), f"{script} has no installed launcher"
        if os.name != "nt":
            assert os.access(launcher, os.X_OK), f"{launcher} is not executable"

        result = _run([str(launcher), "--help"], cwd=installed.empty, env=env)
        output = result.stdout + result.stderr
        assert repo_text not in output.lower(), f"{script} printed a checkout path"
        if script in DOCS_COMMANDS and not docs_available:
            # The docs command is published by the wheel but its optional extra
            # is absent: it must fail fast and name the missing dependency.
            assert result.returncode == 1, output[-2000:]
            assert "ModuleNotFoundError" in output, output[-2000:]
        else:
            assert result.returncode == 0, f"{script} --help failed: " + output[-2000:]
            assert "usage" in output.lower(), f"{script} did not print help"
            assert script.lower() in output.lower()
        launched.append(script)

    assert launched == sorted(scripts)
    assert list(installed.empty.iterdir()) == [], "a launcher wrote into the empty directory"


def test_installed_protocol_entrypoints_answer_json_envelopes_from_empty_working_directory(
    installed: InstalledWheel,
) -> None:
    """The stdin/stdout protocol commands answer from the wheel, not from ``src/``."""
    env = _child_env(installed.root)
    policy_config = installed.root / "model_policy_config.json"
    policy_config.write_text(
        json.dumps(
            {
                "default_provider": "openai",
                "providers": {
                    "openai": {
                        "enabled": True,
                        "api_key": "offline-e2e-fixture-key",
                        "model": "primary-model",
                    }
                },
                "quick_scan_model_policy": policy_document(),
            },
            ensure_ascii=False,
        ),
        encoding="utf-8",
        newline="\n",
    )
    absent = installed.root / "absent"
    absent.mkdir(exist_ok=True)
    ledger = str(absent / "ledger.sqlite")
    read_request = json.dumps(
        {"protocol": "stockqa.model_policy_request/1.0.0", "operation": "read"}
    )
    cases: tuple[tuple[str, tuple[str, ...], str, int, str, bool], ...] = (
        (
            "stockqa-model-policy",
            ("--config", str(policy_config)),
            read_request,
            0,
            "stockqa.model_policy_response/1.0.0",
            True,
        ),
        (
            "stockqa-delivery-scope",
            ("--ledger", ledger),
            "{}",
            2,
            "stockqa.delivery_scope_response/1.0.0",
            False,
        ),
        (
            "stockqa-delivery-control",
            ("--ledger", ledger),
            "{}",
            2,
            "stockqa.delivery_control_response/1.0.0",
            False,
        ),
        (
            "stockqa-continuation-bank",
            ("--ledger", ledger),
            "{}",
            2,
            "iqs.original_work_bank_bindings/1.0.0",
            False,
        ),
        (
            "stockqa-refresh-admission",
            ("--config", str(absent / "admission.json")),
            "{}",
            2,
            "stockqa.refresh_admission/1.0.0",
            False,
        ),
        (
            "stockqa-work-decision-inspect",
            (
                "--ledger",
                ledger,
                "--policy",
                str(absent / "policy.json"),
                "--request",
                str(absent / "request.json"),
            ),
            "{}",
            2,
            "stockqa.work_decision_inspection/1.0.0",
            False,
        ),
    )

    for script, argv, stdin_text, expected_code, protocol, accepted in cases:
        launcher = _launcher(installed, script)
        assert launcher.is_file(), f"{script} has no installed launcher"
        result = _run(
            [str(launcher), *argv],
            cwd=installed.empty,
            env=env,
            stdin_text=stdin_text,
        )
        output = result.stdout + result.stderr
        assert result.returncode == expected_code, f"{script}: " + output[-2000:]
        assert "Traceback" not in output, output[-2000:]

        envelope = _json_envelope(result)
        assert envelope["protocol"] == protocol
        if accepted:
            assert envelope["operation"] == "read"
            policy = envelope["policy"]
            assert policy["policy_id"] == POLICY_ID
        else:
            assert envelope.get("status") == "rejected", envelope
            assert envelope.get("API_requests", 0) == 0, envelope
            assert "error_code" in envelope or "reason" in envelope, envelope

    assert list(installed.empty.iterdir()) == [], "a protocol command wrote into the empty CWD"


def test_installed_main_chain_completes_from_empty_working_directory_and_books_budget(
    installed: InstalledWheel,
) -> None:
    """The installed ``stockqa-with-llm`` runs a full chain and books real money."""
    run_root = installed.root / "main_chain"
    run_root.mkdir()
    assert list(run_root.iterdir()) == []
    workspace = ChildWorkspace(run_root, base_url="https://127.0.0.1:0")
    env = _child_env(installed.root)
    assert env["PYTHONPATH"] == ""

    with serving(default_responder) as endpoint:
        workspace.base_url = endpoint.base_url
        workspace.materialize()
        # The working directory started empty and only ever received generated
        # fixture files: no repository source, package or module lives here.
        assert not any(path.suffix == ".py" for path in run_root.iterdir())
        assert not (run_root / "src").exists()
        assert not (run_root / "scripts").exists()

        argv = [str(_launcher(installed, "stockqa-with-llm")), *workspace.argv()[3:]]
        result = _run(argv, cwd=run_root, env=env)

        assert result.returncode == 0, result.stdout[-4000:] + result.stderr[-4000:]
        assert endpoint.request_count == len(QUESTIONS)
        assert {record.path for record in endpoint.requests} == {"/v1/responses"}

        plans = plan_lines(result.stdout)
        assert plans, "the installed CLI must publish its machine plan on stdout"
        assert plans[-1]["counts"] == {"dispatch": len(QUESTIONS)}
        assert plans[-1]["model_calls_planned"] == len(QUESTIONS)

        document = json.loads(workspace.output_path.read_text(encoding="utf-8"))
        assert set(document["answers"]) == {item["question_id"] for item in QUESTIONS}
        for answer in document["answers"].values():
            assert answer["status"] == "scored"
            assert answer["score"] == 8

        rows = _budget_rows(workspace.database)
        assert len(rows) == len(QUESTIONS), rows
        assert all(row[0] == "settled" for row in rows), rows
        assert all(row[1] == 0 for row in rows), rows
        assert all(row[2] > 0 for row in rows), rows

        emitted = (result.stdout + result.stderr).lower()
        assert (
            str(REPO_ROOT.resolve()).lower() not in emitted
        ), "the run reported a path inside the checkout"


def test_docs_entrypoints_are_installed_and_docs_build_produces_a_site(
    installed: InstalledWheel,
) -> None:
    """``docs-serve`` is never started; ``docs-build`` builds or fails fast cleanly."""
    env = _child_env(installed.root)
    project = installed.root / "docs_project"
    (project / "docs").mkdir(parents=True)
    (project / "docs" / "index.md").write_text(
        "# D7 installed wheel\n", encoding="utf-8", newline="\n"
    )
    config = project / "mkdocs.yml"
    config.write_text(
        "site_name: D7 installed wheel\ndocs_dir: docs\nsite_dir: site\n",
        encoding="utf-8",
        newline="\n",
    )

    serve = _launcher(installed, "docs-serve")
    assert serve.is_file(), "docs-serve must be installed as a launcher"

    result = _run(
        [str(_launcher(installed, "docs-build")), "-f", str(config)],
        cwd=installed.empty,
        env=env,
    )
    output = result.stdout + result.stderr
    if _venv_has_module(installed, "mkdocs"):
        assert result.returncode == 0, output[-3000:]
        built = project / "site" / "index.html"
        assert built.is_file(), "docs-build published no site"
        assert "D7 installed wheel" in built.read_text(encoding="utf-8")
    else:
        assert result.returncode == 1, output[-3000:]
        assert "ModuleNotFoundError" in output

    assert list(installed.empty.iterdir()) == [], "the docs command wrote into the empty CWD"
