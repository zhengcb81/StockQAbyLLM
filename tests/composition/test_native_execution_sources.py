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


@pytest.mark.parametrize("question", ["IQS_16", "IQS_22"])
def test_public_manifest_selection_registers_only_requested_original_work(
    original, tmp_path, capsys, question
):
    from src.utils.quick_scan_refresh_admission_cli import main

    database, deployment, _, _ = original
    manifest = next(Path(_read(deployment)["execution_inputs_root"]).glob("*/manifest.json"))
    assert {"IQS_12", "IQS_16"} <= {row["id"] for row in _read(manifest)["questions"]}
    selection = tmp_path / "selection.json"
    selection.write_text(json.dumps({"question_ids": [question]}), encoding="utf8")
    before = _wallet(database)
    exit_code = main(
        [
            "--config",
            str(deployment),
            "--question-manifest",
            str(manifest),
            "--native-work-selection",
            str(selection),
        ]
    )
    received = json.loads(capsys.readouterr().out.strip().splitlines()[-1])
    assert received["API_requests"] == 0
    assert received["permission_authenticated"] is False
    if question == "IQS_22":  # The entity's manifest also lists unrelated listing questions.
        assert exit_code == 2
        assert received["reason"] == "native_work_selection_subject_mismatch"
    else:
        assert exit_code == 0
        assert [
            (item["question_id"], item["work_item_id"])
            for item in received["registration"]["items"]
        ] == [("IQS_16", "WORK_f38973dc131c4535965340e63f9ad444")]
    assert _wallet(database) == before


@pytest.mark.parametrize("wrong_original", [False, True])
def test_public_manifest_selection_resumes_only_exact_pinned_original(
    original, tmp_path, monkeypatch, wrong_original
):
    import main_with_llm
    from src.utils.quick_scan_refresh_execution import prepare_execution

    database, deployment, _, _ = original
    manifest = next(Path(_read(deployment)["execution_inputs_root"]).glob("*/manifest.json"))
    expected = "WORK_f38973dc131c4535965340e63f9ad444"
    work_id = "WORK_b476c416e53647869da7c0258818d560" if wrong_original else expected
    selection = tmp_path / "selection.json"
    selection.write_text(
        json.dumps(
            {
                "question_ids": ["IQS_16"],
                "work_item_ids": [work_id],
            }
        ),
        encoding="utf8",
    )
    out = tmp_path / "selected-recovery.json"
    before = _wallet(database)
    if wrong_original:
        with pytest.raises(ValueError, match="original_work_scope_mismatch"):
            prepare_execution(
                deployment,
                recovery_only=True,
                input_paths={"manifest.json": str(manifest)},
                native_work_selection=selection,
            )
    else:
        monkeypatch.setattr(
            sys,
            "argv",
            [
                "main_with_llm.py",
                "--refresh-admission-config",
                str(deployment),
                "--question-manifest",
                str(manifest),
                "--native-work-selection",
                str(selection),
                "--seal-deliveries",
                "--recover-checkpoints",
                "--output",
                str(out),
            ],
        )
        assert main_with_llm.main() == 0
        received = _read(out)
        assert received["remaining_work_item_ids"] == [expected]
        assert received["API_requests"] == 0
        monkeypatch.setattr(
            sys,
            "argv",
            [
                "main_with_llm.py",
                "--refresh-admission-config",
                str(deployment),
                "--question-manifest",
                str(manifest),
                "--native-work-selection",
                str(selection),
                "--seal-deliveries",
            ],
        )
        assert main_with_llm.main() == 0
    assert _wallet(database) == before


def test_public_manifest_selection_exposes_cached_reference_beside_original_work(
    original, tmp_path, monkeypatch, capsys
):
    from types import SimpleNamespace

    from src.utils import quick_scan_native_execution
    from src.utils.quick_scan_owner_refresh import OwnerRefreshClient
    from src.utils.quick_scan_refresh_admission_cli import main
    from src.utils.quick_scan_refresh_execution import prepare_execution

    database, deployment, task, _ = original
    previous = prepare_execution(deployment, task_bundle=task, recovery_only=True)
    manifest = next(Path(_read(deployment)["execution_inputs_root"]).glob("*/manifest.json"))
    Path(_read(deployment)["budget_policy_file"]).write_text("{}", encoding="utf8")
    selected_work = "IQS_16"
    cached_question = "IQS_01"
    ref = {"observation_id": "original-cached-observation", "payload_sha256": "a" * 64}
    route = {
        "provider": "openai",
        "model": "original-model",
        "route_id": "original-route",
        "provider_config_ref": "original",
        "quota_group": "original",
    }

    def prepare_from_local_owner(client, manifest, store, **options):
        assert options["ordered_route_targets"] == [route]
        assert options["provider"] == route["provider"]
        assert options["cache_clock"] == "successful_scan"
        assert options.get("recovery_entries") is None

        def reference(question):
            assert question.question_id == cached_question
            return SimpleNamespace(metadata={"owner_observation_reference": {**ref, "payload": {}}})

        return SimpleNamespace(
            fields={
                selected_work: previous.native.fields[selected_work],
                cached_question: {
                    "decision": "reuse",
                    "reuse_observation_id": ref["observation_id"],
                },
            },
            plan={**previous.native.plan, "reused_observations": {ref["observation_id"]: ref}},
            observation_context=previous.native.observation_context,
            scope_bindings={
                **previous.native.scope_bindings,
                cached_question: previous.native.scope_bindings[selected_work],
            },
            projection=previous.native.projection,
            ordered_route_targets=[route],
            reference=reference,
        )

    monkeypatch.setattr(OwnerRefreshClient, "prepare", prepare_from_local_owner)
    monkeypatch.setattr(quick_scan_native_execution, "_new_route", lambda *a, **k: [route])
    request = tmp_path / "selection.json"
    request.write_text(
        json.dumps(
            {
                "question_ids": [selected_work, cached_question],
                "provider": "openai",
                "ordered_route_targets": [route],
                "cache_clock": "successful_scan",
            }
        ),
        encoding="utf8",
    )
    before = _wallet(database)
    assert (
        main(
            [
                "--config",
                str(deployment),
                "--question-manifest",
                str(manifest),
                "--native-work-selection",
                str(request),
            ]
        )
        == 0
    )
    result = json.loads(capsys.readouterr().out.strip().splitlines()[-1])
    work, cached = result["registration"]["items"]
    assert [work["question_id"], cached["question_id"]] == [selected_work, cached_question]
    assert work["work_item_id"] == previous.entries[selected_work]["work_item_id"]
    assert "reference" not in work
    assert cached["work_item_id"] is None
    assert cached["reference"] == ref
    assert result["API_requests"] == 0
    assert _wallet(database) == before
