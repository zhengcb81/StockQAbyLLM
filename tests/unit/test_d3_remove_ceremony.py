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
    policy_receipt,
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
from src.utils.quick_scan_cost_resolver import ExternalSearchCostResolver
from src.utils.quick_scan_external_context import build_shared_external_budget_policy
from src.utils.quick_scan_refresh_admission import (
    AdmissionRejected,
    locate_execution_inputs,
)
from src.utils.quick_scan_refresh_batch import _attach_validated_specs, _validated_specs
from src.utils.quick_scan_refresh_consent import OwnerConsentEndpoint, RefreshConsentClient
from src.utils.quick_scan_refresh_execution import ApprovedRefreshSession, registered_scope
from src.utils.quick_scan_result_outbox import canonical_sha256
from src.utils.quick_scan_work_decision_authority import StockWikiWorkDecisionAuthority
from src.utils.quick_scan_work_store import QuickScanWorkStore
from tests.unit.test_external_search_provider import _permit, _provider, _response
from tests.unit.test_qa_net01_search_boundary import _policy_document
from tests.unit.test_quick_scan_budget import _policy as _budget_policy
from tests.unit.test_quick_scan_refresh_execution import materials


def _write_json(path: Path, value: dict) -> Path:
    path.write_text(json.dumps(value, ensure_ascii=False), encoding="utf-8")
    return path


def _executable_v1_1_policy_doc(*, mode: str = "explicit_hybrid", include_plan: bool = False) -> dict:
    doc = _policy_document()
    doc["schema_version"] = "1.1.0"
    doc["selection"]["mode"] = mode
    doc["selection"]["hybrid_plan_reference"] = None
    doc["external_routes"][0].update(
        endpoint="https://api.search.brave.com/res/v1/web/search",
        dispatch={
            "quota_group": "search-brave",
            "max_in_flight": 1,
            "quota_group_max_in_flight": 2,
        },
        metering={
            "schema_version": "stockqa.external_metering/1.0.0",
            "pricing_ref": "operator-synthetic-pricing/1",
            "charge_policy": "all_http_requests",
            "rejected_request_cost_micros": 3000,
            "usage_unit": "http_requests",
            "max_usage_units_per_request": 1,
        },
    )
    doc["retrieval"]["search_ttl_seconds"] = 3600
    if include_plan:
        doc["execution_plan"] = {
            "schema_version": "stockqa.external_execution_plan/1.0.0",
            "entity_id": "ENT_1",
            "identity_snapshot_sha256": "b" * 64,
            "question_manifest_sha256": "a" * 64,
            "information_as_of": "2026-10-01",
            "locale": "en-US",
            "answer_search_mode": (
                "native_with_external_context"
                if mode == "explicit_hybrid"
                else "external_context_only"
            ),
            "queries": [
                {
                    "query_id": "q1",
                    "query": "Issuer revenue",
                    "question_ids": ["Q1"],
                    "top_k": 2,
                }
            ],
        }
    return doc


def test_search_policy_drops_rehash_and_frozen_plan_locks_while_enforcing_executable_schema(
    tmp_path: Path, monkeypatch
) -> None:
    monkeypatch.setenv("BRAVE_API_KEY", "synthetic-test-key")

    # 1. explicit_hybrid v1.1.0 WITHOUT hybrid_plan_reference or execution_plan is executable.
    exec_doc = _executable_v1_1_policy_doc(mode="explicit_hybrid", include_plan=False)
    exec_path = _write_json(tmp_path / "exec_hybrid.json", exec_doc)
    policy = load_search_policy(exec_path)
    assert policy.mode == "explicit_hybrid"
    assert policy.admitted == ("brave-primary",)
    assert policy.execution_plan is None

    # 2. assert_policy_frozen and execution_query_plans skip per-call _policy_digest re-hashing.
    with monkeypatch.context() as scoped:
        scoped.setattr(
            search_policy_mod,
            "_policy_digest",
            lambda *_a, **_kw: (_ for _ in ()).throw(AssertionError("_policy_digest must not rerun")),
        )
        assert_policy_frozen(policy)
        assert execution_query_plans(policy) == ()

    # 3. Dynamic v1.1.0 policy (no execution_plan) works across receipt, budget, cost resolver, and prepare.
    rec = policy_receipt(policy, external_dispatch_enabled=True)
    assert rec["external_dispatch_enabled"] is True
    assert rec["execution_plan_ready"] is False
    shared_budget = build_shared_external_budget_policy(_budget_policy(), policy)
    assert any(r["id"] == "brave-primary" for r in shared_budget["routes"])
    assert ExternalSearchCostResolver(policy) is not None

    manifest = {"manifest_sha256": "a" * 64, "questions": [{"id": "Q1"}]}
    prepared, receipt = prepare_company_search_policy(
        str(exec_path),
        readonly_recovery=False,
        entity_id="ENT_1",
        identity_snapshot_sha256="b" * 64,
        manifest=manifest,
        question_pack_size=1,
    )
    assert prepared.policy_id == policy.policy_id and receipt is None

    # 4. P1-3 audit fix: non-executable v1.0.0 policy (lacking dispatch/metering) stays rejected everywhere.
    v1_0_path = _write_json(tmp_path / "legacy_v1_0.json", _policy_document())
    legacy_policy = load_search_policy(v1_0_path)
    with pytest.raises(SearchPolicyRejected, match="executable_search_policy_schema_required"):
        execution_query_plans(legacy_policy)
    with pytest.raises(SearchPolicyRejected, match="executable_search_policy_schema_required"):
        policy_receipt(legacy_policy, external_dispatch_enabled=True)
    with pytest.raises(SearchPolicyRejected, match="executable_search_policy_schema_required"):
        build_shared_external_budget_policy(_budget_policy(), legacy_policy)
    with pytest.raises(SearchPolicyRejected, match="executable_search_policy_schema_required"):
        ExternalSearchCostResolver(legacy_policy)
    with pytest.raises(SearchPolicyRejected, match="executable_search_policy_schema_required"):
        prepare_company_search_policy(
            str(v1_0_path),
            readonly_recovery=False,
            entity_id="ENT_1",
            identity_snapshot_sha256="b" * 64,
            manifest=manifest,
            question_pack_size=1,
        )

    # 5. Safety rail #4: missing identity/manifest still fails closed on executable v1.1.0.
    with pytest.raises(SearchPolicyRejected) as missing:
        prepare_company_search_policy(
            str(exec_path),
            readonly_recovery=False,
            entity_id="ENT_1",
            identity_snapshot_sha256=None,
            manifest=None,
            question_pack_size=1,
        )
    assert missing.value.reason == "external_context_requires_identity_and_manifest"

    # 6. Safety rail #3: secret fields in policy JSON remain rejected.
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


def test_refresh_consent_and_work_decision_audit_rails_and_simplifications(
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

    # RefreshConsentClient: accepts additive keys, native_owner_request, skips IQS subprocess & expiry lock,
    # while enforcing request_sha256, policy_sha256, and state/policy alignment (P1-2).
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
    consent_req = {
        "protocol": "iqs.refresh_request/1.0.0",
        "consumer_id": "invest-quick-scan",
    }
    consent_policy = {
        "policy_id": "OP_1",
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
    }
    consent_req_sha = canonical_sha256(consent_req)
    consent_pol_sha = canonical_sha256(consent_policy)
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
            "request_sha256": consent_req_sha,
            "scope_sha256": "2" * 64,
            "policy_sha256": consent_pol_sha,
            "confirmed_at": "2026-10-10T12:01:00Z",
        },
        "request": consent_req,
        "preview": {
            "preview_id": "rv1_" + "b" * 64,
            "request_sha256": consent_req_sha,
            "scope_sha256": "2" * 64,
            "policy_sha256": consent_pol_sha,
            "status": "ready",
            "provider": "openai",
            "model": "mdl-1",
            "items": [item],
            "quote": {"currency": "USD", "max_cost_micros": 1_000_000},
            "created_at": "2026-10-10T12:00:00Z",
            "expires_at": "2026-10-10T12:15:00Z",
        },
        "owner_state": {
            "policy_id": "OP_1",
            "policy_sha256": consent_pol_sha,
            "provider": "openai",
            "model": "mdl-1",
            "items": [item],
            "quote": {"currency": "USD", "max_cost_micros": 1_000_000},
        },
        "owner_policy": consent_policy,
    }
    consent._validate(consent_wire, cid, "fresh_registration")

    # P1-2: tampered request_sha256, policy_sha256, or state/policy drift fails closed in RefreshConsentClient.
    bad_req_sha = copy.deepcopy(consent_wire)
    bad_req_sha["confirmation"]["request_sha256"] = "0" * 64
    bad_req_sha["preview"]["request_sha256"] = "0" * 64
    with pytest.raises(ValueError, match="scope mismatch"):
        consent._validate(bad_req_sha, cid, "fresh_registration")

    bad_state_model = copy.deepcopy(consent_wire)
    bad_state_model["owner_state"]["model"] = "other-model"
    with pytest.raises(ValueError, match="scope mismatch"):
        consent._validate(bad_state_model, cid, "fresh_registration")

    # Safety rail #1: budget policy_id mismatch is still rejected.
    bad_budget_wire = copy.deepcopy(consent_wire)
    bad_budget_wire["owner_policy"]["qa"]["policy_id"] = "BP_WRONG"
    bad_budget_pol_sha = canonical_sha256(bad_budget_wire["owner_policy"])
    bad_budget_wire["confirmation"]["policy_sha256"] = bad_budget_pol_sha
    bad_budget_wire["preview"]["policy_sha256"] = bad_budget_pol_sha
    bad_budget_wire["owner_state"]["policy_sha256"] = bad_budget_pol_sha
    with pytest.raises(ValueError, match="executor policy mismatch"):
        consent._validate(bad_budget_wire, cid, "fresh_registration")

    # StockWikiWorkDecisionAuthority: tolerant subset + skips 6 redundant hashes while enforcing
    # request_sha256, policy_sha256, state/policy alignment, publication rail (P0-1), and delegation rail (P1-1).
    authority = StockWikiWorkDecisionAuthority(
        endpoint,
        work_store=work_store,
        budget_policy_file=budget_path,
        consumer_id="invest-quick-scan",
        confirmation_id=cid,
        clock=lambda: "2026-10-10T18:00:00Z",
    )
    ref = {"entity_id": "ENT_1", "scope": "entity", "scope_id": "ENT_1"}
    wd_decision = {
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
    }
    wd_policy = {
        "protocol": "stockwiki.refresh_owner_policy/1.0.0",
        "policy_id": "OP_1",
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
    }
    wd_pol_sha = canonical_sha256(wd_policy)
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
            "request_sha256": canonical_sha256(wd_decision),
            "policy_sha256": wd_pol_sha,
            "owner_store_id": "STORE_1",
            "action_id": "idem-action-1",
            "confirmed_at": "2026-10-10T12:01:00Z",
            "method": "native_owner_request",
        },
        "request": {
            "protocol": "stockwiki.work_decision_request/1.0.0",
            "consumer_id": "invest-quick-scan",
            "decision_request": wd_decision,
            "permission_request": {
                "consumer_id": "invest-quick-scan",
                "subject_refs": [ref],
                "field_ids": ["f1"],
            },
        },
        "owner_policy": wd_policy,
        "owner_state": {
            "store_id": "STORE_1",
            "policy_id": "OP_1",
            "policy_sha256": wd_pol_sha,
            "provider": "openai",
            "model": "mdl-1",
            "anchors": [{"subject_ref": ref, "identity_revision": 1}],
            "items": [{"question_id": "Q1", "field_id": "f1"}],
        },
    }
    authority._validate(wd_wire)

    # P0-1 audit fix: publish_saved_research NEVER bypasses _validate_publication via 1.0.0 or 1.3.0.
    for spoof_proto in (
        "stockwiki.work_decision_inspection/1.0.0",
        "stockwiki.work_decision_inspection/1.3.0",
    ):
        pub_bypass = copy.deepcopy(wd_wire)
        pub_bypass["protocol"] = spoof_proto
        pub_bypass["request"]["decision_request"]["kind"] = "publish_saved_research"
        pub_bypass["confirmation"]["request_sha256"] = canonical_sha256(
            pub_bypass["request"]["decision_request"]
        )
        with pytest.raises(ValueError):
            authority._validate(pub_bypass)

    # P1-1 audit fix: delegated method or 1.1.0 receipt protocol without valid delegation is rejected.
    for mutate in (
        lambda w: w["confirmation"].update(method="native_owner_delegated_agent"),
        lambda w: w["confirmation"].update(
            protocol="stockwiki.work_decision_confirmation_record/1.1.0"
        ),
    ):
        bad_deleg = copy.deepcopy(wd_wire)
        mutate(bad_deleg)
        with pytest.raises(ValueError, match="kind_invalid"):
            authority._validate(bad_deleg)

    # P1-2 audit fix: request_sha256, policy_sha256, and state/policy alignment fail closed.
    bad_wd_req_sha = copy.deepcopy(wd_wire)
    bad_wd_req_sha["confirmation"]["request_sha256"] = "0" * 64
    with pytest.raises(ValueError, match="confirmation_mismatch"):
        authority._validate(bad_wd_req_sha)

    bad_wd_pol_sha = copy.deepcopy(wd_wire)
    bad_wd_pol_sha["owner_state"]["policy_id"] = "OP_OTHER"
    with pytest.raises(ValueError, match="confirmation_mismatch"):
        authority._validate(bad_wd_pol_sha)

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


def test_locate_execution_inputs_and_additive_spec_roundtrip(
    tmp_path: Path, monkeypatch
) -> None:
    # 1. registered_scope accepts additive spec fields without canonical_bytes re-serialization.
    item, bundle, record = materials()
    spec_with_additive = copy.deepcopy(record["inputs"]["specifications"][0])
    spec_with_additive["additive_producer_note"] = "extra"
    record["inputs"]["specifications"][0] = spec_with_additive
    with monkeypatch.context() as scoped:
        scoped.setattr(
            quick_scan_refresh_execution,
            "canonical_bytes",
            lambda *_a, **_kw: (_ for _ in ()).throw(AssertionError("canonical_bytes must not run")),
        )
        entries = registered_scope([item], bundle, record, information_cutoff="2026-10-10")
        assert list(entries) == ["IQS_05"]

    # 2. P1-4 audit fix: additive spec keys project cleanly into create_or_attach, survive
    #    read_admission_record, and pass _assert_original_registered_binding.
    spec_with_additive["owner_refresh_binding"]["decision_id"] = "route_" + "f" * 64
    store = QuickScanWorkStore(tmp_path / "work.sqlite")
    validated = _validated_specs([spec_with_additive])
    items = _attach_validated_specs(store, validated, run_id="run-d3", scan_id="scan-d3")
    assert len(items) == 1
    cid = "rc1_" + "e" * 64
    action = {
        "confirmation_id": cid,
        "confirmation_sha256": "1" * 64,
        "preview_id": "rv1_" + "2" * 64,
        "scope_sha256": "3" * 64,
        "policy_sha256": "4" * 64,
        "execution_inputs_sha256": "5" * 64,
    }
    normalized = refresh_admission_repo.normalize_admission_inputs(
        action=action,
        specifications=validated,
        run_id="run-d3",
        scan_id="scan-d3",
    )
    import sqlite3
    from contextlib import closing

    with closing(sqlite3.connect(store.path)) as conn:
        conn.row_factory = sqlite3.Row
        refresh_admission_repo.publish_admission_record(
            conn, normalized, items, registered_at=1_700_000_000.0
        )
        conn.commit()
    read_back = refresh_admission_repo.read_registered_admission(store, cid)
    assert read_back is not None
    assert read_back["inputs"]["specifications"][0]["additive_producer_note"] == "extra"

    session = ApprovedRefreshSession.__new__(ApprovedRefreshSession)
    session.service = SimpleNamespace(store=store)
    session.proof = None
    session.entries = {
        "IQS_05": {
            "kind": "work",
            "work_item_id": items[0]["work_item_id"],
            "specification": spec_with_additive,
        }
    }
    work_row = store.get_item(items[0]["work_item_id"])
    binding_row = store.get_owner_refresh_binding(items[0]["work_item_id"])
    assert binding_row is not None
    session._assert_original_registered_binding(
        "IQS_05", work_row, binding_row["binding"], store=store
    )

    # 3. locate_execution_inputs accepts additive native_inputs while still verifying original SHA-256 bytes.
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
