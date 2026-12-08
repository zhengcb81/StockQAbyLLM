"""D1: main chain and exact wire protocol over a real local HTTPS provider.

The command runs as its own process; the provider is a real TLS socket on
``127.0.0.1:0``. Nothing in this module patches the transport, so a change in
the request JSON, the receipt parsing, the budget ledger or the delivered
artifact shows up here exactly as it would in production.
"""

from __future__ import annotations

import json
import sqlite3
from pathlib import Path

import pytest

from src.utils.quick_scan_work_store import QuickScanWorkStore
from tests.integration.e2e_offline.harness import (
    COMPANY,
    ENTITY_ID,
    POLICY_ID,
    PRIMARY_MODEL,
    QUESTIONS,
    ChildWorkspace,
    assert_no_secret_leak,
    default_responder,
    json_plan,
    plan_lines,
    read_log_text,
    response_payload,
    serving,
)

pytestmark = pytest.mark.e2e_offline

PROVIDER_KEY = "offline-e2e-fixture-key"


def _question_ids() -> list[str]:
    return [item["question_id"] for item in QUESTIONS]


def _work_id(store: QuickScanWorkStore, question_id: str) -> str:
    found = store.find_work_items(entity_id=ENTITY_ID, question_ids=[question_id])
    items = found[question_id]
    assert items, f"no work item recorded for {question_id}"
    return str(items[0]["work_item_id"])


def _ledger_rows(database: Path) -> list[tuple]:
    with sqlite3.connect(database) as connection:
        return [
            tuple(row)
            for row in connection.execute(
                "SELECT status, in_flight, COALESCE(actual_cost_micros, -1)"
                " FROM quick_scan_budget_attempt ORDER BY created_at, budget_attempt_id"
            )
        ]


def _durable_snapshot(root: Path, database: Path) -> dict:
    """Everything a later process must only read: attempts, checkpoints, delivery."""
    store = QuickScanWorkStore(database)
    state: dict = {"budget": store.get_quick_scan_budget_status(POLICY_ID), "questions": {}}
    for question_id in _question_ids():
        work_item_id = _work_id(store, question_id)
        state["questions"][question_id] = {
            "attempts": store.list_attempts(work_item_id),
            "checkpoint": store.get_answer_checkpoint(work_item_id),
            "delivery": store.get_result_delivery(work_item_id),
        }
    return state


def _run_refs(database: Path) -> dict[str, list]:
    store = QuickScanWorkStore(database)
    return {
        question_id: store.list_run_refs(_work_id(store, question_id))
        for question_id in _question_ids()
    }


def test_real_subprocess_main_chain_proves_wire_budget_artifact_and_cold_reread(tmp_path):
    workspace = ChildWorkspace(tmp_path, base_url="https://127.0.0.1:0")
    with serving(default_responder) as endpoint:
        workspace.base_url = endpoint.base_url
        workspace.materialize()
        workspace.install_guard(allow_port=endpoint.port)

        cold = workspace.run()
        assert cold.returncode == 0, cold.stdout[-4000:] + cold.stderr[-4000:]
        assert endpoint.request_count == len(QUESTIONS)

        # --- exact request contract ---------------------------------------
        for record in endpoint.requests:
            payload = record.json()
            assert record.method == "POST"
            assert record.path == "/v1/responses"
            assert record.headers["authorization"] == f"Bearer {PROVIDER_KEY}"
            assert record.headers["content-type"].startswith("application/json")
            assert payload["model"] == PRIMARY_MODEL
            dispatched = record.question_id
            assert dispatched in _question_ids(), record.prompt_text[:400]
            assert "questions" in json.dumps(payload)
        assert [record.question_id for record in endpoint.requests] == _question_ids()

        # --- plan protocol on stdout --------------------------------------
        plans = plan_lines(cold.stdout)
        assert plans, "the CLI must publish its machine plan on stdout"
        assert plans[-1]["counts"] == {"dispatch": len(QUESTIONS)}
        assert plans[-1]["model_calls_planned"] == len(QUESTIONS)

        # --- budget ledger booked real money ------------------------------
        status = QuickScanWorkStore(workspace.database).get_quick_scan_budget_status(POLICY_ID)
        assert status["requests"] == len(QUESTIONS)
        assert status["in_flight"] == 0
        assert status["unreconciled_attempts"] == 0
        assert status["cash_actual_complete"] is True
        assert status["spent_micros"] > 0
        assert status["reserved_micros"] == 0
        assert status["max_requests"] == 100
        ledger = _ledger_rows(workspace.database)
        assert len(ledger) == len(QUESTIONS)
        assert all(row[0] == "settled" and row[1] == 0 for row in ledger), ledger
        assert all(row[2] > 0 for row in ledger), ledger

        # --- durable per-question state -----------------------------------
        store = QuickScanWorkStore(workspace.database)
        for question_id in _question_ids():
            work_item_id = _work_id(store, question_id)
            attempts = store.list_attempts(work_item_id)
            assert [attempt["phase"] for attempt in attempts] == ["response_available"]
            checkpoint = store.get_answer_checkpoint(work_item_id)
            assert checkpoint is not None
            assert checkpoint["attempt_id"] == attempts[0]["attempt_id"]
            delivery = store.get_result_delivery(work_item_id)
            assert delivery is not None and delivery["state"] == "ready"

        # --- final artifact on disk ---------------------------------------
        artifact = workspace.output_path
        assert artifact.exists()
        document = json.loads(artifact.read_text(encoding="utf-8"))
        assert set(document["answers"]) == set(_question_ids())
        for question_id, answer in document["answers"].items():
            assert answer["question_id"] == question_id
            assert answer["status"] == "scored"
            assert answer["score"] == 8

        # --- cold re-read by a second process ------------------------------
        before_answers = json.loads(artifact.read_text(encoding="utf-8"))["answers"]
        before_state = _durable_snapshot(workspace.root, workspace.database)
        before_refs = _run_refs(workspace.database)
        warm = workspace.run()
        assert warm.returncode == 0, warm.stdout[-4000:] + warm.stderr[-4000:]
        assert endpoint.request_count == len(QUESTIONS), "a warm run must not post again"
        assert json.loads(artifact.read_text(encoding="utf-8"))["answers"] == before_answers
        assert _durable_snapshot(workspace.root, workspace.database) == before_state
        # A warm run may attach its own run reference, but it must never drop one.
        for question_id, refs in before_refs.items():
            assert set(map(tuple, refs)) <= set(
                map(tuple, _run_refs(workspace.database)[question_id])
            )
        assert plan_lines(warm.stdout)[-1]["counts"] == {"reuse": len(QUESTIONS)}
        assert plan_lines(warm.stdout)[-1]["model_calls_planned"] == 0

        # --- boundary hygiene ---------------------------------------------
        assert workspace.network_attempts == []
        assert workspace.real_home_accesses == []
        assert workspace.child_spawns == []
        diagnostics = cold.stdout + cold.stderr + read_log_text(workspace.root)
        assert_no_secret_leak(diagnostics, [PROVIDER_KEY, "offline-e2e-backup-key"])


def test_provider_receipt_shape_is_what_the_final_artifact_and_store_publish(tmp_path):
    """The loopback answer text must survive verbatim into every durable surface."""

    def responder(request):
        question_id = request.question_id or QUESTIONS[0]["question_id"]
        return json_plan(
            response_payload(
                question_id,
                content=json.dumps(
                    {
                        "entity_id": ENTITY_ID,
                        "company_name": COMPANY,
                        "question_id": question_id,
                        "score": 9,
                        "description": "verbatim marker " + question_id,
                    },
                    ensure_ascii=False,
                ),
            )
        )

    workspace = ChildWorkspace(tmp_path, base_url="https://127.0.0.1:0")
    with serving(responder) as endpoint:
        workspace.base_url = endpoint.base_url
        workspace.materialize()
        workspace.install_guard(allow_port=endpoint.port)
        result = workspace.run()
        assert result.returncode == 0, result.stdout[-4000:] + result.stderr[-4000:]
        document = json.loads(workspace.output_path.read_text(encoding="utf-8"))
        store = QuickScanWorkStore(workspace.database)
        for question_id in _question_ids():
            answer = document["answers"][question_id]
            assert answer["score"] == 9
            assert "verbatim marker " + question_id in json.dumps(answer, ensure_ascii=False)
            work_item_id = _work_id(store, question_id)
            checkpoint = store.get_answer_checkpoint(work_item_id)
            assert checkpoint is not None
            assert question_id in json.dumps(checkpoint["payload"], ensure_ascii=False)


def test_tampered_manifest_is_refused_before_any_external_request(tmp_path):
    workspace = ChildWorkspace(tmp_path, base_url="https://127.0.0.1:0")
    with serving(default_responder) as endpoint:
        workspace.base_url = endpoint.base_url
        workspace.materialize()
        manifest = json.loads((workspace.root / "manifest.json").read_text(encoding="utf-8"))
        manifest["questions"][0]["prompt_sha256"] = "f" * 64
        (workspace.root / "manifest.json").write_text(json.dumps(manifest), encoding="utf-8")
        workspace.install_guard(allow_port=endpoint.port)

        result = workspace.run()

        assert result.returncode != 0
        assert endpoint.request_count == 0, "a refused manifest must never reach the provider"
        assert not workspace.output_path.exists()
        assert not workspace.database.exists()
        combined = result.stdout + result.stderr + read_log_text(workspace.root)
        assert "Traceback" in combined or "失败" in combined or "failed" in combined.lower()
        assert workspace.network_attempts == []
        assert workspace.real_home_accesses == []


def test_bad_json_provider_config_never_reaches_the_provider(tmp_path):
    workspace = ChildWorkspace(tmp_path, base_url="https://127.0.0.1:0")
    with serving(default_responder) as endpoint:
        workspace.base_url = endpoint.base_url
        workspace.materialize()
        workspace.write_text("llm_apis.json", '{"providers": {"primary": ')
        workspace.install_guard(allow_port=endpoint.port)

        result = workspace.run()

        assert result.returncode != 0
        assert endpoint.request_count == 0
        assert workspace.network_attempts == []
        # The run may publish honest partial results, but never a paid answer.
        if workspace.output_path.exists():
            document = json.loads(workspace.output_path.read_text(encoding="utf-8"))
            for answer in document["answers"].values():
                assert answer["status"] != "scored"
                assert answer["score"] is None
        assert not workspace.database.exists() or _ledger_rows(workspace.database) == []
