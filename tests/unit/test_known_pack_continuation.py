"""Known-member continuation: actual engine/SDK/SQLite, synthetic isolated data."""

import copy
import json
import logging
import time
from unittest.mock import Mock

import pytest

from src.core.models import Answer, Question
from src.core.qa_engine import QAEngine
from src.interfaces.dispatch_context import DispatchContext, PromptPolicyContext
from src.providers.llm_provider import LLMProvider, QuestionPackSearchResult
from src.runners.llm_runner import QuickScanWorkLifecycle
from src.utils import quick_scan_work_transport as transport
from src.utils.quick_scan_owner_refresh import OwnerRefreshSession, routing_fingerprints
from src.utils.quick_scan_work_store import QuickScanWorkStore
from tests.unit.test_c06_question_pack_objects import body
from tests.unit.test_qa_question_pack import engine, q, result
from tests.unit.test_quick_scan_question_pack_transport import (
    MANIFEST,
    QIDS,
    _owner_receipt,
    _policy,
    _v2_context,
)


@pytest.fixture(autouse=True)
def isolated_application_logs(tmp_path, monkeypatch):
    """Keep file handlers inside each case's disposable directory."""
    from src.utils import logger as logger_module

    log_dir = tmp_path / "logs"
    log_dir.mkdir()
    monkeypatch.setattr(logger_module, "LOG_DIR", log_dir)
    loggers = {
        value.name: value
        for value in logging.Logger.manager.loggerDict.values()
        if isinstance(value, logging.Logger) and value.name.startswith("src.")
    }
    previous_handlers = {name: list(logger.handlers) for name, logger in loggers.items()}
    for logger in loggers.values():
        logger.handlers.clear()
    for name in sorted(loggers):
        logger_module.get_logger(name)
    try:
        yield
    finally:
        active_loggers = {
            value.name: value
            for value in logging.Logger.manager.loggerDict.values()
            if isinstance(value, logging.Logger) and value.name.startswith("src.")
        }
        for name, logger in active_loggers.items():
            for handler in list(logger.handlers):
                handler.close()
            logger.handlers.clear()
            logger.handlers.extend(previous_handlers.get(name, []))


def test_optin_assertion_runs_after_finalizers_and_continues_only_future_pack():
    e, p, lc = engine()
    original = p.search_question_pack

    def send(questions, **options):
        p.reply = (
            QuestionPackSearchResult(
                (result(questions[0]),),
                (),
                (questions[1].question_id,),
                {"question_pack": {"status": "partial"}},
            )
            if len(questions) == 2
            else None
        )
        return original(questions, **options)

    p.search_question_pack = send
    calls = []

    def prove(handles, failures):
        assert lc.failed == [("CORE_02", "invalid_question")]
        assert [x[0] for x in lc.saved] == ["CORE_01"]
        calls.append(failures)
        return True

    lc.assert_question_pack_terminal = prove
    batch = e.process_questions([q(1), q(2), q(3)], question_pack_size=2)
    assert len(p.calls) == 2
    assert calls == [{"CORE_02": "invalid_question"}]
    assert [x.answer.status for x in batch.results] == ["scored", "error", "scored"]
    assert batch.results[1].answer.score is None


def fixture(tmp_path, monkeypatch, mode):
    return fixture_with_owner(tmp_path, monkeypatch, mode)[:-1]


def fixture_with_owner(tmp_path, monkeypatch, mode):
    from src.providers import llm_client

    monkeypatch.chdir(tmp_path)
    store = QuickScanWorkStore(tmp_path / "work.sqlite")
    context = _v2_context()
    questions = [
        Question(
            text=next(x for x in MANIFEST["questions"] if x["id"] == qid)["prompt"], question_id=qid
        )
        for qid in QIDS
    ]
    identity = dict(
        entity_id="ENT_CONTEXT_FIXTURE",
        identity_revision=1,
        source_binding_version=1,
        identity_state="verified",
        source_binding_ref="BND_SYNTHETIC",
        source_binding_refs=["BND_SYNTHETIC"],
        identity_snapshot_sha256=context["identity_snapshot_sha256"],
    )
    scopes = {qid: {"scope": "entity", "scope_id": identity["entity_id"]} for qid in QIDS}
    owner = OwnerRefreshSession(
        Mock(assert_current=Mock()),
        {},
        dict(
            fields=[
                dict(
                    field_id=qid,
                    decision="dispatch_new_work",
                    generation=1,
                    request_identity_key="synthetic-" + qid,
                )
                for qid in QIDS
            ],
            subject_key="synthetic-subject",
            perimeter_sha256="d" * 64,
            decision_id="route_" + "a" * 64,
            anchor_version=1,
            manifest_raw_sha256=context["manifest_file_sha256"],
            provider="mimo",
            model="mimo-v2.6-flash",
            information_cutoff="2026-09-22",
        ),
        scopes,
        {},
        identity,
        store,
        observation_context=context,
    )
    monkeypatch.setattr(
        owner, "register_subject_dispatch", lambda request: _owner_receipt(request, time.time())
    )
    policy = _policy()
    policy["routes"][0]["provider_config_ref"] = "mimo"
    if mode == "other_inflight":
        policy["dispatch"]["max_in_flight_total"] = 3
        policy["quota_groups"][0]["max_in_flight"] = 3
        policy["routes"][0]["max_in_flight"] = 3
        store.reserve_budget_attempt(
            policy,
            budget_attempt_id="unrelated-company-physical",
            route_id="pack-route",
            provider="mimo",
            model_requested="mimo-v2.6-flash",
            quota_group="pack-quota",
        )
    lc = QuickScanWorkLifecycle(
        store,
        entity_id=identity["entity_id"],
        run_id="RUN_CONTINUE",
        scan_id="SCAN_CONTINUE",
        identity=identity,
        transport_managed=True,
        owner_refresh_session=owner,
        observation_context=context,
        scope_by_question=scopes,
        routing_fingerprint_by_question=routing_fingerprints(owner),
        route_id="pack-route",
        provider_name="mimo",
        model_requested="mimo-v2.6-flash",
        budget_policy=policy,
        budget_route=policy["routes"][0],
        c06_authority={"schema_version": "2.0.0"},
    )
    # Actual pre-registered pending future work, claimed only by original before_question.
    import hashlib

    future = questions[-1]
    future_item = store.create_or_attach(
        **identity,
        question_id=future.question_id,
        generation=1,
        scope="entity",
        scope_id=identity["entity_id"],
        question_fingerprint=hashlib.sha256(future.text.strip().encode()).hexdigest(),
        routing_fingerprint=routing_fingerprints(owner)[future.question_id],
        run_id="RUN_CONTINUE",
        scan_id="SCAN_CONTINUE",
        owner_refresh_binding=owner.binding(future.question_id),
    )
    assert future_item["status"] == "pending"
    config = tmp_path / "apis.json"
    config.write_text(
        json.dumps(
            {
                "default_provider": "mimo",
                "providers": {
                    "mimo": {
                        "enabled": True,
                        "api_key": "",
                        "model": "mimo-v2.6-flash",
                        "base_url": "https://api.xiaomimimo.com/v1",
                        "format_repair_budget": 0,
                    }
                },
            }
        ),
        encoding="utf-8",
    )
    provider = LLMProvider(
        api_key="synthetic-only",
        provider_name="mimo",
        config_file=str(config),
        require_search=True,
        company_name="Synthetic Co",
        entity_id=identity["entity_id"],
    )
    session = Mock()

    def post(*args, **kwargs):
        first = session.post.call_count == 1
        if mode == "unknown" and first:
            from requests.exceptions import ReadTimeout

            raise ReadTimeout("synthetic unknown outcome")
        selected = (
            QIDS[:1] if first and mode == "parsed_missing" else (QIDS[:2] if first else QIDS[2:])
        )
        answers = []
        for qid in selected:
            supplied = body(qid, scored=True)
            if first and (
                (qid == QIDS[1] and mode not in {"answer_generator", "whole_rejected"})
                or mode == "all_invalid"
            ):
                supplied.pop("missing_fields" if mode == "missing_fields" else "coverage")
            answers.append(
                dict(
                    entity_id=identity["entity_id"],
                    company_name="Synthetic Co",
                    question_id=qid,
                    status="scored",
                    score=7,
                    description=supplied,
                    information_as_of="2026-09-22",
                )
            )
        response = Mock(
            status_code=200,
            headers={"x-request-id": "synthetic-request-" + str(session.post.call_count)},
        )
        response.json.return_value = {
            "id": "synthetic-response-" + str(session.post.call_count),
            "model": "mimo-v2.6-flash",
            "object": "chat.completion",
            "usage": {
                "prompt_tokens": 200,
                "completion_tokens": 120,
                "web_search_usage": {"tool_usage": 1},
            },
            "choices": [
                {
                    "finish_reason": "stop",
                    "message": {
                        "role": "assistant",
                        "content": (
                            "not a JSON answer"
                            if mode == "whole_rejected"
                            else json.dumps({"answers": answers})
                        ),
                        "annotations": [
                            {"type": "url_citation", "url": "https://example.org/synthetic"}
                        ],
                    },
                }
            ],
        }
        return response

    session.post.side_effect = post
    monkeypatch.setattr(llm_client.http_client_manager, "get_sync_session", lambda: session)
    if mode == "finalizer_error":
        monkeypatch.setattr(
            lc,
            "after_question_failed",
            Mock(side_effect=RuntimeError("synthetic DB finalizer failure")),
        )
    if mode == "no_hook":
        monkeypatch.setattr(lc, "assert_question_pack_terminal", None, raising=False)
    if mode in {"proof_DB_error", "conflicting_receipt"}:
        from src.storage import terminal_evidence_queries

        original = terminal_evidence_queries.read_question_pack

        def read(connection, pack_id):
            row = connection.execute("SELECT 1 FROM work_item WHERE status='failed'").fetchone()
            if row and mode == "proof_DB_error":
                # Exercise a native read error on the actual terminal proof snapshot.
                connection.execute("SELECT 1 FROM injected_missing_proof_table")
            result = original(connection, pack_id)
            if row and mode == "conflicting_receipt":
                result = {**result, "receipt_sha256": "0" * 64}
            return result

        # Faults are local to terminal proof, after initial dispatch and persistence.
        monkeypatch.setattr(terminal_evidence_queries, "read_question_pack", read)
    return store, provider, lc, questions, session, policy, owner


@pytest.mark.parametrize(
    "mode",
    [
        "coverage",
        "missing_fields",
        "all_invalid",
        "other_inflight",
        "unknown",
        "finalizer_error",
        "no_hook",
        "proof_DB_error",
        "conflicting_receipt",
        "whole_rejected",
        "parsed_missing",
        "answer_generator",
    ],
)
def test_actual_sdk_sqlite_known_failure_continuation_and_failclosed(tmp_path, monkeypatch, mode):
    store, provider, lc, questions, session, policy = fixture(tmp_path, monkeypatch, mode)
    generator = None
    if mode == "answer_generator":
        from src.services.answer_generator import AnswerGenerator

        generator = AnswerGenerator()
        original = generator.generate_answer
        generator.generate_answer = lambda question, results: (
            Answer(text="Synthetic generator rejection", score=None, status="error")
            if question.question_id == QIDS[1]
            else original(question, results)
        )
    dispatch = DispatchContext(
        prompt=PromptPolicyContext(complete_standard_transport=True),
        budget=transport.configure_budget_binding(
            store,
            policy,
            cost_resolver=lambda _: {
                "actual_cost": 0.03,
                "pricing_ref": "fixture-price",
                "source_ref": "synthetic-rate",
            },
        ),
    )
    batch = QAEngine(
        provider, answer_generator=generator, progress_reporter=Mock(), work_item_lifecycle=lc
    ).process_questions(questions, question_pack_size=2, dispatch_context=dispatch)
    expected = (
        2
        if mode
        in {
            "coverage",
            "missing_fields",
            "all_invalid",
            "other_inflight",
            "parsed_missing",
            "answer_generator",
        }
        else 1
    )
    assert session.post.call_count == expected
    assert (
        len(batch.results) == 3
        and batch.results[1].answer.status == "error"
        and batch.results[1].answer.score is None
    )
    rows = store.find_work_items(entity_id="ENT_CONTEXT_FIXTURE", question_ids=QIDS)
    items = {qid: store.get_item(rows[qid][0]["work_item_id"]) for qid in QIDS}
    assert items[QIDS[2]]["status"] == ("result_ready" if expected == 2 else "pending"), {
        "question_metadata": batch.results[2].metadata,
        "question_status": batch.results[2].answer.status,
        "question_text": batch.results[2].answer.text,
        "failed_question_metadata": batch.results[1].metadata,
        "failed_work_status": items[QIDS[1]]["status"],
    }
    assert len(store.list_attempts(items[QIDS[2]]["work_item_id"])) == (1 if expected == 2 else 0)
    assert store.get_answer_checkpoint(items[QIDS[1]]["work_item_id"]) is None
    if mode != "unknown" and mode != "finalizer_error":
        assert items[QIDS[1]]["status"] == "failed"
    if mode not in {"unknown", "all_invalid", "whole_rejected"}:
        assert store.get_answer_checkpoint(items[QIDS[0]]["work_item_id"]) is not None
    budget = store.get_quick_scan_budget_status("pack-transport")
    assert budget["requests"] == expected + (1 if mode == "other_inflight" else 0)
    if expected == 2:
        assert (
            budget["spent_micros"] == 60000
            and budget["in_flight"] == (1 if mode == "other_inflight" else 0)
            and budget["unreconciled_attempts"] == 0
        )


def test_terminal_skip_optin_preserves_failed_result_without_failed_finalizer():
    e, p, lc = engine()
    lc.refused.add("CORE_01")
    lc.assert_question_skip_terminal = lambda question, handle: True
    batch = e.process_questions([q(1), q(2)], question_pack_size=2)
    assert len(p.calls) == 1 and p.calls[0][0] == ("CORE_02",)
    assert batch.results[0].answer.status == "error" and batch.results[0].answer.score is None
    assert not lc.failed


def test_terminal_skip_never_clears_a_fatal_prior_flush():
    e, p, lc = engine()
    lc.refused.add("CORE_02")
    p.error = RuntimeError("synthetic generic transport failure")
    proof = Mock(return_value=True)
    lc.assert_question_skip_terminal = proof
    batch = e.process_questions([q(1), q(2), q(3)], question_pack_size=2)
    assert len(p.calls) == 1 and batch.results[2].metadata["question_pack_not_dispatched"]
    proof.assert_not_called()


@pytest.mark.parametrize(
    "mode",
    [
        "direct",
        "owner_close",
        "unknown",
        "no_hook",
        "DB",
        "checkpoint",
        "new_generation",
        "foreign",
    ],
)
def test_resume_original_failed_work_skips_without_new_attempt_then_sends_pending(
    tmp_path, monkeypatch, mode
):
    setup = (
        "unknown" if mode == "unknown" else ("coverage" if mode == "checkpoint" else "all_invalid")
    )
    store, provider, lc, questions, session, policy, owner = fixture_with_owner(
        tmp_path, monkeypatch, setup
    )
    handles = {}
    before = lc.before_question

    def capture(question):
        value = before(question)
        if value.get("claimed"):
            handles[question.question_id] = value
        return value

    monkeypatch.setattr(lc, "before_question", capture)
    if mode == "owner_close":
        monkeypatch.setattr(lc, "after_question_failed", lambda *_: None)

    def execute(selected):
        dispatch = DispatchContext(
            prompt=PromptPolicyContext(complete_standard_transport=True),
            budget=transport.configure_budget_binding(
                store,
                policy,
                cost_resolver=lambda _: {
                    "actual_cost": 0.03,
                    "pricing_ref": "fixture-price",
                    "source_ref": "synthetic-rate",
                },
            ),
        )
        return QAEngine(
            provider, progress_reporter=Mock(), work_item_lifecycle=lc
        ).process_questions(selected, question_pack_size=2, dispatch_context=dispatch)

    execute(questions[:2])
    assert session.post.call_count == 1
    rows = store.find_work_items(entity_id="ENT_CONTEXT_FIXTURE", question_ids=QIDS)
    ids = {qid: rows[qid][0]["work_item_id"] for qid in QIDS}
    if mode == "owner_close":
        # Test-only injected store clock expires the original captured leases;
        # no real lease, database, service or wall clock is changed.
        from datetime import datetime, timezone

        from src.utils.quick_scan_known_outcome_journal import (
            OwnerWorkDecisionAuthority,
            OwnerWorkDecisionGrant,
        )
        from src.utils.quick_scan_result_outbox import canonical_sha256

        stamp = store.now() + 601
        monkeypatch.setattr(store, "clock", lambda: stamp)
        from src.providers import llm_client

        monkeypatch.setattr(
            llm_client,
            "utc_now",
            lambda: datetime.fromtimestamp(stamp, timezone.utc).isoformat().replace("+00:00", "Z"),
        )

        class SyntheticAuthority(OwnerWorkDecisionAuthority):
            def authorize(self, request):
                return OwnerWorkDecisionGrant(
                    owner_store_id="synthetic-owner",
                    principal_id="synthetic-principal",
                    confirmation_id="rc1_" + "a" * 64,
                    action_id="synthetic-action",
                    request_sha256=canonical_sha256(request),
                    confirmed_at=datetime.fromtimestamp(stamp - 1, timezone.utc).isoformat(),
                )

        for qid in QIDS[:2]:
            attempt = store.list_attempts(ids[qid])[-1]
            response = store.get_attempt_response(attempt["attempt_id"])
            store.resolve_known_response(
                ids[qid],
                attempt_id=attempt["attempt_id"],
                expected_lease=handles[qid]["lease"],
                receipt_sha256=response["receipt_sha256"],
                request_payload_sha256=response["receipt"]["request_payload_sha256"],
                reason="answer_validation_rejected",
                owner_authority=SyntheticAuthority(),
                idempotency_key="synthetic-close-" + qid,
                diagnostic={
                    "code": "standard_answer_invalid",
                    "artifact_ref": "synthetic-validation.json",
                    "artifact_sha256": "a" * 64,
                    "response_sha256": response["response_sha256"],
                },
            )
            assert store.get_item(ids[qid])["status"] == "failed"
    for qid in QIDS[:2]:
        owner.fields[qid]["decision"] = "resume_existing_work"
        owner.projection[qid] = {"work_item_id": ids[qid]}
    if mode == "no_hook":
        monkeypatch.setattr(lc, "assert_question_skip_terminal", None, raising=False)
    if mode == "DB":
        monkeypatch.setattr(
            store,
            "inspect_question_skip_terminal",
            Mock(side_effect=RuntimeError("synthetic DB read failure")),
        )
    if mode == "new_generation":
        lc._generation_by_question[QIDS[0]] = 2
    if mode == "foreign":
        monkeypatch.setattr(
            lc,
            "before_question",
            lambda _: {
                "claimed": False,
                "work_item_id": ids[QIDS[1]],
                "reason": "synthetic-refusal",
            },
        )
    originals = {qid: copy.deepcopy(store.list_attempts(ids[qid])) for qid in QIDS[:2]}
    prior_bytes = {qid: copy.deepcopy(store.get_item(ids[qid])) for qid in QIDS[:2]}
    batch = execute(questions)
    expected = 2 if mode in {"direct", "owner_close"} else 1
    assert session.post.call_count == expected
    assert batch.results[0].answer.status == "error" and batch.results[0].answer.score is None
    assert [store.list_attempts(ids[qid]) for qid in QIDS[:2]] == list(originals.values())
    assert [store.get_item(ids[qid]) for qid in QIDS[:2]] == list(prior_bytes.values())
    assert store.get_item(ids[QIDS[2]])["status"] == (
        "result_ready" if expected == 2 else "pending"
    ), [(row.answer.status, row.answer.text[:100], row.metadata) for row in batch.results]
    if expected == 2:
        assert all(row.metadata["original_terminal_work_skipped"] for row in batch.results[:2])
        assert store.get_quick_scan_budget_status("pack-transport")["requests"] == 2
