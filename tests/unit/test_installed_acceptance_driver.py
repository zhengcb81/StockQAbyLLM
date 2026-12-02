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
    assert receipt["restored_dirs"]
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
    import zipfile

    wheel_path = sorted((REPO_ROOT / "..").glob("*/dist/*.whl"))
    metadata = None
    for candidate in wheel_path:
        with zipfile.ZipFile(candidate) as archive:
            names = archive.namelist()
            prefix = next((n.split("/")[0] for n in names if ".dist-info/METADATA" in n), None)
            if prefix:
                metadata = archive.read(f"{prefix}/METADATA").decode("utf-8")
                break
    if metadata is None:
        pytest.skip("no built wheel available; run the acceptance driver first")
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
