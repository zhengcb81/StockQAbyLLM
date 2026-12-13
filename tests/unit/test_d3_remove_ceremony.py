"""Wave D3 targeted tests for StockQAbyLLM ceremony/micro-cap removal and safety rails."""

from __future__ import annotations

import copy
import hashlib
import io
import json
from pathlib import Path
from types import SimpleNamespace
from unittest.mock import Mock

import pytest

from src.config import quick_scan_search_policy as search_policy_mod
from src.config.quick_scan_search_policy import (
    SearchPolicyRejected,
    assert_policy_frozen,
    execution_query_plans,
    load_search_policy,
    prepare_company_search_policy,
)
from src.providers.external_search_provider import ExternalSearchProvider
from src.storage import refresh_admission_repo, refresh_owner_wire
from src.utils import (
    _quick_scan_owner_io,
    quick_scan_refresh_batch,
    quick_scan_refresh_consent,
    quick_scan_refresh_execution,
    quick_scan_work_decision_authority,
)
from src.utils.quick_scan_refresh_admission import (
    AdmissionRejected,
    locate_execution_inputs,
)
from src.utils.quick_scan_refresh_consent import OwnerConsentEndpoint, RefreshConsentClient
from src.utils.quick_scan_refresh_execution import registered_scope
from src.utils.quick_scan_result_outbox import canonical_sha256
from src.utils.quick_scan_work_decision_authority import StockWikiWorkDecisionAuthority
from tests.unit.test_external_search_provider import _permit, _provider, _response
from tests.unit.test_qa_net01_search_boundary import _policy_document
from tests.unit.test_quick_scan_budget import _policy as _budget_policy
from tests.unit.test_quick_scan_refresh_execution import materials


def _write_json(path: Path, value: dict) -> Path:
    path.write_text(json.dumps(value, ensure_ascii=False), encoding="utf-8")
    return path


def test_search_policy_drops_rehash_and_frozen_plan_locks_while_keeping_secret_and_identity_rails(
    tmp_path: Path, monkeypatch
) -> None:
    monkeypatch.setenv("BRAVE_API_KEY", "synthetic-test-key")

    # 1. explicit_hybrid without hybrid_plan_reference is allowed (no hybrid_mode_without_frozen_plan).
    hybrid_doc = _policy_document()
    hybrid_doc["selection"]["mode"] = "explicit_hybrid"
    hybrid_doc["selection"]["hybrid_plan_reference"] = None
    hybrid_path = _write_json(tmp_path / "hybrid.json", hybrid_doc)
    policy = load_search_policy(hybrid_path)
    assert policy.mode == "explicit_hybrid"
    assert policy.admitted == ("brave-primary",)

    # 2. assert_policy_frozen skips per-call _policy_digest re-hashing.
    with monkeypatch.context() as scoped:
        scoped.setattr(
            search_policy_mod,
            "_policy_digest",
            lambda *_a, **_kw: (_ for _ in ()).throw(AssertionError("_policy_digest must not rerun")),
        )
        assert_policy_frozen(policy)
        assert execution_query_plans(policy) == ()

    # 3. prepare_company_search_policy proceeds without pre-frozen execution_plan when identity+manifest exist.
    manifest = {"manifest_sha256": "a" * 64, "questions": [{"id": "Q1"}]}
    prepared, receipt = prepare_company_search_policy(
        str(hybrid_path),
        readonly_recovery=False,
        entity_id="ENT_1",
        identity_snapshot_sha256="b" * 64,
        manifest=manifest,
        question_pack_size=1,
    )
    assert prepared.policy_id == policy.policy_id and receipt is None

    # 4. Safety rail #4: missing identity/manifest still fails closed.
    with pytest.raises(SearchPolicyRejected) as missing:
        prepare_company_search_policy(
            str(hybrid_path),
            readonly_recovery=False,
            entity_id="ENT_1",
            identity_snapshot_sha256=None,
            manifest=None,
            question_pack_size=1,
        )
    assert missing.value.reason == "external_context_requires_identity_and_manifest"

    # 5. Safety rail #3: secret fields in policy JSON remain rejected.
    leaked = _policy_document()
    leaked["external_routes"][0]["api_key"] = "synthetic-placeholder"  # pragma: allowlist secret
    with pytest.raises(SearchPolicyRejected) as secret:
        load_search_policy(_write_json(tmp_path / "leaked.json", leaked))
    assert secret.value.reason == "policy_contains_secret_field"


def test_external_search_provider_allows_long_query_without_per_fetch_rehash(
    tmp_path: Path, monkeypatch
) -> None:
    provider = _provider(tmp_path, monkeypatch, "brave")
    assert not hasattr(provider, "_frozen_sha256")
    assert not hasattr(ExternalSearchProvider, "_configuration_sha256")

    long_query = "Issuer segment revenue analysis " + ("detail " * 400)
    assert len(long_query) > 2500
    permit = _permit(tmp_path, provider, query=long_query, top_k=2)

    session = Mock()
    session.request.return_value = _response(b'{"web":{"results":[]}}')
    monkeypatch.setattr(
        "src.utils.http_client.http_client_manager.get_metered_sync_session",
        lambda: session,
    )
    receipt = provider.fetch(permit, query=long_query, top_k=2, locale="en-US")
    assert receipt["origin"] == "external"
    assert receipt["http_request_count"] == 1
    assert session.request.call_count == 1

    # Safety rail #1: durable permit requirement stays enforced.
    with pytest.raises(ValueError, match="permit"):
        provider.fetch(None, query=long_query, top_k=2, locale="en-US")  # type: ignore[arg-type]


def _budget_file(tmp_path: Path) -> Path:
    return _write_json(tmp_path / "budget.json", _budget_policy(model="mdl-1"))


def test_refresh_consent_and_work_decision_skip_multi_hash_ceremony_while_enforcing_budget_and_issuer(
    tmp_path: Path, monkeypatch
) -> None:
    repo_root = Path(__file__).resolve().parents[2]
    budget_path = _budget_file(tmp_path)
    work_store = tmp_path / "work.sqlite"
    endpoint = OwnerConsentEndpoint(
        {
            "stockwiki_code_root": str(tmp_path / "sw"),
            "stockwiki_workspace_root": str(tmp_path / "owner"),
            "iqs_code_root": str(tmp_path / "iqs"),
            "iqs_release_root": str(tmp_path / "release"),
        }
    )

    # RefreshConsentClient: accepts additive keys, native_owner_request, skips IQS subprocess & re-hash.
    consent = RefreshConsentClient(
        endpoint,
        work_store=work_store,
        budget_policy_file=budget_path,
        consumer_id="invest-quick-scan",
        clock=lambda: "2026-10-10T18:00:00Z",  # well past legacy expires_at
    )
    monkeypatch.setattr(
        consent,
        "_validate_frozen_record",
        lambda *_a, **_kw: (_ for _ in ()).throw(AssertionError("must not call IQS subprocess")),
    )
    cid = "rc1_" + "a" * 64
    item = {"subject_ref": {"entity_id": "ENT_1"}, "field_id": "f1", "question_id": "Q1"}
    consent_wire = {
        "protocol": "stockwiki.refresh_approval_inspection/1.1.0",
        "authority": "native_owner_account_and_control_namespace",
        "inspection_mode": "fresh_registration",
        "API_requests": 0,
        "dispatch_started": False,
        "registered_with_executor": False,
        "additive_wire_field": "tolerated",
        "confirmation": {
            "protocol": "stockwiki.refresh_confirmation_record/1.0.0",
            "confirmation_id": cid,
            "method": "native_owner_request",
            "owner_principal": "owner-1",
            "consumer_id": "invest-quick-scan",
            "preview_id": "rv1_" + "b" * 64,
            "request_sha256": "1" * 64,
            "scope_sha256": "2" * 64,
            "confirmed_at": "2026-10-10T12:01:00Z",
        },
        "request": {
            "protocol": "iqs.refresh_request/1.0.0",
            "consumer_id": "invest-quick-scan",
        },
        "preview": {
            "preview_id": "rv1_" + "b" * 64,
            "request_sha256": "1" * 64,
            "scope_sha256": "2" * 64,
            "status": "ready",
            "provider": "openai",
            "model": "mdl-1",
            "items": [item],
            "quote": {"currency": "USD", "max_cost_micros": 1_000_000},
            "created_at": "2026-10-10T12:00:00Z",
            "expires_at": "2026-10-10T12:15:00Z",
        },
        "owner_state": {
            "items": [item],
            "quote": {"currency": "USD", "max_cost_micros": 1_000_000},
        },
        "owner_policy": {
            "owner_principal": "owner-1",
            "allowed_consumer_ids": ["invest-quick-scan"],
            "provider": "openai",
            "model": "mdl-1",
            "qa": {
                "code_root": str(repo_root),
                "work_store": str(work_store),
                "budget_policy_file": str(budget_path),
                "policy_id": "q09-fixture",
                "route_id": "route-a1",
                "provider_config_ref": "provider-a1",
            },
        },
    }
    consent._validate(consent_wire, cid, "fresh_registration")

    # Safety rail #1: budget policy_id mismatch is still rejected.
    bad_budget_wire = copy.deepcopy(consent_wire)
    bad_budget_wire["owner_policy"]["qa"]["policy_id"] = "BP_WRONG"
    with pytest.raises(ValueError, match="executor policy mismatch"):
        consent._validate(bad_budget_wire, cid, "fresh_registration")

    # StockWikiWorkDecisionAuthority: tolerant subset + skips 8-hash re-hash while enforcing budget + issuer + idempotency.
    authority = StockWikiWorkDecisionAuthority(
        endpoint,
        work_store=work_store,
        budget_policy_file=budget_path,
        consumer_id="invest-quick-scan",
        confirmation_id=cid,
        clock=lambda: "2026-10-10T18:00:00Z",
    )
    ref = {"entity_id": "ENT_1", "scope": "entity", "scope_id": "ENT_1"}
    wd_wire = {
        "protocol": "stockwiki.work_decision_inspection/1.0.0",
        "authority": "native_owner_account_and_control_namespace",
        "admission_mode": "current_permissions",
        "API_requests": 0,
        "database_writes": 0,
        "dispatch_started": False,
        "principal": "owner-1",
        "additive_field": True,
        "confirmation": {
            "protocol": "stockwiki.work_decision_confirmation_record/1.0.0",
            "confirmation_id": cid,
            "owner_principal": "owner-1",
            "consumer_id": "invest-quick-scan",
            "preview_id": "wdp1_" + "c" * 64,
            "request_sha256": "3" * 64,
            "owner_store_id": "STORE_1",
            "action_id": "idem-action-1",
            "confirmed_at": "2026-10-10T12:01:00Z",
            "method": "native_owner_request",
        },
        "request": {
            "protocol": "stockwiki.work_decision_request/1.0.0",
            "consumer_id": "invest-quick-scan",
            "decision_request": {
                "kind": "known_response_resolution",
                "idempotency_key": "idem-action-1",
                "physical": {
                    "budget_policy_id": "q09-fixture",
                    "budget_currency": "USD",
                    "route_id": "route-a1",
                    "route_provider": "provider-a1",
                    "model_requested": "mdl-1",
                    "subject_binding": {"subject_ref": ref},
                    "work_fingerprint": {"identity_revision": 1, "question_id": "Q1"},
                },
            },
            "permission_request": {
                "consumer_id": "invest-quick-scan",
                "subject_refs": [ref],
                "field_ids": ["f1"],
            },
        },
        "owner_policy": {
            "protocol": "stockwiki.refresh_owner_policy/1.0.0",
            "owner_principal": "owner-1",
            "allowed_consumer_ids": ["invest-quick-scan"],
            "provider": "openai",
            "model": "mdl-1",
            "qa": {
                "code_root": str(repo_root),
                "work_store": str(work_store),
                "budget_policy_file": str(budget_path),
                "policy_id": "q09-fixture",
                "route_id": "route-a1",
                "provider_config_ref": "provider-a1",
            },
        },
        "owner_state": {
            "store_id": "STORE_1",
            "policy_id": "OP_1",
            "provider": "openai",
            "model": "mdl-1",
            "anchors": [{"subject_ref": ref, "identity_revision": 1}],
            "items": [{"question_id": "Q1", "field_id": "f1"}],
        },
    }
    authority._validate(wd_wire)

    # Safety rail #4: issuer mismatch is rejected.
    bad_issuer = copy.deepcopy(wd_wire)
    bad_issuer["owner_state"]["anchors"][0]["identity_revision"] = 99
    with pytest.raises(ValueError, match="subject_fields_mismatch"):
        authority._validate(bad_issuer)

    # Idempotency mismatch is rejected.
    bad_idem = copy.deepcopy(wd_wire)
    bad_idem["confirmation"]["action_id"] = "different-key"
    with pytest.raises(ValueError, match="confirmation_mismatch"):
        authority._validate(bad_idem)


def test_locate_execution_inputs_and_registered_scope_tolerant_without_rehash(
    tmp_path: Path, monkeypatch
) -> None:
    # 1. registered_scope accepts additive spec fields without canonical_bytes re-serialization.
    item, bundle, record = materials()
    record["inputs"]["specifications"][0]["additive_producer_note"] = "extra"
    monkeypatch.setattr(
        quick_scan_refresh_execution,
        "canonical_bytes",
        lambda *_a, **_kw: (_ for _ in ()).throw(AssertionError("canonical_bytes must not run")),
    )
    entries = registered_scope([item], bundle, record, information_cutoff="2026-10-10")
    assert list(entries) == ["IQS_05"]

    # 2. locate_execution_inputs accepts additive native_inputs while still verifying original SHA-256 bytes.
    roots = {
        "stockwiki_code_root": str(tmp_path / "sw"),
        "stockwiki_workspace_root": str(tmp_path / "owner"),
        "iqs_code_root": str(tmp_path / "iqs"),
        "iqs_release_root": str(tmp_path / "release"),
    }
    inputs_root = tmp_path / "inputs"
    inputs_root.mkdir()
    subject = {"entity_id": "ENT_1", "scope": "entity", "scope_id": "ENT_1"}
    subject_dir = inputs_root / ("subject_" + canonical_sha256(subject))
    subject_dir.mkdir()
    files = {
        "manifest.json": json.dumps({"questions": []}).encode("utf-8"),
        "identity.json": json.dumps({"entity_id": "ENT_1"}).encode("utf-8"),
        "authority.json": json.dumps({"observation_context": {"questions": {}}}).encode("utf-8"),
        "owner-config.json": json.dumps(roots).encode("utf-8"),
        "questions.json": json.dumps({"questions": []}).encode("utf-8"),
    }
    native_inputs = {}
    for name, raw in files.items():
        (subject_dir / name).write_bytes(raw)
        native_inputs[name] = {
            "sha256": hashlib.sha256(raw).hexdigest(),
            "bytes": len(raw),
        }
    native_inputs["additive_extra.json"] = {"sha256": "0" * 64, "bytes": 2}
    task_bundle = _write_json(
        tmp_path / "task.json",
        {
            "task_sha256": "not-rehashed-on-read",
            "raw": {
                "owner_binding": {
                    "subject_ref": subject,
                    "native_scope": {"scope": "entity", "scope_id": "ENT_1"},
                    "authority_ref": native_inputs["authority.json"],
                    "original_inputs_sha256": "not-rehashed-on-read",
                },
                "native_inputs": native_inputs,
            },
        },
    )
    deployment = {**roots, "execution_inputs_root": str(inputs_root)}
    located_subject, _, originals, _ = locate_execution_inputs(deployment, task_bundle=task_bundle)
    assert located_subject == subject
    assert set(originals) == set(files)

    # Safety rail #2: tampered original file bytes still fail SHA-256 integrity check.
    (subject_dir / "questions.json").write_bytes(b'{"questions":[1]}')
    with pytest.raises(AdmissionRejected, match="original_task_source_mismatch"):
        locate_execution_inputs(deployment, task_bundle=task_bundle)


def test_unified_64mib_ipc_caps_accept_over_8mib_and_reject_over_64mib(monkeypatch) -> None:
    expected = 64 * 1024 * 1024
    assert refresh_admission_repo.MAX_BYTES == expected
    assert _quick_scan_owner_io.MAX_REQUEST_BYTES == expected
    assert quick_scan_refresh_consent.MAX_BYTES == expected
    assert quick_scan_work_decision_authority.MAX_BYTES == expected
    assert refresh_owner_wire.MAX_BYTES == expected
    assert quick_scan_refresh_batch.MAX_BATCH_BYTES == expected

    # >8 MiB valid JSON passes both read_owner_response and _quick_scan_owner_io.read_request.
    payload = b'{"blob":"' + (b"x" * (9 * 1024 * 1024)) + b'"}'
    parsed = refresh_owner_wire.read_owner_response(payload)
    assert len(parsed["blob"]) == 9 * 1024 * 1024

    fake_stdin = SimpleNamespace(buffer=io.BytesIO(payload))
    monkeypatch.setattr(_quick_scan_owner_io.sys, "stdin", fake_stdin)
    assert len(_quick_scan_owner_io.read_request()["blob"]) == 9 * 1024 * 1024

    # >64 MiB is rejected cleanly.
    oversized = b" " * (expected + 1)
    with pytest.raises(refresh_owner_wire.OwnerRefreshRejected, match="size"):
        refresh_owner_wire.read_owner_response(oversized)
