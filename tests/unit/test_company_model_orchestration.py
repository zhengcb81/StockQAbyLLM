"""Actual single-company orchestration over saved original records; zero live sends.

The shared recovery branch re-reads one real SQLite ledger through the real
ordered-route, hydration and publication interfaces. The three-component
shared engine stays behind its established local seam (the original engine
exports the completed safe slots and then stops); every saved-record read,
route binding, coordinate reuse and publication below is the production
implementation. The versioned consent bundle is a component fixture: native
consent is NOT authenticated here, exactly like ``state_session``.
"""

from __future__ import annotations

import json
from types import SimpleNamespace

import pytest

import src.utils.quick_scan_shared_company as shared_engine_module
from src.core.models import QABatchResult
from src.providers.llm_client import LLMClient
from src.runners.llm_runner import LLMRunner, shared_recovery_report_state
from src.utils.quick_scan_result_proof import result_proof_port_for_store
from src.utils.quick_scan_work_store import QuickScanWorkStore
from tests.unit import test_quick_scan_work_store as ledger_fixture
from tests.unit.test_q07_checkpoint import UUID_ENTITY

QUESTIONS = {
    "Q1": "Original paid question about revenue durability?",
    "Q2": "Original unknown-send question about margin trend?",
    "Q3": "Original never-sent question about cash conversion?",
}
ROUTE_ID = "original-account-route"
ACCOUNT = "original-account"
MODEL = "original-model"


def _component_owner(store, questions, *, saved_first=True):
    """Real approved-session type over a real ledger; consent NOT authenticated."""
    from src.utils.quick_scan_refresh_execution import ApprovedRefreshSession

    session = ApprovedRefreshSession.__new__(ApprovedRefreshSession)
    session.store = store
    session.service = SimpleNamespace(store=store, budget={"configured": True})
    session.native = SimpleNamespace(
        store=store, observation_context={"schema": "context-v1", "questions": {}}
    )
    session.plan = {
        "provider": "mimo",
        "model": MODEL,
        "subject_key": "ASJ-original@1",
        "decision_id": "route_" + "d" * 64,
        "anchor_version": 1,
        "manifest_raw_sha256": "b" * 64,
        "fields": [
            dict(
                field_id=qid,
                decision="resume_existing_work",
                generation=1,
                request_identity_key="original-" + qid,
                reuse_observation_id=None,
            )
            for qid in questions
        ],
        "reused_observations": {},
    }
    session.proof = {
        "request": {"protocol": "iqs.refresh_request/1.5.0"},
        "owner_policy": {
            "provider": "mimo",
            "model": MODEL,
            "qa": {"provider_config_ref": ACCOUNT, "route_id": ROUTE_ID},
        },
    }
    session.record = {"inputs": {"run_id": "ORIGINAL", "scan_id": "ORIGINAL"}}
    session.bundle = {
        "authority": {"schema_version": "3.0.0"},
        "manifest": {"questions": [{"id": qid} for qid in questions]},
    }
    session.entries = {
        qid: {"kind": "work", "work_item_id": work} for qid, work in questions.items()
    }
    session.fields = {
        qid: {"decision": "resume_existing_work", "generation": 1} for qid in questions
    }
    session.work = {}
    session.deferred = {}
    session.scope_bindings = {
        qid: {"scope": "entity", "scope_id": UUID_ENTITY} for qid in questions
    }
    session.recovery_only = True
    session.recovery_work_item_ids = [questions["Q1"]] if saved_first else []
    session.remaining_work_item_ids = (
        [questions["Q2"], questions["Q3"]]
        if saved_first
        else [questions["Q1"], questions["Q2"], questions["Q3"]]
    )
    session.observation_context = None
    session.check = lambda: None
    session.validate_session = lambda: None
    session.existing_work = lambda qid: store.get_item(questions[qid])
    session.dispatch_scope_report = lambda batch: {"original_question_count": batch.total_questions}

    def restore_registered_checkpoint(question, *, store):
        entry = session.entries.get(question.question_id)
        if entry is None or entry["kind"] != "work":
            return None
        work = store.get_item(entry["work_item_id"])
        if work["status"] not in {"result_ready", "delivered"}:
            return None
        return store.get_answer_checkpoint(entry["work_item_id"], for_recovery=True)

    session.restore_registered_checkpoint = restore_registered_checkpoint

    def snapshot():
        from src.interfaces.quick_scan_owner_refresh import OwnerRefreshSnapshot

        return OwnerRefreshSnapshot(
            kind="approved",
            plan=dict(session.plan),
            proof=dict(session.proof),
            record=dict(session.record),
            bundle=dict(session.bundle),
            entries=dict(session.entries),
            fields=dict(session.fields),
            work=dict(session.work),
            deferred=dict(session.deferred),
            scope_bindings=dict(session.scope_bindings),
            observation_context=None,
            ordered_route_targets=None,
            requested_question_ids=tuple(questions),
            needs_new_dispatch=False,
            recovery_only=True,
            recovery_work_item_ids=tuple(session.recovery_work_item_ids),
            remaining_work_item_ids=tuple(session.remaining_work_item_ids),
        )

    session.snapshot = snapshot
    return session


def _original_ledger(tmp_path, *, saved_first=True):
    """One real ledger holding the original send states, then reopened read-only."""
    store = QuickScanWorkStore(tmp_path / "original.sqlite")
    questions = {
        qid: ledger_fixture._created(
            store,
            entity_id=UUID_ENTITY,
            scope_id=UUID_ENTITY,
            question_id=qid,
            run_id="ORIGINAL",
            scan_id="ORIGINAL",
        )["work_item_id"]
        for qid in QUESTIONS
    }
    receipt = ledger_fixture._synthetic_search_receipt(provider="mimo", model=MODEL)
    ids = [questions["Q1"], questions["Q2"]] if saved_first else [questions["Q2"]]
    saved_ids = [questions["Q1"]] if saved_first else []
    for index, work_id in enumerate(ids):
        lease = store.claim(work_id, lease_seconds=60)
        attempt_id = ledger_fixture._prepared(
            store, work_id, lease, provider=ACCOUNT, model=MODEL, route_id=ROUTE_ID
        )["attempt_id"]
        store.mark_send_intent(work_id, lease, attempt_id)
        if work_id in saved_ids:
            store.record_attempt_outcome(
                work_id,
                lease,
                attempt_id,
                outcome="response_available",
                http_status_code=200,
                request_id=receipt["request_id"],
                receipt_sha256=ledger_fixture.quick_scan_receipt_sha256(receipt),
                execution_receipt=receipt,
                actual_cost=0.25,
                cost_source_ref="fixture-original-invoice",
            )
            store.save_answer_checkpoint(
                work_id,
                lease,
                attempt_id,
                answer={
                    "entity_id": UUID_ENTITY,
                    "question_id": "Q1" if saved_first else "Q2",
                    "status": "scored",
                    "score": 7,
                    "description": "original saved answer",
                },
                execution_receipt=receipt,
            )
    return QuickScanWorkStore.for_existing_ledger(store.path), questions, receipt


def _original_questions():
    from src.core.models import Question

    return [Question(text, question_id=qid) for qid, text in QUESTIONS.items()]


def _shared_recovery(tmp_path, monkeypatch, *, saved_first=True):
    from src.utils.quick_scan_owner_refresh_api import adapt_owner_refresh

    store, questions, receipt = _original_ledger(tmp_path, saved_first=saved_first)
    ledger_before = store.path.read_bytes()
    owner = adapt_owner_refresh(_component_owner(store, questions, saved_first=saved_first))

    def paused_engine(*_args, **_kwargs):
        """Original engine exported the completed safe slots and then stopped."""
        raise shared_engine_module.SharedCompanyIncomplete()

    monkeypatch.setattr(shared_engine_module, "run_shared_company_scan", paused_engine)
    # The recovery branch must not bind today's model configuration or budget.
    import src.runners.llm_runner as runner_module

    for name in ("LLMConfig", "QuickScanCostResolver"):
        monkeypatch.setattr(
            runner_module,
            name,
            SimpleNamespace(_forbidden="recovery must not use today's " + name),
        )
    return SimpleNamespace(
        owner=owner,
        store=store,
        questions=questions,
        receipt=receipt,
        ledger_before=ledger_before,
        output=str(tmp_path / "recovered.json"),
        runner=LLMRunner(),
        shared_config={"state_root": str(tmp_path / "state")},
        identity={"entity_id": UUID_ENTITY, "identity_revision": 1},
    )


def _run_shared_recovery(shared, *, lifecycle_factory=None):
    return shared.runner._recover_shared_company_answers(
        shared.owner,
        shared.shared_config,
        _original_questions(),
        ledger=shared.store,
        result_proof=result_proof_port_for_store(shared.store),
        lifecycle_factory=lifecycle_factory or shared.runner._paid_lifecycle_factory(shared.store),
        identity=shared.identity,
        company="Synthetic Corp",
        entity_id=UUID_ENTITY,
        output=shared.output,
    )


def test_shared_recovery_constructs_original_results_through_saved_records(tmp_path, monkeypatch):
    shared = _shared_recovery(tmp_path, monkeypatch)
    status = _run_shared_recovery(shared)
    assert status == 0
    report = json.loads((tmp_path / "recovered.json.scope.json").read_text(encoding="utf-8"))
    assert report["status"] == "paused_unknown"
    assert report["pause_reason"] == "original_send_outcome_unknown"
    assert report["recovery_mode"] == "received_plus_unknown"
    assert report["saved_question_ids"] == ["Q1"]
    assert report["unknown_question_ids"] == ["Q2"]
    assert report["never_sent_question_ids"] == ["Q3"]
    assert report["remaining_question_ids"] == ["Q2", "Q3"]
    assert report["API_requests"] == 0 and report["dispatch_started"] is False
    assert report["original_question_count"] == 3 and report["restored_question_count"] == 1
    result = json.loads((tmp_path / "recovered.json").read_text(encoding="utf-8"))
    receipt = result["dispatched_result"]["execution_receipts"]["Q1"]
    for key in ("request_id", "response_id", "actual_model", "provider"):
        assert receipt[key] == shared.receipt[key]
    assert shared.store.path.read_bytes() == shared.ledger_before


def test_shared_recovery_unknown_send_waits_and_never_redispatches(tmp_path, monkeypatch):
    shared = _shared_recovery(tmp_path, monkeypatch, saved_first=False)
    status = _run_shared_recovery(shared)
    assert status == 0
    report = json.loads((tmp_path / "recovered.json.scope.json").read_text(encoding="utf-8"))
    assert report["status"] == "paused_unknown"
    assert report["pause_reason"] == "original_send_outcome_unknown"
    assert report["unknown_question_ids"] == ["Q2"]
    assert report["unknown_intent_question_ids"] == ["Q2"]
    assert report["never_sent_question_ids"] == ["Q1", "Q3"]
    assert report["API_requests"] == 0 and report["dispatch_started"] is False
    assert report["restored_question_count"] == 0
    # A second recovery pass waits again on the same original evidence and
    # never turns the unknown send into another dispatch or ledger write.
    before = shared.store.path.read_bytes()
    assert _run_shared_recovery(shared) == 0
    again = json.loads((tmp_path / "recovered.json.scope.json").read_text(encoding="utf-8"))
    assert again == report
    assert shared.store.path.read_bytes() == before


def test_shared_recovery_report_state_projects_stable_nondispatching_states():
    assert shared_recovery_report_state([], [], ["Q1", "Q2"], ["Q1", "Q2"]) == {
        "recovery_mode": "never_sent_only",
        "status": "partial",
        "pause_reason": "original_scope_never_sent",
    }
    assert shared_recovery_report_state(["Q2"], ["W1"], [], ["Q2"]) == {
        "recovery_mode": "received_plus_unknown",
        "status": "paused_unknown",
        "pause_reason": "original_send_outcome_unknown",
    }


def test_shared_recovery_route_client_carries_no_credentials(tmp_path, monkeypatch):
    shared = _shared_recovery(tmp_path, monkeypatch)
    observed = {}

    import src.utils.quick_scan_shared_routes as shared_routes

    original_scan = shared_routes.run_ordered_company_scan

    def trace(lifecycle, pairs, **kwargs):
        observed.update(kwargs, pairs=pairs, lifecycle=lifecycle)
        return original_scan(lifecycle, pairs, **kwargs)

    monkeypatch.setattr(shared_routes, "run_ordered_company_scan", trace)
    status = _run_shared_recovery(shared)
    assert status == 0
    ((route, client),) = observed["pairs"]
    assert route["id"] == ROUTE_ID and route["provider_config_ref"] == ACCOUNT
    assert isinstance(client, LLMClient)
    assert (client.api_key, client.base_url, client.model, client.provider_name) == (
        "",
        "",
        MODEL,
        "mimo",
    )
    assert observed["recovery_only"] is True
    lifecycle = observed["lifecycle"]
    work = lifecycle.registered_research_work()
    assert work.transport_managed is True
    assert work.route_id == ROUTE_ID and work.model_requested == MODEL


def test_shared_recovery_requires_original_send_intent_evidence(tmp_path, monkeypatch):
    """A send-intent row without its transmission instant is a bounded refusal."""
    import sqlite3

    shared = _shared_recovery(tmp_path, monkeypatch)
    # Corrupt only the transmission instant: the unknown row loses its own
    # send_intent_at while the paid answer stays untouched.
    with sqlite3.connect(shared.store.path) as connection:
        connection.execute(
            "UPDATE attempt SET send_intent_at = NULL "
            "WHERE attempt_id IN (SELECT attempt_id FROM attempt WHERE work_item_id = ?)",
            (shared.questions["Q2"],),
        )
        connection.commit()
    with pytest.raises(ValueError, match="shared_recovery_unknown_send_intent_unavailable"):
        _run_shared_recovery(shared)


def test_non_inheriting_stub_dispatches_with_only_required_capabilities():
    """Only the capabilities the execution needs are injected — no inheritance."""
    from src.interfaces.dispatch_context import DispatchContext
    from src.runners.company_model_execution import execute_company_model_dispatch

    class StubEngine:  # not a QAEngine subclass
        def __init__(self):
            self.processed = None

        def process_questions(self, questions, **options):
            self.processed = (questions, options)
            return QABatchResult(total_questions=len(questions))

    engine = StubEngine()
    execution = SimpleNamespace(
        engine=engine,
        questions=["stub-question"],
        processing_options={},
        execution_routes=[],
        route_providers=[],
        cost_resolver=None,
        thinking_enabled=True,
        max_output_tokens=None,
        recovery_only=False,
        approved_session=None,
        work_lifecycle=None,
        quick_scan_policy={"configured": False},
        shared_document=None,
        budget_store=None,
        shared_budget_policy=None,
        complete_transport=False,
    )

    def configure_budget(*_args, **_kwargs):
        raise AssertionError("an unconfigured policy must not bind a budget")

    batch = execute_company_model_dispatch(
        execution,
        configure_budget_binding=configure_budget,
    )
    assert engine.processed is not None
    assert isinstance(engine.processed[1]["dispatch_context"], DispatchContext)
    assert engine.processed[1]["dispatch_context"].budget is None
    assert engine.processed[1]["dispatch_context"].prompt.complete_standard_transport is False
    assert batch.total_questions == 1


@pytest.mark.parametrize(
    "unknown,recovered,never_sent,remaining,expected",
    [
        ([], [], ["Q1"], ["Q1"], ("never_sent_only", "partial", "original_scope_never_sent")),
        (
            ["Q2"],
            ["W1"],
            [],
            ["Q2"],
            ("received_plus_unknown", "paused_unknown", "original_send_outcome_unknown"),
        ),
    ],
)
def test_report_state_helper_contract(unknown, recovered, never_sent, remaining, expected):
    state = shared_recovery_report_state(unknown, recovered, never_sent, remaining)
    assert (state["recovery_mode"], state["status"], state["pause_reason"]) == expected
