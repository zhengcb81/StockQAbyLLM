"""B-02 contract tests for immutable DispatchContext and narrow role ports.

All doubles in this file are pure in-memory ``protocol_double`` objects with
zero ``sqlite3`` usage and zero ``QuickScanWorkStore`` subclassing.
"""

from __future__ import annotations

import asyncio
import dataclasses
import json
from contextlib import nullcontext
from types import SimpleNamespace
from typing import Any, cast
from unittest.mock import AsyncMock, Mock

import pytest

from src.core.models import QABatchResult, Question, SearchResult
from src.core.qa_engine import QAEngine
from src.interfaces.dispatch_context import (
    BudgetBinding,
    DispatchContext,
    ExternalQuestionContext,
    PromptPolicyContext,
    QuestionPackBinding,
    ResearchSessionBinding,
    RouteBinding,
    WorkBinding,
    build_analysis_subject_scope,
    merge_dispatch_contexts,
)
from src.interfaces.quick_scan_work_values import (
    Lease,
    QuickScanWorkPersistenceError,
    SendPermit,
    WorkBudgetAuthority,
)
from src.providers.async_llm_provider import AsyncLLMProvider
from src.runners.company_model_execution import (
    CompanyModelExecution,
    execute_company_model_dispatch,
)
from src.utils.llm_integration import OrderedSearchProviderCascade
from src.utils.quick_scan_work_transport import (
    QuickScanBudgetDeferredError,
    begin_quick_scan_send,
    configure_budget_binding,
)
from tools.anti_trick_gate_spec.fixtures import protocol_double


def _memory_budget_double(*, fail_configure: bool = False):
    """Pure in-memory BudgetPort protocol_double (zero sqlite3)."""
    events: list[tuple[str, dict]] = []

    def configure_quick_scan_budget(policy, *, update_existing=True):
        events.append(("configure", {"policy_id": policy["policy_id"], "update": update_existing}))
        if fail_configure:
            raise RuntimeError("synthetic budget store unavailable")
        return {"policy_id": policy["policy_id"]}

    def reserve_budget_attempt(
        policy,
        *,
        budget_attempt_id,
        route_id,
        provider,
        model_requested,
        quota_group=None,
        independent_task=None,
        company_request_scope=None,
        owner_refresh=None,
    ):
        events.append(
            (
                "reserve",
                {
                    "budget_attempt_id": budget_attempt_id,
                    "route_id": route_id,
                    "provider": provider,
                    "model_requested": model_requested,
                },
            )
        )
        return {"budget_attempt_id": budget_attempt_id, "reserved_cost_micros": 1000}

    def record_budget_outcome(budget_attempt_id, **kwargs):
        events.append(("budget_outcome", {"budget_attempt_id": budget_attempt_id, **kwargs}))
        return {"budget_attempt_id": budget_attempt_id, "status": "settled"}

    def count_route_in_flight_budget_attempts(policy_id, route_id):
        events.append(("count_route", {"policy_id": policy_id, "route_id": route_id}))
        return 0

    def get_quick_scan_budget_status(policy_id, *, include_isolation=False):
        return {"policy_id": policy_id, "in_flight": 0, "requests": len(events)}

    double = protocol_double(
        configure_quick_scan_budget=configure_quick_scan_budget,
        reserve_budget_attempt=reserve_budget_attempt,
        record_budget_outcome=record_budget_outcome,
        count_route_in_flight_budget_attempts=count_route_in_flight_budget_attempts,
        get_quick_scan_budget_status=get_quick_scan_budget_status,
    )
    return double, events


def _memory_work_store_double(work_item_id: str, lease: Lease):
    """Pure in-memory WorkAttemptStorePort + BudgetPort protocol_double."""
    events: list[tuple[str, dict]] = []
    attempt_seq = [0]

    def get_item(wid):
        return {"work_item_id": wid, "entity_id": "ENT_MEMORY", "question_id": "CORE_01"}

    def get_observation_context(_wid):
        return None

    def get_external_search(_op_id):
        return None

    def now():
        return 1_800_000_000.0

    def prepare_attempt(
        wid,
        active_lease,
        *,
        route_id,
        provider,
        model_requested,
        request_cache_key,
        prompt_sha256,
        allow_format_repair=False,
        model_resolution=None,
    ):
        assert wid == work_item_id and active_lease == lease
        attempt_seq[0] += 1
        attempt_id = f"ATT_{work_item_id}_{attempt_seq[0]}"
        events.append(
            (
                "prepare",
                {
                    "work_item_id": wid,
                    "attempt_id": attempt_id,
                    "route_id": route_id,
                    "provider": provider,
                    "model_requested": model_requested,
                    "allow_format_repair": allow_format_repair,
                },
            )
        )
        return {"attempt_id": attempt_id, "phase": "prepared"}

    def mark_send_intent(
        wid,
        active_lease,
        attempt_id,
        *,
        budget_policy=None,
        budget_route=None,
        company_request_scope=None,
        owner_refresh=None,
    ):
        assert wid == work_item_id and active_lease == lease
        events.append(
            (
                "mark_send_intent",
                {
                    "work_item_id": wid,
                    "attempt_id": attempt_id,
                    "budget_route": budget_route,
                    "has_owner_refresh": owner_refresh is not None,
                },
            )
        )
        return SendPermit(
            attempt_id=attempt_id,
            committed_at=1_800_000_000.0,
            lease_epoch=active_lease.lease_epoch,
        )

    def record_attempt_outcome(wid, active_lease, attempt_id, **kwargs):
        events.append(
            (
                "record_outcome",
                {
                    "work_item_id": wid,
                    "attempt_id": attempt_id,
                    "outcome": kwargs.get("outcome"),
                    "http_status_code": kwargs.get("http_status_code"),
                },
            )
        )
        return {"attempt_id": attempt_id, "phase": kwargs.get("outcome")}

    def note_late_receipt(wid, active_lease, attempt_id, **kwargs):
        events.append(("late_receipt", {"work_item_id": wid, "attempt_id": attempt_id}))

    def release_unsent(wid, active_lease):
        events.append(("release_unsent", {"work_item_id": wid}))
        return "pending"

    def release_unsent_group(members):
        events.append(("release_unsent_group", {"count": len(members)}))
        return ["pending"] * len(members)

    def list_attempts(_wid):
        return []

    def configure_quick_scan_budget(policy, *, update_existing=True):
        events.append(("configure_budget", {"policy_id": policy["policy_id"]}))
        return {"policy_id": policy["policy_id"]}

    def count_route_in_flight_budget_attempts(policy_id, route_id):
        return 0

    def original_refusal_cost_pending(policy_id, receipt_sha256, budget_only_id):
        return False

    def save_received_research(
        attempt_id,
        visible_output,
        *,
        record_response,
        stage_for_recovery=False,
    ):
        events.append(
            (
                "save_received_research",
                {
                    "attempt_id": attempt_id,
                    "stage_for_recovery": stage_for_recovery,
                    "has_content": bool(visible_output.get("content")),
                },
            )
        )
        record_response()

    double = protocol_double(
        get_item=get_item,
        get_observation_context=get_observation_context,
        get_external_search=get_external_search,
        now=now,
        prepare_attempt=prepare_attempt,
        mark_send_intent=mark_send_intent,
        record_attempt_outcome=record_attempt_outcome,
        note_late_receipt=note_late_receipt,
        release_unsent=release_unsent,
        release_unsent_group=release_unsent_group,
        list_attempts=list_attempts,
        configure_quick_scan_budget=configure_quick_scan_budget,
        count_route_in_flight_budget_attempts=count_route_in_flight_budget_attempts,
        original_refusal_cost_pending=original_refusal_cost_pending,
        save_received_research=save_received_research,
    )
    return double, events


def _sample_policy(policy_id: str, route_id: str, provider: str, model: str) -> dict:
    return {
        "configured": True,
        "policy_id": policy_id,
        "policy_version": f"{policy_id}@v1",
        "budget": {
            "currency": "USD",
            "max_cost": 10,
            "max_requests": 10,
            "max_cost_per_attempt": 1,
        },
        "cost_policy": {
            "pricing_basis": "verified_rate_card",
            "pricing_ref": "memory-rate-v1",
            "reserve_before_dispatch": True,
            "unknown_actual_cost_action": "retain_reservation_and_pause",
        },
        "dispatch": {"max_in_flight_total": 4},
        "quota_groups": [{"id": "G1", "max_in_flight": 4}],
        "routes": [
            {
                "id": route_id,
                "provider_config_ref": provider,
                "model": model,
                "quota_group": "G1",
                "max_in_flight": 2,
                "eligible": True,
                "unavailable_reason": None,
            }
        ],
    }


def _pack_store_double():
    return protocol_double(
        get_question_pack=lambda _pid: None,
        prepare_question_pack=lambda *args, **kwargs: {},
    )


def test_dispatch_context_structural_invariants_and_immutability():
    lease = Lease("lease-a", 1)
    work_store, _ = _memory_work_store_double("WORK_A", lease)
    pack_store = _pack_store_double()
    budget_store, _ = _memory_budget_double()

    work = WorkBinding(store=work_store, work_item_id="WORK_A", lease=lease)
    pack = QuestionPackBinding(store=pack_store, members=(("WORK_A", lease),))
    route_1 = RouteBinding(route_id="r1", provider="p1", model_requested="m1")
    route_2 = RouteBinding(route_id="r2", provider="p2", model_requested="m2")
    ext = ExternalQuestionContext(
        store=work_store,
        work_item_id="WORK_A",
        lease=lease,
        policy={},
        operation_ids=("OP_1",),
        question_manifest_sha256="a" * 64,
        encoded="ctx",
        context_sha256="b" * 64,
        mode="external_context_only",
    )
    session = ResearchSessionBinding(
        store=work_store,
        work_item_id="WORK_A",
        lease=lease,
        session_id="S1",
        intent_sha256="c" * 64,
    )
    indep_budget = BudgetBinding(
        store=budget_store,
        policy=_sample_policy("pol", "r1", "p1", "m1"),
        independent_task={"task_id": "t1", "task_sha256": "d" * 64},
    )

    # Mutual exclusion invariants enforced structurally in __post_init__
    with pytest.raises(QuickScanWorkPersistenceError):
        DispatchContext(work=work, question_pack=pack)
    with pytest.raises(QuickScanWorkPersistenceError):
        DispatchContext(question_pack=pack, external_context=ext)
    with pytest.raises(QuickScanWorkPersistenceError):
        DispatchContext(question_pack=pack, format_repair=True)
    with pytest.raises(QuickScanWorkPersistenceError):
        DispatchContext(question_pack=pack, research_session=session)
    with pytest.raises(
        QuickScanWorkPersistenceError, match="research_continuation_cannot_bind_owner_work"
    ):
        DispatchContext(work=work, budget=indep_budget)
    with pytest.raises(
        QuickScanWorkPersistenceError, match="research_continuation_cannot_bind_owner_work"
    ):
        DispatchContext(question_pack=pack, budget=indep_budget)
    with pytest.raises(ValueError, match="subject_dispatch_registrar_invalid"):
        DispatchContext(subject_dispatch_registrar=cast(Any, "not-callable"))

    # Immutability + derivation methods leave parent context untouched
    base = DispatchContext(work=work, route=route_1)
    with pytest.raises(dataclasses.FrozenInstanceError):
        setattr(base, "format_repair", True)

    derived_route = base.with_route(route_2)
    assert base.route == route_1
    assert derived_route.route == route_2
    assert derived_route.work == work

    repaired = base.for_format_repair()
    assert base.format_repair is False
    assert repaired.format_repair is True

    pack_ctx = DispatchContext(question_pack=pack)
    with pytest.raises(
        QuickScanWorkPersistenceError, match="do not permit automatic format repair"
    ):
        pack_ctx.for_format_repair()

    # Merge preserves run-level prompt/budget and overlays item-level work
    scope = build_analysis_subject_scope(
        {
            "scope_kind": "standalone_issuer",
            "primary_issuer_id": "ENT_ALPHA",
            "analysis_subject_id": "ASJ_ALPHA",
        }
    )
    assert scope is not None
    run_ctx = DispatchContext(
        prompt=PromptPolicyContext(complete_standard_transport=True, analysis_subject_scope=scope),
        budget=BudgetBinding(store=budget_store, policy=_sample_policy("pol", "r1", "p1", "m1")),
    )
    merged = merge_dispatch_contexts(run_ctx, DispatchContext(work=work, route=route_1))
    assert merged is not None
    assert merged.prompt.complete_standard_transport is True
    assert merged.prompt.analysis_subject_scope == scope
    assert merged.budget == run_ctx.budget
    assert merged.work == work
    assert run_ctx.work is None

    # Derived boolean properties
    assert base.own_reservation_held is False
    assert (
        DispatchContext(
            work=WorkBinding(
                store=work_store,
                work_item_id="WORK_A",
                lease=lease,
                budget_authority=WorkBudgetAuthority.LEASE,
            )
        ).own_reservation_held
        is True
    )
    assert DispatchContext().request_identity_required is False
    assert base.request_identity_required is True
    assert (
        DispatchContext(external_context=ext).external_answer_search_mode == "external_context_only"
    )


def test_execute_company_model_dispatch_eager_budget_failure_never_calls_engine():
    budget_store, events = _memory_budget_double(fail_configure=True)
    policy = _sample_policy("eager-pol", "route-1", "openai", "gpt-memory")
    engine = Mock()
    engine.process_questions = Mock(
        side_effect=AssertionError("engine must not run on budget error")
    )
    execution = CompanyModelExecution(
        engine=engine,
        questions=[Question(text="Synthetic", question_id="CORE_01")],
        processing_options={},
        execution_routes=policy["routes"],
        route_providers=[],
        cost_resolver=None,
        thinking_enabled=None,
        max_output_tokens=None,
        recovery_only=False,
        approved_session=None,
        work_lifecycle=None,
        quick_scan_policy=policy,
        shared_document=None,
        budget_store=budget_store,
        shared_budget_policy=policy,
        complete_transport=True,
    )
    with pytest.raises(QuickScanBudgetDeferredError, match="budget_policy_unavailable"):
        execute_company_model_dispatch(execution, configure_budget_binding=configure_budget_binding)
    engine.process_questions.assert_not_called()
    assert events == [("configure", {"policy_id": "eager-pol", "update": False})]


def test_explicit_dispatch_context_propagates_through_engine_cascade_and_send_attempt():
    lease = Lease("lease-prop", 1)
    work_store, store_events = _memory_work_store_double("WORK_PROP", lease)
    policy = _sample_policy("prop-pol", "backup-route", "backup-prov", "backup-model")
    policy["routes"].insert(
        0,
        {
            "id": "primary-route",
            "provider_config_ref": "primary-prov",
            "model": "primary-model",
            "quota_group": "G1",
            "max_in_flight": 2,
            "eligible": True,
            "unavailable_reason": None,
        },
    )

    observed_contexts: list[tuple[str, DispatchContext | None]] = []

    class _FakeRouteProvider:
        def __init__(self, name: str, model: str, *, fail: bool):
            self._name = name
            self.model = model
            self._fail = fail
            self.client = SimpleNamespace(supports_web_search=True)

        def get_provider_name(self) -> str:
            return self._name

        def search_question(self, question: Question, *, dispatch_context=None):
            observed_contexts.append((self._name, dispatch_context))
            attempt = begin_quick_scan_send(
                question.text,
                "system",
                model_requested=self.model,
                provider_actual=self._name,
                dispatch_context=dispatch_context,
            )
            assert attempt is not None
            attempt.consume_for_post()
            with pytest.raises(QuickScanWorkPersistenceError, match="already consumed"):
                attempt.consume_for_post()
            if self._fail:
                attempt.record_failure(
                    {
                        "attempt_id": "p-fail",
                        "http_status_code": 401,
                        "failure_category": "authentication_rejected",
                        "search_status": "unverified",
                    }
                )
                return [
                    SearchResult(
                        title="err",
                        snippet="refused",
                        source="llm_api",
                        status="error",
                        metadata={
                            "attempts": [{"attempt_id": "p-fail", "http_status_code": 401}],
                            "execution": {"search_status": "unverified"},
                        },
                    )
                ]
            attempt.record_response(
                http_status_code=200,
                request_id="req-ok",
                receipt={"attempt_id": "p-ok", "http_status_code": 200},
            )
            return [
                SearchResult(
                    title="ok",
                    snippet="verified answer",
                    source="llm_api",
                    score=9,
                    status="scored",
                    metadata={
                        "question_id": question.question_id,
                        "attempts": [{"attempt_id": "p-ok", "http_status_code": 200}],
                        "execution": {"search_status": "executed"},
                        "search_status": "executed",
                    },
                )
            ]

    cascade = OrderedSearchProviderCascade(
        providers=[
            _FakeRouteProvider("primary-prov", "primary-model", fail=True),
            _FakeRouteProvider("backup-prov", "backup-model", fail=False),
        ],
        routes=policy["routes"],
        policy_version=policy["policy_version"],
        max_attempts_per_dispatch_round=2,
    )

    lifecycle = protocol_double(
        before_question=lambda _q: {"claimed": True, "work_item_id": "WORK_PROP", "lease": lease},
        dispatch_context=lambda h, **_kw: nullcontext(
            DispatchContext(
                work=WorkBinding(store=work_store, work_item_id=h["work_item_id"], lease=h["lease"])
            )
        ),
        after_question=lambda _h, _r: None,
        after_question_failed=lambda _h, _e: None,
    )

    engine = QAEngine(cascade, progress_reporter=Mock(), work_item_lifecycle=lifecycle)
    execution = CompanyModelExecution(
        engine=engine,
        questions=[Question(text="Synthetic prompt", question_id="CORE_01")],
        processing_options={},
        execution_routes=policy["routes"],
        route_providers=[],
        cost_resolver=None,
        thinking_enabled=None,
        max_output_tokens=None,
        recovery_only=False,
        approved_session=None,
        work_lifecycle=lifecycle,
        quick_scan_policy=policy,
        shared_document=None,
        budget_store=work_store,
        shared_budget_policy=policy,
        complete_transport=True,
    )
    batch = execute_company_model_dispatch(
        execution, configure_budget_binding=configure_budget_binding
    )
    assert isinstance(batch, QABatchResult)
    assert batch.results[0].answer.score == 9
    # Primary and backup each saw their own derived route while sharing run budget + work
    assert len(observed_contexts) == 2
    primary_ctx = observed_contexts[0][1]
    backup_ctx = observed_contexts[1][1]
    assert primary_ctx is not None and backup_ctx is not None
    assert primary_ctx.route is not None and primary_ctx.route.route_id == "primary-route"
    assert backup_ctx.route is not None and backup_ctx.route.route_id == "backup-route"
    assert primary_ctx.prompt.complete_standard_transport is True
    assert backup_ctx.prompt.complete_standard_transport is True
    assert primary_ctx.budget is not None and backup_ctx.budget is primary_ctx.budget
    assert [kind for kind, _ in store_events] == [
        "configure_budget",
        "prepare",
        "mark_send_intent",
        "record_outcome",
        "prepare",
        "mark_send_intent",
        "record_outcome",
    ]


def test_concurrent_asyncio_gather_dispatches_never_bleed_dispatch_context(tmp_path, monkeypatch):
    """Two interleaved async dispatches keep completely isolated DispatchContexts."""
    config_file = tmp_path / "models.json"
    config_file.write_text(
        json.dumps(
            {
                "default_provider": "openai",
                "providers": {
                    "openai": {
                        "enabled": True,
                        "api_key": "",
                        "model": "model-alpha",
                        "base_url": "https://api.openai.com/v1/responses",
                        "max_retries": 1,
                        "format_repair_budget": 0,
                    }
                },
            }
        ),
        encoding="utf-8",
    )

    lease_a = Lease("lease-alpha", 1)
    lease_b = Lease("lease-beta", 2)
    store_a, events_a = _memory_work_store_double("WORK_ALPHA", lease_a)
    store_b, events_b = _memory_work_store_double("WORK_BETA", lease_b)
    policy_a = _sample_policy("pol-alpha", "route-alpha", "openai", "model-alpha")
    policy_b = _sample_policy("pol-beta", "route-beta", "openai", "model-beta")

    scope_a = build_analysis_subject_scope(
        {
            "scope_kind": "standalone_issuer",
            "primary_issuer_id": "ENT_ALPHA",
            "analysis_subject_id": "ASJ_ALPHA",
        }
    )
    scope_b = build_analysis_subject_scope(
        {
            "scope_kind": "standalone_issuer",
            "primary_issuer_id": "ENT_BETA",
            "analysis_subject_id": "ASJ_BETA",
        }
    )
    ctx_a = DispatchContext(
        prompt=PromptPolicyContext(
            complete_standard_transport=True, analysis_subject_scope=scope_a
        ),
        work=WorkBinding(store=store_a, work_item_id="WORK_ALPHA", lease=lease_a),
        route=RouteBinding(
            route_id="route-alpha",
            provider="openai",
            model_requested="model-alpha",
            quota_group="G1",
        ),
        budget=configure_budget_binding(store_a, policy_a),
    )
    ctx_b = DispatchContext(
        prompt=PromptPolicyContext(
            complete_standard_transport=False, analysis_subject_scope=scope_b
        ),
        work=WorkBinding(store=store_b, work_item_id="WORK_BETA", lease=lease_b),
        route=RouteBinding(
            route_id="route-beta",
            provider="openai",
            model_requested="model-beta",
            quota_group="G1",
        ),
        budget=configure_budget_binding(store_b, policy_b),
    )

    provider_a = AsyncLLMProvider(
        provider_name="openai",
        api_key="synthetic-key",
        model="model-alpha",
        config_file=str(config_file),
        require_search=True,
        entity_id="ENT_ALPHA",
        company_name="Alpha Corp",
    )
    provider_b = AsyncLLMProvider(
        provider_name="openai",
        api_key="synthetic-key",
        model="model-beta",
        config_file=str(config_file),
        require_search=True,
        entity_id="ENT_BETA",
        company_name="Beta Corp",
    )

    posted_by_model: dict[str, dict] = {}
    both_in_flight = asyncio.Event()
    entered_count = [0]

    async def fake_post(_url, *, json: dict, **_kwargs):
        model = json["model"]
        posted_by_model[model] = json
        entered_count[0] += 1
        if entered_count[0] == 2:
            both_in_flight.set()
        await asyncio.wait_for(both_in_flight.wait(), timeout=5.0)
        is_alpha = model == "model-alpha"
        entity = "ENT_ALPHA" if is_alpha else "ENT_BETA"
        company = "Alpha Corp" if is_alpha else "Beta Corp"
        resp = Mock()
        resp.status_code = 200
        resp.headers = {"x-request-id": f"req-{model}"}
        resp.json.return_value = {
            "id": f"resp-{model}",
            "status": "completed",
            "model": model,
            "output": [
                {
                    "type": "web_search_call",
                    "id": f"search-{model}",
                    "status": "completed",
                    "action": {
                        "type": "search",
                        "sources": [{"type": "url", "url": f"https://example.org/{model}"}],
                    },
                },
                {
                    "type": "message",
                    "status": "completed",
                    "content": [
                        {
                            "type": "output_text",
                            "text": (
                                f'{{"question_id":"CORE_01","entity_id":"{entity}",'
                                f'"company_name":"{company}","status":"scored","score":8,'
                                f'"description":"synthetic {model}"}}'
                            ),
                        }
                    ],
                },
            ],
        }
        return resp

    http_client = Mock()
    http_client.post = AsyncMock(side_effect=fake_post)
    monkeypatch.setattr(
        "src.providers.llm_client.http_client_manager.get_async_client",
        AsyncMock(return_value=http_client),
    )

    async def run_both():
        return await asyncio.gather(
            provider_a.search_question_async(
                Question(text="Alpha question", question_id="CORE_01"),
                dispatch_context=ctx_a,
            ),
            provider_b.search_question_async(
                Question(text="Beta question", question_id="CORE_01"),
                dispatch_context=ctx_b,
            ),
        )

    res_a, res_b = asyncio.run(run_both())
    assert res_a[0].status == "scored" and res_b[0].status == "scored"
    assert entered_count[0] == 2

    # Verify strict prompt & subject isolation across interleaved coroutines
    prompt_a = posted_by_model["model-alpha"]["input"]
    prompt_b = posted_by_model["model-beta"]["input"]
    assert "ASJ_ALPHA" in prompt_a and "ASJ_BETA" not in prompt_a
    assert "ASJ_BETA" in prompt_b and "ASJ_ALPHA" not in prompt_b

    # Verify strict store/work/route isolation across interleaved coroutines
    prep_a = [payload for kind, payload in events_a if kind == "prepare"]
    prep_b = [payload for kind, payload in events_b if kind == "prepare"]
    assert len(prep_a) == 1 and prep_a[0]["work_item_id"] == "WORK_ALPHA"
    assert prep_a[0]["route_id"] == "route-alpha" and prep_a[0]["model_requested"] == "model-alpha"
    assert len(prep_b) == 1 and prep_b[0]["work_item_id"] == "WORK_BETA"
    assert prep_b[0]["route_id"] == "route-beta" and prep_b[0]["model_requested"] == "model-beta"
