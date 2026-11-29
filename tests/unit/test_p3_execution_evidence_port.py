"""The C06 proof assembler depends only on one durable evidence snapshot."""

from contextlib import contextmanager
from types import SimpleNamespace

from src.utils.quick_scan_execution_inspect import inspect_execution_evidence
from src.utils.quick_scan_result_outbox import canonical_sha256


def test_proof_is_built_through_a_one_method_snapshot_owner():
    subject = {"entity_id": "ENT_snapshot"}
    execution = {
        "attempt_id": "provider-attempt",
        "provider": "fixture",
        "model_requested": "fixture-model",
        "prompt_sha256": "a" * 64,
    }
    original = dict(
        observation_id="obs_" + "1" * 64,
        observed_at="2026-01-01T00:00:00Z",
        execution=execution,
        field_id="field-1",
        question_id="question-1",
    )
    payload_hash = canonical_sha256(original)
    target = dict(
        work_item_id="WORK_test",
        observation_id=original["observation_id"],
        payload_sha256=payload_hash,
        subject_ref=subject,
    )
    request = dict(
        protocol="stockqa.execution_inspection_request/1.0.0",
        owner_store_id="fixture-owner",
        observations=[target],
    )
    evidence = SimpleNamespace(
        item={"question_fingerprint": "frozen-question"},
        checkpoint={
            "checkpoint_id": "checkpoint",
            "payload_sha256": "checkpoint-sha",
            "attempt_id": "native-attempt",
            "payload": {
                "provenance": {"response_sha256": "http-result", "receipt_sha256": "fee-receipt"}
            },
        },
        delivery={
            "payload_sha256": payload_hash,
            "package_sha256": "package-sha",
            "package_bytes_sha256": "package-bytes-sha",
            "state": "delivered",
        },
        original=original,
        pre_dispatch={
            "receipt": {
                "store_id": "fixture-owner",
                "receipt_id": "dispatch-receipt",
                "dispatch_request": {
                    "subject_ref": subject,
                    "work_item_id": "WORK_test",
                    "execution_attempt_id": "provider-attempt",
                    "provider": "fixture",
                    "model_requested": "fixture-model",
                    "dispatch_prompt_sha256": "a" * 64,
                    "dispatch_manifest_sha256": "manifest",
                    "dispatch_identity_snapshot_sha256": "identity",
                    "dispatch_work_prompt_sha256": "underlying-prompt",
                },
            },
            "receipt_sha256": "pre-dispatch-sha",
        },
        response={"response_sha256": "http-result", "receipt_sha256": "fee-receipt"},
    )
    calls = []

    def load(work_id):
        calls.append(work_id)
        assert work_id == target["work_item_id"]
        return evidence

    @contextmanager
    def snapshot():
        yield SimpleNamespace(read=load)

    owner = SimpleNamespace(snapshot=snapshot, ledger_ref="offline-fixture")
    result = inspect_execution_evidence(owner, request)
    assert calls == ["WORK_test"]
    assert result["ledger_ref_sha256"] == canonical_sha256("offline-fixture")
    proof = result["observations"][target["observation_id"]]
    assert proof["execution_receipt_sha256"] == "fee-receipt"
    assert proof["delivery_state"] == "delivered"
    assert result["API_requests"] == result["database_writes"] == 0
