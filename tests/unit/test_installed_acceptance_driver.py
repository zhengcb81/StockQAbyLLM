"""Fast contracts for the P3-01E installed acceptance driver.

These tests keep the driver's own inputs honest without building or
installing anything: the published command list really comes from
pyproject.toml, the child guard is importable source, the synthetic C06
fixture still loads, the acceptance budget policy passes the real Q09
validator, and the F4 action digest matches the public wire protocol.
"""

from __future__ import annotations

import hashlib
import importlib.util
import json
import sys
from pathlib import Path
from subprocess import CompletedProcess

import pytest

REPO_ROOT = Path(__file__).resolve().parents[2]
DRIVER_PATH = REPO_ROOT / "tools" / "installed_acceptance" / "driver.py"

spec = importlib.util.spec_from_file_location("installed_acceptance_driver", DRIVER_PATH)
driver = importlib.util.module_from_spec(spec)
sys.modules.setdefault("installed_acceptance_driver", driver)
spec.loader.exec_module(driver)


def test_published_commands_come_from_pyproject_and_cover_the_matrix():
    commands = driver.read_published_commands(REPO_ROOT)
    assert len(commands) == 18
    product = [name for name in commands if name.startswith("stockqa")]
    tooling = [name for name in commands if name not in product]
    assert len(product) == 15
    assert sorted(tooling) == ["docs-build", "docs-serve", "security-scan"]
    assert set(commands) >= {
        "stockqa",
        "stockqa-with-llm",
        "stockqa-basic",
        "stockqa-llm",
        "stockqa-feedback-owner",
        "stockqa-execution-inspect",
    }


def test_dependency_contract_lists_the_declared_runtime_dependencies():
    requires, extras = driver.read_dependency_contract(REPO_ROOT)
    joined = " ".join(requires)
    for package in ("httpx", "requests", "aiohttp", "jsonschema"):
        assert package in joined
    assert "mkdocs==" in " ".join(extras["docs"])


def test_child_guard_source_compiles_and_never_imports_the_package():
    compile(driver.GUARD_SOURCE, "sitecustomize.py", "exec")
    lowered = driver.GUARD_SOURCE.lower()
    assert "import src" not in lowered
    assert "from src" not in lowered


def test_c06_fixture_inputs_load_with_pinned_hashes():
    fixtures = driver.load_c06_fixtures(REPO_ROOT)
    assert len(fixtures["questions"]) >= 1
    assert fixtures["prompts"]
    assert fixtures["manifest_sha256"] == hashlib.sha256(fixtures["manifest_bytes"]).hexdigest()
    answer = driver.c06_standard_answer(fixtures["questions"][0])
    assert answer["question_id"] == fixtures["questions"][0]
    assert answer["status"] == "scored"
    responses = driver.c06_stub_responses(fixtures)
    assert set(responses) == set(fixtures["questions"])
    for payload in responses.values():
        assert "Target" not in payload  # the dispatch text is built by the runner


def test_acceptance_budget_policy_passes_the_real_q09_validator():
    from src.interfaces.quick_scan_work_values import budget_policy_projection

    projection = budget_policy_projection(driver.budget_policy())
    assert projection["policy_id"] == "p3-01e-acceptance"
    assert projection["route_identity"]["route-acceptance"]["model"] == driver.C06_MODEL


def test_feedback_action_request_matches_the_public_wire_protocol():
    payload = {"observation": {"evidence_ref": "stockqa-invocation/1/abc"}}
    action = driver.feedback_action("triage", payload)
    assert action["schema_version"] == "feedback-action/1"
    assert action["owner"] == "stockqa"
    assert action["kind"] == "triage"
    assert action["method"] == "submit"
    wire = json.dumps(
        ["stockqa", "triage", action["action_id"], payload],
        ensure_ascii=True,
        sort_keys=True,
        separators=(",", ":"),
        allow_nan=False,
    ).encode("ascii")
    assert action["request_digest"] == hashlib.sha256(wire).hexdigest()
    assert action["action_id"] == driver.canonical_sha256(["triage", payload])


def test_driver_writes_a_machine_readable_receipt_skeleton(tmp_path):
    instance = driver.Driver(REPO_ROOT, tmp_path, keep=False, extras=["docs"])
    instance.published_commands = driver.read_published_commands(REPO_ROOT)
    entry = instance.record_case("stockqa", "receipt_shape", expected="documented")
    instance.check(entry, "probe", True)
    instance.check(entry, "negative", False, "detail")
    path = instance.write_receipt()
    receipt = json.loads(path.read_text(encoding="utf-8"))
    assert receipt["schema"] == driver.RECEIPT_SCHEMA
    assert receipt["published_commands"] == driver.read_published_commands(REPO_ROOT)
    assert receipt["restored_dirs"] == []
    failed = instance.failed_cases()
    assert len(failed) == 1 and failed[0]["first_failure"] == "negative"
    for key in (
        "source_sha",
        "wheel",
        "wheelhouse_dir",
        "command_cases",
        "cases",
        "defects",
        "phase_outputs",
    ):
        assert key in receipt


def test_case_plan_covers_every_published_command():
    """The driver's case registration must mention all 18 published names."""
    source = DRIVER_PATH.read_text(encoding="utf-8")
    commands = driver.read_published_commands(REPO_ROOT)
    for name in commands:
        assert f'"{name}"' in source, f"no case registered for {name}"


def test_wheel_metadata_contract_checker_accepts_a_faithful_metadata_document():
    project = driver.tomllib.loads((REPO_ROOT / "pyproject.toml").read_text(encoding="utf-8"))[
        "project"
    ]
    headers = [f"Name: {project['name']}", f"Version: {project['version']}"]
    headers.extend(f"Requires-Dist: {dep}" for dep in project["dependencies"])
    for extra, dependencies in project["optional-dependencies"].items():
        headers.extend(f'Requires-Dist: {dep}; extra == "{extra}"' for dep in dependencies)
    metadata = "\n".join(headers)
    assert driver.wheel_metadata_contract_errors(metadata, REPO_ROOT, ["docs", "dev"]) == []


def test_wheel_metadata_contract_checker_rejects_a_drifted_contract():
    requires, extras = driver.read_dependency_contract(REPO_ROOT)
    drifted_base = ["httpx>=0.25.0", "requests>=2.31.0"]  # missing aiohttp/jsonschema
    drifted = ["Name: FakePackage\n", "Version: 9.9.9\n"]
    drifted += [f"Requires-Dist: {dep}\n" for dep in drifted_base]
    document = "".join(drifted)
    errors = driver.wheel_metadata_contract_errors(document, REPO_ROOT, ["docs"])
    assert any("name" in error for error in errors)
    assert any("version" in error for error in errors)
    assert any("base dependencies differ" in error for error in errors)
    assert any("extra docs dependency" in error for error in errors)
    assert extras  # the contract reader supplies the expected extra sets


def test_installed_scan_uses_active_environment_from_empty_directory(monkeypatch, tmp_path):
    from scripts import security_scan

    calls = []

    def invoke(argv, **kwargs):
        calls.append((argv, kwargs))
        return CompletedProcess(argv, 0, '{"dependencies":[],"fixes":[]}', "")

    monkeypatch.chdir(tmp_path)
    monkeypatch.setattr(security_scan.subprocess, "run", invoke)
    assert security_scan.run_pip_audit(strict=True, dry_run=True) == 0
    argv, options = calls.pop()
    assert argv[:3] == [sys.executable, "-m", "pip_audit"]
    assert "--strict" in argv and "--dry-run" in argv
    assert "cwd" not in options


def test_pinned_archive_owns_the_entrypoint_inventory(tmp_path):
    repo = tmp_path / "checkout"
    repo.mkdir()
    driver.git(repo, ["init", "--quiet"])
    (repo / "src/cli").mkdir(parents=True)
    (repo / "tests/fixtures").mkdir(parents=True)
    (repo / "src/cli/entrypoints.py").touch()
    (repo / "tests/fixtures/sample").touch()
    manifest = repo / "pyproject.toml"
    manifest.write_text('[project.scripts]\noriginal="pkg:original"\n', encoding="utf-8")
    driver.git(repo, ["add", "."])
    driver.git(
        repo,
        ["-c", "user.name=fixture", "-c", "user.email=fixture@invalid", "commit", "-qm", "frozen"],
    )
    sha = driver.git(repo, ["rev-parse", "HEAD"]).strip()
    manifest.write_text('[project.scripts]\ndirty="pkg:dirty"\n', encoding="utf-8")
    work = tmp_path / "run"
    work.mkdir()
    instance = driver.Driver(repo, work, keep=True, extras=[], source_sha=sha)
    instance.phase_source()
    assert instance.published_commands == {"original": "pkg:original"}
    assert driver.read_published_commands(instance.src_dir) == instance.published_commands


def test_default_cleanup_preserves_output_and_caller_files(monkeypatch, tmp_path):
    target = tmp_path / "evidence"
    target.mkdir()
    (target / "existing.txt").write_text("leave this here", encoding="utf-8")

    def fake_phase(self):
        (self.out_dir / "transient-wheel.whl").touch()

    for phase in ("source", "build", "wheelhouse", "install", "verify", "cases"):
        monkeypatch.setattr(driver.Driver, f"phase_{phase}", fake_phase)
    monkeypatch.setattr(
        sys, "argv", ["driver", "--repo-root", str(tmp_path), "--out-dir", str(target)]
    )
    assert driver.main() == 0
    assert sorted(p.name for p in target.iterdir()) == ["acceptance_receipt.json", "existing.txt"]
    assert json.loads((target / "acceptance_receipt.json").read_text(encoding="utf-8"))[
        "restored_dirs"
    ]


def test_install_provenance_handles_equivalent_names_and_checks_archive_hash(tmp_path):
    archive = tmp_path / "owner_lib-1.0-py3-none-any.whl"
    archive.write_bytes(b"controlled local wheel")
    digest = driver.sha256_file(archive)
    rows = [{"name": "Owner.Lib", "version": "1.0"}]
    record = {
        "metadata": {"name": "Owner-Lib", "version": "1.0"},
        "download_info": {
            "url": archive.resolve().as_uri(),
            "archive_info": {"hashes": {"sha256": digest}},
        },
    }
    manifest = {archive.name: digest}
    assert driver.installed_sources(rows, [record], tmp_path, manifest) == {
        "owner-lib": archive.name
    }
    record["download_info"]["archive_info"]["hashes"]["sha256"] = "unrelated"
    with pytest.raises(ValueError, match="archive"):
        driver.installed_sources(rows, [record], tmp_path, manifest)


def test_failed_phase_is_reproducible_after_cleanup(tmp_path, monkeypatch):
    def fail(_driver):
        raise OSError("injected install failure")

    monkeypatch.setattr(driver.Driver, "phase_source", fail)
    monkeypatch.setattr(
        sys, "argv", ["driver", "--repo-root", str(tmp_path), "--out-dir", str(tmp_path)]
    )
    with pytest.raises(OSError, match="injected install failure"):
        driver.main()
    receipt = json.loads((tmp_path / "acceptance_receipt.json").read_bytes())
    assert receipt["failure"]["phase"] == "source"
    assert receipt["failure"]["type"] == "OSError"
    assert "injected install failure" in receipt["failure"]["message"]
    assert list(tmp_path.iterdir()) == [tmp_path / "acceptance_receipt.json"]


@pytest.mark.parametrize("timed_out", [False, True])
def test_capture_preserves_failing_child_receipt_and_context(tmp_path, timed_out):
    import subprocess

    from tools.installed_acceptance.capture import capture_run

    destination = tmp_path / "captured.json"
    code = (
        'import pathlib, time; pathlib.Path("acceptance_receipt.json").write_text("exact bytes"); '
        'print("failure context", flush=True); '
        + ("time.sleep(15)" if timed_out else "raise SystemExit(17)")
    )
    with pytest.raises(
        subprocess.TimeoutExpired if timed_out else subprocess.CalledProcessError
    ) as caught:
        capture_run(
            [sys.executable, "-c", code],
            cwd=tmp_path,
            work=tmp_path,
            destination=destination,
            timeout=2 if timed_out else 10,
        )
    assert destination.read_bytes() == b"exact bytes"
    diagnostic = json.loads((tmp_path / "stockqa-installed-failure.json").read_bytes())
    assert "failure context" in diagnostic["stdout"]
    assert diagnostic["timeout_s"] == (2 if timed_out else None)
    if not timed_out:
        assert caught.value.returncode == diagnostic["exit_code"] == 17


def test_isolated_guard_allows_direct_python_module_and_keeps_guard(tmp_path):
    import subprocess

    instance = driver.Driver(REPO_ROOT, tmp_path, keep=True, extras=[])
    env = instance.child_env(tmp_path, stub=None)
    code = """
import json, os, subprocess, sys
argv = [sys.executable, "-m", "json.tool"]
for inherited in (None, os.environ.copy()):
    sys.audit("os.posix_spawn", sys.executable, argv, inherited)
for child_argv, child_env in ((argv, {}), ([sys.executable, "-I", "-m", "json.tool"], None)):
    try:
        sys.audit("os.posix_spawn", sys.executable, child_argv, child_env)
    except PermissionError:
        pass
    else:
        raise RuntimeError("unguarded child accepted")
child = subprocess.run(argv, input='{"guarded": true}', text=True, capture_output=True)
assert child.returncode == 0 and json.loads(child.stdout) == {"guarded": True}
"""
    run = subprocess.run(
        [sys.executable, "-c", code],
        cwd=tmp_path,
        env=env,
        capture_output=True,
        text=True,
        encoding="utf-8",
        errors="replace",
        creationflags=driver.CREATE_NO_WINDOW,
    )
    assert run.returncode == 0, run.stderr
    assert not (tmp_path / "network-attempts.jsonl").exists()
