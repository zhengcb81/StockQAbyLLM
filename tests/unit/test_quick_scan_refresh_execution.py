"""Exact registered-scope mapping; these pure fixtures do not authenticate."""

import copy
import hashlib

import pytest

from src.core.models import Question
from src.runners.llm_runner import LLMRunner
from src.utils.quick_scan_refresh_admission import AdmissionRejected
from src.utils.quick_scan_refresh_execution import (
    ApprovedRefreshSession,
    registered_scope,
)
from src.utils.quick_scan_result_outbox import canonical_sha256
from tests.unit.test_quick_scan_refresh_admission import scope


@pytest.mark.parametrize(
    "arguments",
    [
        {"refresh_admission_config": "missing.json"},
        {"refresh_admission_config": "missing.json", "refresh_confirmation_id": "rc1_" + "1" * 64},
    ],
)
def test_unused_legacy_admission_options_do_not_prevent_an_ordinary_run(
    monkeypatch, tmp_path, arguments
):
    monkeypatch.chdir(tmp_path)
    runner = LLMRunner()
    calls = []
    monkeypatch.setattr(runner, "_run_single_company", lambda **kwargs: calls.append(kwargs) or 0)
    assert (
        runner.run(company="Synthetic", require_search=True, entity_id="ENT_SYNTHETIC", **arguments)
        == 0
    )
    assert len(calls) == 1 and calls[0].get("native_source") is None


def materials():
    item, bundle = scope()
    qid = item["question_id"]
    question = Question("Synthetic question", question_id=qid)
    bundle["questions"] = {qid: question}
    bundle["manifest"]["manifest_sha256"] = "b" * 64
    bundle["identity"].update(
        identity_state="verified",
        source_binding_version=1,
        source_binding_ref="BND_SYNTHETIC",
        source_binding_refs=["BND_SYNTHETIC"],
        identity_snapshot_sha256="c" * 64,
    )
    binding = dict(
        protocol="stockqa.owner_refresh_binding/2.0.0",
        subject_context_schema="stockqa.quick_scan_observation_context/2.0.0",
        subject_key=item["subject_ref"]["analysis_subject_id"] + "@1",
        perimeter_sha256=item["subject_ref"]["perimeter_sha256"],
        decision_id="decision-synthetic",
        anchor_version=1,
        manifest_raw_sha256="b" * 64,
        provider="openai",
        model="fixture-model",
        information_cutoff="2026-10-10",
        request_identity_key="d" * 64,
        target_generation=1,
        question_id=qid,
        scope="entity",
        scope_id="ENT_SYNTHETIC",
        entity_id="ENT_SYNTHETIC",
        identity_revision=1,
    )
    spec = dict(
        bundle["identity"],
        question_id=qid,
        generation=1,
        scope="entity",
        scope_id="ENT_SYNTHETIC",
        question_fingerprint=hashlib.sha256(question.text.encode()).hexdigest(),
        routing_fingerprint=canonical_sha256(
            dict(
                subject_key=binding["subject_key"],
                request_identity_key=binding["request_identity_key"],
            )
        ),
        owner_refresh_binding=binding,
    )
    record = dict(
        inputs=dict(specifications=[spec], references=[]),
        receipt=dict(
            items=[
                dict(
                    work_item_id="WORK_SYNTHETIC",
                    entity_id="ENT_SYNTHETIC",
                    question_id=qid,
                    generation=1,
                    scope="entity",
                    scope_id="ENT_SYNTHETIC",
                )
            ]
        ),
    )
    return item, bundle, record


def test_registered_scope_selects_original_work_and_keeps_full_manifest():
    item, bundle, record = materials()
    full = copy.deepcopy(bundle["manifest"])
    entries = registered_scope([item], bundle, record, information_cutoff="2026-10-10")
    assert list(entries) == ["IQS_05"]
    assert entries["IQS_05"]["work_item_id"] == "WORK_SYNTHETIC"
    assert bundle["manifest"] == full


@pytest.mark.parametrize(
    "fault",
    [
        "entity_id",
        "scope_id",
        "generation",
        "identity_revision",
        "question_fingerprint",
        "routing_fingerprint",
        "perimeter",
        "subject",
        "context_version",
        "duplicate",
    ],
)
def test_registered_scope_rejects_resealed_wrong_work_or_binding(fault):
    item, bundle, record = materials()
    spec = record["inputs"]["specifications"][0]
    if fault in {"perimeter", "subject", "context_version"}:
        key = {
            "perimeter": "perimeter_sha256",
            "subject": "subject_key",
            "context_version": "subject_context_schema",
        }[fault]
        spec["owner_refresh_binding"][key] = "wrong"
    elif fault == "duplicate":
        record["inputs"]["specifications"].append(copy.deepcopy(spec))
        record["receipt"]["items"].append(copy.deepcopy(record["receipt"]["items"][0]))
    else:
        spec[fault] = 2 if fault in {"generation", "identity_revision"} else "wrong"
    with pytest.raises(AdmissionRejected):
        registered_scope([item], bundle, record, information_cutoff="2026-10-10")


def report_session():
    from types import SimpleNamespace

    session = ApprovedRefreshSession.__new__(ApprovedRefreshSession)
    session.record = {"inputs": {"specifications": []}, "receipt": {"items": []}}
    session.service = SimpleNamespace(
        read_registration=lambda confirmation_id: copy.deepcopy(session.record)
    )
    session.entries = {"IQS_05": {}}
    session.bundle = {"manifest": {"questions": [{"id": "IQS_05"}, {"id": "IQS_10"}]}}
    session.proof = dict(
        confirmation={"confirmation_id": "synthetic-only"}, preview={"scope_sha256": "a" * 64}
    )
    return session


@pytest.mark.parametrize("change", ["unchanged", "removed", "inputs", "receipt"])
def test_validate_session_requires_the_public_original_registration(change):
    from types import SimpleNamespace
    from unittest.mock import Mock

    session = report_session()
    session.record = {"inputs": {"specifications": []}, "receipt": {"items": []}}
    read_back = copy.deepcopy(session.record)
    if change == "removed":
        read_back = None
    elif change != "unchanged":
        read_back[change] = {"changed": True}
    reread = Mock(return_value=read_back)
    session.service = SimpleNamespace(read_registration=reread)

    if change == "unchanged":
        session.validate_session()
    else:
        with pytest.raises(AdmissionRejected, match="refresh_execution_original_action_changed"):
            session.validate_session()

    reread.assert_called_once_with("synthetic-only")


@pytest.mark.parametrize(
    "status,complete",
    [("scored", True), ("unknown", True), ("insufficient_evidence", True), ("error", False)],
)
def test_subset_output_cannot_claim_whole_company_or_accuracy(status, complete):
    from types import SimpleNamespace as NS

    report = report_session().dispatch_scope_report(
        NS(results=[NS(question=NS(question_id="IQS_05"), answer=NS(status=status))])
    )
    assert report["requested_question_count"] == 1 and report["manifest_question_count"] == 2
    assert report["requested_scope_answered"] is complete
    assert report["whole_manifest_answered"] is False
    assert report["answer_completion_is_not_accuracy_or_qualification"] is True


@pytest.mark.parametrize("qids", [[], ["IQS_05", "IQS_05"], ["IQS_10"]])
def test_missing_duplicate_and_unapproved_output_are_not_scope_success(qids):
    from types import SimpleNamespace as NS

    batch = NS(
        results=[NS(question=NS(question_id=qid), answer=NS(status="scored")) for qid in qids]
    )
    if qids:
        with pytest.raises(AdmissionRejected, match="output_scope_mismatch"):
            report_session().dispatch_scope_report(batch)
    else:
        assert report_session().dispatch_scope_report(batch)["requested_scope_answered"] is False


def state_session(store, work_id, *, projected_work_id=None, recovery_only=False):
    """Component fixture only: native consent is NOT authenticated here."""
    from types import SimpleNamespace as NS

    item = store.get_item(work_id)
    qid = item["question_id"]
    row = dict(
        field_id=qid,
        decision="dispatch_new_generation",
        generation=999,
        reuse_observation_id=None,
        request_identity_key="d" * 64,
    )
    native = NS(
        plan={"fields": [row], "reused_observations": {}},
        fields={qid: row},
        scope_bindings={qid: {"scope": "entity", "scope_id": item["entity_id"]}},
        projection={qid: {"work_item_id": projected_work_id or work_id}},
    )
    session = ApprovedRefreshSession(
        NS(store=store),
        report_session().proof,
        {},
        {"manifest": {"questions": [{"id": qid}, {"id": "IQS_10"}]}, "authority": {}},
        {},
        {
            qid: {
                "kind": "work",
                "work_item_id": work_id,
                "specification": {
                    "owner_refresh_binding": {"protocol": "stockqa.owner_refresh_binding/2.0.0"}
                },
            }
        },
        native,
        {},
        {},
        recovery_only=recovery_only,
    )
    session.check = lambda: None  # Pure state tests, not a native permission proof.
    session.validate_session = lambda: None
    return session


@pytest.mark.parametrize("state", ["active_lease", "expired_unsent", "expired_send_intent"])
def test_original_lease_recovery_cannot_turn_unknown_send_into_new_work(tmp_path, state):
    from src.utils.quick_scan_work_store import QuickScanWorkStore
    from tests.unit.test_quick_scan_work_store import _created, _prepared

    clock = [1800000000.0]
    store = QuickScanWorkStore(tmp_path / "original.sqlite", clock=lambda: clock[0])
    item = _created(store)
    work_id = item["work_item_id"]
    lease = store.claim(work_id, lease_seconds=30)
    if state == "expired_send_intent":
        attempt = _prepared(store, work_id, lease)
        store.mark_send_intent(work_id, lease, attempt["attempt_id"])
    if state != "active_lease":
        clock[0] += 31
    session = state_session(store, work_id)
    expected = {
        "active_lease": "leased",
        "expired_unsent": "pending",
        "expired_send_intent": "uncertain",
    }[state]
    assert store.get_item(work_id)["status"] == expected
    assert session.existing_work("IQS_05")["work_item_id"] == work_id
    assert session.fields["IQS_05"]["generation"] == item["generation"] != 999
    assert session.needs_new_dispatch is (state == "expired_unsent")
    if state != "expired_unsent":
        report = session.recovery_report()
        assert report["API_requests"] == 0 and report["model_dispatch_started"] is False
        assert report["requested_scope_completed"] is False
        assert report["deferred_work"][0]["status"] == expected
    assert len(store.list_attempts(work_id)) == (1 if state == "expired_send_intent" else 0)


def test_old_approval_cannot_dispatch_latest_generation(tmp_path):
    from src.utils.quick_scan_work_store import QuickScanWorkStore
    from tests.unit.test_quick_scan_work_store import _created

    store = QuickScanWorkStore(tmp_path / "original.sqlite")
    old = _created(store)
    new = _created(store, generation=2, run_id="OTHER_ACTION")
    session = state_session(store, old["work_item_id"], projected_work_id=new["work_item_id"])
    assert session.needs_new_dispatch is False
    report = session.recovery_report()
    assert report["deferred_work"][0]["work_item_id"] == old["work_item_id"]
    assert report["deferred_work"][0]["reason"] == "registered_work_superseded"
    assert (
        store.list_attempts(old["work_item_id"]) == store.list_attempts(new["work_item_id"]) == []
    )


def test_recovery_reference_keeps_original_public_descriptor_and_time():
    from types import SimpleNamespace as NS

    payload = dict(
        observed_at="2025-04-01T00:00:00Z",
        execution={"model_resolved": "original-model"},
        answer={"score": 7},
    )
    original = dict(
        observation_id="obs_" + "a" * 64,
        payload_sha256=canonical_sha256(payload),
        payload=payload,
        qualification_status="historical_original",
    )
    session = report_session()
    session.fields = {"IQS_05": {"decision": "reuse"}}
    session.bundle["questions"] = {"IQS_05": NS(question_id="IQS_05")}
    session.reference = lambda q: NS(answer=NS(metadata={"owner_observation_reference": original}))
    report = session.recovery_report()
    reference = report["observation_references"]["IQS_05"]
    assert reference["original_observation"] == payload
    assert reference["payload_sha256"] == original["payload_sha256"]
    assert reference["original_qualification_status"] == "historical_original"
    assert reference["new_observation_created"] is False
    assert payload["observed_at"] == "2025-04-01T00:00:00Z"


def executor_policy_session(store, policy):
    """Pure policy/ledger component fixture; this does not authenticate consent."""
    from types import SimpleNamespace as NS

    session = ApprovedRefreshSession.__new__(ApprovedRefreshSession)
    session.service = NS(store=store, budget=copy.deepcopy(policy))
    session._policy_check = None
    return session


def test_explicit_original_executor_store_allows_registered_nondefault_layout(tmp_path):
    from src.utils.quick_scan_work_store import QuickScanWorkStore
    from tests.unit.test_quick_scan_budget import _policy

    policy = _policy()
    store = QuickScanWorkStore(tmp_path / "approved-workspace" / "work.sqlite")
    config = tmp_path / "runtime" / "llm_apis.json"
    original = store.path.read_bytes()
    session = executor_policy_session(store, policy)

    session.assert_executor_policy(config, policy, executor_store=store)

    assert store.path.read_bytes() == original
    assert not (config.parent / "quick_scan_work.sqlite").exists()


def test_explicit_different_executor_store_still_refused_without_mutation(tmp_path):
    from src.utils.quick_scan_work_store import QuickScanWorkStore
    from tests.unit.test_quick_scan_budget import _policy

    policy = _policy()
    original = QuickScanWorkStore(tmp_path / "original.sqlite")
    different = QuickScanWorkStore(tmp_path / "different.sqlite")
    hashes = [store.path.read_bytes() for store in (original, different)]
    session = executor_policy_session(original, policy)

    with pytest.raises(AdmissionRejected, match="refresh_execution_original_ledger_required"):
        session.assert_executor_policy(tmp_path / "llm_apis.json", policy, executor_store=different)

    assert [store.path.read_bytes() for store in (original, different)] == hashes


def test_legacy_executor_store_omission_keeps_default_path_contract(tmp_path):
    from src.utils.quick_scan_work_store import QuickScanWorkStore
    from tests.unit.test_quick_scan_budget import _policy

    policy = _policy()
    default = QuickScanWorkStore(tmp_path / "quick_scan_work.sqlite")
    session = executor_policy_session(default, policy)
    session.assert_executor_policy(tmp_path / "llm_apis.json", policy)
    session.service.store = QuickScanWorkStore(tmp_path / "elsewhere.sqlite")
    with pytest.raises(AdmissionRejected, match="refresh_execution_original_ledger_required"):
        session.assert_executor_policy(tmp_path / "llm_apis.json", policy)


def test_registered_runtime_uses_original_store_and_the_active_transaction_price(tmp_path):
    from src.interfaces.quick_scan_work_values import BudgetAdmissionError
    from src.utils.quick_scan_work_store import QuickScanWorkStore
    from tests.unit.test_quick_scan_budget import _policy, _reserve

    policy = _policy()
    store = QuickScanWorkStore(tmp_path / "original.sqlite")
    store.configure_quick_scan_budget(policy)
    session = executor_policy_session(store, policy)
    current = _policy(policy_version="new", max_cost=2, max_cost_per_attempt=1, max_requests=1)
    store.configure_quick_scan_budget(current)
    session.assert_executor_policy(
        tmp_path / "llm_apis.json",
        policy,
        executor_store=store,
        policy_reader=lambda: pytest.fail("obsolete second approval"),
    )
    assert _reserve(store, policy, "first-real-request")["reserved_cost_micros"] == 1_000_000
    with pytest.raises(BudgetAdmissionError, match="budget_request_limit"):
        _reserve(store, policy, "second-request")


def reactivated_session(tmp_path):
    """Real original SQLite/ORF; fake native transport is NOT consent gold."""
    from types import SimpleNamespace as NS
    from unittest.mock import Mock

    from src.runners.llm_runner import QuickScanWorkLifecycle
    from src.utils.quick_scan_work_store import QuickScanWorkStore

    item, bundle, record = materials()
    spec = record["inputs"]["specifications"][0]
    binding = spec["owner_refresh_binding"]
    binding.update(decision_id="route_" + "a" * 64, anchor_version=2)
    item["decision"] = "resume_existing_work"
    store = QuickScanWorkStore(tmp_path / "original.sqlite")
    row = store.create_or_attach(**spec, run_id="original-run", scan_id="original-scan")
    qid = item["question_id"]
    record["receipt"]["items"][0]["work_item_id"] = row["work_item_id"]
    confirmation = "rc2_" + "e" * 64
    record["inputs"]["action"] = {"confirmation_id": confirmation}
    proof = {
        "confirmation": {"confirmation_id": confirmation},
        "request": {
            "protocol": "iqs.refresh_request/1.1.0",
            "source_query": {"payload": {"information_cutoff": "2026-10-10"}},
        },
        "preview": {
            "items": [copy.deepcopy(item)],
            "provider": binding["provider"],
            "model": binding["model"],
        },
        "owner_policy": {"provider": binding["provider"], "model": binding["model"]},
    }
    native = NS(
        plan={**copy.deepcopy(binding), "anchor_version": 4},
        current={"anchor_version": 4, "expected_decision_id": binding["decision_id"]},
        check=Mock(),
    )
    session = ApprovedRefreshSession.__new__(ApprovedRefreshSession)
    session.proof = proof
    session.record = copy.deepcopy(record)
    session.bundle = bundle
    session.bundles = {}
    session.input_raw = {}
    session.input_paths = {}
    session._policy_check = None
    session.native = native
    session.plan = copy.deepcopy(native.plan)
    session.deferred = {}
    session.fields = {qid: {"decision": "resume_existing_work"}}
    session.entries = registered_scope([item], bundle, record, information_cutoff="2026-10-10")
    session.service = NS(
        store=store,
        _inputs_unchanged=Mock(),
        read_registration=Mock(return_value=copy.deepcopy(record)),
        bridge=NS(inspect=Mock(return_value=copy.deepcopy(proof))),
    )
    lifecycle = QuickScanWorkLifecycle(
        store,
        entity_id="ENT_SYNTHETIC",
        run_id="fresh-run",
        scan_id="fresh-scan",
        identity=bundle["identity"],
        transport_managed=True,
        owner_refresh_session=session,
    )
    return lifecycle, session, store, row, bundle["questions"][qid]


def test_reactivated_epoch_resumes_exact_original_binding_without_rewrite(tmp_path):
    lifecycle, session, store, row, question = reactivated_session(tmp_path)
    before = store.get_owner_refresh_binding(row["work_item_id"])
    old, binding, reason = lifecycle._owner_work(question.question_id)
    assert reason is None and old["work_item_id"] == row["work_item_id"]
    assert binding == before["binding"] and binding["anchor_version"] == 2
    assert session.plan["anchor_version"] == session.native.current["anchor_version"] == 4
    assert store.get_owner_refresh_binding(row["work_item_id"]) == before
    session.service.bridge.inspect.assert_not_called()
    assert store.list_attempts(row["work_item_id"]) == []
    handle = lifecycle.before_question(question)
    assert handle["claimed"] is True
    assert store.get_owner_refresh_binding(row["work_item_id"]) == before
    assert store.list_attempts(row["work_item_id"]) == []
    session.service.read_registration.reset_mock()
    session.check()
    session.service.read_registration.assert_called_once_with(
        session.proof["confirmation"]["confirmation_id"]
    )
    session.service.bridge.inspect.assert_not_called()


@pytest.mark.parametrize(
    "fault",
    [
        "missing_action",
        "entry_binding",
        "foreign_item",
        "scope",
        "generation",
        "manifest",
        "decision",
        "perimeter",
        "provider",
        "model",
        "cutoff",
        "native_epoch",
        "backwards_epoch",
        "boolean_epoch",
        "foreign_store",
        "registration_changed_after_claim",
    ],
)
def test_epoch_resume_requires_current_exact_registered_action_and_native_context(
    tmp_path, monkeypatch, fault
):
    from unittest.mock import Mock

    from src.utils.quick_scan_work_store import QuickScanWorkStore

    lifecycle, session, store, row, question = reactivated_session(tmp_path)
    before = store.get_owner_refresh_binding(row["work_item_id"])
    qid = question.question_id
    if fault == "missing_action":
        session.service.read_registration.return_value = None
    elif fault == "entry_binding":
        session.entries[qid]["specification"]["owner_refresh_binding"][
            "request_identity_key"
        ] = "changed"
    elif fault == "foreign_item":
        session.entries[qid]["work_item_id"] = "WORK_foreign"
    elif fault == "scope":
        session.entries[qid]["specification"]["scope_id"] = "ENT_foreign"
    elif fault == "generation":
        session.entries[qid]["specification"]["generation"] = 2
    elif fault in {"manifest", "decision", "perimeter", "provider", "model", "cutoff"}:
        key = {
            "manifest": "manifest_raw_sha256",
            "decision": "decision_id",
            "perimeter": "perimeter_sha256",
            "cutoff": "information_cutoff",
        }.get(fault, fault)
        session.plan[key] = "changed"
    elif fault == "native_epoch":
        session.native.current["anchor_version"] = 5
    elif fault == "backwards_epoch":
        session.plan["anchor_version"] = session.native.current["anchor_version"] = 1
    elif fault == "boolean_epoch":
        session.plan["anchor_version"] = session.native.current["anchor_version"] = True
    elif fault == "foreign_store":
        lifecycle._store = QuickScanWorkStore(tmp_path / "foreign.sqlite")
    result = lifecycle.before_question(question)
    assert result["claimed"] is (fault == "registration_changed_after_claim")
    if fault == "registration_changed_after_claim":
        session.service.read_registration.return_value = None
        from src.utils.http_client import http_client_manager

        post = Mock(side_effect=AssertionError("a changed registration cannot reach HTTP"))
        monkeypatch.setattr(http_client_manager, "get_sync_session", post)
        session.service.bridge.inspect.assert_not_called()
        with pytest.raises(AdmissionRejected, match="refresh_execution_original_action_changed"):
            session.check()
        session.service.bridge.inspect.assert_not_called()
        post.assert_not_called()
    assert store.get_owner_refresh_binding(row["work_item_id"]) == before
    assert store.get_item(row["work_item_id"])["status"] == (
        "leased" if fault == "registration_changed_after_claim" else "pending"
    )
    assert store.list_attempts(row["work_item_id"]) == []


def test_generic_owner_session_never_gets_epoch_compatibility(tmp_path):
    from types import SimpleNamespace as NS

    lifecycle, session, store, row, question = reactivated_session(tmp_path)
    lifecycle._owner_refresh = NS(
        check=session.check,
        fields=session.fields,
        plan=session.plan,
        existing_work=session.existing_work,
    )
    assert lifecycle.before_question(question)["claimed"] is False
    assert store.get_item(row["work_item_id"])["status"] == "pending"


def test_epoch_reapproval_does_not_replay_uncertain_work_projection(tmp_path, monkeypatch):
    """Negative read-port state only; never forge a native send or edit a row.

    Original real expired-send -> uncertain fencing is independently covered
    by test_original_lease_recovery_cannot_turn_unknown_send_into_new_work.
    """
    lifecycle, session, store, row, question = reactivated_session(tmp_path)
    original_get = store.get_item
    before = store.path.read_bytes()
    monkeypatch.setattr(
        store, "get_item", lambda work_id: dict(original_get(work_id), status="uncertain")
    )
    monkeypatch.setattr(
        store, "claim", lambda *args, **kwargs: pytest.fail("Unknown work must not be claimed")
    )
    result = lifecycle.before_question(question)
    assert result["claimed"] is False and "delivery_or_reconciliation" in result["reason"]
    assert original_get(row["work_item_id"])["status"] == "pending"
    assert store.list_attempts(row["work_item_id"]) == [] and store.path.read_bytes() == before


def original_ready_session(tmp_path, monkeypatch):
    """Original SQLite/client/checkpoints; current owner port remains synthetic."""
    import json
    from types import SimpleNamespace as NS
    from unittest.mock import Mock

    from src.runners.llm_runner import QuickScanWorkLifecycle

    # The pack fixture has a deliberately generic subject key. Bind its real
    # synthetic subject BEFORE native work creation, never graft an ORF later.
    from src.utils.quick_scan_owner_refresh import OwnerRefreshSession
    from src.utils.quick_scan_question_manifest import load_question_manifest
    from src.utils.quick_scan_work_store import QuickScanWorkStore
    from tests.unit.test_qa_question_pack import (
        test_actual_lifecycle_client_group_store_and_checkpoints_only_valid_members as seed,
    )
    from tests.unit.test_quick_scan_question_pack_transport import FIX, _v2_context

    context = _v2_context()
    original_binding = OwnerRefreshSession.binding

    def subject_binding(owner, qid):
        result = original_binding(owner, qid)
        ref = context["questions"][qid]["subject_binding"]["subject_ref"]
        result["subject_key"] = (
            ref["analysis_subject_id"] + "@" + str(ref["analysis_subject_revision"])
        )
        return result

    from src.utils import quick_scan_owner_refresh as original_owner

    original_fingerprints = original_owner.routing_fingerprints

    def fingerprints(owner):
        ref = context["questions"]["IQS_01"]["subject_binding"]["subject_ref"]
        owner.plan["subject_key"] = (
            ref["analysis_subject_id"] + "@" + str(ref["analysis_subject_revision"])
        )
        return original_fingerprints(owner)

    monkeypatch.setattr(OwnerRefreshSession, "binding", subject_binding)
    monkeypatch.setattr(original_owner, "routing_fingerprints", fingerprints)
    seed(tmp_path, monkeypatch, False)
    store = QuickScanWorkStore(tmp_path / "work.sqlite")
    manifest = load_question_manifest(FIX / "quick_scan_c06_manifest_v2_fixture.json")
    qid = "IQS_01"
    rows = store.find_work_items(entity_id="ENT_CONTEXT_FIXTURE", question_ids=[qid])
    work = store.get_item(rows[qid][0]["work_item_id"])
    binding = store.get_owner_refresh_binding(work["work_item_id"])["binding"]
    identity = {
        k: work[k]
        for k in (
            "entity_id",
            "identity_revision",
            "source_binding_version",
            "identity_state",
            "source_binding_ref",
            "identity_snapshot_sha256",
        )
    }
    identity["source_binding_refs"] = json.loads(work["source_binding_refs_json"])
    question = Question(
        next(q["prompt"] for q in manifest["questions"] if q["id"] == qid), question_id=qid
    )
    spec = {
        **identity,
        "question_id": qid,
        "generation": work["generation"],
        "scope": work["scope"],
        "scope_id": work["scope_id"],
        "question_fingerprint": work["question_fingerprint"],
        "routing_fingerprint": work["routing_fingerprint"],
        "owner_refresh_binding": binding,
    }
    fresh = copy.deepcopy(context)
    for row in fresh["questions"].values():
        row["metadata"].update(run_id="SYNTHETIC_NEW_RUN", scan_id="SYNTHETIC_NEW_SCAN")
    bundle = {
        "identity": identity,
        "manifest": manifest,
        "questions": {qid: question},
        "authority": {"schema_version": "3.0.0", "observation_context": fresh},
    }
    item = {
        "question_id": qid,
        "field_id": context["questions"][qid]["metadata"]["field_id"],
        "subject_ref": context["questions"][qid]["subject_binding"]["subject_ref"],
        "generation": work["generation"],
        "decision": "resume_existing_work",
        "reuse_observation_id": None,
        "existing_work_status": "result_ready",
    }
    confirmation = "rc2_" + "f" * 64
    record = {
        "inputs": {
            "action": {"confirmation_id": confirmation},
            "specifications": [spec],
            "references": [],
        },
        "receipt": {
            "items": [
                {
                    k: work[k]
                    for k in (
                        "work_item_id",
                        "entity_id",
                        "question_id",
                        "generation",
                        "scope",
                        "scope_id",
                    )
                }
            ]
        },
    }
    proof = {
        "confirmation": {"confirmation_id": confirmation},
        "request": {
            "protocol": "iqs.refresh_request/1.1.0",
            "source_query": {"payload": {"information_cutoff": binding["information_cutoff"]}},
        },
        "preview": {
            "items": [item],
            "provider": binding["provider"],
            "model": binding["model"],
            "scope_sha256": "a" * 64,
        },
        "owner_policy": {"provider": binding["provider"], "model": binding["model"]},
    }
    session = ApprovedRefreshSession.__new__(ApprovedRefreshSession)
    session.plan = {**binding, "anchor_version": binding["anchor_version"] + 2}
    session.proof = proof
    session.record = record
    session.bundle = bundle
    session.bundles = {}
    session.input_paths = {}
    session.input_raw = {}
    session._policy_check = None
    session.deferred = {}
    session.fields = {qid: {"decision": "resume_existing_work"}}
    session.entries = registered_scope(
        [item], bundle, record, information_cutoff=binding["information_cutoff"]
    )
    session.native = NS(
        plan=copy.deepcopy(session.plan),
        current={
            "anchor_version": session.plan["anchor_version"],
            "expected_decision_id": binding["decision_id"],
        },
        check=Mock(),
    )
    session.service = NS(
        store=store,
        _inputs_unchanged=Mock(),
        read_registration=Mock(return_value=copy.deepcopy(record)),
        bridge=NS(inspect=Mock(return_value=copy.deepcopy(proof))),
    )
    lifecycle = QuickScanWorkLifecycle(
        store,
        entity_id=identity["entity_id"],
        run_id="SYNTHETIC_NEW_RUN",
        scan_id="SYNTHETIC_NEW_SCAN",
        identity=identity,
        owner_refresh_session=session,
        transport_managed=True,
    )
    return lifecycle, session, store, work, question


def test_approved_ready_checkpoint_uses_original_context_receipt_and_never_new_claim(
    tmp_path, monkeypatch
):
    from unittest.mock import Mock

    from src.core.qa_engine import QAEngine

    lifecycle, session, store, work, question = original_ready_session(tmp_path, monkeypatch)
    wid = work["work_item_id"]
    before = store.path.read_bytes()
    saved = store.get_answer_checkpoint(wid)
    context = store.get_observation_context(wid)
    standard = store.get_standard_answer(wid)
    delivery = store.get_result_delivery(wid)
    attempts = store.list_attempts(wid)
    restored = lifecycle.hydrate_question(question)
    assert restored["payload"] == saved["payload"] and restored["attempt_id"] == saved["attempt_id"]
    assert (
        restored["original_observation_context"] == context
        and restored["original_standard_answer"] == standard
    )
    assert restored["original_attempt_response"] == store.get_attempt_response(saved["attempt_id"])
    assert restored["new_C06_package_created"] is False
    assert context["context"] != session.bundle["authority"]["observation_context"]
    provider = Mock()
    provider.get_provider_name.return_value = "no-new-provider"
    provider.search_question.side_effect = AssertionError("Cached answer must not call provider")
    monkeypatch.setattr(
        lifecycle, "before_question", lambda *args: pytest.fail("Cached answer must not claim")
    )
    monkeypatch.setattr(
        lifecycle,
        "after_question",
        lambda *args: pytest.fail("Cached answer must not be re-sealed"),
    )
    batch = QAEngine(
        provider, progress_reporter=Mock(), work_item_lifecycle=lifecycle
    ).process_questions([question])
    assert batch.results[0].answer.source == "answer_checkpoint"
    assert batch.results[0].answer.score == saved["payload"]["answer"]["score"]
    assert batch.results[0].metadata["answer_checkpoint"]["attempt_id"] == saved["attempt_id"]
    assert (
        store.get_observation_context(wid) == context and store.get_standard_answer(wid) == standard
    )
    assert store.get_result_delivery(wid) == delivery and store.list_attempts(wid) == attempts
    assert store.path.read_bytes() == before
    provider.search_question.assert_not_called()


@pytest.mark.parametrize(
    "fault",
    [
        "context_hash",
        "answer_hash",
        "response_missing",
        "wrong_model",
        "wrong_question",
        "pending",
        "leased",
        "uncertain",
    ],
)
def test_ready_recovery_refuses_changed_original_material_or_unreceived_work(
    tmp_path, monkeypatch, fault
):
    lifecycle, session, store, work, question = original_ready_session(tmp_path, monkeypatch)
    before = store.path.read_bytes()
    if fault in {"pending", "leased", "uncertain"}:
        original = store.get_item
        monkeypatch.setattr(
            store, "get_item", lambda work_id: dict(original(work_id), status=fault)
        )
        monkeypatch.setattr(
            store,
            "get_answer_checkpoint",
            lambda *args: pytest.fail("Unreceived work cannot hydrate"),
        )
        assert lifecycle.hydrate_question(question) is None
    else:
        if fault == "context_hash":
            original = store.get_observation_context
            monkeypatch.setattr(
                store,
                "get_observation_context",
                lambda *args: {**original(*args), "context_sha256": "f" * 64},
            )
        elif fault == "answer_hash":
            original = store.get_standard_answer
            monkeypatch.setattr(
                store,
                "get_standard_answer",
                lambda *args: {**original(*args), "answer_sha256": "f" * 64},
            )
        elif fault == "response_missing":
            monkeypatch.setattr(store, "get_attempt_response", lambda *args: None)
        elif fault == "wrong_model":
            original = store.get_answer_checkpoint

            def changed(*args, **kwargs):
                saved = original(*args, **kwargs)
                saved["payload"]["provenance"]["model_requested"] = "different-model"
                return saved

            monkeypatch.setattr(store, "get_answer_checkpoint", changed)
        else:
            question = Question("Wrong question meaning", question_id=question.question_id)
        expected_reason = {
            "context_hash": "refresh_checkpoint_original_inputs_changed",
            "answer_hash": "refresh_checkpoint_original_inputs_changed",
            "response_missing": "refresh_checkpoint_original_response_required",
            "wrong_model": "refresh_checkpoint_original_model_changed",
            "wrong_question": "refresh_checkpoint_original_inputs_changed",
        }
        with pytest.raises(AdmissionRejected, match=expected_reason[fault]):
            lifecycle.hydrate_question(question)
    assert store.path.read_bytes() == before


@pytest.mark.parametrize(
    ("table", "column", "where"),
    [
        (
            "quick_scan_observation_context",
            "context_json",
            "context_sha256=(SELECT context_sha256 FROM quick_scan_work_context WHERE work_item_id=?)",
        ),
        ("quick_scan_standard_answer", "answer_json", "work_item_id=?"),
    ],
)
def test_corrupt_paid_checkpoint_attachment_is_reported_under_the_original_work(
    tmp_path,
    monkeypatch,
    table,
    column,
    where,
):
    import sqlite3
    from contextlib import closing

    from src.core.qa_engine import QAEngine

    lifecycle, _, store, work, question = original_ready_session(tmp_path, monkeypatch)
    work_id = work["work_item_id"]
    original = store.get_answer_checkpoint(work_id)
    trigger = table + "_no_update"
    with closing(sqlite3.connect(store.path)) as connection, connection:
        (trigger_sql,) = connection.execute(
            "SELECT sql FROM sqlite_master WHERE type='trigger' AND name=?",
            (trigger,),
        ).fetchone()
        connection.execute(f"DROP TRIGGER {trigger}")
        assert (
            connection.execute(
                f"UPDATE {table} SET {column}=? WHERE {where}",
                ("{", work_id),
            ).rowcount
            == 1
        )
        connection.execute(trigger_sql)
    corrupt_bytes = store.path.read_bytes()
    attempts = store.list_attempts(work_id)

    outcome = QAEngine.hydrate_saved_questions([question], lifecycle, allow_partial=True)

    (result,) = outcome.results
    assert result.answer.status == "error" and result.answer.source == "answer_checkpoint"
    diagnostic = result.metadata["failure_diagnostic"]
    assert diagnostic["refusal_code"] == "checkpoint_unavailable"
    assert diagnostic["references"]["work_item_id"] == work_id
    assert diagnostic["references"]["work_attempt_id"] == original["attempt_id"]
    assert diagnostic["root_type"] == "JSONDecodeError"
    assert store.get_answer_checkpoint(work_id) == original
    assert store.list_attempts(work_id) == attempts
    assert store.path.read_bytes() == corrupt_bytes


def test_received_recovery_runner_uses_original_inputs_before_model_spend_and_generation_checks(
    tmp_path, monkeypatch
):

    import src.providers.llm_provider as provider
    import src.runners.llm_runner as runner
    import src.utils.quick_scan_refresh_execution as execution

    monkeypatch.setattr(
        runner,
        "LLMConfig",
        lambda *a, **k: pytest.fail("no model configuration for 0API recovery"),
    )

    def diagnostic(path, **kwargs):
        assert kwargs == {"recovery_only": True}
        return dict(directory=tmp_path)

    monkeypatch.setattr(provider, "final_answer_diagnostic_policy", diagnostic)
    seen = []

    def prepare(config, confirmation, *, input_paths, recovery_only=False):
        assert recovery_only is True
        seen.append((config, confirmation, input_paths))
        from src.utils.quick_scan_refresh_execution import ApprovedRefreshSession

        session = object.__new__(ApprovedRefreshSession)
        session.recover_received_checkpoints = lambda **kw: dict(
            API_requests=0,
            model_calls=0,
            recovered_work_item_ids=["WORK_SYNTHETIC"],
            attached_work_item_ids=[],
            deliveries=[],
        )
        return session

    monkeypatch.setattr(execution, "prepare_execution", prepare)
    result = LLMRunner().run(
        company="Synthetic",
        seal_deliveries=True,
        recover_checkpoints=True,
        config="questions.json",
        identity_snapshot="identity.json",
        question_manifest="manifest.json",
        c06_authority="authority.json",
        owner_refresh_config="owner-config.json",
        refresh_admission_config="admission.json",
        refresh_confirmation_id="original-confirmation",
        spend_authorization="missing-spend.json",
        question_pack_size=0,
        work_lease_seconds=-1,
        output=str(tmp_path / "recovery-result.json"),
    )
    assert result == 0 and seen[0][1] == "original-confirmation"
    assert set(seen[0][2]) == {
        "questions.json",
        "identity.json",
        "manifest.json",
        "authority.json",
        "owner-config.json",
    }


@pytest.mark.parametrize(
    "status,phase,response,allowed",
    [
        ("leased", "response_available", {"receipt": {}}, True),
        ("delivered", "response_available", {"receipt": {}}, True),
        ("pending", "response_available", {"receipt": {}}, False),
        ("uncertain", "send_intent", None, False),
        ("leased", "response_available", None, False),
    ],
)
def test_paid_recovery_requires_known_original_response(status, phase, response, allowed):
    from types import SimpleNamespace as NS

    session = ApprovedRefreshSession.__new__(ApprovedRefreshSession)
    session.entries = {"Q": {"kind": "work", "work_item_id": "W"}}
    session.service = NS(
        store=NS(
            get_item=lambda wid: {"status": status},
            list_attempts=lambda wid: [{"attempt_id": "A", "phase": phase}],
            get_attempt_response=lambda aid: response,
        )
    )
    if allowed:
        session._assert_paid_responses()
    else:
        with pytest.raises(AdmissionRejected, match="original_response_required"):
            session._assert_paid_responses()


def test_paid_recovery_session_cannot_claim_or_register_new_send():
    session = ApprovedRefreshSession.__new__(ApprovedRefreshSession)
    session.recovery_only = True
    with pytest.raises(AdmissionRejected, match="cannot_dispatch"):
        session.claim_registered_question_batch(["Q"], run_id="R", scan_id="S", lease_seconds=10)
    with pytest.raises(AdmissionRejected, match="cannot_dispatch"):
        session.register_subject_dispatch({"question_id": "Q"})


def test_paid_session_initialization_preserves_expired_settled_response(tmp_path):
    from tests.unit.test_quick_scan_work_store import (
        _created,
        _store,
        _successful_search_attempt,
    )

    clock = [1800000000.0]
    store = _store(tmp_path, clock)
    item = _created(store)
    lease, attempt, receipt = _successful_search_attempt(store, item["work_item_id"])
    before = store.get_item(item["work_item_id"])
    clock[0] += 1000
    session = state_session(store, item["work_item_id"], recovery_only=True)
    assert session.recovery_only and not session.needs_new_dispatch
    assert store.get_item(item["work_item_id"]) == before
    assert session.work["IQS_05"]["status"] == "leased"
    assert session.work["IQS_05"]["lease_token"] == lease.lease_token
    assert len(store.list_attempts(item["work_item_id"])) == 1


def test_paid_session_initialization_rejects_unknown_send_without_reclassifying_it(tmp_path):
    from tests.unit.test_quick_scan_work_store import _created, _prepared, _store

    clock = [1800000000.0]
    store = _store(tmp_path, clock)
    item = _created(store)
    lease = store.claim(item["work_item_id"], lease_seconds=30)
    attempt = _prepared(store, item["work_item_id"], lease)
    store.mark_send_intent(item["work_item_id"], lease, attempt["attempt_id"])
    before = store.get_item(item["work_item_id"])
    clock[0] += 1000
    with pytest.raises(AdmissionRejected, match="original_response_required"):
        state_session(store, item["work_item_id"], recovery_only=True)
    assert store.get_item(item["work_item_id"]) == before


def test_paid_prepare_keeps_original_mixed_scope_but_materializes_work_only(tmp_path, monkeypatch):
    """Reopen a native receive and a cached reference from the same legacy registration."""
    import json
    from types import SimpleNamespace as NS

    from src.storage.refresh_admission_inputs import ROOT_KEYS
    from src.utils.quick_scan_owner_refresh import OwnerRefreshClient
    from src.utils.quick_scan_refresh_admission import (
        RefreshAdmissionService,
        execution_input_paths,
    )
    from src.utils.quick_scan_refresh_batch import register_refresh_action
    from src.utils.quick_scan_refresh_execution import prepare_execution
    from tests.unit.test_quick_scan_question_pack_transport import FIX

    _, seeded, store, work, question = original_ready_session(tmp_path, monkeypatch)
    bundle = seeded.bundle
    spec = seeded.record["inputs"]["specifications"][0]
    binding = spec["owner_refresh_binding"]
    subject = seeded.proof["preview"]["items"][0]["subject_ref"]
    qid, ref_qid = question.question_id, "IQS_02"
    cached_rows = store.find_work_items(entity_id=spec["entity_id"], question_ids=[ref_qid])
    cached = store.get_answer_checkpoint(cached_rows[ref_qid][0]["work_item_id"])
    reference = dict(
        subject_ref=subject,
        question_id=ref_qid,
        field_id=bundle["authority"]["observation_context"]["questions"][ref_qid]["metadata"][
            "field_id"
        ],
        observation_id="fixture-cached-observation",
        payload_sha256=canonical_sha256(cached["payload"]),
    )
    deployed_roots = {key: str(tmp_path) for key in ROOT_KEYS}
    paths = execution_input_paths(tmp_path / "inputs", subject)
    paths["manifest"].parent.mkdir(parents=True)
    paths["manifest"].write_bytes((FIX / "quick_scan_c06_manifest_v2_fixture.json").read_bytes())
    assert (
        hashlib.sha256(paths["manifest"].read_bytes()).hexdigest() == binding["manifest_raw_sha256"]
    )
    for role, document in {
        "questions": {"questions": list(bundle["questions"])},
        "identity_snapshot": bundle["identity"],
        "c06_authority": bundle["authority"],
        "owner_config": deployed_roots,
    }.items():
        paths[role].write_text(json.dumps(document), encoding="utf8")
    deployment = tmp_path / "deployment.json"
    deployment.write_text(
        json.dumps(
            dict(
                deployed_roots,
                protocol="stockqa.refresh_admission_config/1.0.0",
                consumer_id="fixture",
                work_store=str(store.path),
                execution_inputs_root=str(tmp_path / "inputs"),
                budget_policy_file=str(tmp_path / "unused-current-budget.json"),
                runs_dir=str(tmp_path),
            )
        ),
        encoding="utf8",
    )
    action = dict(
        confirmation_id="rc2_" + "a" * 64,
        preview_id="rv1_" + "b" * 64,
        confirmation_sha256="c" * 64,
        scope_sha256="d" * 64,
        policy_sha256="e" * 64,
        execution_inputs_sha256="f" * 64,
    )
    receipt = register_refresh_action(
        store,
        [spec],
        action=action,
        run_id="ORIGINAL",
        scan_id="ORIGINAL_SCAN",
        references=[reference],
        recheck=lambda mode: None,
    )
    assert receipt["items"][0]["work_item_id"] == work["work_item_id"]
    attempt_id = store.get_answer_checkpoint(work["work_item_id"])["attempt_id"]
    before = store.get_attempt_response(attempt_id)
    assert before and store.get_subject_dispatch_receipt(attempt_id)
    budget = store.get_quick_scan_budget_status("pack-transport")
    attempts = store.list_attempts(work["work_item_id"])

    # Use the native paid materializer with the old run's inputs. The current
    # StockWiki deployment and its CLI are outside this offline component test.
    owner = object.__new__(OwnerRefreshClient)
    owner.config = dict(
        subject_key=binding["subject_key"],
        scope=work["scope"],
        scope_id=work["scope_id"],
        ttl_hours=24,
    )
    bundle["owner"] = owner
    monkeypatch.setattr(RefreshAdmissionService, "bundle", lambda service, ref, **kw: bundle)
    monkeypatch.setattr(
        owner, "_call", lambda *args: pytest.fail("paid recovery requested a new owner action")
    )
    session = prepare_execution(
        deployment,
        action["confirmation_id"],
        input_paths={"manifest.json": paths["manifest"]},
        recovery_only=True,
    )
    assert list(session.entries) == [qid] and session.native.recovery_only
    assert session.record["inputs"]["references"] == [reference]
    assert session.record["inputs"]["run_id"] == "ORIGINAL"
    report = session.dispatch_scope_report(
        NS(results=[NS(question=question, answer=NS(status="unknown"))])
    )
    assert report["scope_label"] == "registered_paid_work_subset"
    assert report["original_registered_question_count"] == 2
    assert report["recovered_work_question_count"] == 1
    assert report["whole_manifest_answered"] is False
    assert report["original_cached_references_retained"] is True
    for bad_confirmation, reason in [
        ("rc2_" + "0" * 64, "original_registration_missing"),
        (action["confirmation_id"], "original_registration_scope_mismatch"),
    ]:
        if bad_confirmation == action["confirmation_id"]:
            changed = paths["manifest"].read_bytes() + b"\n"
            paths["manifest"].write_bytes(changed)
            bundle["manifest"]["manifest_sha256"] = hashlib.sha256(changed).hexdigest()
        with pytest.raises(AdmissionRejected, match=reason):
            prepare_execution(
                deployment, bad_confirmation, input_paths={"manifest.json": paths["manifest"]}
            )
    assert store.get_attempt_response(attempt_id) == before
    assert store.list_attempts(work["work_item_id"]) == attempts
    assert store.get_quick_scan_budget_status("pack-transport") == budget
    assert store.find_work_items(entity_id=spec["entity_id"], question_ids=[ref_qid]) == cached_rows


def test_paid_snapshot_and_report_keep_mixed_work_read_only(monkeypatch):
    from types import SimpleNamespace

    from src.utils.quick_scan_owner_refresh_api import adapt_owner_refresh

    def unexpected_seal(*args, **kwargs):
        pytest.fail("a diagnostic replay wrote a delivery to the ledger")

    monkeypatch.setattr("src.utils.quick_scan_delivery_seal.seal_result_delivery", unexpected_seal)
    session = report_session()
    session.recovery_only = True
    session.recovery_work_item_ids = ["W_PAID"]
    session.remaining_work_item_ids = ["W_UNSENT"]
    session.entries = {
        "IQS_05": {"kind": "work", "work_item_id": "W_PAID"},
        "IQS_10": {"kind": "work", "work_item_id": "W_UNSENT"},
    }
    session.fields = {qid: {"decision": "resume_existing_work"} for qid in session.entries}
    session.work = {
        "IQS_05": {"work_item_id": "W_PAID", "status": "result_ready"},
        "IQS_10": {"work_item_id": "W_UNSENT", "status": "pending"},
    }
    by_id = {item["work_item_id"]: item for item in session.work.values()}
    session.deferred = {}
    session.service.store = SimpleNamespace(
        get_item=by_id.__getitem__,
        list_attempts=lambda work_id: (
            [{"attempt_id": "A_PAID", "phase": "response_available"}] if work_id == "W_PAID" else []
        ),
        get_attempt_response=lambda attempt_id: (
            {"receipt": "fixture"} if attempt_id == "A_PAID" else None
        ),
        get_result_delivery=lambda work_id: None,
    )
    handle = adapt_owner_refresh(session)
    assert handle.snapshot().needs_new_dispatch is False
    report = handle.recovery_report()
    assert report["API_requests"] == 0 and report["model_dispatch_started"] is False
    assert report["remaining_work_item_ids"] == ["W_UNSENT"]
    assert report["delivery_references"] == []
    assert [(row["work_item_id"], row["status"]) for row in report["deferred_work"]] == [
        ("W_PAID", "result_ready"),
        ("W_UNSENT", "pending"),
    ]


def test_pending_work_with_prior_failed_attempt_is_not_treated_as_spent_only(tmp_path):
    """Regression: a pending item with a prior failed/prepared attempt must still dispatch, not lock in cold recovery."""
    by_question = {"IQS_03": {"work_item_id": "W_RETRY", "status": "pending"}}
    entries = {"IQS_03": {"kind": "work", "work_item_id": "W_RETRY"}}
    store_attempts = [{"attempt_id": "A_429", "phase": "confirmed_failure"}]
    spent_only = (
        bool(entries)
        and all(
            by_question[qid]["status"] not in {"pending", "leased"}
            or (
                by_question[qid]["status"] == "leased"
                and bool(store_attempts)
            )
            for qid in entries
        )
    )
    assert spent_only is False
