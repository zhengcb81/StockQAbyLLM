"""Regression tests for SQA-G01..G08 dead-gate removal, consumer contracts, and SQA-G16..G19 iron guardrails."""

from __future__ import annotations

import importlib
import json
import math
from pathlib import Path

import pytest

from src.config.llm_config import LLMConfig
from src.config.quick_scan_search_policy import SearchPolicyRejected, load_search_policy
from src.interfaces.owner_work_decision_authority import authorize_owner_work_decision
from src.providers.llm_client import LLMSearchResponse
from src.runners.llm_runner import LLMRunner
from src.storage.refresh_admission_inputs import MAX_BYTES as ADMISSION_MAX_BYTES
from src.storage.research_delivery_authority import require_saved_publication_authority
from src.utils import quick_scan_result_outbox as outbox
from src.utils.quick_scan_c06_authority import (
    authority_adapter_input,
    default_c06_authority,
)
from src.utils.quick_scan_delivery_seal import seal_result_delivery
from src.utils.quick_scan_work_store import Lease, LeaseFencedError, QuickScanWorkStore
from src.utils.quick_scan_work_transport import assert_controlled_generation_payload

REPO_ROOT = Path(__file__).resolve().parents[2]


def test_sqa_g01_g03_dead_delegation_and_permissions_modules_deleted():
    """SQA-G01 & SQA-G03: dead delegated consent & registered permissions modules are gone."""
    for rel in (
        "src/utils/quick_scan_delegated_consent.py",
        "src/utils/quick_scan_owner_budget_permissions.py",
        "src/utils/quick_scan_registered_permissions_cli.py",
    ):
        assert not (REPO_ROOT / rel).exists(), f"{rel} should be deleted"
    pyproject = (REPO_ROOT / "pyproject.toml").read_text(encoding="utf-8")
    assert "stockqa-registered-permissions" not in pyproject
    assert "stockqa-ledger-doctor" in pyproject


def test_sqa_g02_local_work_decision_and_saved_publication_need_zero_external_cli(tmp_path):
    """SQA-G02: owner_authority=None uses local state machine with zero external StockWiki CLI calls."""
    grant = authorize_owner_work_decision(
        None,
        {"kind": "owner_retry_decision", "work_item_id": "WORK_LOCAL_1", "purpose": "retry"},
        1_700_000_000.0,
    )
    assert grant["owner_store_id"] == "local-state-machine"
    assert grant["confirmation_id"].startswith("rc1_")
    pub_req = require_saved_publication_authority(
        {
            "request": {"kind": "publish_saved_research", "work_item_id": "WORK_LOCAL_1"},
            "grant": {},
        },
        None,
        clock=lambda: 1_700_000_000.0,
    )
    assert pub_req["work_item_id"] == "WORK_LOCAL_1"


def test_sqa_g04_empty_cwd_require_search_runs_without_spend_authorization(tmp_path, monkeypatch):
    """SQA-G04: empty CWD --require-search succeeds without spend_authorization.json or TTY."""
    monkeypatch.chdir(tmp_path)
    (tmp_path / "llm_apis.json").write_text(
        json.dumps(
            {
                "default_provider": "mimo",
                "providers": {
                    "mimo": {
                        "enabled": True,
                        "api_key": "test-key",
                        "model": "mimo-v2.6-pro",
                        "base_url": "https://api.xiaomimimo.com/v1",
                        "max_retries": 1,
                        "format_repair_budget": 0,
                    }
                },
            }
        ),
        encoding="utf-8",
    )
    q_file = tmp_path / "questions.json"
    q_file.write_text(
        json.dumps({"questions": [{"question_id": "Q1", "text": "核心竞争力是什么？"}]}),
        encoding="utf-8",
    )
    out_file = tmp_path / "result.json"

    def fake_search(self, prompt, system_prompt="", **kwargs):
        return LLMSearchResponse(
            content=json.dumps(
                {
                    "entity_id": "ENT_EMPTY_CWD",
                    "company_name": "空目录测试公司",
                    "question_id": "Q1",
                    "status": "scored",
                    "score": 8,
                    "description": "无 spend_authorization.json 正常完成。",
                },
                ensure_ascii=False,
            ),
            request_id="req-empty-cwd",
            response_id="resp-empty-cwd",
            actual_model="mimo-v2.6-pro",
            source_urls=("https://example.org/empty-cwd",),
            execution_metadata={
                "provider": "mimo",
                "actual_model": "mimo-v2.6-pro",
                "request_id": "req-empty-cwd",
                "response_id": "resp-empty-cwd",
                "search_status": "executed",
                "search_receipt_id": "resp-empty-cwd",
                "source_urls": ["https://example.org/empty-cwd"],
                "response_status": "completed",
                "http_status_code": 200,
            },
        )

    monkeypatch.setattr("src.providers.llm_client.LLMClient.send_search_request", fake_search)
    assert not (tmp_path / "spend_authorization.json").exists()
    code = LLMRunner().run(
        company="空目录测试公司",
        provider="mimo",
        config=str(q_file),
        output=str(out_file),
        require_search=True,
        entity_id="ENT_EMPTY_CWD",
    )
    assert code == 0
    assert out_file.exists()


def test_sqa_g05_100_question_direct_work_creation_and_high_admission_limit(tmp_path):
    """SQA-G05: 100-question manifest creates work items directly without 4-subprocess gate or 8 MiB cap."""
    assert ADMISSION_MAX_BYTES >= 64 * 1024 * 1024
    store = QuickScanWorkStore(tmp_path / "work.sqlite")
    created_ids = []
    for i in range(1, 101):
        item = store.create_or_attach(
            entity_id="ENT_100Q",
            run_id="run-100q",
            scan_id="scan-100q",
            question_id=f"Q{i:03d}",
            question_fingerprint=f"{i:064x}",
            generation=1,
            scope="entity",
            scope_id="ENT_100Q",
            identity_snapshot_sha256="a" * 64,
            identity_revision=1,
            identity_state="verified",
            source_binding_version=1,
            source_binding_ref="BND_100Q",
            source_binding_refs=["BND_100Q"],
            routing_fingerprint="b" * 64,
        )
        created_ids.append(item["work_item_id"])
    assert len(set(created_ids)) == 100


def test_sqa_g06_g07_per_post_failover_and_non_mimo_provider_unblocked():
    """SQA-G06 & SQA-G07: primary->fallback provider/model switch & DeepSeek payloads pass pre-POST check."""
    # DeepSeek fallback payload with dynamic token count & thinking must not raise per-POST mismatch
    assert_controlled_generation_payload(
        {"model": "deepseek-chat", "max_tokens": 16384},
        provider="deepseek",
        protocol="chat_completions",
    )
    assert_controlled_generation_payload(
        {"model": "custom-model-v2", "max_output_tokens": 65536},
        provider="custom_gateway",
        protocol="responses",
    )


def test_sqa_g08_missing_c06_authority_seals_with_local_defaults(tmp_path):
    """SQA-G08: authority=None falls back to local default C06 coordinates and seals cleanly."""
    defaults = default_c06_authority()
    assert defaults["schema_version"] == "1.0.0"
    projected = authority_adapter_input(None)
    assert projected["producer_build_id"] == "stockqa-local-default"
    assert "standard_observation_v1" in projected["capabilities"]

    from tests.unit.test_qa_net01_c06_seal import _lifecycle, _settle

    store = QuickScanWorkStore(tmp_path / "c06_default.sqlite")
    wid = _settle(store, _lifecycle(store, authority=None), "Q_G08")
    res = seal_result_delivery(store, wid, authority=None)
    assert res["action"] in {"sealed", "already_sealed"}
    delivery = store.get_result_delivery(wid)
    assert delivery is not None and delivery["state"] == "ready"
    outbox.validate_exchange_package(delivery["package"])


def test_iqs_gr01_and_stockwiki_consumer_contracts_remain_importable():
    """Verify every required IQS GR-01 & StockWiki native entrypoint imports cleanly."""
    required_modules = [
        "main_with_llm",
        "src.utils.quick_scan_refresh_admission_cli",
        "src.utils.quick_scan_continuation_bank_cli",
        "src.utils.quick_scan_delivery_control_cli",
        "src.utils.quick_scan_delivery_scope_cli",
        "src.utils.quick_scan_execution_inspect_cli",
        "src.utils.quick_scan_model_policy_cli",
        "src.utils.quick_scan_work_decision_inspect_cli",
        "src.utils.quick_scan_refresh_inspect_cli",
        "src.utils.quick_scan_work_store",
        "src.utils.quick_scan_work_transport",
        "src.utils.quick_scan_company_api",
        "src.utils.quick_scan_ledger_doctor",
    ]
    for mod_name in required_modules:
        mod = importlib.import_module(mod_name)
        assert mod is not None


# ============================================================================
# IRON GUARDRAILS (SQA-G16..SQA-G19) NEGATIVE TESTS — MUST NEVER BE RELAXED
# ============================================================================


def test_guardrail_sqa_g16_atomic_budget_request_cap_enforced(tmp_path):
    """SQA-G16: atomic request/cost cap still rejects over-budget reservations."""
    store = QuickScanWorkStore(tmp_path / "budget_guard.sqlite")
    policy = {
        "configured": True,
        "policy_id": "guard-g16",
        "policy_version": "1.0.0",
        "budget": {
            "currency": "USD",
            "max_requests": 1,
            "max_cost": 1.0,
            "max_cost_per_attempt": 0.5,
        },
        "dispatch": {"max_in_flight_total": 1},
        "cost_policy": {
            "pricing_basis": "user_cap",
            "reserve_before_dispatch": True,
            "unknown_actual_cost_action": "retain_reservation_and_pause",
        },
        "routes": [
            {
                "id": "route-1",
                "provider_config_ref": "mimo",
                "model": "mimo-v2.6-pro",
                "quota_group": "g1",
                "max_in_flight": 1,
                "max_cost_per_attempt": 0.5,
                "eligible": True,
            }
        ],
        "quota_groups": [{"id": "g1", "max_in_flight": 1, "unknown_reset_cooldown_seconds": 60}],
    }
    first = store.reserve_budget_attempt(
        policy,
        budget_attempt_id="BATT_1",
        route_id="route-1",
        provider="mimo",
        model_requested="mimo-v2.6-pro",
        quota_group="g1",
    )
    assert first["budget_attempt_id"] == "BATT_1"
    with pytest.raises(Exception) as exc_info:
        store.reserve_budget_attempt(
            policy,
            budget_attempt_id="BATT_2",
            route_id="route-1",
            provider="mimo",
            model_requested="mimo-v2.6-pro",
            quota_group="g1",
        )
    assert (
        "budget" in str(exc_info.value).lower()
        or "limit" in str(exc_info.value).lower()
        or "in_flight" in str(exc_info.value).lower()
    )


def test_guardrail_sqa_g17_single_dispatch_lease_fencing_and_uncertain_anti_redispatch(tmp_path):
    """SQA-G17: stale lease is fenced and uncertain attempt blocks automatic redispatch."""
    now = [1_700_000_000.0]
    store = QuickScanWorkStore(tmp_path / "lease_guard.sqlite", clock=lambda: now[0])
    item = store.create_or_attach(
        entity_id="ENT_G17",
        run_id="run-g17",
        scan_id="scan-g17",
        question_id="Q1",
        question_fingerprint="a" * 64,
        generation=1,
        scope="entity",
        scope_id="ENT_G17",
        identity_snapshot_sha256="b" * 64,
        identity_revision=1,
        identity_state="verified",
        source_binding_version=1,
        source_binding_ref="BND_G17",
        source_binding_refs=["BND_G17"],
        routing_fingerprint="c" * 64,
    )
    lease = store.claim(item["work_item_id"], lease_seconds=30.0)
    assert lease is not None
    # Second claim while lease is active must be refused
    assert store.claim(item["work_item_id"], lease_seconds=30.0) is None
    # Stale lease token is fenced
    stale = Lease("wrong-token", lease.lease_epoch)
    with pytest.raises(LeaseFencedError):
        store.prepare_attempt(
            item["work_item_id"],
            stale,
            route_id="r1",
            provider="mimo",
            model_requested="mimo-v2.6-pro",
            request_cache_key="REQ_" + "1" * 64,
            prompt_sha256="2" * 64,
        )
    # Mark uncertain -> cannot re-claim even after lease expires!
    att = store.prepare_attempt(
        item["work_item_id"],
        lease,
        route_id="r1",
        provider="mimo",
        model_requested="mimo-v2.6-pro",
        request_cache_key="REQ_" + "1" * 64,
        prompt_sha256="2" * 64,
    )
    store.mark_send_intent(item["work_item_id"], lease, att["attempt_id"])
    store.record_attempt_outcome(item["work_item_id"], lease, att["attempt_id"], outcome="unknown")
    now[0] += 3600.0
    assert store.claim(item["work_item_id"], lease_seconds=30.0) is None


def test_guardrail_sqa_g18_no_secrets_in_policies_and_path_traversal_blocked(tmp_path):
    """SQA-G18: secrets embedded in search/model policies and path traversal are rejected."""
    secret_policy = tmp_path / "bad_search_policy.json"
    secret_policy.write_text(
        json.dumps(
            {
                "schema_version": "stockqa.search_policy/1.0.0",
                "mode": "external",
                "api_key": "sk-leaked-secret",
                "routes": [],
            }
        ),
        encoding="utf-8",
    )
    with pytest.raises((SearchPolicyRejected, ValueError)):
        load_search_policy(secret_policy)

    bad_llm = tmp_path / "bad_llm_apis.json"
    bad_llm.write_text(
        json.dumps(
            {
                "default_provider": "mimo",
                "providers": {
                    "mimo": {
                        "enabled": True,
                        "api_key": "",
                        "model": "mimo-v2.6-pro",
                        "base_url": "https://api.xiaomimimo.com/v1",
                    }
                },
                "quick_scan_model_policy": {
                    "schema_version": "2.0.0",
                    "policy_id": "bad",
                    "authorization": "Bearer leaked-token",
                },
            }
        ),
        encoding="utf-8",
    )
    with pytest.raises(ValueError):
        LLMConfig(str(bad_llm)).get_quick_scan_model_policy()


def test_guardrail_sqa_g19_cross_company_scope_and_non_finite_rejected(tmp_path):
    """SQA-G19: cross-company scope_id mismatch and non-finite lease/numbers are rejected."""
    store = QuickScanWorkStore(tmp_path / "scope_guard.sqlite")
    with pytest.raises(ValueError, match="entity scope_id must equal entity_id"):
        store.create_or_attach(
            entity_id="ENT_COMPANY_A",
            run_id="run-g19",
            scan_id="scan-g19",
            question_id="Q1",
            question_fingerprint="a" * 64,
            generation=1,
            scope="entity",
            scope_id="ENT_COMPANY_B",
            identity_snapshot_sha256="b" * 64,
            identity_revision=1,
            identity_state="verified",
            source_binding_version=1,
            source_binding_ref="BND_G19",
            source_binding_refs=["BND_G19"],
            routing_fingerprint="c" * 64,
        )
    # Non-finite lease seconds must fail closed
    with pytest.raises(ValueError):
        LLMRunner().run(
            company="测试公司",
            require_search=True,
            entity_id="ENT_G19",
            work_lease_seconds=math.nan,
        )
    # Single-company --require-search without --entity-id still fails closed
    with pytest.raises(ValueError):
        LLMRunner().run(company="测试公司", require_search=True)
