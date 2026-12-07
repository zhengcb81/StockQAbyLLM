"""Upper-layer B-01 import-fence proofs and B-02 pure protocol_double proofs (Gap 6).

B-01b proves ``src/core/qa_engine.py`` imports and executes single-question,
question-pack, hydration, and result-output paths in a fresh subprocess under
``tools.anti_trick_gate_spec.fixtures.block_imports`` with zero provider,
SQLite, or work-store imports.

B-01c proves the six decoupled runner orchestration modules
(``company_run_request``, ``company_provider_setup``, ``company_run_io``,
``company_model_execution``, ``company_recovery_evidence``, ``basic_runner``)
import and execute genuine end-to-end functions in a fresh subprocess with
``sqlite3``, storage engines, concrete providers, and HTTP libraries blocked.

B-02a..d prove core, model-execution, transport-send, and ordered-cascade
contracts exclusively through non-inheriting ``protocol_double`` objects with
zero SQLite and zero concrete store/provider subclassing.
"""

from __future__ import annotations

import json
import os
import subprocess
import sys
from contextlib import contextmanager
from pathlib import Path
from typing import Any

import pytest

from src.core.models import Answer, QABatchResult, QAResult, Question, SearchResult
from src.core.qa_engine import QAEngine
from src.interfaces.dispatch_context import (
    BudgetBinding,
    DispatchContext,
    PromptPolicyContext,
    QuestionPackBinding,
    RouteBinding,
    WorkBinding,
)
from src.interfaces.quick_scan_work_values import (
    Lease,
    QuickScanWorkPersistenceError,
    SendPermit,
)
from src.interfaces.search_provider import QuestionPackSearchResult
from src.interfaces.transport_outcome import UncertainTransportOutcome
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

ROOT = Path(__file__).resolve().parents[2]


def _run_fresh_subprocess(
    program: str, tmp_path: Path, *extra_args: str
) -> subprocess.CompletedProcess[str]:
    env = dict(os.environ)
    env["PYTHONPATH"] = str(ROOT)
    env["PYTHONUTF8"] = "1"
    env["PYTHONIOENCODING"] = "utf-8"
    return subprocess.run(
        [sys.executable, "-X", "utf8", "-B", "-c", program, str(tmp_path), *extra_args],
        env=env,
        cwd=tmp_path,
        capture_output=True,
        text=True,
        encoding="utf-8",
        errors="replace",
        stdin=subprocess.DEVNULL,
        creationflags=getattr(subprocess, "CREATE_NO_WINDOW", 0),
        timeout=60,
        check=False,
    )


# ---------------------------------------------------------------------------
# B-01b: src/core/qa_engine.py fresh-subprocess import-fence proof
# ---------------------------------------------------------------------------

_B01B_QA_ENGINE_PROGRAM = """
import json
import sys
from contextlib import contextmanager
from pathlib import Path

from tools.anti_trick_gate_spec.fixtures import block_imports, protocol_double

BLOCKED = (
    "src.providers",
    "src.storage.sqlite_engine",
    "src.storage.budget_ledger_repo",
    "src.utils.quick_scan_work_store",
    "src.utils.quick_scan_work_transport",
    "src.utils.quick_scan_owner_refresh_api",
    "sqlite3",
    "requests",
    "httpx",
    "aiohttp",
)

tmp_dir = Path(sys.argv[1])

with block_imports(BLOCKED):
    from src.core.models import Question, SearchResult
    from src.core.qa_engine import QAEngine
    from src.interfaces.dispatch_context import (
        DispatchContext,
        PromptPolicyContext,
        RouteBinding,
    )
    from src.interfaces.search_provider import QuestionPackSearchResult

    seen_single_dispatches = []
    seen_pack_dispatches = []
    lifecycle_events = []

    def search_question(question, *, dispatch_context=None):
        seen_single_dispatches.append(dispatch_context)
        return [
            SearchResult(
                title=f"Answer for {question.question_id}",
                snippet=f"Evidence snippet for {question.question_id}",
                source="protocol-double",
                score=8,
                status="scored",
                metadata={"question_id": question.question_id, "search_status": "executed"},
            )
        ]

    def search_question_pack(
        questions, *, thinking_enabled=True, max_output_tokens=8192, dispatch_context=None
    ):
        seen_pack_dispatches.append((tuple(q.question_id for q in questions), dispatch_context))
        items = tuple(
            SearchResult(
                title=f"Pack answer for {q.question_id}",
                snippet=f"Pack snippet for {q.question_id}",
                source="protocol-double-pack",
                score=7,
                status="scored",
                metadata={"question_id": q.question_id, "search_status": "executed"},
            )
            for q in questions
        )
        return QuestionPackSearchResult(
            results=items,
            missing_question_ids=(),
            invalid_question_ids=(),
            execution_metadata={"pack_route": "route-pack"},
        )

    provider = protocol_double(
        search=lambda query: [],
        search_question=search_question,
        search_question_pack=search_question_pack,
        get_provider_name=lambda: "protocol-double-provider",
    )
    provider.require_search = True

    @contextmanager
    def dispatch_context_cm(handle, base_dispatch=None):
        lifecycle_events.append(("dispatch", handle["question_id"]))
        yield DispatchContext(
            prompt=PromptPolicyContext(
                complete_standard_transport=(
                    base_dispatch.prompt.complete_standard_transport
                    if base_dispatch is not None
                    else False
                )
            ),
            route=RouteBinding(
                route_id="route-single",
                provider="double-provider",
                model_requested="double-model",
            ),
        )

    @contextmanager
    def dispatch_pack_cm(handles, base_dispatch=None):
        lifecycle_events.append(("pack_dispatch", [h["question_id"] for h in handles]))
        yield DispatchContext(
            prompt=PromptPolicyContext(
                complete_standard_transport=(
                    base_dispatch.prompt.complete_standard_transport
                    if base_dispatch is not None
                    else False
                )
            ),
            route=RouteBinding(
                route_id="route-pack",
                provider="double-provider",
                model_requested="double-model",
            ),
        )

    lifecycle = protocol_double(
        reference_question=lambda q: None,
        hydrate_question=lambda q: None,
        before_question=lambda q: {"claimed": True, "question_id": q.question_id},
        dispatch_context=dispatch_context_cm,
        after_question=lambda h, r: lifecycle_events.append(("succeeded", h["question_id"])),
        after_question_failed=lambda h, err: lifecycle_events.append(("failed", h["question_id"])),
        assert_question_pack_ready=lambda qs: lifecycle_events.append(("pack_ready", len(qs))),
        question_pack_group_key=lambda q: ("entity", "ENT_B01", "general"),
        dispatch_question_pack_context=dispatch_pack_cm,
    )

    engine = QAEngine(search_provider=provider, work_item_lifecycle=lifecycle)
    base_ctx = DispatchContext(prompt=PromptPolicyContext(complete_standard_transport=True))

    # 1. Single-question path
    single_q = [Question("Single question?", question_id="Q1")]
    single_batch = engine.process_questions(single_q, dispatch_context=base_ctx)
    assert single_batch.processed_count == 1
    assert single_batch.results[0].answer.score == 8
    assert len(seen_single_dispatches) == 1
    assert seen_single_dispatches[0].route.route_id == "route-single"
    assert seen_single_dispatches[0].prompt.complete_standard_transport is True

    # 2. Question-pack path
    pack_qs = [
        Question("Pack question 1?", question_id="P1"),
        Question("Pack question 2?", question_id="P2"),
    ]
    pack_batch = engine.process_questions(
        pack_qs, question_pack_size=2, dispatch_context=base_ctx
    )
    assert pack_batch.processed_count == 2
    assert [r.answer.score for r in pack_batch.results] == [7, 7]
    assert len(seen_pack_dispatches) == 1
    assert seen_pack_dispatches[0][0] == ("P1", "P2")
    assert seen_pack_dispatches[0][1].route.route_id == "route-pack"

    # 3. Hydrate saved questions path
    saved_cp = {
        "work_item_id": "W_SAVED",
        "attempt_id": "A_SAVED",
        "payload": {
            "answer": {"status": "scored", "score": 9, "description": "Hydrated answer"},
            "provenance": {
                "actual_provider": "double-provider",
                "actual_model": "double-model",
                "response_completed_at": "2026-12-01T00:00:00Z",
                "search_status": "executed",
                "source_urls": ["https://example.test/filing"],
            },
        },
    }
    hydrate_life = protocol_double(
        reference_question=lambda q: None,
        hydrate_question=lambda q: saved_cp if q.question_id == "H1" else None,
    )
    hydrated = QAEngine.hydrate_saved_questions(
        [Question("Hydrated?", question_id="H1")], hydrate_life
    )
    assert hydrated.processed_count == 1
    assert hydrated.results[0].answer.score == 9
    assert hydrated.results[0].answer.metadata["actual_model"] == "double-model"

    # 4. output_results through pure OwnerRefreshResultPort protocol_double
    rendered_calls = []

    def build_refresh_result(batch_result, quick_scan_context):
        rendered_calls.append((batch_result.processed_count, quick_scan_context["entity_id"]))
        return {
            "protocol": "b01-owner-result/1.0.0",
            "entity_id": quick_scan_context["entity_id"],
            "count": batch_result.processed_count,
        }

    owner_result_port = protocol_double(build_refresh_result=build_refresh_result)
    out_path = tmp_dir / "b01b_output.json"
    QAEngine.output_results(
        single_batch,
        str(out_path),
        quick_scan_context={"entity_id": "ENT_B01", "company_name": "B01 Co"},
        owner_refresh_session=owner_result_port,
    )
    written = json.loads(out_path.read_text(encoding="utf-8"))
    assert written == {"protocol": "b01-owner-result/1.0.0", "entity_id": "ENT_B01", "count": 1}
    assert rendered_calls == [(1, "ENT_B01")]

loaded_blocked = [
    name
    for name in sys.modules
    if any(name == prefix or name.startswith(prefix + ".") for prefix in BLOCKED)
]
assert not loaded_blocked, f"blocked modules loaded: {loaded_blocked}"
print(
    json.dumps(
        {
            "status": "b01b-ok",
            "single_score": single_batch.results[0].answer.score,
            "pack_scores": [r.answer.score for r in pack_batch.results],
            "hydrated_score": hydrated.results[0].answer.score,
            "output_written": written["count"],
        }
    )
)
"""


def test_b01b_qa_engine_runs_end_to_end_under_strict_import_fence(tmp_path):
    proc = _run_fresh_subprocess(_B01B_QA_ENGINE_PROGRAM, tmp_path)
    assert proc.returncode == 0, proc.stderr
    payload = json.loads(proc.stdout.strip().splitlines()[-1])
    assert payload == {
        "status": "b01b-ok",
        "single_score": 8,
        "pack_scores": [7, 7],
        "hydrated_score": 9,
        "output_written": 1,
    }


# ---------------------------------------------------------------------------
# B-01c: src/runners/ orchestration fresh-subprocess import-fence proof
# ---------------------------------------------------------------------------

_B01C_RUNNERS_PROGRAM = """
import json
import logging
import sys
from pathlib import Path
from types import SimpleNamespace

from tools.anti_trick_gate_spec.fixtures import block_imports, protocol_double

BLOCKED = (
    "sqlite3",
    "src.storage.sqlite_engine",
    "src.storage.budget_ledger_repo",
    "src.utils.quick_scan_work_store",
    "src.providers.llm_client",
    "src.providers.llm_provider",
    "src.providers.async_llm_provider",
    "requests",
    "httpx",
    "aiohttp",
)

tmp_dir = Path(sys.argv[1])

with block_imports(BLOCKED):
    from src.core.models import Answer, QABatchResult, QAResult, Question
    from src.interfaces.dispatch_context import BudgetBinding, DispatchContext
    from src.interfaces.quick_scan_owner_refresh import (
        OwnerRefreshRuntimeProjection,
        OwnerRefreshSnapshot,
    )
    from src.interfaces.search_controls import validate_search_generation_controls
    from src.runners.basic_runner import BasicRunner
    from src.runners.company_model_execution import (
        CompanyModelExecution,
        execute_company_model_dispatch,
        resolve_company_run_coordinates,
    )
    from src.runners.company_provider_setup import (
        CompanyProviderDependencies,
        CompanyProviderOptions,
        build_company_provider_plan,
    )
    from src.runners.company_recovery_evidence import (
        OriginalExecutionEvidence,
        recover_original_shared_company_answers,
        select_original_questions,
    )
    from src.runners.company_run_io import (
        CompanyResultContext,
        prepare_company_run_inputs,
        publish_company_result,
        publish_recovery_report,
    )
    from src.runners.company_run_request import (
        admit_company_run_controls,
        admit_company_run_request,
        draft_company_run_request,
    )

    test_logger = logging.getLogger("src.b01c.test")

    # 1. company_run_request
    draft = draft_company_run_request(
        company="B01 Co",
        provider="double-provider",
        config="questions.json",
        output=str(tmp_dir / "company_out.json"),
        config_format="json",
        entity_id="ENT_B01C",
        require_search=True,
        question_pack_size=2,
        work_lease_seconds=120.0,
    )
    admitted = admit_company_run_request(
        draft, validate_work_lease_seconds=lambda seconds: float(seconds)
    )
    controlled = admit_company_run_controls(
        admitted, validate_search_generation_controls=validate_search_generation_controls
    )
    assert controlled.generation == {"thinking_enabled": True, "max_output_tokens": 8192}

    # 2. company_provider_setup
    policy_doc = {
        "configured": True,
        "policy_id": "pol-b01c",
        "policy_version": "1.0.0",
        "max_attempts_per_dispatch_round": 2,
        "quota_groups": {"grp": {"max_in_flight": 1}},
        "cost_policy": {"pricing_basis": "flat_estimate", "pricing_ref": "none"},
        "routes": [
            {
                "id": "route-1",
                "provider_config_ref": "double-acc",
                "model": "double-model",
                "quota_group": "grp",
                "eligible": True,
            }
        ],
    }
    config_double = protocol_double(
        get_quick_scan_model_policy=lambda default_provider=None: policy_doc
    )
    config_double.config_file = tmp_dir / "llm_apis.json"

    def make_route_provider(**kwargs):
        prov = protocol_double(
            search=lambda q: [],
            get_provider_name=lambda: kwargs["provider_name"],
        )
        prov.retry_strategy = SimpleNamespace(max_retries=2)
        return prov

    resolver_double = SimpleNamespace(has_pricing_reference=True)
    cascade_double = protocol_double(search=lambda q: [], get_provider_name=lambda: "cascade")
    plan = build_company_provider_plan(
        CompanyProviderOptions(
            company="B01 Co",
            entity_id="ENT_B01C",
            selected_provider="double-acc",
            require_search=True,
            question_pack_size=1,
            generation_options={},
        ),
        CompanyProviderDependencies(
            read_config=lambda _path: config_double,
            make_provider=make_route_provider,
            open_ledger=lambda p: SimpleNamespace(path=p),
            make_health=lambda p: SimpleNamespace(path=p),
            make_cost_resolver=lambda p, pol: resolver_double,
            make_cascade=lambda **kwargs: cascade_double,
            build_route_providers=lambda *a, **kw: [],
            read_effective_mode=lambda p: "normal",
            logger=test_logger,
        ),
    )
    assert plan.provider is cascade_double
    assert len(plan.routes) == 1

    # 3. company_run_io
    qs = [Question("Q1 text?", question_id="Q1"), Question("Q2 text?", question_id="Q2")]
    json_cfg = protocol_double(load_question_items=lambda: list(qs))
    run_inputs = prepare_company_run_inputs(
        config_path="questions.json",
        config_format="json",
        require_search=True,
        identity_payload={"identity_snapshot_sha256": "a" * 64},
        authority_path=None,
        make_json_config=lambda _p: json_cfg,
        make_plain_config=lambda _p: json_cfg,
        read_bound_manifest=None,
        read_authority=lambda *a, **kw: None,
        logger=test_logger,
    )
    assert len(run_inputs.questions) == 2

    recovery_report_path = tmp_dir / "recovery_report.json"
    assert (
        publish_recovery_report(
            {"status": "completed", "API_requests": 0}, str(recovery_report_path)
        )
        == 0
    )
    assert json.loads(recovery_report_path.read_text(encoding="utf-8"))["status"] == "completed"

    # 4. company_model_execution
    coords = resolve_company_run_coordinates(
        controlled,
        quick_scan_policy=policy_doc,
        execution_routes=policy_doc["routes"],
        approved_session=None,
    )
    assert coords.route_id == "route-1" and coords.model_requested == "double-model"

    seen_engine_dispatch = []

    def fake_process_questions(questions, **options):
        seen_engine_dispatch.append(options.get("dispatch_context"))
        batch = QABatchResult(total_questions=len(questions))
        for q in questions:
            batch.add_result(QAResult(q, Answer("B01C answer", score=8, status="scored")))
        return batch

    engine_double = protocol_double(
        process_questions=fake_process_questions,
        output_results=lambda batch, out, **kw: Path(out).write_text(
            json.dumps(batch.to_dict()), encoding="utf-8"
        ),
        get_statistics=lambda batch: {
            "total_questions": batch.total_questions,
            "success_count": batch.processed_count,
            "error_count": 0,
        },
    )
    budget_store_double = protocol_double(
        configure_quick_scan_budget=lambda policy, *, update_existing=True: {
            "policy_id": policy["policy_id"]
        }
    )
    execution = CompanyModelExecution(
        engine=engine_double,
        questions=list(qs),
        processing_options={},
        execution_routes=policy_doc["routes"],
        route_providers=[],
        cost_resolver=None,
        thinking_enabled=None,
        max_output_tokens=None,
        recovery_only=False,
        approved_session=None,
        work_lifecycle=None,
        quick_scan_policy=policy_doc,
        shared_document=None,
        budget_store=budget_store_double,
        shared_budget_policy=None,
        complete_transport=True,
    )
    batch_res = execute_company_model_dispatch(
        execution,
        configure_budget_binding=lambda store, policy, **kw: BudgetBinding(
            store=store, policy=policy
        ),
    )
    assert batch_res.processed_count == 2
    assert isinstance(seen_engine_dispatch[0], DispatchContext)
    assert seen_engine_dispatch[0].prompt.complete_standard_transport is True

    company_out = tmp_dir / "published_company.json"
    assert (
        publish_company_result(
            engine_double,
            batch_res,
            CompanyResultContext(
                company="B01 Co",
                total_questions=2,
                output=str(company_out),
                require_search=True,
                entity_id="ENT_B01C",
                preferred_route=policy_doc["routes"][0],
                owner_session=None,
                approved_session=None,
                result_proof=None,
            ),
            test_logger,
        )
        == 0
    )
    assert company_out.is_file()

    # 5. company_recovery_evidence
    owner_snapshot = OwnerRefreshSnapshot(
        kind="approved",
        plan={"provider": "double-provider", "model": "double-model"},
        proof={"request": {"protocol": "iqs.refresh_request/1.5.0"}},
        record={"inputs": {"run_id": "RUN_ORIG", "scan_id": "SCAN_ORIG"}},
        bundle={"authority": {"schema_version": "3.0.0"}},
        entries={"Q1": {"kind": "work", "work_item_id": "W1"}},
        fields={"Q1": {"decision": "resume_existing_work", "generation": 1}},
        work={},
        deferred={},
        scope_bindings={"Q1": {"scope": "entity", "scope_id": "ENT_B01C"}},
        observation_context=None,
        ordered_route_targets=None,
        requested_question_ids=("Q1",),
        needs_new_dispatch=False,
        recovery_only=True,
        recovery_work_item_ids=("W1",),
        remaining_work_item_ids=(),
    )
    evidence = OriginalExecutionEvidence(
        shared_document=None,
        recovery_store=None,
        approved_session=None,
        approved_snapshot=owner_snapshot,
        approved_runtime=None,
        readonly_recovery=True,
    )
    selected_qs = list(qs)
    select_original_questions(evidence, selected_qs)
    assert [q.question_id for q in selected_qs] == ["Q1"]

    runtime_proj = OwnerRefreshRuntimeProjection(
        kind="approved",
        request_protocol="iqs.refresh_request/1.5.0",
        recovery_only=True,
        information_cutoff="2026-12-01",
        observation_context_sha256=None,
        plan_bindings={"provider": "double-provider", "model": "double-model"},
        entries={"Q1": {"kind": "work", "work_item_id": "W1"}},
        decisions={"Q1": "resume_existing_work"},
        module_locks={},
        ordered_route_targets=None,
        legacy_route_target={
            "route_id": "route-1",
            "provider_config_ref": "double-acc",
            "model": "double-model",
            "provider": "double-provider",
        },
        requested_question_ids=("Q1",),
        recovery_work_item_ids=("W1",),
        remaining_work_item_ids=(),
    )
    session_double = protocol_double(
        runtime_projection=lambda: runtime_proj,
        snapshot=lambda: owner_snapshot,
        existing_work=lambda qid: {"generation": 1},
        dispatch_scope_report=lambda batch: {"original_question_count": batch.total_questions},
        build_refresh_result=lambda batch, ctx: {
            "protocol": "b01c-recovery/1.0.0",
            "answers": {r.question.question_id: r.answer.score for r in batch.results},
        },
    )
    ledger_double = protocol_double(
        list_attempts=lambda wid: [
            {
                "attempt_id": "ATT_1",
                "route_id": "route-1",
                "provider": "double-acc",
                "model_requested": "double-model",
                "phase": "response_available",
            }
        ],
        get_attempt_response=lambda aid: {"receipt": {"provider": "double-provider"}},
        get_attempt_transmission=lambda aid: {"send_intent_at": 1700000000.0},
        get_subject_dispatch_receipt=lambda aid: None,
    )
    recovered_clients = []
    scan_invocations = []

    def recovery_client_factory(*, model, provider_name):
        client = SimpleNamespace(model=model, provider_name=provider_name, api_key="", base_url="")
        recovered_clients.append(client)
        return client

    def run_scan(lifecycle, pairs, **kwargs):
        scan_invocations.append((len(pairs), kwargs.get("recovery_only")))

    saved_checkpoint = {
        "work_item_id": "W1",
        "attempt_id": "ATT_1",
        "payload": {
            "answer": {"status": "scored", "score": 8, "description": "Recovered paid answer"},
            "provenance": {"actual_model": "double-model"},
        },
    }
    recovery_lifecycle = protocol_double(
        reference_question=lambda q: None,
        hydrate_question=lambda q: saved_checkpoint if q.question_id == "Q1" else None,
    )
    recovered_out = tmp_dir / "recovered.json"
    rc = recover_original_shared_company_answers(
        session_double,
        {"shared": True},
        selected_qs,
        ledger=ledger_double,
        result_proof=protocol_double(project_checkpoint_search=lambda *a, **kw: {}),
        lifecycle_factory=lambda **kw: recovery_lifecycle,
        identity={"entity_id": "ENT_B01C"},
        company="B01 Co",
        entity_id="ENT_B01C",
        output=str(recovered_out),
        recovery_client_factory=recovery_client_factory,
        run_ordered_company_scan=run_scan,
        project_runtime=lambda s: s.runtime_projection(),
    )
    assert rc == 0
    assert len(recovered_clients) == 1
    assert recovered_clients[0].provider_name == "double-provider"
    assert scan_invocations == [(1, True)]
    assert json.loads(recovered_out.read_text(encoding="utf-8"))["answers"] == {"Q1": 8}
    assert json.loads(recovered_out.with_suffix(".json.scope.json").read_text(encoding="utf-8"))[
        "status"
    ] == "completed"

    # 6. basic_runner
    basic_cfg = tmp_dir / "basic_questions.txt"
    basic_cfg.write_text("Basic mode isolation question?\\n", encoding="utf-8")
    basic_out = tmp_dir / "basic_out.json"
    basic_rc = BasicRunner(verbose=False).run(str(basic_cfg), str(basic_out))
    assert basic_rc == 0
    assert basic_out.is_file()

loaded_blocked = [
    name
    for name in sys.modules
    if any(name == prefix or name.startswith(prefix + ".") for prefix in BLOCKED)
]
assert not loaded_blocked, f"blocked modules loaded: {loaded_blocked}"
print(
    json.dumps(
        {
            "status": "b01c-ok",
            "pack_defaults": controlled.generation,
            "route_id": coords.route_id,
            "recovered_answers": json.loads(recovered_out.read_text(encoding="utf-8"))["answers"],
            "basic_rc": basic_rc,
        }
    )
)
"""


def test_b01c_runner_orchestration_modules_execute_under_strict_import_fence(tmp_path):
    proc = _run_fresh_subprocess(_B01C_RUNNERS_PROGRAM, tmp_path)
    assert proc.returncode == 0, proc.stderr
    payload = json.loads(proc.stdout.strip().splitlines()[-1])
    assert payload == {
        "status": "b01c-ok",
        "pack_defaults": {"thinking_enabled": True, "max_output_tokens": 8192},
        "route_id": "route-1",
        "recovered_answers": {"Q1": 8},
        "basic_rc": 0,
    }


# ---------------------------------------------------------------------------
# B-02a: QAEngine + QuestionExecutionPort + SearchProvider + DispatchContext
# ---------------------------------------------------------------------------


def test_b02a_qa_engine_single_claim_refusal_failure_and_pack_stop():
    events: list[tuple[str, Any]] = []
    dispatched_contexts: list[DispatchContext] = []

    def search_question(question: Question, *, dispatch_context: DispatchContext | None = None):
        assert dispatch_context is not None
        dispatched_contexts.append(dispatch_context)
        if question.question_id == "Q_FAIL":
            raise UncertainTransportOutcome(
                "ATT_UNCERTAIN",
                {"attempt_id": "ATT_UNCERTAIN", "provider": "double", "http_status_code": None},
            )
        return [
            SearchResult(
                title=f"Title {question.question_id}",
                snippet=f"Snippet {question.question_id}",
                source="double",
                score=8,
                status="scored",
                metadata={"question_id": question.question_id, "search_status": "executed"},
            )
        ]

    provider = protocol_double(
        search=lambda query: [],
        search_question=search_question,
        get_provider_name=lambda: "double-single",
    )

    @contextmanager
    def dispatch_cm(handle: dict[str, Any], base_dispatch: DispatchContext | None = None):
        yield DispatchContext(
            prompt=PromptPolicyContext(
                complete_standard_transport=(
                    base_dispatch.prompt.complete_standard_transport
                    if base_dispatch is not None
                    else False
                )
            ),
            route=RouteBinding(
                route_id=f"route-{handle['question_id']}",
                provider="double",
                model_requested="double-model",
            ),
        )

    def before_question(question: Question) -> dict[str, Any]:
        if question.question_id == "Q_REFUSED":
            return {"claimed": False, "question_id": question.question_id, "reason": "lease_held"}
        return {"claimed": True, "question_id": question.question_id}

    lifecycle = protocol_double(
        reference_question=lambda q: None,
        hydrate_question=lambda q: None,
        before_question=before_question,
        dispatch_context=dispatch_cm,
        after_question=lambda h, r: events.append(("succeeded", h["question_id"])),
        after_question_failed=lambda h, err: events.append(
            (
                "failed",
                h["question_id"],
                type(err).__name__,
                type(err.__cause__).__name__ if err.__cause__ is not None else None,
            )
        ),
    )

    engine = QAEngine(search_provider=provider, work_item_lifecycle=lifecycle)
    base_ctx = DispatchContext(prompt=PromptPolicyContext(complete_standard_transport=True))
    batch = engine.process_questions(
        [
            Question("Question 1?", question_id="Q_OK"),
            Question("Question 2?", question_id="Q_REFUSED"),
            Question("Question 3?", question_id="Q_FAIL"),
        ],
        dispatch_context=base_ctx,
    )

    assert batch.processed_count == 3
    # Q_OK succeeded and received explicit DispatchContext
    assert batch.results[0].answer.score == 8
    assert dispatched_contexts[0].route is not None
    assert dispatched_contexts[0].route.route_id == "route-Q_OK"
    assert dispatched_contexts[0].prompt.complete_standard_transport is True
    # Q_REFUSED made 0 search calls and preserved work_claim_refused=True
    assert len(dispatched_contexts) == 2
    assert batch.results[1].metadata["work_claim_refused"] is True
    assert batch.results[1].answer.status == "error"
    # Q_FAIL invoked after_question_failed and attached uncertain transport metadata
    assert batch.results[2].answer.status == "error"
    assert batch.results[2].answer.metadata["failure_type"] == "outcome_uncertain"
    assert batch.results[2].answer.metadata["execution"]["attempt_id"] == "ATT_UNCERTAIN"
    assert (
        batch.results[2].answer.metadata["execution"]["dispatch_outcome"]["uncertain_attempt_id"]
        == "ATT_UNCERTAIN"
    )
    assert ("succeeded", "Q_OK") in events
    assert ("failed", "Q_FAIL", "ProcessingError", "UncertainTransportOutcome") in events


def test_b02a_qa_engine_question_pack_ready_ordering_and_unresolved_stop():
    call_order: list[tuple[str, Any]] = []
    pack_dispatches: list[tuple[tuple[str, ...], DispatchContext | None]] = []

    def search_question_pack(
        questions: list[Question],
        *,
        thinking_enabled: bool = True,
        max_output_tokens: int = 8192,
        dispatch_context: DispatchContext | None = None,
    ) -> QuestionPackSearchResult:
        ids = tuple(q.question_id or "" for q in questions)
        pack_dispatches.append((ids, dispatch_context))
        # First pack returns P1 ok and P2 missing -> unresolved stops second pack!
        return QuestionPackSearchResult(
            results=(
                SearchResult(
                    title="P1",
                    snippet="P1 answer",
                    source="double-pack",
                    score=9,
                    status="scored",
                    metadata={"question_id": "P1", "search_status": "executed"},
                ),
            ),
            missing_question_ids=("P2",),
            invalid_question_ids=(),
            execution_metadata={
                "question_pack": {
                    "status": "partial",
                    "automatic_retry_allowed": False,
                }
            },
        )

    provider = protocol_double(
        search=lambda query: [],
        search_question_pack=search_question_pack,
        get_provider_name=lambda: "double-pack",
    )
    provider.require_search = True

    @contextmanager
    def dispatch_pack_cm(
        handles: list[dict[str, Any]], base_dispatch: DispatchContext | None = None
    ):
        call_order.append(("pack_ctx", tuple(h["question_id"] for h in handles)))
        yield DispatchContext(
            prompt=PromptPolicyContext(
                complete_standard_transport=(
                    base_dispatch.prompt.complete_standard_transport
                    if base_dispatch is not None
                    else False
                )
            ),
            route=RouteBinding(
                route_id="pack-route",
                provider="double",
                model_requested="double-model",
            ),
        )

    lifecycle = protocol_double(
        reference_question=lambda q: None,
        hydrate_question=lambda q: None,
        assert_question_pack_ready=lambda qs: call_order.append(
            ("ready", tuple(q.question_id for q in qs))
        ),
        question_pack_group_key=lambda q: ("entity", "ENT_PACK", "general"),
        before_question=lambda q: (
            call_order.append(("before", q.question_id))
            or {"claimed": True, "question_id": q.question_id}
        ),
        dispatch_question_pack_context=dispatch_pack_cm,
        after_question=lambda h, r: call_order.append(("succeeded", h["question_id"])),
        after_question_failed=lambda h, err: call_order.append(
            ("failed", h["question_id"], str(err))
        ),
    )

    engine = QAEngine(search_provider=provider, work_item_lifecycle=lifecycle)
    qs = [
        Question("P1?", question_id="P1"),
        Question("P2?", question_id="P2"),
        Question("P3?", question_id="P3"),
        Question("P4?", question_id="P4"),
    ]
    batch = engine.process_questions(
        qs,
        question_pack_size=2,
        dispatch_context=DispatchContext(
            prompt=PromptPolicyContext(complete_standard_transport=True)
        ),
    )

    # assert_question_pack_ready MUST run before any before_question claim
    assert call_order[0] == ("ready", ("P1", "P2", "P3", "P4"))
    assert call_order[1] == ("before", "P1")
    # Only the first pack (P1, P2) was dispatched; second pack (P3, P4) was halted!
    assert len(pack_dispatches) == 1
    assert pack_dispatches[0][0] == ("P1", "P2")
    assert pack_dispatches[0][1] is not None
    assert pack_dispatches[0][1].route is not None
    assert pack_dispatches[0][1].route.route_id == "pack-route"
    assert batch.results[0].answer.score == 9
    assert batch.results[1].answer.status == "error"
    assert batch.results[2].answer.status == "error"
    assert batch.results[3].answer.status == "error"
    assert batch.results[2].metadata.get("question_pack_not_dispatched") is True
    assert batch.results[3].metadata.get("question_pack_not_dispatched") is True
    assert batch.results[2].metadata.get("automatic_retry_allowed") is False
    assert batch.results[3].metadata.get("automatic_retry_allowed") is False
    assert ("succeeded", "P1") in call_order
    assert ("failed", "P2", "missing_question") in call_order


# ---------------------------------------------------------------------------
# B-02b: execute_company_model_dispatch + BudgetPort + DispatchContext
# ---------------------------------------------------------------------------


def test_b02b_execute_company_model_dispatch_budget_port_success_and_failure():
    budget_calls: list[tuple[str, dict[str, Any]]] = []
    engine_calls: list[tuple[list[Any], DispatchContext]] = []

    def ok_configure(policy: dict[str, Any], *, update_existing: bool = True) -> dict[str, Any]:
        budget_calls.append(
            ("configure", {"policy_id": policy["policy_id"], "update": update_existing})
        )
        return {"policy_id": policy["policy_id"]}

    budget_double = protocol_double(configure_quick_scan_budget=ok_configure)

    def process_questions(questions: list[Any], **options: Any) -> QABatchResult:
        ctx = options["dispatch_context"]
        engine_calls.append((questions, ctx))
        batch = QABatchResult(total_questions=len(questions))
        for q in questions:
            batch.add_result(QAResult(q, Answer("ok", score=8, status="scored")))
        return batch

    engine_double = protocol_double(process_questions=process_questions)
    policy = {"configured": True, "policy_id": "pol-b02b", "routes": []}

    execution = CompanyModelExecution(
        engine=engine_double,
        questions=[Question("Q1?", question_id="Q1")],
        processing_options={},
        execution_routes=[],
        route_providers=[],
        cost_resolver=None,
        thinking_enabled=None,
        max_output_tokens=None,
        recovery_only=False,
        approved_session=None,
        work_lifecycle=None,
        quick_scan_policy=policy,
        shared_document=None,
        budget_store=budget_double,
        shared_budget_policy=None,
        complete_transport=True,
    )
    batch = execute_company_model_dispatch(
        execution, configure_budget_binding=configure_budget_binding
    )
    assert batch.processed_count == 1
    assert budget_calls == [("configure", {"policy_id": "pol-b02b", "update": False})]
    assert len(engine_calls) == 1
    passed_ctx = engine_calls[0][1]
    assert passed_ctx.prompt.complete_standard_transport is True
    assert passed_ctx.budget is not None
    assert passed_ctx.budget.store is budget_double

    # Failure to configure budget raises QuickScanBudgetDeferredError with 0 engine calls
    engine_calls.clear()

    def failing_configure(
        policy: dict[str, Any], *, update_existing: bool = True
    ) -> dict[str, Any]:
        raise RuntimeError("synthetic budget store unavailable")

    failing_budget = protocol_double(configure_quick_scan_budget=failing_configure)
    failing_exec = CompanyModelExecution(
        engine=engine_double,
        questions=[Question("Q1?", question_id="Q1")],
        processing_options={},
        execution_routes=[],
        route_providers=[],
        cost_resolver=None,
        thinking_enabled=None,
        max_output_tokens=None,
        recovery_only=False,
        approved_session=None,
        work_lifecycle=None,
        quick_scan_policy=policy,
        shared_document=None,
        budget_store=failing_budget,
        shared_budget_policy=None,
        complete_transport=True,
    )
    with pytest.raises(QuickScanBudgetDeferredError, match="budget_policy_unavailable"):
        execute_company_model_dispatch(
            failing_exec, configure_budget_binding=configure_budget_binding
        )
    assert engine_calls == []


# ---------------------------------------------------------------------------
# B-02c: begin_quick_scan_send + WorkAttemptStorePort + BudgetPort
# ---------------------------------------------------------------------------


def test_b02c_begin_quick_scan_send_lifecycle_single_use_and_conflict(tmp_path):
    lease = Lease("tok-b02c", 1)
    events: list[tuple[str, dict[str, Any]]] = []
    seq = [0]

    def prepare_attempt(
        wid: str,
        active_lease: Lease,
        *,
        route_id: str,
        provider: str,
        model_requested: str,
        request_cache_key: str,
        prompt_sha256: str,
        allow_format_repair: bool = False,
        model_resolution: Any = None,
        research_session_id: Any = None,
        research_intent_sha256: Any = None,
    ) -> dict[str, Any]:
        seq[0] += 1
        attempt_id = f"ATT_{seq[0]}"
        events.append(("prepare", {"attempt_id": attempt_id, "route_id": route_id}))
        return {"attempt_id": attempt_id, "work_item_id": wid, "phase": "prepared"}

    def mark_send_intent(
        wid: str,
        active_lease: Lease,
        attempt_id: str,
        *,
        budget_policy: Any = None,
        budget_route: Any = None,
        company_request_scope: Any = None,
        owner_refresh: Any = None,
    ) -> SendPermit:
        events.append(
            (
                "mark_send_intent",
                {
                    "attempt_id": attempt_id,
                    "has_budget_policy": budget_policy is not None,
                    "owner_refresh_present": owner_refresh is not None,
                },
            )
        )
        return SendPermit(
            attempt_id=attempt_id,
            committed_at=1_800_000_000.0,
            lease_epoch=active_lease.lease_epoch,
        )

    def record_attempt_outcome(
        wid: str,
        active_lease: Lease,
        attempt_id: str,
        *,
        outcome: str,
        http_status_code: int | None = None,
        receipt_sha256: str | None = None,
        failure_category: str | None = None,
        provider_error_code: str | None = None,
        request_id: str | None = None,
        actual_cost: object = None,
        cost_source_ref: str | None = None,
        execution_receipt: dict[str, Any] | None = None,
    ) -> None:
        events.append(
            (
                "record_outcome",
                {
                    "attempt_id": attempt_id,
                    "outcome": outcome,
                    "http_status_code": http_status_code,
                },
            )
        )

    work_store = protocol_double(
        get_item=lambda wid: {"work_item_id": wid, "entity_id": "ENT_B02C", "question_id": "Q1"},
        get_observation_context=lambda wid: None,
        list_attempts=lambda wid: [],
        prepare_attempt=prepare_attempt,
        mark_send_intent=mark_send_intent,
        record_attempt_outcome=record_attempt_outcome,
        note_late_receipt=lambda *a, **kw: None,
        release_unsent_group=lambda members: events.append(("release_unsent", {"n": len(members)})),
        get_subject_dispatch_receipt=lambda aid: None,
        persist_subject_dispatch_receipt=lambda *a, **kw: {},
        record_external_context_use_intent=lambda *a, **kw: {},
        get_external_context_use=lambda aid: None,
        save_received_research=lambda *a, **kw: None,
        now=lambda: 1_800_000_000.0,
    )
    work_store.path = tmp_path / "memory_only.sqlite"

    budget_store = protocol_double(
        configure_quick_scan_budget=lambda pol, *, update_existing=True: {
            "policy_id": pol["policy_id"]
        },
        reserve_budget_attempt=lambda *a, **kw: {},
        record_budget_outcome=lambda *a, **kw: {},
        original_refusal_cost_pending=lambda *a, **kw: False,
        count_route_in_flight_budget_attempts=lambda *a, **kw: 0,
        consume_external_search=lambda *a, **kw: None,
        consume_mcp_stage=lambda *a, **kw: None,
        save_received_research=lambda *a, **kw: None,
    )
    budget_store.path = work_store.path

    budget_binding = configure_budget_binding(
        budget_store,
        {"policy_id": "pol-b02c", "configured": True, "routes": []},
    )
    dispatch = DispatchContext(
        work=WorkBinding(store=work_store, work_item_id="W_B02C", lease=lease),
        route=RouteBinding(
            route_id="route-1",
            provider="double-acc",
            model_requested="double-model",
            quota_group="grp",
        ),
        budget=budget_binding,
    )
    attempt = begin_quick_scan_send(
        "Prompt body",
        "System body",
        model_requested="double-model",
        provider_actual="double",
        execution_attempt_id="exec-b02c",
        request_payload_sha256="a" * 64,
        dispatch_context=dispatch,
    )
    assert attempt is not None
    attempt.consume_for_post()
    # Second consume_for_post MUST fail immediately
    with pytest.raises(QuickScanWorkPersistenceError, match="send permit already consumed"):
        attempt.consume_for_post()

    attempt.record_response(
        http_status_code=200,
        request_id="req-1",
        receipt={"provider": "double", "actual_model": "double-model", "http_status_code": 200},
    )
    assert [name for name, _ in events] == ["prepare", "mark_send_intent", "record_outcome"]
    assert events[1][1]["has_budget_policy"] is True
    assert events[2][1]["outcome"] == "response_available"

    # Structural conflict: DispatchContext(work=..., question_pack=...) fails in __post_init__
    events.clear()
    pack_store = protocol_double(
        get_question_pack=lambda *a, **kw: None,
        prepare_question_pack=lambda *a, **kw: {},
    )
    with pytest.raises(
        QuickScanWorkPersistenceError, match="conflicting single or external authority"
    ):
        DispatchContext(
            work=WorkBinding(store=work_store, work_item_id="W_B02C", lease=lease),
            question_pack=QuestionPackBinding(
                store=pack_store,
                members=(("W_B02C", lease), ("W_B02C_2", Lease("tok-b02c-2", 1))),
            ),
        )
    assert events == []


# ---------------------------------------------------------------------------
# B-02d: OrderedSearchProviderCascade + BudgetPort + DispatchContext.with_route
# ---------------------------------------------------------------------------


def test_b02d_cascade_failover_with_immutable_route_and_cost_pending_stop():
    in_flight_counts: list[tuple[str, str]] = []
    refusal_checks: list[tuple[str, str, str | None]] = []
    route1_dispatches: list[DispatchContext] = []
    route2_dispatches: list[DispatchContext] = []

    cost_pending_flag = [False]

    def count_in_flight(policy_id: str, route_id: str) -> int:
        in_flight_counts.append((policy_id, route_id))
        return 0

    def refusal_cost_pending(
        policy_id: str, receipt_sha256: str, budget_only_id: str | None
    ) -> bool:
        refusal_checks.append((policy_id, receipt_sha256, budget_only_id))
        return cost_pending_flag[0]

    budget_double = protocol_double(
        configure_quick_scan_budget=lambda pol, *, update_existing=True: pol,
        count_route_in_flight_budget_attempts=count_in_flight,
        original_refusal_cost_pending=refusal_cost_pending,
    )

    def r1_search_question(
        question: Question, *, dispatch_context: DispatchContext | None = None
    ) -> list[SearchResult]:
        assert dispatch_context is not None
        route1_dispatches.append(dispatch_context)
        return [
            SearchResult(
                title="Rate limited on route 1",
                snippet="429",
                source="error",
                status="error",
                metadata={
                    "failure_type": "rate_limited",
                    "search_status": "unavailable",
                    "attempts": [
                        {
                            "attempt_id": "exec-r1",
                            "request_payload_sha256": "a" * 64,
                            "provider": "openai",
                            "http_status_code": 429,
                        }
                    ],
                },
            )
        ]

    def r2_search_question(
        question: Question, *, dispatch_context: DispatchContext | None = None
    ) -> list[SearchResult]:
        assert dispatch_context is not None
        route2_dispatches.append(dispatch_context)
        return [
            SearchResult(
                title="Route 2 answered",
                snippet="Evidence from route 2",
                source="double-r2",
                score=8,
                status="scored",
                metadata={"search_status": "executed"},
            )
        ]

    p1 = protocol_double(
        search=lambda q: [],
        search_question=r1_search_question,
        get_provider_name=lambda: "acc-1",
    )
    p2 = protocol_double(
        search=lambda q: [],
        search_question=r2_search_question,
        get_provider_name=lambda: "acc-2",
    )
    routes = [
        {
            "id": "route-1",
            "provider_config_ref": "acc-1",
            "model": "model-1",
            "quota_group": "grp-1",
            "eligible": True,
            "max_in_flight": 1,
        },
        {
            "id": "route-2",
            "provider_config_ref": "acc-2",
            "model": "model-2",
            "quota_group": "grp-2",
            "eligible": True,
            "max_in_flight": 1,
        },
    ]
    policy = {"policy_id": "pol-b02d", "configured": True, "routes": routes}
    caller_route = RouteBinding(
        route_id="caller-initial",
        provider="caller-acc",
        model_requested="caller-model",
    )
    caller_dispatch = DispatchContext(
        route=caller_route,
        budget=BudgetBinding(store=budget_double, policy=policy),
    )

    # Case 1: refusal cost settled -> fails over to Route 2 with immutable dispatch.with_route
    cascade = OrderedSearchProviderCascade(
        providers=[p1, p2],
        routes=routes,
        policy_version="1.0.0",
        max_attempts_per_dispatch_round=2,
        require_search=False,
    )
    results = cascade.search_question(
        Question("Cascade Q1?", question_id="Q1"), dispatch_context=caller_dispatch
    )
    assert results[0].score == 8
    assert in_flight_counts == [("pol-b02d", "route-1")]
    assert len(route1_dispatches) == 1 and route1_dispatches[0].route.route_id == "route-1"
    assert len(route2_dispatches) == 1 and route2_dispatches[0].route.route_id == "route-2"
    # Caller's original DispatchContext remains completely unmodified
    assert caller_dispatch.route == caller_route

    # Case 2: original_refusal_cost_pending == True -> halts failover immediately, 0 Route 2 calls
    route1_dispatches.clear()
    route2_dispatches.clear()
    refusal_checks.clear()
    cost_pending_flag[0] = True
    cascade_pending = OrderedSearchProviderCascade(
        providers=[p1, p2],
        routes=routes,
        policy_version="1.0.0",
        max_attempts_per_dispatch_round=2,
        require_search=False,
    )
    stopped = cascade_pending.search_question(
        Question("Cascade Q2?", question_id="Q2"), dispatch_context=caller_dispatch
    )
    assert route2_dispatches == []
    assert len(refusal_checks) == 1
    trace = stopped[0].metadata["execution"]["route_trace"]
    assert any(
        entry.get("decision") == "budget_deferred"
        and entry.get("budget_reason") == "original_request_cost_pending"
        for entry in trace
    )

    # Case 3: preferred route busy (count_in_flight >= max_in_flight) defers without failover
    busy_budget = protocol_double(
        configure_quick_scan_budget=lambda pol, *, update_existing=True: pol,
        count_route_in_flight_budget_attempts=lambda policy_id, route_id: 1,
        original_refusal_cost_pending=lambda *a, **kw: False,
    )
    busy_cascade = OrderedSearchProviderCascade(
        providers=[p1, p2],
        routes=routes,
        policy_version="1.0.0",
        max_attempts_per_dispatch_round=2,
        require_search=False,
    )
    busy_cascade.PREFERRED_CAPACITY_WAIT_SECONDS = 0.0
    route1_dispatches.clear()
    route2_dispatches.clear()
    deferred = busy_cascade.search_question(
        Question("Cascade Q3?", question_id="Q3"),
        dispatch_context=DispatchContext(
            route=caller_route,
            budget=BudgetBinding(store=busy_budget, policy=policy),
        ),
    )
    assert route1_dispatches == []
    assert route2_dispatches == []
    assert deferred[0].metadata["failure_type"] == "budget_deferred"
    assert (
        deferred[0].metadata["execution"]["route_trace"][0]["budget_reason"]
        == "dispatch_route_capacity_full"
    )
