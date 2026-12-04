"""Read the original task, work, SDK receipts and physical fees from a copied ledger."""

import json
import os
import shutil
import sqlite3
import sys
from contextlib import closing
from pathlib import Path

import pytest

from src.utils.quick_scan_result_outbox import canonical_sha256


def _read(path):
    return json.loads(path.read_bytes())


@pytest.fixture
def original(tmp_path, monkeypatch):
    folder = os.environ.get("IQS_SAVED_PUBLICATION_ROOT")
    if not folder:
        pytest.skip("requires the archived physical task and work ledger")
    root = Path(folder)
    source = root.parent / "actual-native-catl-profile-01"
    deployed = _read(source / "admission-config.json")
    database = tmp_path / "work.sqlite"
    shutil.copyfile(root / "fixtures/actual102-uncertain.sqlite", database)
    task = tmp_path / "task.json"
    shutil.copyfile(source / "cold-session/task-bundle.json", task)
    frozen = Path(_read(source / "run-config.json")["bundle"])
    inputs = tmp_path / "inputs"
    directory = inputs / frozen.name
    directory.mkdir(parents=True)
    for name in _read(task)["raw"]["native_inputs"]:
        shutil.copyfile(frozen / name, directory / name)
    deployed.update(
        work_store=str(database),
        execution_inputs_root=str(inputs),
        budget_policy_file=str(tmp_path / "missing-current-price.json"),
        runs_dir=str(tmp_path),
    )
    deployment = tmp_path / "deployment.json"
    deployment.write_text(json.dumps(deployed), encoding="utf8")
    projects = root.parents[3]
    shared = tmp_path / "shared.json"
    shared.write_text(
        json.dumps(
            dict(
                schema_version="1.0.0",
                iqs_root=deployed["iqs_code_root"],
                company_agent_root=os.environ.get(
                    "IQS_C06_COMPANY_ROOT", str(projects / "iqs-company-agent-lab")
                ),
                runtime_bridge_root=os.environ.get(
                    "IQS_C06_BRIDGE_ROOT", str(projects / "iqs-agent-runtime-lab")
                ),
                state_root=str(tmp_path / "engine-state"),
            )
        ),
        encoding="utf8",
    )
    from src.utils.quick_scan_owner_refresh import OwnerRefreshClient
    from src.utils.quick_scan_refresh_consent import OwnerConsentEndpoint

    def no_external(*args, **kwargs):
        pytest.fail("an original local task attempted an owner or provider request")

    monkeypatch.setattr(OwnerRefreshClient, "_call", no_external)
    monkeypatch.setattr(OwnerConsentEndpoint, "__init__", no_external)
    monkeypatch.setattr("requests.sessions.Session.request", no_external)
    monkeypatch.chdir(tmp_path)
    return database, deployment, task, shared


def _wallet(database):
    with closing(sqlite3.connect(database)) as con:
        return con.execute(
            "SELECT * FROM quick_scan_budget_attempt ORDER BY budget_attempt_id"
        ).fetchall()


def test_public_original_admission_resume_pack_and_seal_share_work_without_spending(
    original, tmp_path, monkeypatch, capsys
):
    import main_with_llm
    from src.utils.quick_scan_refresh_admission_cli import main as admission

    database, deployment, task, shared = original
    args = ["--native-task-bundle", str(task)]
    before = _wallet(database)
    assert len(before) == 102
    assert admission(["--config", str(deployment), *args]) == 0
    receipt = json.loads(capsys.readouterr().out.strip().splitlines()[-1])
    assert receipt["API_requests"] == 0 and receipt["permission_authenticated"] is False
    by_question = {
        item["question_id"]: item["work_item_id"] for item in receipt["registration"]["items"]
    }
    assert by_question == {
        "IQS_12": "WORK_b476c416e53647869da7c0258818d560",
        "IQS_16": "WORK_f38973dc131c4535965340e63f9ad444",
    }
    assert len({item["subject_ref"]["entity_id"] for item in receipt["registration"]["items"]}) == 1
    common = ["main_with_llm.py", "--refresh-admission-config", str(deployment), *args]
    monkeypatch.setattr(
        sys,
        "argv",
        common
        + ["--seal-deliveries", "--recover-checkpoints", "--output", str(tmp_path / "resume.json")],
    )
    assert main_with_llm.main() == 0
    resumed = _read(tmp_path / "resume.json")
    assert set(resumed["remaining_work_item_ids"]) == set(by_question.values())
    assert resumed["API_requests"] == 0
    monkeypatch.setattr(sys, "argv", common + ["--seal-deliveries"])
    assert main_with_llm.main() == 0
    monkeypatch.setattr(
        sys,
        "argv",
        common
        + [
            "--company",
            "CATL",
            "--require-search",
            "--seal-deliveries",
            "--recover-checkpoints",
            "--question-pack-size",
            "2",
            "--shared-company-config",
            str(shared),
            "--output",
            str(tmp_path / "shared-output.json"),
        ],
    )
    assert main_with_llm.main() == 0
    assert _wallet(database) == before


@pytest.mark.parametrize(
    "fault", ["source_bytes", "changed_question", "different_original", "wrong_subject"]
)
def test_public_task_refuses_changed_source_or_unrelated_original(original, tmp_path, fault):
    from src.utils.quick_scan_refresh_execution import prepare_execution

    database, deployment, file, _ = original
    original_task = _read(file)
    if fault == "source_bytes":
        binding = original_task["raw"]["owner_binding"]["subject_ref"]
        frozen = (
            Path(_read(deployment)["execution_inputs_root"])
            / ("subject_" + canonical_sha256(binding))
            / "questions.json"
        )
        frozen.write_bytes(frozen.read_bytes() + b" ")
    elif fault == "changed_question":
        original_task["questions"][0]["question"]["prompt"] += " changed"
    elif fault == "different_original":
        original_task["raw"]["information_cutoff"] = "2026-10-19"
        original_task["task_sha256"] = canonical_sha256(original_task["raw"])
    else:
        original_task["raw"]["owner_binding"]["subject_ref"]["entity_id"] = "OTHER"
        original_task["task_sha256"] = canonical_sha256(original_task["raw"])
    file.write_text(json.dumps(original_task, ensure_ascii=False), encoding="utf8")
    before = _wallet(database)
    with pytest.raises(ValueError):
        prepare_execution(deployment, task_bundle=file, recovery_only=True)
    assert _wallet(database) == before
