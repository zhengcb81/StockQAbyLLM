"""Synthetic owner/SQLite boundaries; all owner CLI and HTTP calls are replaced."""

import copy
import json
import sqlite3
from collections import Counter
from contextlib import contextmanager
from pathlib import Path
from types import SimpleNamespace
from unittest.mock import Mock

import pytest

from src.core.models import Question
from src.core.qa_engine import QAEngine
from src.interfaces.dispatch_context import DispatchContext, RouteBinding
from src.runners.llm_runner import QuickScanWorkLifecycle
from src.utils import quick_scan_work_transport as transport
from src.utils.quick_scan_owner_refresh import OwnerRefreshRejected, OwnerRefreshSession
from src.utils.quick_scan_refresh_consent import RefreshConsentClient
from src.utils.quick_scan_refresh_execution import ApprovedRefreshSession
from src.utils.quick_scan_result_outbox import canonical_sha256
from src.utils.quick_scan_work_store import (
    Lease,
    LeaseFencedError,
    QuickScanWorkStore,
    quick_scan_receipt_sha256,
)
from tests.unit.test_provided_answer_sources import _sealed_provided_input
from tests.unit.test_provided_answer_sources import provided as provided
from tests.unit.test_quick_scan_question_pack_transport import (
    MANIFEST,
    _begin,
    _owner_receipt,
    _policy,
    _response,
    _v2_context,
)


@pytest.fixture
def session(tmp_path):
    clock = [1800000000.0]
    store = QuickScanWorkStore(tmp_path / "isolated.sqlite", clock=lambda: clock[0])
    context = _v2_context()
    qids = ("IQS_01", "IQS_02", "IQS_04")
    questions = {
        qid: Question(
            text=context["questions"][qid]["subject_binding"]["question_contract"]["prompt"],
            question_id=qid,
        )
        for qid in qids
    }
    identity = dict(
        entity_id="ENT_CONTEXT_FIXTURE",
        identity_revision=1,
        source_binding_version=1,
        identity_state="verified",
        source_binding_ref="BND_FIXTURE",
        source_binding_refs=["BND_FIXTURE"],
        identity_snapshot_sha256=context["identity_snapshot_sha256"],
    )
    scopes = {qid: dict(scope="entity", scope_id=identity["entity_id"]) for qid in qids}
    counts = Counter()
    state = {"revoked": False, "after_registration": None}
    current = {
        "anchor_version": 1,
        "expected_decision_id": "route_" + "a" * 64,
        "snapshot": {
            "subject_binding": {
                "subject": context["questions"][qids[0]]["subject_binding"]["subject_ref"],
            }
        },
    }

    def anchor(*_args):
        counts["anchor"] += 1
        if state["revoked"]:
            raise OwnerRefreshRejected("fixture_revoked")

    def register(_current, request):
        counts["register"] += 1
        if state["after_registration"] is not None:
            state["after_registration"](counts["register"])
        return _owner_receipt(request, clock[0])

    native = OwnerRefreshSession(
        SimpleNamespace(config={}, assert_current=anchor, register_subject_dispatch=register),
        current,
        dict(
            fields=[
                dict(
                    field_id=qid,
                    decision="dispatch_new_work",
                    generation=1,
                    request_identity_key="fixture-" + qid,
                )
                for qid in qids
            ],
            subject_key="fixture-subject",
            perimeter_sha256="d" * 64,
            decision_id=current["expected_decision_id"],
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
    specs, items, entries = [], [], {}
    for qid in qids:
        binding = native.binding(qid)
        spec = dict(
            **identity,
            question_id=qid,
            generation=1,
            **scopes[qid],
            question_fingerprint=context["questions"][qid]["work_prompt_sha256"],
            routing_fingerprint=canonical_sha256(
                dict(
                    subject_key=binding["subject_key"],
                    request_identity_key=binding["request_identity_key"],
                )
            ),
            owner_refresh_binding=binding,
        )
        item = store.create_or_attach(**spec, run_id="ORIGINAL", scan_id="ORIGINAL")
        specs.append(spec)
        items.append(item)
        entries[qid] = dict(
            kind="work",
            work_item_id=item["work_item_id"],
            specification=spec,
            item=dict(
                question_id=qid,
                subject_ref=context["questions"][qid]["subject_binding"]["subject_ref"],
            ),
        )
        native.fields[qid]["decision"] = "resume_existing_work"
        native.projection[qid] = dict(
            work_item_id=item["work_item_id"], generation=1, status="pending"
        )
    record = dict(
        inputs=dict(action=dict(confirmation_id="rc2_" + "a" * 64), specifications=specs),
        receipt=dict(items=items),
    )
    proof = dict(
        request=dict(protocol="iqs.refresh_request/1.0.0"),
        confirmation=dict(confirmation_id="rc2_" + "a" * 64),
        preview=dict(provider="mimo", model="mimo-v2.6-flash"),
        owner_policy={},
    )

    def inspect(_confirmation, *, mode):
        counts[mode] += 1
        if state["revoked"] and mode == "current_permissions":
            raise OwnerRefreshRejected("fixture_revoked")
        return copy.deepcopy(proof)

    service = SimpleNamespace(
        store=store,
        budget=_policy(),
        bridge=SimpleNamespace(inspect=inspect),
        read_registration=lambda _confirmation: copy.deepcopy(record),
        _inputs_unchanged=Mock(),
    )
    bundle = dict(manifest=MANIFEST, identity=identity, questions=questions, authority={})
    approved = ApprovedRefreshSession(
        service,
        proof,
        {},
        bundle,
        record,
        entries,
        native,
        {},
        {},
    )

    lifecycle = QuickScanWorkLifecycle(
        store,
        entity_id=identity["entity_id"],
        run_id="RUN_FIXTURE",
        scan_id="SCAN_FIXTURE",
        identity=identity,
        transport_managed=True,
        owner_refresh_session=approved,
        observation_context=context,
        scope_by_question=scopes,
        route_id="pack-route",
        provider_name="mimo-fixture",
        model_requested="mimo-v2.6-flash",
        budget_policy=_policy(),
        budget_route=_policy()["routes"][0],
    )
    return SimpleNamespace(
        store=store,
        owner=approved,
        lifecycle=lifecycle,
        questions=questions,
        counts=counts,
        state=state,
        clock=clock,
    )


@contextmanager
def _start(session, qids, **changes):
    import dataclasses

    questions = [session.questions[qid] for qid in qids]
    lifecycle = session.lifecycle
    lifecycle.assert_question_pack_ready(questions)
    handles = []
    for question in questions:
        assert lifecycle.hydrate_question(question) is None
        handle = lifecycle.before_question(question)
        assert handle["claimed"] is True, handle
        handles.append(handle)
    with lifecycle.dispatch_question_pack_context(handles) as pack_ctx:
        dispatch = dataclasses.replace(
            pack_ctx,
            budget=transport.configure_budget_binding(
                session.store,
                _policy(),
                cost_resolver=lambda _: {
                    "actual_cost": 0.03,
                    "pricing_ref": "fixture-price",
                    "source_ref": "fixture-rate",
                },
            ),
        )
        yield _begin(dispatch_context=dispatch, **changes)


@contextmanager
def _single(session, *, handle=None, **changes):
    import dataclasses

    handle = handle or session.lifecycle.before_question(session.questions["IQS_01"])
    assert handle["claimed"] is True, handle
    with session.lifecycle.dispatch_context(handle) as work_ctx:
        dispatch = dataclasses.replace(
            work_ctx,
            route=RouteBinding(
                route_id="pack-route",
                provider="mimo-fixture",
                model_requested="mimo-v2.6-flash",
                quota_group="pack-quota",
            ),
            budget=transport.configure_budget_binding(
                session.store,
                _policy(),
                cost_resolver=lambda _: {
                    "actual_cost": 0.03,
                    "pricing_ref": "fixture-price",
                    "source_ref": "fixture-rate",
                },
            ),
        )
        yield _begin(dispatch_context=dispatch, **changes)


def test_two_question_pack_registers_both_members_without_legacy_permission(session):
    with _start(session, ("IQS_01", "IQS_02")) as handle:
        before_consume = session.counts.copy()
        handle.consume_for_post()
    assert session.counts == Counter(register=2)
    assert session.counts == before_consume


def _mixed_paid_session(f, tmp_path, *, delivered, superseded=False):
    """Reload an original v2 response/outbox, alongside its registered pending work."""
    from src.utils.quick_scan_delivery_seal import seal_result_delivery
    from src.utils.quick_scan_question_manifest import load_question_manifest
    from src.utils.quick_scan_refresh_execution import registered_scope
    from tests.unit.test_quick_scan_c06_complete_seal import _ack

    authority, identity, _ = _sealed_provided_input(f, tmp_path)
    original = f.store.get_item(f.work_id)
    identity = {**identity, "entity_id": original["entity_id"]}
    binding = f.store.get_owner_refresh_binding(f.work_id)["binding"]
    specs, items = [], []
    for qid in ("IQS_01", "IQS_02"):
        row = f.context["questions"][qid]
        selected = dict(binding, question_id=qid)
        if qid != "IQS_01":
            selected["request_identity_key"] = "original-request-" + qid
        spec = dict(
            **identity,
            question_id=qid,
            generation=1,
            scope="entity",
            scope_id=identity["entity_id"],
            question_fingerprint=row["work_prompt_sha256"],
            routing_fingerprint=canonical_sha256(
                dict(
                    subject_key=selected["subject_key"],
                    request_identity_key=selected["request_identity_key"],
                )
            ),
            owner_refresh_binding=selected,
        )
        specs.append(spec)
        items.append(
            f.store.create_or_attach(
                **spec, run_id=row["metadata"]["run_id"], scan_id=row["metadata"]["scan_id"]
            )
        )
    assert items[0]["work_item_id"] == f.work_id
    assert seal_result_delivery(f.store, f.work_id, authority=authority)["action"] == "sealed"
    consumer = dict(component="StockWiki", namespace="quick_scan", store_id="mixed-paid-store")
    f.store.bind_result_delivery_consumer(f.work_id, consumer, source_ref="fixture:mixed-paid")
    if delivered:
        delivery = f.store.begin_result_delivery(f.work_id)
        ack = _ack(delivery, ack_id="ack_mixed_paid")
        ack.update(consumer=consumer, received_at="2027-01-15T08:05:00Z")
        f.store.apply_result_delivery_ack(f.work_id, ack)
    if superseded:
        newer = copy.deepcopy(specs[0])
        newer.update(generation=2)
        newer["owner_refresh_binding"].update(target_generation=2, request_identity_key="later")
        newer["routing_fingerprint"] = canonical_sha256(
            dict(subject_key=binding["subject_key"], request_identity_key="later")
        )
        f.store.create_or_attach(**newer, run_id="LATER", scan_id="LATER")
    store = QuickScanWorkStore(f.store.path, clock=lambda: 1800000000.0)
    manifest = load_question_manifest(
        Path(__file__).parents[1] / "fixtures" / "quick_scan_c06_manifest_v2_fixture.json"
    )
    questions = {
        qid: Question(
            f.context["questions"][qid]["subject_binding"]["question_contract"]["prompt"],
            question_id=qid,
        )
        for qid in ("IQS_01", "IQS_02")
    }
    bundle = dict(identity=identity, manifest=manifest, questions=questions, authority=authority)
    preview = [
        dict(
            question_id=item["question_id"],
            field_id=f.context["questions"][item["question_id"]]["metadata"]["field_id"],
            subject_ref=f.subject,
            generation=1,
            decision="resume_existing_work",
            reuse_observation_id=None,
            existing_work_status=item["status"],
        )
        for item in items
    ]
    confirmation = "rc2_" + "f" * 64
    record = dict(
        inputs=dict(action=dict(confirmation_id=confirmation), specifications=specs, references=[]),
        receipt=dict(items=items),
    )
    proof = dict(
        confirmation=dict(confirmation_id=confirmation),
        request=dict(
            protocol="iqs.refresh_request/1.1.0",
            source_query=dict(payload=dict(information_cutoff=binding["information_cutoff"])),
        ),
        preview=dict(items=preview, provider="mimo", model=binding["model"], scope_sha256="a" * 64),
        owner_policy=dict(provider="mimo", model=binding["model"]),
    )
    scopes = {qid: dict(scope="entity", scope_id=identity["entity_id"]) for qid in questions}
    current = dict(
        anchor_version=2,
        expected_decision_id=binding["decision_id"],
        snapshot=dict(subject_binding=dict(subject=f.subject)),
    )
    counts = Counter()

    def register(_current, request):
        counts["register"] += 1
        return _owner_receipt(request, 1800000000.0)

    native = OwnerRefreshSession(
        SimpleNamespace(config={}, assert_current=Mock(), register_subject_dispatch=register),
        current,
        dict(
            binding,
            anchor_version=2,
            fields=[
                dict(
                    field_id=qid,
                    decision="dispatch_new_work",
                    generation=3,
                    reasons=["ttl_expired"],
                )
                for qid in questions
            ],
            reused_observations={},
        ),
        scopes,
        store.owner_refresh_projection(
            entity_id=identity["entity_id"], question_ids=list(questions), scope_bindings=scopes
        ),
        identity,
        store,
        observation_context=f.context,
    )

    def inspect(_confirmation, *, mode):
        counts[mode] += 1
        return copy.deepcopy(proof)

    service = SimpleNamespace(
        store=store,
        budget=_policy(),
        read_registration=lambda _confirmation: copy.deepcopy(record),
        bridge=SimpleNamespace(inspect=inspect),
    )
    owner = ApprovedRefreshSession(
        service,
        proof,
        {},
        bundle,
        record,
        registered_scope(preview, bundle, record, information_cutoff=binding["information_cutoff"]),
        native,
        {},
        {},
    )
    lifecycle = QuickScanWorkLifecycle(
        store,
        entity_id=identity["entity_id"],
        identity=identity,
        run_id="RESUMED",
        scan_id="RESUMED",
        transport_managed=True,
        owner_refresh_session=owner,
        observation_context=f.context,
        scope_by_question=scopes,
        route_id="pack-route",
        provider_name="mimo-fixture",
        model_requested=binding["model"],
        budget_policy=_policy(),
        budget_route=_policy()["routes"][0],
    )
    return SimpleNamespace(
        store=store,
        owner=owner,
        lifecycle=lifecycle,
        questions=questions,
        counts=counts,
    )


def _paid_snapshot(f, session):
    store, wid = session.store, f.work_id
    checkpoint = store.get_answer_checkpoint(wid)
    attempt_id = checkpoint["attempt_id"]
    return dict(
        work=store.get_item(wid),
        checkpoint=checkpoint,
        attempts=store.list_attempts(wid),
        response=store.get_attempt_response(attempt_id),
        subject_receipt=store.get_subject_dispatch_receipt(attempt_id),
        context=store.get_observation_context(wid),
        standard=store.get_standard_answer(wid),
        delivery=store.get_result_delivery(wid),
    )


@pytest.mark.parametrize("delivered", [False, True], ids=["ready", "acknowledged"])
def test_mixed_original_paid_checkpoint_and_pending_resume(
    provided, tmp_path, monkeypatch, delivered
):
    from src.providers.llm_provider import LLMProvider
    from src.utils.http_client import http_client_manager
    from tests.unit.test_llm_client import _b01_thinking_response
    from tests.unit.test_quick_scan_observation_context import content

    f = provided
    session = _mixed_paid_session(f, tmp_path, delivered=delivered)
    before = _paid_snapshot(f, session)
    assert before["subject_receipt"] is not None
    body = content()
    body["question_id"] = "IQS_02"
    body["evidence"][0]["url"] = "https://example.org/source"
    final = dict(
        answers=[
            dict(
                entity_id=before["work"]["entity_id"],
                company_name="Synthetic Co",
                question_id="IQS_02",
                status="scored",
                score=8,
                description=json.dumps(body),
                information_as_of="2026-09-01",
            )
        ]
    )
    wire = Mock()

    def post(*_args, **kwargs):
        f.sent.append(copy.deepcopy(kwargs["json"]))
        return _b01_thinking_response(
            "mimo_chat_completions", "mimo-v2.6-flash", final=json.dumps(final)
        )

    wire.post.side_effect = post
    monkeypatch.setattr(http_client_manager, "get_sync_session", lambda: wire)
    config = tmp_path / "llm_apis.json"
    config.write_text(
        json.dumps(
            dict(
                default_provider="mimo-fixture",
                providers={
                    "mimo-fixture": dict(
                        enabled=True,
                        api_key="",
                        model="mimo-v2.6-flash",
                        base_url="https://api.xiaomimimo.com/v1",
                        format_repair_budget=0,
                    )
                },
            )
        ),
        encoding="utf-8",
    )
    provider = LLMProvider(
        api_key="synthetic-only",
        provider_name="mimo-fixture",
        config_file=str(config),
        require_search=True,
        company_name="Synthetic Co",
        entity_id=before["work"]["entity_id"],
    )
    dispatch = DispatchContext(budget=transport.configure_budget_binding(session.store, _policy()))
    batch = QAEngine(
        provider, progress_reporter=Mock(), work_item_lifecycle=session.lifecycle
    ).process_questions(
        list(session.questions.values()),
        question_pack_size=2,
        dispatch_context=dispatch,
    )
    assert [result.answer.score for result in batch.results] == [8, 8]
    assert (
        batch.results[0].metadata["answer_checkpoint"]["attempt_id"]
        == before["checkpoint"]["attempt_id"]
    )
    assert len(f.sent) == 2  # Original paid POST plus only the previously pending question.
    assert session.counts == Counter(register=1)
    assert _paid_snapshot(f, session) == before


@pytest.mark.parametrize("delivered", [False, True], ids=["ready", "acknowledged"])
def test_original_paid_reads_ignore_new_dispatch_projection_and_permission(
    provided,
    tmp_path,
    delivered,
):
    f = provided
    session = _mixed_paid_session(f, tmp_path, delivered=delivered, superseded=delivered)
    before = _paid_snapshot(f, session)
    if delivered:
        assert session.owner.deferred["IQS_01"] == "registered_work_superseded"
    session.owner.plan.update(
        anchor_version=9, decision_id="route_" + "0" * 64, information_cutoff="2027-02-01"
    )
    session.owner.service.bridge.inspect = Mock(
        side_effect=AssertionError("paid reads cannot authorize new work")
    )
    question = session.questions["IQS_01"]
    restored = session.owner.restore_registered_checkpoint(question, store=session.store)
    assert restored["payload"] == before["checkpoint"]["payload"]
    session.owner.assert_received_checkpoint_recovery(
        f.work_id,
        before["checkpoint"]["attempt_id"],
        store=session.store,
    )
    report = session.owner.recovery_report()
    assert f.work_id in [row["work_item_id"] for row in report["delivery_references"]]
    assert "IQS_01" not in [row["question_id"] for row in report["deferred_work"]]
    assert session.lifecycle.before_question(question)["claimed"] is False
    pending_id = session.owner.entries["IQS_02"]["work_item_id"]
    assert session.lifecycle.before_question(session.questions["IQS_02"])["claimed"] is False
    assert session.store.get_item(pending_id)["status"] == "pending"
    assert session.store.list_attempts(pending_id) == []
    assert _paid_snapshot(f, session) == before and len(f.sent) == 1
    assert session.counts == Counter()


def _bind_target_endpoint(session):
    config = session.store.path.with_name("models.json")
    target = dict(
        route_id="pack-route",
        provider="mimo",
        provider_config_ref="mimo-fixture",
        model="mimo-v2.6-flash",
        quota_group="pack-quota",
    )

    def configure(url):
        config.write_text(
            json.dumps({"providers": {"mimo-fixture": {"base_url": url}}}), encoding="utf8"
        )

    configure("https://api.xiaomimimo.com/v1")
    session.owner.proof["request"]["protocol"] = "iqs.refresh_request/1.6.0"
    session.owner.proof["preview"]["ordered_route_targets"] = [target]
    session.owner.assert_executor_policy(config, _policy(), executor_store=session.store)
    return configure


def test_vendor_change_before_intent_releases_unsent_without_budget_or_unknown(session):
    configure = _bind_target_endpoint(session)

    def change_after_last_member(count):
        if count == 2:
            configure("https://api.openai.com/v1/responses")

    session.state["after_registration"] = change_after_last_member
    with pytest.raises(transport.QuickScanWorkPersistenceError) as caught:
        with _start(session, ("IQS_01", "IQS_02")):
            pytest.fail("a rebound vendor cannot obtain a send permit")
    assert caught.value.diagnostic["released_unsent"] is True
    for qid in ("IQS_01", "IQS_02"):
        wid = session.owner.entries[qid]["work_item_id"]
        assert session.store.get_item(wid)["status"] == "pending"
        assert session.store.list_attempts(wid)[-1]["phase"] == "abandoned_unsent"
    assert session.store.get_quick_scan_budget_status("pack-transport")["requests"] == 0


def test_issued_permit_preserves_its_response_and_next_send_checks_vendor(session):
    configure = _bind_target_endpoint(session)
    with _start(session, ("IQS_01", "IQS_02")) as handle:
        configure("https://api.openai.com/v1/responses")
        handle.consume_for_post()
        # The committed request owns its response after the endpoint changes.
        handle.record_response(http_status_code=200, request_id="req-fixture", receipt=_response())
    before = session.store.get_attempt_response(handle.attempt_id)
    with pytest.raises(transport.QuickScanWorkPersistenceError) as caught:
        with _start(
            session, ("IQS_04",), execution_attempt_id="22222222-2222-4222-8222-222222222222"
        ):
            pytest.fail("the next send must check its current vendor")
    assert caught.value.diagnostic["released_unsent"] is True
    assert session.counts == Counter(register=3)
    assert session.store.get_attempt_response(handle.attempt_id) == before
    assert session.store.get_quick_scan_budget_status("pack-transport")["requests"] == 1


def test_snapshot_and_paid_binding_reads_never_recheck_live_permission(session, monkeypatch):
    with _start(session, ("IQS_01", "IQS_02")) as handle:
        handle.consume_for_post()
        handle.record_response(http_status_code=200, request_id="req-fixture", receipt=_response())
    session.state["revoked"] = True
    before = session.counts.copy()
    owner_port = session.lifecycle._owner_refresh
    for _ in range(3):
        owner_port.snapshot()
        owner_port.existing_work("IQS_01")
    # The separate pure binding proof is still required, not a new-send check.
    proof = Mock()
    monkeypatch.setattr(session.owner, "_assert_original_registered_binding", proof)
    member = session.store.get_question_pack(handle.question_pack_id)["members"][0]
    session.owner.assert_received_checkpoint_recovery(
        member["work_item_id"],
        member["attempt_id"],
        store=session.store,
    )
    assert proof.called and session.counts == before


def test_paid_recovery_does_not_require_future_send_permission(session):
    with _start(session, ("IQS_01", "IQS_02")) as handle:
        handle.consume_for_post()
        handle.record_response(http_status_code=200, request_id="req-fixture", receipt=_response())
    session.state["revoked"] = True
    before = session.counts.copy()
    report = session.owner.recover_received_checkpoints()
    assert report["API_requests"] == 0 and report["dispatch_started"] is False
    assert session.counts == before


def test_identical_frozen_contract_is_validated_once_but_changed_bytes_are_not_reused(tmp_path):
    client = object.__new__(RefreshConsentClient)
    client.owner = SimpleNamespace(config={"iqs_code_root": str(tmp_path)})
    calls = []

    def run(*_args, input_bytes, **_kwargs):
        import hashlib

        calls.append(input_bytes)
        return dict(
            protocol="iqs.refresh_validation/1.0.0",
            status="validated",
            operation="frozen-record",
            input_sha256=hashlib.sha256(input_bytes).hexdigest(),
            API_requests=0,
            database_writes=0,
            permission_authenticated=False,
        )

    client._run_read = run
    frozen = dict(request={"original": 1}, preview={}, owner_state={})
    client._validate_frozen_record(frozen)
    client._validate_frozen_record(copy.deepcopy(frozen))
    assert len(calls) == 1
    frozen["request"]["original"] = 2
    client._validate_frozen_record(frozen)
    assert len(calls) == 2


@pytest.mark.parametrize("failure", ["vendor_changed", "ordinary", "busy"])
def test_single_preintent_failure_returns_exact_original_work_without_fee(
    session, monkeypatch, failure
):
    store = session.store
    wid = session.owner.entries["IQS_01"]["work_item_id"]
    original = store.mark_send_intent
    if failure == "vendor_changed":
        configure = _bind_target_endpoint(session)
        configure("https://api.openai.com/v1/responses")
    else:
        error = RuntimeError("synthetic pre-intent failure")
        if failure == "busy":
            error = sqlite3.OperationalError("synthetic busy")
            error.sqlite_errorcode, error.sqlite_errorname = (
                getattr(sqlite3, "SQLITE_BUSY", 5),
                "SQLITE_BUSY",
            )

        def fail(*_args, **_kwargs):
            raise error

        monkeypatch.setattr(store, "mark_send_intent", fail)
    with pytest.raises(transport.QuickScanWorkPersistenceError) as caught:
        with _single(session):
            pytest.fail("failed admission must not return a permit")
    attempt = store.list_attempts(wid)[-1]
    assert store.get_item(wid)["status"] == "pending"
    assert attempt["phase"] == "abandoned_unsent" and attempt["send_intent_at"] is None
    assert store.get_subject_dispatch_receipt(attempt["attempt_id"]) is not None
    assert caught.value.diagnostic["released_unsent"] is True
    assert store.get_quick_scan_budget_status("pack-transport")["requests"] == 0
    old_lease = Lease(attempt["lease_token"], attempt["lease_epoch"])
    with pytest.raises(LeaseFencedError):
        store.release_unsent(wid, old_lease)
    fresh = store.claim(wid, lease_seconds=60)
    assert fresh.lease_epoch == old_lease.lease_epoch + 1
    if failure == "vendor_changed":
        configure("https://api.xiaomimimo.com/v1")
    monkeypatch.setattr(store, "mark_send_intent", original)
    with _single(
        session,
        handle=dict(claimed=True, work_item_id=wid, lease=fresh),
        execution_attempt_id="22222222-2222-4222-8222-222222222222",
    ) as permit:
        assert permit.attempt_id != attempt["attempt_id"]
    assert store.list_attempts(wid)[-1]["phase"] == "send_intent"
    assert store.get_quick_scan_budget_status("pack-transport")["requests"] == 1


@pytest.mark.parametrize("outcome", ["send_intent", "response_available", "unknown"])
def test_single_committed_native_evidence_is_never_released(session, monkeypatch, outcome):
    store = session.store
    wid = session.owner.entries["IQS_01"]["work_item_id"]
    original = store.mark_send_intent

    def fail(work_id, lease, attempt_id, **kwargs):
        original(work_id, lease, attempt_id, **kwargs)
        if outcome == "response_available":
            receipt = _response()
            store.record_attempt_outcome(
                work_id,
                lease,
                attempt_id,
                outcome=outcome,
                http_status_code=200,
                receipt_sha256=quick_scan_receipt_sha256(receipt),
                execution_receipt=receipt,
                actual_cost=0.03,
                cost_source_ref="fixture-rate",
            )
        elif outcome == "unknown":
            store.record_attempt_outcome(work_id, lease, attempt_id, outcome="unknown")
        raise RuntimeError("synthetic post-intent failure")

    monkeypatch.setattr(store, "mark_send_intent", fail)
    with pytest.raises(transport.QuickScanWorkPersistenceError) as caught:
        with _single(session):
            pytest.fail("failed admission must not return another permit")
    assert store.list_attempts(wid)[-1]["phase"] == (
        "uncertain" if outcome == "unknown" else outcome
    )
    assert caught.value.diagnostic["released_unsent"] is False
    assert store.claim(wid, lease_seconds=60) is None
    assert store.get_quick_scan_budget_status("pack-transport")["requests"] == 1


@pytest.mark.parametrize(
    "failure",
    [
        "ordinary",
        "uncertain",
        "implicit_context",
        "from_none",
        "both_links",
        "unreadable_diagnostic",
    ],
)
def test_provider_failure_before_begin_releases_only_known_unsent_work(session, failure):
    cause = transport.QuickScanWorkUncertainError(
        "original-physical",
        {"request_id": "original-request", "search_status": "unverified"},
    )
    error = RuntimeError("synthetic render failure")
    if failure == "uncertain":
        error.__cause__ = cause
    elif failure == "unreadable_diagnostic":

        class UnreadableDiagnostic(RuntimeError):
            @property
            def diagnostic(self):
                raise RuntimeError("synthetic optional diagnostic property failed")

        error = UnreadableDiagnostic("synthetic render failure")

    def search(*_args, **_kwargs):
        if failure in {"implicit_context", "from_none", "both_links"}:
            try:
                raise cause
            except transport.QuickScanWorkUncertainError:
                if failure == "from_none":
                    raise error from None
                if failure == "both_links":
                    raise error from ValueError("synthetic explicit cause")
                raise error
        raise error

    provider = SimpleNamespace(
        require_search=True,
        search_question_pack=search,
        get_provider_name=lambda: "synthetic",
    )
    engine = QAEngine(provider, progress_reporter=Mock(), work_item_lifecycle=session.lifecycle)
    batch = engine.process_questions(
        [session.questions["IQS_01"], session.questions["IQS_02"]],
        question_pack_size=2,
    )
    for result in batch.results:
        wid = session.owner.entries[result.question.question_id]["work_item_id"]
        known_uncertain = failure in {"uncertain", "implicit_context", "from_none", "both_links"}
        assert session.store.get_item(wid)["status"] == ("leased" if known_uncertain else "pending")
        assert session.store.list_attempts(wid) == []
        if known_uncertain:
            assert result.answer.metadata["execution"]["attempt_id"] == "original-physical"
    assert (
        session.counts == Counter()
    )  # Rendering failed before subject registration or fee checks.


def test_legacy_lifecycle_still_records_unknown_for_typed_transport_failure(tmp_path):
    from tests.unit.test_quick_scan_work_store import _prepared
    from tests.unit.test_quick_scan_work_transport import _create_claimed_item

    store, wid, lease = _create_claimed_item(tmp_path)
    attempt = _prepared(store, wid, lease)
    store.mark_send_intent(wid, lease, attempt["attempt_id"])
    legacy = QuickScanWorkLifecycle(
        store,
        entity_id="ENT_FIXTURE_CO",
        run_id="LEGACY",
        scan_id="LEGACY",
        identity={},
    )
    legacy.after_question_failed(
        dict(work_item_id=wid, lease=lease, attempt_id=attempt["attempt_id"]),
        transport.QuickScanWorkUncertainError("legacy-physical"),
    )
    assert store.get_item(wid)["status"] == "uncertain"


def test_deep_uncertainty_retains_original_lease_and_cold_cause(session, tmp_path, monkeypatch):
    import subprocess
    import sys

    from tests.unit.test_execution_feedback_intake import _offline_env
    from tests.unit.test_quick_scan_feedback_owner import _action

    inbox = tmp_path / "deep-cause"
    monkeypatch.setenv("RESEARCH_FEEDBACK_DIR", str(inbox))
    sentinel = "private-deep-wrapper"
    outcome = transport.QuickScanWorkUncertainError(
        "retained-physical",
        {"request_id": "retained-request", "search_status": "unverified"},
    )
    outer = outcome
    for _ in range(24):
        wrapped = RuntimeError(sentinel)
        wrapped.__cause__ = outer
        outer = wrapped
    outcome.__context__ = outer
    original_items = {}

    def fail_after_dispatch(pack, **_kwargs):
        for question in pack:
            work_id = session.owner.entries[question.question_id]["work_item_id"]
            original_items[work_id] = session.store.get_item(work_id)
        raise outer

    search = Mock(side_effect=fail_after_dispatch)
    provider = SimpleNamespace(
        require_search=True,
        search_question_pack=search,
        get_provider_name=lambda: "synthetic",
    )
    engine = QAEngine(provider, progress_reporter=Mock(), work_item_lifecycle=session.lifecycle)
    questions = [session.questions["IQS_01"], session.questions["IQS_02"]]
    batch = engine.process_questions(questions, question_pack_size=2)
    assert len(batch.results) == len(questions)
    assert search.call_count == 1 and session.counts == Counter()
    with pytest.raises(KeyError, match="unknown budget policy"):
        session.store.get_quick_scan_budget_status("pack-transport")

    markers = list(inbox.glob("*.ready"))
    assert len(markers) == len(questions)
    observation = json.loads(markers[0].with_suffix(".jsonl").read_bytes())
    receipt = subprocess.run(
        [
            sys.executable,
            "-B",
            "-X",
            "utf8",
            "-m",
            "src.utils.quick_scan_feedback_owner",
            "--state",
            str(tmp_path / "deep-feedback.sqlite"),
            "triage",
        ],
        input=json.dumps(
            _action("triage", {"occurrence_id": "deep", "observation": observation})
        ).encode(),
        cwd=tmp_path,
        env={**_offline_env(tmp_path), "RESEARCH_FEEDBACK_DIR": str(inbox)},
        capture_output=True,
        timeout=30,
        check=True,
    )
    cold = json.loads(receipt.stdout)["result"]
    assert cold["evidence_ref"] == observation["evidence_ref"]
    diagnostic = cold["diagnostic"]
    assert diagnostic["stage"] == "question_pack.dispatch"
    assert diagnostic["references"]["work_item_id"] in original_items
    assert [row["type"] for row in diagnostic["chain"]] == [
        *["RuntimeError"] * 24,
        "QuickScanWorkUncertainError",
    ]
    assert sentinel not in receipt.stdout.decode()

    for result in batch.results:
        question = result.question
        work_id = session.owner.entries[question.question_id]["work_item_id"]
        assert original_items[work_id]["status"] == "leased"
        assert session.store.get_item(work_id) == original_items[work_id]
        assert session.store.list_attempts(work_id) == []
        execution = result.answer.metadata["execution"]
        assert execution["attempt_id"] == "retained-physical"
        assert execution["request_id"] == "retained-request"
        assert execution["dispatch_outcome"]["state"] == "uncertain"
        assert session.lifecycle.before_question(question)["claimed"] is False
        assert session.store.get_item(work_id) == original_items[work_id]
    assert search.call_count == 1 and session.counts == Counter()


def test_public_exception_chain_keeps_distinct_facts_and_deduplicates_both_links():
    from src.interfaces.transport_outcome import iter_exception_chain

    errors = [RuntimeError("synthetic") for _ in range(30)]
    for left, right in zip(errors, errors[1:]):
        left.__cause__ = right
    errors[-1].__context__ = errors[0]
    errors[0].__context__ = errors[1]
    found = list(iter_exception_chain(errors[0]))
    assert found == errors
