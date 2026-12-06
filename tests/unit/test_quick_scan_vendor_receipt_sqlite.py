"""Synthetic real SQLite integration; never vendor/StockWiki/financial gold."""

import copy
import json
from datetime import datetime, timezone

import pytest

from src.interfaces.model_resolution import model_resolution_sha256
from src.utils.quick_scan_c06_adapter import build_complete_c06_package
from src.utils.quick_scan_c06_authority import (
    authority_adapter_input,
    load_c06_authority,
)
from src.utils.quick_scan_delivery_seal import (
    BLOCK_RECEIPT,
    seal_pending_deliveries,
    seal_result_delivery,
)
from src.utils.quick_scan_result_outbox import canonical_sha256
from src.utils.quick_scan_work_store import (
    QuickScanWorkStore,
    WorkConflictError,
    quick_scan_receipt_sha256,
)
from tests.unit.test_quick_scan_c06_complete_seal import _forged_complete_package
from tests.unit.test_quick_scan_observation_context import fact_content
from tests.unit.test_quick_scan_vendor_receipt_seal import exported as exported
from tests.unit.test_quick_scan_vendor_receipt_seal import pair


def stored(tmp_path, exported, *, fact=False, fact_status="answered", request_id=None):
    raw_authority, manifest = exported
    checkpoint, bound, body, response = pair(exported)
    if fact:
        from src.utils.quick_scan_observation_context import bind_context_to_work_item

        raw_authority = copy.deepcopy(raw_authority)
        raw_authority["schema_version"] = "3.0.0"
        raw_authority["capabilities"].append("fact_v1")
        context = raw_authority["observation_context"]
        context["schema"] = "stockqa.quick_scan_observation_context/2.0.0"
        qid = bound["metadata"]["question_id"]
        row = context["questions"][qid]
        context["questions"] = {qid: row}
        entity = row["metadata"]["entity_id"]
        row["subject_binding"] = {
            "protocol": "stockqa.subject_context/1.0.0",
            "identity_revision": 1,
            "subject_ref": dict(
                entity_id=entity,
                primary_issuer_id=entity,
                analysis_subject_id="ASJ_11111111-1111-4111-8111-111111111111",
                analysis_subject_revision=1,
                perimeter_sha256="d" * 64,
                scope="entity",
                scope_id=entity,
                security_id=None,
                segment_id=None,
                listing_id=None,
            ),
            "question_contract": {
                **next(q for q in manifest["questions"] if q["id"] == qid),
                "response_kind": "fact",
                "relations": ["sells_to"],
            },
        }
        raw_authority["observation_context_sha256"] = canonical_sha256(context)
        body = dict(fact_content(), question_id=qid)
        if fact_status == "insufficient_evidence":
            body.update(status=fact_status, items=[], evidence=[])
        checkpoint["answer"].update(status=fact_status, score=None, description=body["summary"])
        bound = bind_context_to_work_item(
            context,
            work_item={**checkpoint["work"], "identity_revision": 1},
            question_id=qid,
        )
    authority_file = tmp_path / "authority.json"
    authority_file.write_text(json.dumps(raw_authority), encoding="utf-8")
    authority = load_c06_authority(authority_file)
    meta = bound["metadata"]
    clock = datetime(2026, 10, 12, 10, 0, tzinfo=timezone.utc).timestamp()
    store = QuickScanWorkStore(tmp_path / "work.sqlite", clock=lambda: clock)
    item = store.create_or_attach(
        entity_id=meta["entity_id"],
        question_id=meta["question_id"],
        generation=1,
        scope="entity",
        scope_id=meta["entity_id"],
        identity_revision=1,
        source_binding_version=1,
        identity_state="verified",
        source_binding_ref="BND_COMPLETE_SEAL",
        source_binding_refs=("BND_COMPLETE_SEAL",),
        identity_snapshot_sha256=bound["identity_snapshot_sha256"],
        question_fingerprint=bound["work_prompt_sha256"],
        routing_fingerprint="d" * 64,
        run_id=meta["run_id"],
        scan_id=meta["scan_id"],
    )
    work = item["work_item_id"]
    lease = store.claim(work, lease_seconds=60)
    attempt = store.prepare_attempt(
        work,
        lease,
        route_id="synthetic-vendor",
        provider="mimo",
        model_requested="mimo-v2.6-flash",
        request_cache_key="REQ_" + "f" * 64,
        prompt_sha256=bound["work_prompt_sha256"],
    )
    store.mark_send_intent(work, lease, attempt["attempt_id"])
    receipt = copy.deepcopy(response["receipt"])
    receipt["model_resolution_sha256"] = model_resolution_sha256(None)
    receipt["search_protocol"] = "mimo_chat_completions"
    receipt["request_id"] = request_id
    store.record_attempt_outcome(
        work,
        lease,
        attempt["attempt_id"],
        outcome="response_available",
        http_status_code=200,
        receipt_sha256=quick_scan_receipt_sha256(receipt),
        request_id=request_id,
        execution_receipt=receipt,
    )
    answer = {
        **checkpoint["answer"],
        "entity_id": meta["entity_id"],
        "question_id": meta["question_id"],
    }
    saved = store.save_answer_checkpoint(
        work,
        lease,
        attempt["attempt_id"],
        answer=answer,
        execution_receipt=receipt,
        observation_context=authority["observation_context"],
        standard_answer=body,
    )
    return store, item, saved, authority, body, bound


def test_real_sqlite_seal_preserves_vendor_null_header_and_replays_after_restart(
    tmp_path, exported
):
    store, item, saved, authority, body, bound = stored(tmp_path, exported)
    work = item["work_item_id"]
    response = store.get_attempt_response(saved["attempt_id"])
    result = seal_result_delivery(store, work, authority=authority)
    assert result["action"] == "sealed"
    delivered = store.get_result_delivery(work)
    obs = delivered["package"]["items"][0]["observation"]
    assert obs["schema_version"] == "1.2.0" and obs["execution"]["request_id"] is None
    for key in ["response_id", "response_sha256", "receipt_sha256"]:
        assert obs["execution"][key] == response[key]
    assert obs["execution"]["attempt_id"] == response["provider_attempt_id"] != saved["attempt_id"]
    assert (
        obs["execution"]["request_payload_sha256"] == response["receipt"]["request_payload_sha256"]
    )
    reopened = QuickScanWorkStore(
        tmp_path / "work.sqlite",
        clock=lambda: datetime(2026, 10, 12, 10, 0, tzinfo=timezone.utc).timestamp(),
    )
    assert seal_result_delivery(reopened, work, authority=authority)["action"] == "already_sealed"
    assert reopened.get_result_delivery(work)["package_bytes"] == delivered["package_bytes"]
    assert len(reopened.list_delivery_revisions(work)) == 1
    assert seal_pending_deliveries(reopened, authority=authority)["model_calls"] == 0


def test_missing_adapter_durable_record_blocks_without_new_model_call_then_recovers(
    tmp_path, exported, monkeypatch
):
    store, item, saved, authority, body, bound = stored(tmp_path, exported)
    work = item["work_item_id"]
    real = store.get_attempt_response
    monkeypatch.setattr(store, "get_attempt_response", lambda attempt_id: None)
    result = seal_result_delivery(store, work, authority=authority)
    assert result["action"] == "blocked" and result["block_code"] == BLOCK_RECEIPT
    assert store.get_item(work)["status"] == "result_ready" and not store.list_delivery_revisions(
        work
    )
    monkeypatch.setattr(store, "get_attempt_response", real)
    assert seal_pending_deliveries(store, authority=authority)["model_calls"] == 0
    assert store.get_result_delivery(work)["state"] == "ready"


@pytest.mark.parametrize(
    "key",
    [
        "response_id",
        "attempt_id",
        "request_id",
        "request_payload_sha256",
        "response_sha256",
        "receipt_sha256",
    ],
)
def test_rehashed_caller_receipt_forgery_cannot_write_sqlite_head(
    tmp_path, exported, monkeypatch, key
):
    store, item, saved, authority, body, bound = stored(tmp_path, exported)
    work = item["work_item_id"]
    response = store.get_attempt_response(saved["attempt_id"])
    package = build_complete_c06_package(
        saved["payload"],
        authority=authority_adapter_input(authority),
        context=bound,
        standard_answer=body,
        started_at="2026-10-12T10:00:00Z",
        durable_response=response,
    )
    bad = _forged_complete_package(
        package,
        lambda obs: obs["execution"].__setitem__(
            key, "9" * 64 if key.endswith("sha256") else "SYNTHETIC_FORGED"
        ),
    )
    # SQL proof must re-read persisted row rather than trusting a caller getter or recomputed payload hashes.
    monkeypatch.setattr(
        store,
        "get_attempt_response",
        lambda aid: dict(response, provider_attempt_id="SYNTHETIC_FORGED"),
    )
    with pytest.raises((ValueError, WorkConflictError)):
        store.prepare_result_delivery(work, bad)
    assert not store.list_delivery_revisions(work)
    assert store.get_result_delivery(work) is None
    assert store.prepare_result_delivery(work, package)["state"] == "ready"


def test_explicit_null_header_key_cannot_be_deleted_even_in_vendor12(tmp_path, exported):
    from src.utils.quick_scan_result_outbox import validate_checkpoint_binding

    store, item, saved, authority, body, bound = stored(tmp_path, exported)
    response = store.get_attempt_response(saved["attempt_id"])
    package = build_complete_c06_package(
        saved["payload"],
        authority=authority_adapter_input(authority),
        context=bound,
        standard_answer=body,
        started_at="2026-10-12T10:00:00Z",
        durable_response=response,
    )
    bad = _forged_complete_package(package, lambda obs: obs["execution"].pop("request_id"))
    with pytest.raises(ValueError):
        validate_checkpoint_binding(bad, saved)


def test_legacy11_does_not_gain_nullable_header_by_new_profile_support(tmp_path):
    from src.utils.quick_scan_result_outbox import validate_checkpoint_binding
    from tests.unit.test_quick_scan_c06_complete_seal import (
        _checkpointed,
        _v2_authority,
    )

    store, item, saved, body = _checkpointed(tmp_path)
    assert (
        seal_result_delivery(store, item["work_item_id"], authority=_v2_authority(tmp_path))[
            "action"
        ]
        == "sealed"
    )
    package = store.get_result_delivery(item["work_item_id"])["package"]
    assert package["items"][0]["observation"]["schema_version"] == "1.1.0"
    bad = _forged_complete_package(
        package, lambda obs: obs["execution"].__setitem__("request_id", None)
    )
    # SQA-G15: absent x-request-id (None) is accepted when checkpoint provenance matches,
    # while a mismatched request_id still raises ValueError.
    with pytest.raises(ValueError):
        validate_checkpoint_binding(bad, saved)
    changed = copy.deepcopy(saved)
    changed["payload"]["provenance"]["request_id"] = None
    validate_checkpoint_binding(bad, changed)


def test_native_fact_is_immutable_and_seals_after_sqlite_restart(tmp_path, exported):
    store, item, saved, authority, body, _bound = stored(tmp_path, exported, fact=True)
    work = item["work_item_id"]
    assert saved["payload"]["answer"]["status"] == "answered"
    assert saved["payload"]["answer"]["score"] is None
    assert store.get_standard_answer(work)["answer"] == body

    reopened = QuickScanWorkStore(
        store.path,
        clock=lambda: datetime(2026, 10, 12, 10, 0, tzinfo=timezone.utc).timestamp(),
    )
    assert seal_result_delivery(reopened, work, authority=authority)["action"] == "sealed"
    delivery = reopened.get_result_delivery(work)
    observation = delivery["package"]["items"][0]["observation"]
    assert observation["answer"] == body
    assert observation["execution"]["search_receipt_id"] == "SYNTHETIC_native-search-A"
    assert observation["execution"]["request_id"] is None
    assert seal_result_delivery(reopened, work, authority=authority)["action"] == "already_sealed"
    assert reopened.get_result_delivery(work)["package_bytes"] == delivery["package_bytes"]
    assert seal_pending_deliveries(reopened, authority=authority)["model_calls"] == 0


@pytest.mark.parametrize(
    ("fact_status", "incoming_kind"), [("answered", "fact"), ("insufficient_evidence", "score")]
)
def test_compact_cannot_replace_original_fact(tmp_path, exported, fact_status, incoming_kind):
    store, item, saved, authority, body, bound = stored(
        tmp_path,
        exported,
        fact=True,
        fact_status=fact_status,
        request_id="SYNTHETIC_REQUEST_HEADER",
    )
    work = item["work_item_id"]
    package = build_complete_c06_package(
        saved["payload"],
        authority=authority_adapter_input(authority),
        context=bound,
        standard_answer=body,
        started_at="2026-10-12T10:00:00Z",
        durable_response=store.get_attempt_response(saved["attempt_id"]),
    )

    def compact_and_alter(observation):
        for key in set(observation) - {
            "observation_id",
            "entity_id",
            "security_id",
            "segment_id",
            "question_id",
            "scope",
            "execution",
            "answer",
        }:
            del observation[key]
        observation["answer"]["response_kind"] = incoming_kind
        if incoming_kind == "fact":
            observation["answer"]["items"][0].update(name="Replaced relation", relation="supplies")

    compact = _forged_complete_package(package, compact_and_alter)
    with pytest.raises(WorkConflictError, match="fact delivery requires the complete original"):
        store.prepare_result_delivery(work, compact)
    assert not store.list_delivery_revisions(work)
    assert seal_result_delivery(store, work, authority=authority)["action"] == "sealed"
    genuine = store.get_result_delivery(work)
    assert genuine["package"]["items"][0]["observation"]["answer"] == body
    with pytest.raises(WorkConflictError, match="fact delivery requires the complete original"):
        store.supersede_result_delivery(work, compact)
    assert len(store.list_delivery_revisions(work)) == 1
    assert store.get_result_delivery(work)["package_bytes"] == genuine["package_bytes"]
