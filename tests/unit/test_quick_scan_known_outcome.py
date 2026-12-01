"""Synthetic settled native receipts and fixture-only owner authority; zero HTTP.

No fixture here represents a real owner approval, company answer or gold label.
The existing store/subject dispatcher/budget APIs create every normal control.
"""

import copy
import hashlib
import json
import sqlite3
from contextlib import closing, contextmanager
from datetime import datetime, timezone
from pathlib import Path

import pytest

from src.utils import quick_scan_subject_journal as subject
from src.utils.quick_scan_refresh_inspect import inspect_refresh
from src.utils.quick_scan_result_outbox import canonical_sha256
from src.utils.quick_scan_work_store import (
    SCHEMA_VERSION,
    Lease,
    LeaseFencedError,
    QuickScanWorkStore,
    WorkConflictError,
)
from tests.c06_legacy_fixture import remove_c06_additions
from tests.unit.test_c06_subject_send import receipt as subject_receipt
from tests.unit.test_c06_subject_send import v2
from tests.unit.test_quick_scan_question_pack_store import (
    _mark,
    _policy,
    _prepare,
    _receipt,
)

PROFILE = "iqs.refresh.native-currency/1.0.0"


def authority(*, bad=False, revoke=False):
    from src.utils.quick_scan_known_outcome_journal import (
        OwnerWorkDecisionAuthority,
        OwnerWorkDecisionGrant,
    )

    class FixtureAuthority(OwnerWorkDecisionAuthority):
        """Test double only; production must use the configured owner adapter."""

        calls = 0

        def authorize(self, request):
            self.calls += 1
            if revoke:
                raise PermissionError("synthetic revoked decision")
            return OwnerWorkDecisionGrant(
                owner_store_id="synthetic-owner",
                principal_id="synthetic-operator",
                confirmation_id="rc1_" + "a" * 64,
                action_id="synthetic-action",
                request_sha256="0" * 64 if bad else canonical_sha256(request),
                confirmed_at="2027-01-15T08:00:00Z",
            )

    return FixtureAuthority()


def fixture(
    tmp_path,
    *,
    response_status="length",
    outcome="response_available",
    cost=0.02,
    freeze=True,
    currency="CNY",
):
    clock = [1800000000.0]
    store = QuickScanWorkStore(tmp_path / "work.sqlite", clock=lambda: clock[0])
    context = v2()
    qids = list(context["questions"])[:3]
    members = []
    for qid in qids:
        row = context["questions"][qid]
        meta = row["metadata"]
        item = store.create_or_attach(
            entity_id=meta["entity_id"],
            question_id=qid,
            generation=1,
            scope=meta["scope"],
            scope_id=meta["entity_id"],
            identity_revision=1,
            source_binding_version=1,
            identity_state="verified",
            source_binding_ref="BND_FIXTURE",
            source_binding_refs=["BND_FIXTURE"],
            identity_snapshot_sha256=context["identity_snapshot_sha256"],
            question_fingerprint=row["work_prompt_sha256"],
            routing_fingerprint="e" * 64,
            run_id="RUN_SYNTHETIC",
            scan_id="SCAN_SYNTHETIC",
        )
        lease = store.claim(item["work_item_id"], lease_seconds=120)
        if freeze:
            store.freeze_observation_context_before_send(item["work_item_id"], lease, context)
        members.append(dict(work_item_id=item["work_item_id"], lease=lease))
    pack = _prepare(store, members)
    if freeze:
        with store.transaction() as con:
            for member in pack["members"]:
                item = store.item_in_transaction(con, member["work_item_id"])
                attempt = con.execute(
                    "SELECT * FROM attempt WHERE attempt_id=?", (member["attempt_id"],)
                ).fetchone()
                bound = subject.bound_context(con, item)
                request = subject.dispatch_request(
                    item,
                    attempt,
                    bound,
                    execution_attempt_id=pack["execution_attempt_id"],
                    provider_actual="mimo",
                    provider_prompt_sha256=pack["provider_prompt_sha256"],
                )
                original = next(m for m in members if m["work_item_id"] == member["work_item_id"])
                store.persist_subject_dispatch_receipt(
                    member["work_item_id"],
                    original["lease"],
                    member["attempt_id"],
                    subject_receipt(request),
                    expected_request=request,
                )
    policy = _policy()
    policy["budget"]["currency"] = currency
    _mark(store, pack, policy)
    now = datetime.fromtimestamp(clock[0], timezone.utc).isoformat().replace("+00:00", "Z")
    receipt = _receipt(
        response_status=response_status,
        completed_at=now,
        source_urls=["https://example.invalid/company"],
    )
    if outcome == "unknown":
        receipt.update(
            response_sha256=None,
            response_id=None,
            actual_model=None,
            http_status_code=None,
            search_status="unverified",
            response_status="unknown",
        )
    store.record_question_pack_outcome(
        pack["pack_id"],
        outcome=outcome,
        execution_receipt=receipt,
        http_status_code=receipt["http_status_code"],
        actual_cost=cost if outcome != "unknown" else None,
        cost_source_ref="synthetic-cost" if cost is not None and outcome != "unknown" else None,
    )
    return store, clock, members, pack, receipt, policy, context


def arguments(store, members, pack, receipt, *, index=0, reason="output_length", **changes):
    member = pack["members"][index]
    expected = next(m["lease"] for m in members if m["work_item_id"] == member["work_item_id"])
    value = dict(
        attempt_id=member["attempt_id"],
        expected_lease=expected,
        receipt_sha256=store.get_attempt_response(member["attempt_id"])["receipt_sha256"],
        request_payload_sha256=receipt["request_payload_sha256"],
        reason=reason,
        owner_authority=authority(),
        idempotency_key="resolve-fixture-" + str(index),
        diagnostic=None,
    )
    value.update(changes)
    return value


def resolve(store, members, pack, receipt, **changes):
    index = changes.get("index", 0)
    return store.resolve_known_response(
        pack["members"][index]["work_item_id"],
        **arguments(store, members, pack, receipt, **changes),
    )


def immutable(store):
    with closing(store._connect()) as con:
        return {
            t: [tuple(row) for row in con.execute("SELECT * FROM " + t)]
            for t in (
                "attempt",
                "quick_scan_attempt_response",
                "quick_scan_question_pack",
                "quick_scan_question_pack_member",
                "quick_scan_question_pack_outcome",
                "quick_scan_budget_attempt",
                "quick_scan_budget_terminal",
                "answer_checkpoint",
            )
        }


def test_settled_length_closes_only_one_logical_member_preserving_original_physical_cost(tmp_path):
    store, clock, members, pack, receipt, policy, _ = fixture(tmp_path)
    clock[0] += 121  # fixture clock only; production method reads real current clock.
    before = immutable(store)
    status = store.get_quick_scan_budget_status("pack-policy")
    saved = resolve(store, members, pack, receipt)
    assert saved["request"]["kind"] == "known_response_resolution"
    assert (
        saved["request"]["physical"]["budget_attempt_id"]
        == store.get_question_pack(pack["pack_id"])["budget_attempt_id"]
    )
    assert store.get_item(members[0]["work_item_id"])["status"] == "failed"
    assert store.get_item(members[1]["work_item_id"])["status"] == "leased"
    assert immutable(store) == before
    assert store.get_quick_scan_budget_status("pack-policy") == status
    assert store.get_answer_checkpoint(members[0]["work_item_id"]) is None
    again = QuickScanWorkStore(store.path, clock=lambda: clock[0])
    clock[0] += 30
    assert resolve(again, members, pack, receipt) == saved
    assert again.list_attempts(members[0]["work_item_id"])[0]["phase"] == "response_available"


def test_active_lease_cannot_be_taken_over_even_by_fixture_authority(tmp_path):
    store, clock, members, pack, receipt, _, _ = fixture(tmp_path)
    before = store.path.read_bytes()
    with pytest.raises(LeaseFencedError, match="active_lease"):
        resolve(store, members, pack, receipt)
    assert store.path.read_bytes() == before
    assert store.get_item(members[0]["work_item_id"])["lease_expires_at"] == clock[0] + 120


@pytest.mark.parametrize(
    "fault",
    [
        "lease-token",
        "epoch",
        "attempt",
        "receipt",
        "payload",
        "reason",
        "approval-dict",
        "wrong-grant",
        "revoked",
        "missing-context",
    ],
)
def test_resolution_rejects_unbound_or_unauthorized_inputs_atomically(tmp_path, fault):
    store, clock, members, pack, receipt, _, _ = fixture(
        tmp_path, freeze=fault != "missing-context"
    )
    clock[0] += 121
    kwargs = {}
    if fault == "lease-token":
        kwargs["expected_lease"] = Lease("different", members[0]["lease"].lease_epoch)
    if fault == "epoch":
        kwargs["expected_lease"] = Lease(members[0]["lease"].lease_token, 2)
    if fault == "attempt":
        kwargs["attempt_id"] = pack["members"][1]["attempt_id"]
    if fault == "receipt":
        kwargs["receipt_sha256"] = "0" * 64
    if fault == "payload":
        kwargs["request_payload_sha256"] = "0" * 64
    if fault == "reason":
        kwargs["reason"] = "provider_error"
    if fault == "approval-dict":
        kwargs["owner_authority"] = {"approved": True}
    if fault == "wrong-grant":
        kwargs["owner_authority"] = authority(bad=True)
    if fault == "revoked":
        kwargs["owner_authority"] = authority(revoke=True)
    before = store.path.read_bytes()
    with pytest.raises((ValueError, RuntimeError, PermissionError, TypeError)):
        resolve(store, members, pack, receipt, **kwargs)
    assert store.path.read_bytes() == before


def test_known_response_requires_settled_completed_physical_outcome(tmp_path):
    store, clock, members, pack, receipt, _, _ = fixture(tmp_path, cost=None)
    clock[0] += 121
    before = store.path.read_bytes()
    with pytest.raises(WorkConflictError, match="physical_not_settled"):
        resolve(store, members, pack, receipt)
    assert store.path.read_bytes() == before
    assert store.get_quick_scan_budget_status("pack-policy")["reserved_micros"] > 0


def test_unknown_send_never_becomes_known_response_or_retry(tmp_path):
    store, clock, members, pack, receipt, _, _ = fixture(tmp_path, outcome="unknown")
    clock[0] += 121
    before = store.path.read_bytes()
    # Deliberately supply fabricated hashes: the method must re-read owner data.
    with pytest.raises(WorkConflictError):
        store.resolve_known_response(
            members[0]["work_item_id"],
            attempt_id=pack["members"][0]["attempt_id"],
            expected_lease=members[0]["lease"],
            receipt_sha256="f" * 64,
            request_payload_sha256="e" * 64,
            reason="output_length",
            owner_authority=authority(),
            idempotency_key="unknown-denied",
        )
    with pytest.raises(WorkConflictError):
        store.record_owner_retry_decision(
            members[0]["work_item_id"],
            purpose="retry_unusable_answer",
            retry_after_seconds=0,
            owner_authority=authority(),
            idempotency_key="retry-denied",
        )
    assert store.path.read_bytes() == before
    assert store.get_quick_scan_budget_status("pack-policy")["reserved_micros"] == 1000000


def test_completed_invalid_answer_requires_bound_owner_validation_diagnostic(tmp_path):
    store, clock, members, pack, receipt, _, _ = fixture(tmp_path, response_status="completed")
    clock[0] += 121
    with pytest.raises(WorkConflictError):
        resolve(store, members, pack, receipt)
    with pytest.raises(WorkConflictError):
        resolve(store, members, pack, receipt, reason="answer_validation_rejected")
    response = store.get_attempt_response(pack["members"][0]["attempt_id"])
    diagnostic = dict(
        code="standard_answer_invalid",
        artifact_ref="synthetic-validation.json",
        artifact_sha256="a" * 64,
        response_sha256=response["response_sha256"],
    )
    saved = resolve(
        store, members, pack, receipt, reason="answer_validation_rejected", diagnostic=diagnostic
    )
    assert saved["request"]["diagnostic"] == diagnostic
    assert store.list_attempts(members[0]["work_item_id"])[0]["failure_category"] is None
    assert store.get_answer_checkpoint(members[0]["work_item_id"]) is None


def test_durable_retry_uses_decision_clock_without_resetting_budget_or_creating_generation(
    tmp_path,
):
    store, clock, members, pack, receipt, _, _ = fixture(tmp_path)
    clock[0] += 121
    resolved = resolve(store, members, pack, receipt)
    before = immutable(store)
    clock[0] += 10
    kwargs = dict(
        purpose="retry_unusable_answer",
        retry_after_seconds=60,
        owner_authority=authority(),
        idempotency_key="retry-control",
    )
    saved = store.record_owner_retry_decision(members[0]["work_item_id"], **kwargs)
    retry_at = datetime.fromisoformat(saved["next_retry_at"].replace("Z", "+00:00")).timestamp()
    assert retry_at == clock[0] + 60
    assert saved["request"]["source_resolution_id"] == resolved["decision_id"]
    assert saved["request"]["target_generation"] == 2
    assert immutable(store) == before
    entity = store.get_item(members[0]["work_item_id"])["entity_id"]
    qid = pack["members"][0]["question_id"]
    p = store.owner_refresh_projection(
        entity_id=entity,
        question_ids=[qid],
        scope_bindings={qid: dict(scope="entity", scope_id=entity)},
        include_owner_decisions=True,
    )
    assert p[qid]["next_retry_at"] == saved["next_retry_at"]
    assert p[qid]["retry_decision_id"] == saved["decision_id"]
    reopened = QuickScanWorkStore(store.path, clock=lambda: clock[0])
    clock[0] += 30
    assert reopened.record_owner_retry_decision(members[0]["work_item_id"], **kwargs) == saved
    assert reopened.get_owner_retry_decision(members[0]["work_item_id"]) == saved
    assert len(reopened.find_work_items(entity_id=entity, question_ids=[qid])) == 1
    with pytest.raises(WorkConflictError):
        reopened.record_owner_retry_decision(
            members[0]["work_item_id"], **{**kwargs, "retry_after_seconds": 0}
        )


@pytest.mark.parametrize("delay", [-1, True, float("nan"), float("inf"), 86401, "60"])
def test_retry_delay_cannot_be_past_or_non_numeric(tmp_path, delay):
    store, clock, members, pack, receipt, _, _ = fixture(tmp_path)
    clock[0] += 121
    resolve(store, members, pack, receipt)
    before = store.path.read_bytes()
    with pytest.raises((ValueError, TypeError)):
        store.record_owner_retry_decision(
            members[0]["work_item_id"],
            purpose="retry_unusable_answer",
            retry_after_seconds=delay,
            owner_authority=authority(),
            idempotency_key="invalid-delay",
        )
    assert store.path.read_bytes() == before


def test_independent_comparison_after_owner_resolution_does_not_relabel_invalid_as_scored(tmp_path):
    store, clock, members, pack, receipt, _, _ = fixture(tmp_path)
    clock[0] += 121
    resolve(store, members, pack, receipt)
    before = immutable(store)
    saved = store.record_owner_retry_decision(
        members[0]["work_item_id"],
        purpose="comparison",
        retry_after_seconds=0,
        owner_authority=authority(),
        idempotency_key="comparison-independent",
        comparison_controls=dict(pack_size=1, thinking_enabled=True, max_output_tokens=32768),
    )
    assert saved["request"]["source_checkpoint_sha256"] is None
    assert saved["request"]["source_resolution_id"] is not None
    assert saved["request"]["requires_prior_delivery"] is False
    assert store.get_item(members[0]["work_item_id"])["status"] == "failed"
    assert store.get_answer_checkpoint(members[0]["work_item_id"]) is None
    assert immutable(store) == before


def save_synthetic_standard(
    store, members, pack, receipt, context, *, status="insufficient_evidence"
):
    member = pack["members"][0]
    qid = member["question_id"]
    body = dict(
        question_id=qid,
        response_kind="score",
        status=status,
        score=None if status != "scored" else 8,
        summary="Synthetic test answer, no real company accuracy claim.",
        information_as_of="2026-09-01",
        period_start="2026-01-01",
        period_end="2026-06-30",
        basis="current",
        trend="stable",
        confidence="medium",
        metrics=[],
        items=[],
        evidence=[
            dict(
                id="e1",
                title="Synthetic fixture source",
                url="https://example.invalid/company",
                published_at="2026-09-01",
                claim="Synthetic fixture claim only.",
            )
        ],
        counterevidence="Synthetic missing detail.",
        watch_triggers=["Synthetic trigger"],
        missing_fields=["Synthetic missing detail"],
        coverage=dict(status="partial", reason="Synthetic fixture coverage only."),
    )
    answer = dict(
        entity_id=context["questions"][qid]["metadata"]["entity_id"],
        question_id=qid,
        status=body["status"],
        score=body["score"],
        description=body["summary"],
    )
    return store.save_answer_checkpoint(
        member["work_item_id"],
        members[0]["lease"],
        member["attempt_id"],
        answer=answer,
        execution_receipt=receipt,
        observation_context=context,
        standard_answer=body,
    )


@pytest.mark.parametrize("purpose", ["comparison", "retry_unknown_answer"])
def test_lawful_unknown_records_distinct_owner_intent_and_keeps_delivery_required(
    tmp_path, purpose
):
    store, clock, members, pack, receipt, _, context = fixture(
        tmp_path, response_status="completed"
    )
    checkpoint = save_synthetic_standard(store, members, pack, receipt, context)
    before = immutable(store)
    kwargs = dict(
        purpose=purpose,
        retry_after_seconds=30,
        owner_authority=authority(),
        idempotency_key="lawful-" + purpose,
    )
    if purpose == "comparison":
        kwargs["comparison_controls"] = dict(
            pack_size=1, thinking_enabled=True, max_output_tokens=32768
        )
    result = store.record_owner_retry_decision(members[0]["work_item_id"], **kwargs)
    assert result["request"]["source_checkpoint_sha256"] == checkpoint["payload_sha256"]
    assert result["request"]["requires_prior_delivery"] is (purpose != "comparison")
    assert result["request"]["target_generation"] == 2
    assert store.get_item(members[0]["work_item_id"])["status"] == "result_ready"
    assert (
        store.get_answer_checkpoint(members[0]["work_item_id"])["payload"]["answer"]["score"]
        is None
    )
    assert immutable(store) == before
    entity = store.get_item(members[0]["work_item_id"])["entity_id"]
    qid = pack["members"][0]["question_id"]
    projected = store.owner_refresh_projection(
        entity_id=entity,
        question_ids=[qid],
        scope_bindings={qid: dict(scope="entity", scope_id=entity)},
        include_owner_decisions=True,
    )
    assert projected[qid]["delivery_required"] is (purpose != "comparison")
    assert projected[qid]["status"] == "result_ready"
    with pytest.raises(WorkConflictError, match="existing_checkpoint"):
        resolve(store, members, pack, receipt)


@pytest.mark.parametrize(
    "fault", ["scope", "identity", "prompt", "request", "receipt", "lease_epoch"]
)
def test_current_durable_bindings_are_rechecked_not_just_caller_hashes(tmp_path, fault):
    store, clock, members, pack, receipt, _, _ = fixture(tmp_path)
    clock[0] += 121
    args = arguments(store, members, pack, receipt)
    with closing(sqlite3.connect(store.path)) as con:
        if fault == "scope":
            con.execute(
                "UPDATE work_item SET scope_id='ENT_FOREIGN' WHERE work_item_id=?",
                (members[0]["work_item_id"],),
            )
        elif fault == "identity":
            con.execute(
                "UPDATE work_item SET identity_revision=2 WHERE work_item_id=?",
                (members[0]["work_item_id"],),
            )
        else:
            field = {
                "prompt": "prompt_sha256",
                "request": "request_id",
                "receipt": "receipt_sha256",
                "lease_epoch": "lease_epoch",
            }[fault]
            value = 2 if fault == "lease_epoch" else "0" * 64
            con.execute(
                "UPDATE attempt SET " + field + "=? WHERE attempt_id=?",
                (value, pack["members"][0]["attempt_id"]),
            )
        con.commit()
    before = store.path.read_bytes()
    with pytest.raises((ValueError, RuntimeError)):
        store.resolve_known_response(members[0]["work_item_id"], **args)
    assert store.path.read_bytes() == before


def test_delegated_child_guard_prevents_network_foreign_db_and_file_writes(tmp_path):
    import os
    import subprocess
    import sys

    code = """import os,pathlib,socket,sqlite3
checks=0
for action in (lambda:socket.create_connection(('127.0.0.1',9)),
 lambda:sqlite3.connect(str(pathlib.Path(os.environ['IQS_C06_OWN']).parent/'foreign.sqlite')),
 lambda:(pathlib.Path(os.environ['IQS_C06_OWN']).parent/'foreign.txt').write_text('blocked')):
 try:action()
 except (RuntimeError,PermissionError):checks+=1
 else:raise AssertionError('guard bypass')
assert not any(k.endswith('_API_KEY') for k in os.environ)
assert checks==3
print('3 guard refusals')
print('guard-child-pid',os.getpid())
"""
    owned = tmp_path / "owned"
    owned.mkdir()
    guard = Path(__file__).resolve().parents[1] / "fixtures" / "delegated_guard"
    env = {
        key: value
        for key, value in os.environ.items()
        if key.upper() in {"SYSTEMROOT", "WINDIR", "PATH", "PATHEXT", "TEMP", "TMP"}
    }
    env.update(IQS_C06_OWN=str(owned), PYTHONPATH=str(guard))
    result = subprocess.run(
        [sys.executable, "-B", "-X", "utf8", "-c", code],
        env=env,
        capture_output=True,
        encoding="utf-8",
        timeout=15,
    )
    assert result.returncode == 0, result.stderr
    assert "3 guard refusals" in result.stdout
    child_pid = int(result.stdout.split("guard-child-pid ")[1].split()[0])
    attestation = json.loads((owned / "attestations" / f"{child_pid}.json").read_bytes())
    assert attestation["pid"] == child_pid
    assert attestation["guard_loaded"] is True
    assert attestation["refusal_counts"] == {"network": 1, "foreign_sqlite": 1, "foreign_write": 1}


@pytest.mark.parametrize("currency", ["CNY", "USD"])
def test_inspection_native_quote_preserves_currency_without_writing(tmp_path, currency):
    store, clock, members, pack, receipt, policy, _ = fixture(tmp_path, currency=currency)
    clock[0] += 121
    resolve(store, members, pack, receipt)
    store.record_owner_retry_decision(
        members[0]["work_item_id"],
        purpose="retry_unusable_answer",
        retry_after_seconds=60,
        owner_authority=authority(),
        idempotency_key="retry-quote",
    )
    entity = store.get_item(members[0]["work_item_id"])["entity_id"]
    qid = pack["members"][0]["question_id"]
    req = dict(
        entity_id=entity,
        question_ids=[qid],
        scope_bindings={qid: dict(scope="entity", scope_id=entity)},
        policy_id="pack-policy",
        route_id="route-pack",
        provider_config_ref="mimo-config",
        model="mimo-v2.6-flash",
    )
    before = store.path.read_bytes()
    result = inspect_refresh(store.path, req, policy=policy, schema_version="1.1.0")
    assert (
        result["protocol"] == "stockqa.refresh_inspection/1.1.0"
        and "contract_profile" not in result
    )
    assert result["quote"]["currency"] == currency
    assert result["quote"]["max_cost_micros"] == 1980000
    assert result["quote"]["max_http_requests"] == 19
    assert "next_retry_at" not in result["work_items"][qid]
    assert store.get_owner_retry_decision(members[0]["work_item_id"])["next_retry_at"]
    assert store.path.read_bytes() == before
    if currency == "CNY":
        with pytest.raises(ValueError):
            inspect_refresh(store.path, req, policy=policy)
    else:
        original = inspect_refresh(store.path, req, policy=policy)
        explicit = inspect_refresh(store.path, req, policy=policy, schema_version="1.0.0")
        assert original == explicit and "contract_profile" not in original


def test_journal_rows_are_immutable_and_cannot_hide_source_tampering(tmp_path):
    store, clock, members, pack, receipt, _, _ = fixture(tmp_path)
    clock[0] += 121
    resolve(store, members, pack, receipt)
    with closing(sqlite3.connect(store.path)) as con:
        with pytest.raises(sqlite3.IntegrityError):
            con.execute("DELETE FROM quick_scan_owner_work_decision")
        with pytest.raises(sqlite3.IntegrityError):
            con.execute("UPDATE quick_scan_owner_work_decision SET document_sha256='x'")
    assert (
        QuickScanWorkStore(store.path, clock=lambda: clock[0]).get_item(members[0]["work_item_id"])[
            "status"
        ]
        == "failed"
    )


def test_version18_migration_preserves_original_rows_and_does_not_backfill_decisions(tmp_path):
    store, clock, members, pack, receipt, _, _ = fixture(tmp_path)
    before = immutable(store)

    with closing(sqlite3.connect(store.path)) as con:
        remove_c06_additions(con, after_version=18)
        con.execute("PRAGMA user_version=18")
        con.commit()
    reopened = QuickScanWorkStore(store.path, clock=lambda: clock[0])
    assert immutable(reopened) == before
    assert reopened.get_owner_retry_decision(members[0]["work_item_id"]) is None
    with closing(sqlite3.connect(store.path)) as con:
        assert con.execute("PRAGMA user_version").fetchone()[0] == SCHEMA_VERSION
        assert (
            con.execute(
                "SELECT COUNT(*) FROM sqlite_master WHERE name IN ('quick_scan_work_event_no_delete','quick_scan_work_event_no_update')"
            ).fetchone()[0]
            == 2
        )
        assert con.execute("SELECT COUNT(*) FROM quick_scan_owner_work_decision").fetchone()[0] == 0


def test_public_read_only_quote_keeps_version18_compatible_without_hidden_migration(tmp_path):
    store, clock, members, pack, receipt, policy, _ = fixture(tmp_path, currency="USD")

    with closing(sqlite3.connect(store.path)) as con:
        remove_c06_additions(con, after_version=18)
        con.execute("PRAGMA user_version=18")
        con.commit()
    entity = store.get_item(members[0]["work_item_id"])["entity_id"]
    qid = pack["members"][0]["question_id"]
    request = dict(
        entity_id=entity,
        question_ids=[qid],
        scope_bindings={qid: dict(scope="entity", scope_id=entity)},
        policy_id="pack-policy",
        route_id="route-pack",
        provider_config_ref="mimo-config",
        model="mimo-v2.6-flash",
    )
    before = store.path.read_bytes()
    result = inspect_refresh(store.path, request, policy=policy)
    assert (
        result["work_items"][qid]["status"] == "leased"
        and "next_retry_at" not in result["work_items"][qid]
    )
    assert store.path.read_bytes() == before
    with closing(sqlite3.connect(store.path)) as con:
        con.execute("PRAGMA user_version=19")
        con.commit()
    before = store.path.read_bytes()
    with pytest.raises(ValueError, match="schema"):
        inspect_refresh(store.path, request, policy=policy)
    assert store.path.read_bytes() == before


@pytest.mark.parametrize(
    "response_status", ["completed", "length", "content_filter", "provider_terminal_example", None]
)
def test_neutral_owner_resolution_does_not_claim_a_specific_parser_or_financial_fault(
    tmp_path, response_status
):
    store, clock, members, pack, receipt, _, _ = fixture(tmp_path, response_status=response_status)
    clock[0] += 121
    diagnostic = dict(
        code="known_response_no_accepted_answer",
        artifact_ref="synthetic-terminal.json",
        artifact_sha256="d" * 64,
        response_sha256=store.get_attempt_response(pack["members"][0]["attempt_id"])[
            "response_sha256"
        ],
    )
    before = immutable(store)
    saved = resolve(
        store,
        members,
        pack,
        receipt,
        reason="known_response_no_accepted_answer",
        diagnostic=diagnostic,
    )
    assert saved["request"]["diagnostic"]["code"] == "known_response_no_accepted_answer"
    assert saved["request"]["physical"]["response_status"] == response_status
    assert immutable(store) == before
    assert store.get_answer_checkpoint(members[0]["work_item_id"]) is None


@pytest.mark.parametrize("response_status", ["content_filter", "provider_terminal_example", None])
def test_non_completed_response_cannot_claim_a_specific_parser_fault(tmp_path, response_status):
    """A parser diagnostic requires a completed response from the provider."""
    store, clock, members, pack, receipt, _, _ = fixture(tmp_path, response_status=response_status)
    clock[0] += 121
    for reason, code in (
        ("missing_question_answer", "missing_question_answer"),
        ("answer_validation_rejected", "standard_answer_invalid"),
    ):
        diagnostic = dict(
            code=code,
            artifact_ref="synthetic-terminal.json",
            artifact_sha256="d" * 64,
            response_sha256=store.get_attempt_response(pack["members"][0]["attempt_id"])[
                "response_sha256"
            ],
        )
        with pytest.raises(WorkConflictError, match="diagnostic_required"):
            resolve(
                store,
                members,
                pack,
                receipt,
                reason=reason,
                diagnostic=diagnostic,
            )
        clock[0] += 121


def received_recovery_fixture(tmp_path, monkeypatch, *, fault=None):
    from types import SimpleNamespace

    from src.providers.llm_provider import _capture_final_answer_diagnostic
    from src.utils.quick_scan_refresh_execution import ApprovedRefreshSession
    from tests.unit.test_c06_subject_send import MANIFEST

    store, clock, members, pack, receipt, policy, context = fixture(
        tmp_path,
        response_status="completed",
        cost=2 if fault == "budget_exhausted" else 0.02,
    )
    for member in pack["members"]:
        lease = next(m["lease"] for m in members if m["work_item_id"] == member["work_item_id"])
        store.fail_received_without_answer(
            member["work_item_id"],
            lease,
            member["attempt_id"],
            reason_code="invalid_question",
        )
    bodies = []
    for member in pack["members"]:
        qid = member["question_id"]
        body = dict(
            question_id=qid,
            response_kind="score",
            status="scored",
            score=8,
            summary="Synthetic paid response; no actual company claim.",
            information_as_of="2026-09-01",
            period_start="2026-01-01",
            period_end="2026-06-30",
            basis="current",
            trend="stable",
            confidence="medium",
            metrics=[],
            items=[],
            evidence=[
                dict(
                    id="e1",
                    title="Synthetic source",
                    url="https://example.invalid/company",
                    published_at="2026-09-01",
                    claim="Synthetic only",
                )
            ],
            counterevidence="Synthetic uncertainty",
            watch_triggers=["Synthetic change"],
            missing_fields=[],
            coverage=dict(status="partial", reason="Synthetic only"),
        )
        if fault == "bad_second_body" and len(bodies) == 1:
            body["basis"] = "not_a_valid_basis"
        bodies.append(
            dict(
                question_id=qid,
                entity_id=context["questions"][qid]["metadata"]["entity_id"],
                company_name="Synthetic fixture",
                status="scored",
                score=8,
                information_as_of="2026-09-01",
                description=body,
            )
        )
    current = store.get_question_pack(pack["pack_id"])
    trusted = dict(
        pack_id=pack["pack_id"],
        execution_attempt_id=pack["execution_attempt_id"],
        budget_attempt_id=current["budget_attempt_id"],
        members=[
            dict(
                question_id=m["question_id"],
                work_item_id=m["work_item_id"],
                work_attempt_id=m["attempt_id"],
            )
            for m in pack["members"]
        ],
    )
    capture = dict(
        directory=(tmp_path / "d").absolute(),
        max_final_answer_bytes=262144,
    )
    retained = _capture_final_answer_diagnostic(
        capture, json.dumps(dict(answers=bodies)), receipt, trusted
    )
    assert retained["status"] == "recorded"
    path = capture["directory"] / retained["artifact_name"]
    if fault in {"wrong_body_hash", "wrong_response", "wrong_members"}:
        doc = json.loads(path.read_text(encoding="utf8"))
        if fault == "wrong_body_hash":
            doc["final_answer"] += " "
        elif fault == "wrong_response":
            doc["response_id"] = "foreign_response"
        else:
            doc["original_transport"]["members"][0]["work_item_id"] = "WORK_FOREIGN"
        path.write_text(json.dumps(doc), encoding="utf8")
    entries = {
        m["question_id"]: dict(
            kind="work",
            work_item_id=m["work_item_id"],
            item=dict(question_id=m["question_id"]),
        )
        for m in pack["members"]
    }
    manifest = copy.deepcopy(MANIFEST)
    manifest["manifest_sha256"] = context["manifest_file_sha256"]
    raw = {
        "identity.json": json.dumps(dict(payload=dict(canonical_name="Synthetic fixture"))).encode()
    }
    confirmation_id = "fixture"
    record = {"inputs": {}, "receipt": {}}
    session = ApprovedRefreshSession(
        service=SimpleNamespace(
            store=store,
            read_registration=lambda identifier: (
                copy.deepcopy(record) if identifier == confirmation_id else None
            ),
        ),
        proof={"confirmation": {"confirmation_id": confirmation_id}},
        bundles={},
        bundle=dict(
            identity=dict(entity_id=bodies[0]["entity_id"]), manifest=manifest, authority={}
        ),
        record=record,
        entries=entries,
        native=SimpleNamespace(
            store=store,
            plan={},
            scope_bindings={qid: {} for qid in entries},
            fields={qid: {} for qid in entries},
        ),
        input_paths={},
        raw=raw,
        recovery_only=True,
    )
    checks = []
    checkpoint_inserts = []

    if fault == "revoked_before_commit":
        transaction = store.transaction

        def track_checkpoint(sql):
            if sql.startswith("INSERT INTO answer_checkpoint "):
                checkpoint_inserts.append(True)

        @contextmanager
        def traced_transaction():
            with transaction() as con:
                con.set_trace_callback(track_checkpoint)
                try:
                    yield con
                finally:
                    con.set_trace_callback(None)

        monkeypatch.setattr(store, "transaction", traced_transaction)

    def guard(wid, aid, *, store):
        checks.append((wid, aid))
        if fault == "revoked":
            raise PermissionError("synthetic current owner revoked")
        if checkpoint_inserts:
            raise PermissionError("synthetic current owner revoked after checkpoint insert")

    session.assert_received_checkpoint_recovery = guard  # fixture-only native port boundary
    monkeypatch.setattr(
        "src.utils.quick_scan_delivery_seal.seal_result_delivery",
        lambda store, wid, authority: dict(work_item_id=wid, action="sealed"),
    )
    clock[0] += 3600  # original member leases already closed; no extension or new lease
    return store, clock, pack, receipt, policy, session, capture, checks


def test_received_original_pack_recovers_same_attempt_after_closed_failure_without_new_spend(
    tmp_path, monkeypatch
):
    store, clock, pack, receipt, policy, session, capture, checks = received_recovery_fixture(
        tmp_path, monkeypatch
    )
    before = immutable(store)
    budget = store.get_quick_scan_budget_status("pack-policy")
    result = session.recover_received_checkpoints(capture_policy=capture)
    assert (
        result["API_requests"]
        == result["model_calls"]
        == result["new_attempts"]
        == result["new_generations"]
        == 0
    )
    assert len(result["recovered_work_item_ids"]) == len(pack["members"])
    after = immutable(store)
    for key in before:
        if key != "answer_checkpoint":
            assert after[key] == before[key]
    assert store.get_quick_scan_budget_status("pack-policy") == budget
    for member in pack["members"]:
        saved = store.get_answer_checkpoint(member["work_item_id"])
        assert (
            saved["attempt_id"] == member["attempt_id"] and saved["payload"]["answer"]["score"] == 8
        )
        assert saved["payload"]["provenance"]["response_completed_at"] == receipt["completed_at"]
        assert store.get_item(member["work_item_id"])["status"] == "result_ready"
        assert (
            store.get_standard_answer(member["work_item_id"])["answer"]["information_as_of"]
            == "2026-09-01"
        )
    assert (
        session.recover_received_checkpoints(capture_policy=capture)["recovered_work_item_ids"]
        == []
    )
    assert immutable(store) == after and checks


@pytest.mark.parametrize(
    "fault",
    [
        "wrong_body_hash",
        "wrong_response",
        "wrong_members",
        "revoked",
        "revoked_before_commit",
        "bad_second_body",
    ],
)
def test_received_original_pack_recovery_preserves_invalid_members_and_ledger(
    tmp_path, monkeypatch, fault
):
    store, clock, pack, receipt, policy, session, capture, checks = received_recovery_fixture(
        tmp_path, monkeypatch, fault=fault
    )
    before = immutable(store)
    budget = store.get_quick_scan_budget_status("pack-policy")
    if fault.startswith("revoked"):
        phase = " after checkpoint insert" if fault == "revoked_before_commit" else ""
        with pytest.raises(PermissionError, match=f"current owner revoked{phase}$"):
            session.recover_received_checkpoints(capture_policy=capture)
        assert immutable(store) == before
    else:
        result = session.recover_received_checkpoints(capture_policy=capture)
        assert result["API_requests"] == result["new_attempts"] == result["new_generations"] == 0
        if fault == "bad_second_body":
            invalid = pack["members"][1]["work_item_id"]
            assert result["remaining_work_item_ids"] == [invalid]
            assert set(result["recovered_work_item_ids"]) == {
                member["work_item_id"]
                for member in pack["members"]
                if member["work_item_id"] != invalid
            }
            assert result["recovery_errors"] == [
                {
                    "work_item_ids": [invalid],
                    "reason": "received_checkpoint_standard_member_invalid",
                }
            ]
            assert store.get_answer_checkpoint(invalid) is None
            assert store.get_item(invalid)["status"] == "failed"
            after = immutable(store)
            assert {key: value for key, value in after.items() if key != "answer_checkpoint"} == {
                key: value for key, value in before.items() if key != "answer_checkpoint"
            }
        else:
            assert result["recovered_work_item_ids"] == []
            assert set(result["remaining_work_item_ids"]) == {
                member["work_item_id"] for member in pack["members"]
            }
            assert {issue["reason"] for issue in result["recovery_errors"]} == {
                "received_checkpoint_original_body_binding_mismatch",
            }
            assert immutable(store) == before
    assert store.get_quick_scan_budget_status("pack-policy") == budget


def test_received_member_decode_failure_reaches_original_f4_without_reasking(
    tmp_path, monkeypatch, capsys
):
    import socket
    import subprocess
    import sys

    from tests.unit.test_execution_feedback_intake import _offline_env
    from tests.unit.test_quick_scan_feedback_owner import _action

    monkeypatch.chdir(tmp_path)
    outbox = tmp_path / "feedback"
    monkeypatch.setenv("RESEARCH_FEEDBACK_DIR", str(outbox))
    monkeypatch.setenv("RESEARCH_FEEDBACK_RUN_ID", "stockqa-s2-recovery")
    monkeypatch.setenv("RESEARCH_FEEDBACK_ATTEMPT_ID", "original-local-replay")

    def forbidden(*_args, **_kwargs):
        raise AssertionError("local replay must not open a provider or socket")

    monkeypatch.setattr(socket.socket, "connect", forbidden)
    monkeypatch.setattr(socket, "getaddrinfo", forbidden)
    store, _, pack, _, _, session, capture, _ = received_recovery_fixture(
        tmp_path, monkeypatch, fault="bad_second_body"
    )
    monkeypatch.setattr("src.providers.llm_provider.LLMProvider.__init__", forbidden)
    monkeypatch.setattr(
        "src.providers.llm_provider.final_answer_diagnostic_policy", lambda *a, **k: capture
    )
    monkeypatch.setattr(
        "src.utils.quick_scan_refresh_execution.prepare_execution", lambda *a, **k: session
    )
    output = tmp_path / "result.json"
    monkeypatch.setattr(
        sys,
        "argv",
        [
            "main_with_llm.py",
            "--recover-checkpoints",
            "--seal-deliveries",
            "--output",
            str(output),
            "--config",
            "questions.json",
            "--identity-snapshot",
            "identity.json",
            "--question-manifest",
            "manifest.json",
            "--c06-authority",
            "authority.json",
            "--quick-scan-owner-config",
            "owner.json",
            "--refresh-admission-config",
            "admission.json",
            "--refresh-confirmation-id",
            "fixture",
        ],
    )
    from main_with_llm import main

    budget = store.get_quick_scan_budget_status("pack-policy")
    before = immutable(store)
    assert main() == 0
    stdout, stderr = capsys.readouterr()
    result = json.loads(stdout.splitlines()[-1])
    assert result == json.loads(output.read_bytes())
    bad_member = pack["members"][1]
    assert result["status"] == "partial"
    assert result["recovery_errors"] == [
        {
            "work_item_ids": [bad_member["work_item_id"]],
            "reason": "received_checkpoint_standard_member_invalid",
        }
    ]
    assert result["API_requests"] == result["model_calls"] == result["new_attempts"] == 0
    assert result["new_generations"] == 0 and result["dispatch_started"] is False
    assert store.get_answer_checkpoint(bad_member["work_item_id"]) is None
    assert "not_a_valid_basis" not in stdout + stderr

    (marker,) = outbox.glob("*.ready")
    observation = json.loads(marker.with_suffix(".jsonl").read_bytes())
    record = json.loads(marker.with_suffix(".cause.json").read_bytes())
    diagnostic = record["diagnostic"]
    assert observation["run_id"] == "stockqa-s2-recovery"
    assert observation["attempt_id"] == "original-local-replay"
    assert diagnostic["stage"] == "owner.local.received_checkpoint.member_decode"
    assert diagnostic["references"]["work_item_id"] == bad_member["work_item_id"]
    assert diagnostic["references"]["question_id"] == bad_member["question_id"]
    assert diagnostic["references"]["work_attempt_id"] == bad_member["attempt_id"]
    assert [item["type"] for item in diagnostic["chain"]] == ["ValueError", "ValidationError"]
    assert "not_a_valid_basis" not in json.dumps(record)

    payload = {"occurrence_id": "stockqa-s2-recovery", "observation": observation}
    request = _action("reconcile", payload)
    state = tmp_path / "feedback-actions.sqlite"
    env = {**_offline_env(tmp_path), "RESEARCH_FEEDBACK_DIR": str(outbox)}
    for _ in range(2):
        cold = subprocess.run(
            [
                sys.executable,
                "-B",
                "-X",
                "utf8",
                "-m",
                "src.utils.quick_scan_feedback_owner",
                "--state",
                str(state),
                "reconcile",
            ],
            cwd=tmp_path,
            env=env,
            input=json.dumps(request).encode("ascii"),
            capture_output=True,
            timeout=30,
            check=True,
        )
        assert json.loads(cold.stdout) == {
            "state": "done",
            "result": {
                "status": "known",
                "job_status": "failed",
                "cost_state": "not_applicable",
                "evidence_ref": observation["evidence_ref"],
            },
        }
    assert not state.exists()
    assert list(outbox.glob("*.ready")) == [marker]
    assert store.get_quick_scan_budget_status("pack-policy") == budget
    after = immutable(store)
    assert {k: v for k, v in after.items() if k != "answer_checkpoint"} == {
        k: v for k, v in before.items() if k != "answer_checkpoint"
    }


def test_received_recovery_keeps_valid_members_when_one_body_is_invalid(tmp_path, monkeypatch):
    store, _, pack, _, _, session, capture, _ = received_recovery_fixture(
        tmp_path, monkeypatch, fault="bad_second_body"
    )
    first, invalid, third = [member["work_item_id"] for member in pack["members"]]
    budget = store.get_quick_scan_budget_status("pack-policy")
    result = session.recover_received_checkpoints(capture_policy=capture)
    assert set(result["recovered_work_item_ids"]) == {first, third}
    assert result["remaining_work_item_ids"] == [invalid]
    assert store.get_answer_checkpoint(invalid) is None
    for member in (pack["members"][0], pack["members"][2]):
        assert (
            store.get_answer_checkpoint(member["work_item_id"])["attempt_id"]
            == member["attempt_id"]
        )
    assert result["API_requests"] == result["new_attempts"] == 0
    assert store.get_quick_scan_budget_status("pack-policy") == budget


def test_received_recovery_ignores_unrelated_bad_captures_and_needs_no_remaining_budget(
    tmp_path, monkeypatch
):
    store, clock, pack, receipt, policy, session, capture, checks = received_recovery_fixture(
        tmp_path, monkeypatch, fault="budget_exhausted"
    )
    (capture["directory"] / ("0" * 64 + ".final.json")).write_text(
        "{broken unrelated JSON", encoding="utf8"
    )
    (capture["directory"] / ("1" * 64 + ".final.json")).write_text("[]", encoding="utf8")
    budget = store.get_quick_scan_budget_status("pack-policy")
    assert budget["spent_micros"] == budget["max_cost_micros"] and budget["reserved_micros"] == 0
    result = session.recover_received_checkpoints(capture_policy=capture)
    assert len(result["recovered_work_item_ids"]) == 3 and result["API_requests"] == 0
    assert store.get_quick_scan_budget_status("pack-policy") == budget


def test_received_recovery_rejects_later_generation_without_changing_prior_failed_work(
    tmp_path, monkeypatch
):
    store, clock, pack, receipt, policy, session, capture, checks = received_recovery_fixture(
        tmp_path, monkeypatch
    )
    old = store.get_item(pack["members"][0]["work_item_id"])
    spec = {
        k: old[k]
        for k in (
            "entity_id",
            "question_id",
            "generation",
            "scope",
            "scope_id",
            "identity_revision",
            "source_binding_version",
            "identity_state",
            "source_binding_ref",
            "identity_snapshot_sha256",
            "question_fingerprint",
            "routing_fingerprint",
        )
    }
    spec.update(
        generation=old["generation"] + 1,
        source_binding_refs=json.loads(old["source_binding_refs_json"]),
        run_id="RUN_NEW",
        scan_id="SCAN_NEW",
    )
    new = store.create_or_attach(**spec)
    before = immutable(store)
    budget = store.get_quick_scan_budget_status("pack-policy")
    result = session.recover_received_checkpoints(capture_policy=capture)
    assert result["API_requests"] == result["new_attempts"] == result["new_generations"] == 0
    old_id = old["work_item_id"]
    assert result["remaining_work_item_ids"] == [old_id]
    assert set(result["recovered_work_item_ids"]) == {
        member["work_item_id"] for member in pack["members"][1:]
    }
    assert result["recovery_errors"] == [
        {
            "work_item_ids": [old_id],
            "reason": "received_checkpoint_later_generation_exists",
        }
    ]
    assert store.get_item(old_id) == old
    assert store.get_answer_checkpoint(old_id) is None
    assert store.get_answer_checkpoint(new["work_item_id"]) is None
    after = immutable(store)
    assert {key: value for key, value in after.items() if key != "answer_checkpoint"} == {
        key: value for key, value in before.items() if key != "answer_checkpoint"
    }
    assert store.get_quick_scan_budget_status("pack-policy") == budget


def test_received_recovery_cannot_downgrade_to_compact_checkpoint_without_standard_body(
    tmp_path, monkeypatch
):
    store, clock, pack, receipt, policy, session, capture, checks = received_recovery_fixture(
        tmp_path, monkeypatch
    )
    member = pack["members"][0]
    item = store.get_item(member["work_item_id"])
    before = immutable(store)
    with pytest.raises(ValueError, match="full_standard_inputs_required"):
        store.save_answer_checkpoint(
            member["work_item_id"],
            Lease(member["lease_token"], member["lease_epoch"]),
            member["attempt_id"],
            answer=dict(
                entity_id=item["entity_id"],
                question_id=item["question_id"],
                status="scored",
                score=8,
                description="Unbound synthetic body",
            ),
            execution_receipt=receipt,
            _recovery_session=session,
        )
    assert immutable(store) == before


@pytest.mark.parametrize("different_body", [False, True])
def test_received_recovery_deduplicates_safe_same_content_copies_but_rejects_body_conflict(
    tmp_path, monkeypatch, different_body
):
    store, clock, pack, receipt, policy, session, capture, checks = received_recovery_fixture(
        tmp_path, monkeypatch
    )
    original = next(capture["directory"].glob("*.final.json"))
    raw = original.read_bytes()
    if different_body:
        doc = json.loads(raw)
        answers = json.loads(doc["final_answer"])
        answers["answers"][0]["description"]["summary"] += " Different captured content."
        doc["final_answer"] = json.dumps(answers)
        body = doc["final_answer"].encode("utf8")
        doc.update(
            final_answer_sha256=hashlib.sha256(body).hexdigest(),
            final_answer_bytes=len(body),
        )
        raw = json.dumps(doc).encode("utf8")
    (capture["directory"] / ("2" * 64 + ".final.json")).write_bytes(raw)
    before = immutable(store)
    result = session.recover_received_checkpoints(capture_policy=capture)
    if different_body:
        assert result["recovered_work_item_ids"] == []
        assert {issue["reason"] for issue in result["recovery_errors"]} == {
            "received_checkpoint_unique_original_body_required",
        }
        assert immutable(store) == before
    else:
        assert len(result["recovered_work_item_ids"]) == 3


@pytest.mark.parametrize("action", ["resolve", "retry"])
def test_owner_decision_asks_authority_without_holding_the_original_write_lock(tmp_path, action):
    import subprocess
    import sys

    from src.utils.quick_scan_known_outcome_journal import OwnerWorkDecisionAuthority

    store, clock, members, pack, receipt, _, _ = fixture(tmp_path)
    clock[0] += 121
    before = immutable(store)
    monetary = store.get_quick_scan_budget_status("pack-policy")
    assert monetary["requests"] == 1 and monetary["spent_micros"] == 20_000

    class ReadOwner(OwnerWorkDecisionAuthority):
        def authorize(self, request):
            child = subprocess.run(
                [
                    sys.executable,
                    "-B",
                    "-c",
                    "import sqlite3,sys; "
                    "db=sqlite3.connect(sys.argv[1],timeout=0,isolation_level=None); "
                    "db.execute('BEGIN IMMEDIATE'); db.execute('ROLLBACK')",
                    str(store.path),
                ],
                capture_output=True,
                text=True,
                check=False,
                timeout=20,
                creationflags=getattr(subprocess, "CREATE_NO_WINDOW", 0),
            )
            assert child.returncode == 0, child.stderr
            return authority().authorize(request)

    if action == "resolve":
        result = resolve(store, members, pack, receipt, owner_authority=ReadOwner())
        assert result["request"]["kind"] == "known_response_resolution"
    else:
        settled = resolve(store, members, pack, receipt)
        result = store.record_owner_retry_decision(
            members[0]["work_item_id"],
            purpose="retry_unusable_answer",
            retry_after_seconds=60,
            owner_authority=ReadOwner(),
            idempotency_key="retry-after-check",
        )
        assert result["request"]["source_resolution_id"] == settled["decision_id"]
    assert immutable(store) == before
    assert store.get_quick_scan_budget_status("pack-policy") == monetary


@pytest.mark.parametrize("change", [False, True], ids=["exact-replay", "different-request"])
def test_owner_decision_revalidates_competing_native_commit(tmp_path, change):
    from src.utils.quick_scan_known_outcome_journal import OwnerWorkDecisionAuthority

    store, clock, members, pack, receipt, _, _ = fixture(tmp_path)
    clock[0] += 121
    settled = resolve(store, members, pack, receipt)
    work_item = members[0]["work_item_id"]
    before = immutable(store)
    monetary = store.get_quick_scan_budget_status("pack-policy")
    concurrent = QuickScanWorkStore.for_existing_ledger(store.path, clock=lambda: clock[0])

    class CommitDuringAuthorization(OwnerWorkDecisionAuthority):
        original = None

        def authorize(self, request):
            self.original = concurrent.record_owner_retry_decision(
                work_item,
                purpose="retry_unusable_answer",
                retry_after_seconds=90 if change else 60,
                owner_authority=authority(),
                idempotency_key="race",
            )
            return authority().authorize(request)

    current = CommitDuringAuthorization()

    def invoke():
        return store.record_owner_retry_decision(
            work_item,
            purpose="retry_unusable_answer",
            retry_after_seconds=60,
            owner_authority=current,
            idempotency_key="race",
        )

    if change:
        with pytest.raises(WorkConflictError, match="owner_work_idempotency_conflict"):
            invoke()
    else:
        assert invoke() == current.original
    assert current.original["request"]["source_resolution_id"] == settled["decision_id"]
    assert store.get_owner_retry_decision(work_item) == current.original
    with closing(sqlite3.connect(store.path)) as current_ledger:
        assert (
            current_ledger.execute(
                "SELECT COUNT(*) FROM quick_scan_owner_work_decision WHERE idempotency_key='race'"
            ).fetchone()[0]
            == 1
        )
    assert immutable(store) == before
    assert store.get_quick_scan_budget_status("pack-policy") == monetary


@pytest.mark.parametrize("with_checkpoint", [False, True])
def test_native_terminal_proof_preserves_settled_pack_and_original_member_order(
    tmp_path, with_checkpoint
):
    store, clock, members, pack, receipt, _, context = fixture(
        tmp_path, response_status="completed"
    )
    checkpoint = (
        save_synthetic_standard(store, members, pack, receipt, context) if with_checkpoint else None
    )
    by_work = {member["work_item_id"]: member["lease"] for member in members}
    handles = []
    bindings = {}
    failures = {}
    expected = []
    for member in pack["members"]:
        work_id = member["work_item_id"]
        original = store.get_item(work_id)
        question = original["question_id"]
        if checkpoint is None or member["attempt_id"] != checkpoint["attempt_id"]:
            reason = "invalid_question"
            store.fail_received_without_answer(
                work_id, by_work[work_id], member["attempt_id"], reason_code=reason
            )
            failures[question] = reason
        expected.append(question)
        handles.append({"claimed": True, "work_item_id": work_id, "lease": by_work[work_id]})
        bindings[question] = (original["scope"], original["scope_id"], original["generation"])

    ledger_before = store.path.read_bytes()
    reopened = QuickScanWorkStore(store.path, clock=lambda: clock[0], create=False)
    assert (
        reopened.assert_question_pack_terminal_persistence(
            handles,
            failures,
            entity_id=original["entity_id"],
            expected_bindings=bindings,
        )
        == expected
    )
    if checkpoint is not None:
        first_work_id = pack["members"][0]["work_item_id"]
        assert (
            reopened.get_answer_checkpoint(first_work_id)["checkpoint_id"]
            == checkpoint["checkpoint_id"]
        )
        assert save_synthetic_standard(reopened, members, pack, receipt, context) == checkpoint
    assert store.path.read_bytes() == ledger_before
