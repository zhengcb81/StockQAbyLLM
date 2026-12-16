"""Step 3 regressions: unified 3-tier Flash, dynamic external search, daily UTC USD cap, and over-gate cleanup.

All API keys use the `test-` prefix and all company/financial payloads are synthetic.
"""

from __future__ import annotations

import copy
import json
from decimal import Decimal
from pathlib import Path
from unittest.mock import Mock, patch

import pytest

from src.config.llm_config import LLMConfig, provider_credential_env_names
from src.config.quick_scan_search_policy import load_search_policy
from src.core.models import Question, SearchResult
from src.interfaces.dispatch_context import (
    BudgetBinding,
    DispatchContext,
    WorkBinding,
    WorkBudgetAuthority,
)
from src.interfaces.model_resolution import model_resolution_allowed
from src.interfaces.quick_scan_work_values import (
    BudgetAdmissionError,
    budget_policy_projection,
    canonical_source_urls,
)
from src.interfaces.search_controls import (
    EXECUTION_PROVIDERS,
    SearchCapabilityUnavailable,
    resolve_search_endpoint,
    validate_search_generation_controls,
)
from src.providers.llm_client import (
    LLMClient,
    LLMSearchResponse,
    _request_generation_metadata,
    _search_request_payload,
)
from src.providers.llm_provider import LLMProvider
from src.providers.llm_research_client import research_channel_capabilities
from src.providers.llm_response_parser import LLMResponseParser
from src.runners.llm_runner import LLMRunner
from src.storage.budget_journal import read_daily_utc_spend_micros
from src.utils.llm_integration import OrderedSearchProviderCascade
from src.utils.quick_scan_external_context import retrieve_external_question_context
from src.utils.quick_scan_observation_context import (
    _validate_evidence_url,
    build_observation,
    validate_standard_answer,
)
from src.utils.quick_scan_provider_health import QuickScanProviderHealth
from src.utils.quick_scan_result_outbox import validate_checkpoint_binding
from src.utils.quick_scan_work_store import QuickScanWorkStore
from src.utils.quick_scan_work_transport import (
    _sanitized_standard_answer_diagnostic,
    build_external_question_context_binding,
    parse_standard_pack_member,
)
from tests.unit.test_external_search_provider import _response as _search_http_response
from tests.unit.test_quick_scan_budget import _policy as _budget_policy
from tests.unit.test_quick_scan_external_context import _execution_policy_document
from tests.unit.test_quick_scan_observation_context import (
    CONTEXT as OBS_CONTEXT,
    QID as OBS_QID,
    bound as obs_bound,
    checkpoint as obs_checkpoint,
    content as obs_content,
    normalized as obs_normalized,
)

# ---------------------------------------------------------------------------
# 1. Unified 3-Tier Flash, shared credentials, endpoints, reasoning_effort, 402
# ---------------------------------------------------------------------------


def test_execution_providers_and_v1_1_model_resolution_include_three_tier_flash():
    assert {"openai", "minimax", "mimo", "deepseek", "glm"} <= set(EXECUTION_PROVIDERS)
    for provider in ("minimax", "glm", "mimo", "deepseek"):
        assert model_resolution_allowed(
            provider,
            "chat_completions",
            "fixture-model",
            "fixture-model",
            {
                "schema_version": "1.1.0",
                "aliases": [
                    {
                        "provider": provider,
                        "protocol": "chat_completions",
                        "requested_model": "fixture-model",
                        "resolved_model": "fixture-model-resolved",
                    }
                ],
            },
        )
        assert model_resolution_allowed(
            provider,
            "chat_completions",
            "fixture-model",
            "fixture-model-resolved",
            {
                "schema_version": "1.1.0",
                "aliases": [
                    {
                        "provider": provider,
                        "protocol": "chat_completions",
                        "requested_model": "fixture-model",
                        "resolved_model": "fixture-model-resolved",
                    }
                ],
            },
        )


def test_glm_zai_api_key_coding_paas_endpoint_and_reasoning_effort(tmp_path, monkeypatch):
    monkeypatch.setenv("ZAI_API_KEY", "test-zai-key-001")
    monkeypatch.delenv("GLM_API_KEY", raising=False)
    monkeypatch.delenv("ZHIPU_API_KEY", raising=False)
    monkeypatch.delenv("LLM_API_KEY", raising=False)

    assert provider_credential_env_names("glm")[:3] == (
        "ZAI_API_KEY",
        "GLM_API_KEY",
        "ZHIPU_API_KEY",
    )

    # Endpoint resolution gates tool-less GLM chat_completions on external_context_only=True
    for url in (
        "https://api.z.ai/api/coding/paas/v4/chat/completions",
        "https://api.z.ai/api/paas/v4/chat/completions",
    ):
        with pytest.raises(SearchCapabilityUnavailable):
            resolve_search_endpoint(url, "glm-5.3-flash", "glm")
        resolved_url, provider, protocol = resolve_search_endpoint(
            url, "glm-5.3-flash", "glm", external_context_only=True
        )
        assert resolved_url == url
        assert (provider, protocol) == ("glm", "chat_completions")

    config_path = tmp_path / "llm_apis.json"
    config_path.write_text(
        json.dumps(
            {
                "default_provider": "glm",
                "providers": {
                    "glm": {
                        "enabled": True,
                        "api_key": "",
                        "model": "glm-5.3-flash",
                        "base_url": "https://api.z.ai/api/coding/paas/v4/chat/completions",
                        "reasoning_effort": "low",
                    }
                },
                "quick_scan_model_policy": {
                    "schema_version": "2.0.0",
                    "policy_id": "three-tier-glm",
                    "execution_owner": "StockQAbyLLM",
                    "configured": True,
                    "budget": {
                        "currency": "USD",
                        "max_cost": 10.0,
                        "max_requests": 100,
                        "max_cost_per_attempt": 0.5,
                        "max_daily_utc_cost": 5.0,
                    },
                    "cost_policy": {
                        "pricing_basis": "verified_rate_card",
                        "pricing_ref": "test-card",
                        "reserve_before_dispatch": True,
                        "unknown_actual_cost_action": "retain_reservation_and_pause",
                    },
                    "dispatch": {"max_in_flight_total": 4},
                    "quota_groups": [{"id": "glm-group", "max_in_flight": 2}],
                    "models": [
                        {
                            "id": "tier-2-glm",
                            "enabled": True,
                            "provider_config_ref": "glm",
                            "model": "glm-5.3-flash",
                            "quota_group": "glm-group",
                            "max_in_flight": 2,
                            "reasoning_effort": "low",
                        }
                    ],
                },
            }
        ),
        encoding="utf-8",
    )
    cfg = LLMConfig(str(config_path))
    policy = cfg.get_quick_scan_model_policy()
    assert policy["routes"][0]["eligible"] is True
    assert policy["routes"][0]["unavailable_reason"] is None
    assert policy["routes"][0]["reasoning_effort"] == "low"

    provider_instance = LLMProvider(provider_name="glm", config_file=str(config_path))
    assert provider_instance.api_key == "test-zai-key-001"
    assert provider_instance.reasoning_effort == "low"
    assert provider_instance.thinking_enabled is None

    payload = _search_request_payload(
        "Synthetic query",
        "System prompt",
        "glm-5.3-flash",
        "glm",
        "chat_completions",
        thinking_enabled=provider_instance.thinking_enabled,
        reasoning_effort=provider_instance.reasoning_effort,
    )
    assert payload["reasoning_effort"] == "low"
    assert "thinking" not in payload


def test_minimax_chat_completions_endpoint_and_reasoning_effort():
    for url in (
        "https://api.minimaxi.com/v1/chat/completions",
        "https://api.minimax.io/v1/chat/completions",
    ):
        with pytest.raises(SearchCapabilityUnavailable):
            resolve_search_endpoint(url, "MiniMax-M3.1-Flash", "minimax")
        resolved_url, provider, protocol = resolve_search_endpoint(
            url, "MiniMax-M3.1-Flash", "minimax", external_context_only=True
        )
        assert resolved_url == url
        assert (provider, protocol) == ("minimax", "chat_completions")

    client = LLMClient(
        "test-minimax-key",
        "MiniMax-M3.1-Flash",
        "https://api.minimaxi.com/v1/chat/completions",
        provider_name="minimax",
        reasoning_effort="low",
    )
    assert client.supports_web_search is False
    payload = _search_request_payload(
        "Synthetic query",
        "System prompt",
        "MiniMax-M3.1-Flash",
        "minimax",
        "chat_completions",
        thinking_enabled=client.thinking_enabled,
        reasoning_effort=client.reasoning_effort,
    )
    assert payload["reasoning_effort"] == "low"
    assert "thinking" not in payload
    meta = _request_generation_metadata(payload)
    assert meta["reasoning_effort"] == "low"


def test_mimo_credential_precedence_and_thinking_disabled(tmp_path, monkeypatch):
    monkeypatch.setenv("MIMO_API_KEY", "test-mimo-standard-key")
    monkeypatch.setenv("MIMO_PLAN_API_KEY", "test-mimo-plan-key")
    monkeypatch.delenv("LLM_API_KEY", raising=False)

    assert provider_credential_env_names("mimo", "https://token-plan-cn.xiaomimimo.com/v1")[:2] == (
        "MIMO_PLAN_API_KEY",
        "MIMO_API_KEY",
    )
    assert provider_credential_env_names("mimo", "https://api.xiaomimimo.com/v1")[:2] == (
        "MIMO_API_KEY",
        "MIMO_PLAN_API_KEY",
    )

    plan_cfg = tmp_path / "mimo_plan.json"
    plan_cfg.write_text(
        json.dumps(
            {
                "default_provider": "mimo",
                "providers": {
                    "mimo": {
                        "enabled": True,
                        "api_key": "",
                        "model": "mimo-v2.6-flash",
                        "base_url": "https://token-plan-cn.xiaomimimo.com/v1/chat/completions",
                        "thinking": "disabled",
                    }
                },
            }
        ),
        encoding="utf-8",
    )
    plan_provider = LLMProvider(provider_name="mimo", config_file=str(plan_cfg))
    assert plan_provider.api_key == "test-mimo-plan-key"
    assert plan_provider.thinking_enabled is False
    assert plan_provider.reasoning_effort is None

    payload = _search_request_payload(
        "Synthetic query",
        "System prompt",
        "mimo-v2.6-flash",
        "mimo",
        "chat_completions",
        thinking_enabled=plan_provider.thinking_enabled,
        reasoning_effort=plan_provider.reasoning_effort,
    )
    assert payload["thinking"] == {"type": "disabled"}
    assert "reasoning_effort" not in payload

    std_cfg = tmp_path / "mimo_std.json"
    std_cfg.write_text(
        json.dumps(
            {
                "default_provider": "mimo",
                "providers": {
                    "mimo": {
                        "enabled": True,
                        "api_key": "",
                        "model": "mimo-v2.6-flash",
                        "base_url": "https://api.xiaomimimo.com/v1/chat/completions",
                        "thinking": "disabled",
                    }
                },
            }
        ),
        encoding="utf-8",
    )
    std_provider = LLMProvider(provider_name="mimo", config_file=str(std_cfg))
    assert std_provider.api_key == "test-mimo-standard-key"


def test_reasoning_effort_validation_accepts_allowed_and_rejects_unknown():
    for effort in (None, "none", "minimal", "low", "medium", "high"):
        validate_search_generation_controls(None, None, reasoning_effort=effort)
    with pytest.raises(ValueError, match="reasoning_effort"):
        validate_search_generation_controls(None, None, reasoning_effort="ultra")


def test_http_402_maps_to_quota_exhausted_for_tier_fallback():
    failed = SearchResult(
        title="error",
        snippet="HTTP 402 Payment Required",
        source="llm:minimax",
        status="error",
        metadata={"attempts": [{"http_status_code": 402, "provider_error_code": None}]},
    )
    assert OrderedSearchProviderCascade._fallback_failure_category(failed) == "quota_exhausted"


# ---------------------------------------------------------------------------
# 2. Dynamic external search plan (execution_plan is None) + strict PiT filter
# ---------------------------------------------------------------------------


def test_dynamic_external_search_plan_synthesizes_dedups_and_enforces_pit(tmp_path, monkeypatch):
    monkeypatch.setenv("BRAVE_API_KEY", "test-brave-key")
    doc = _execution_policy_document()
    doc.pop("execution_plan")
    doc["retrieval"]["dynamic_queries_per_question"] = 2
    policy_path = tmp_path / "dynamic-search-policy.json"
    policy_path.write_text(json.dumps(doc), encoding="utf-8")
    policy = load_search_policy(policy_path)
    assert policy.execution_plan is None

    clock = [1_800_000_000.0]
    store = QuickScanWorkStore(tmp_path / "work.sqlite", clock=lambda: clock[0])
    health = QuickScanProviderHealth(tmp_path / "health.sqlite", clock=lambda: clock[0])
    item = store.create_or_attach(
        entity_id="ENT_BABA_FIXTURE",
        question_id="IQS_24",
        generation=1,
        scope="entity",
        scope_id="ENT_BABA_FIXTURE",
        identity_revision=1,
        source_binding_version=1,
        identity_state="verified",
        source_binding_ref="BND_BABA",
        source_binding_refs=["BND_BABA"],
        identity_snapshot_sha256="a" * 64,
        question_fingerprint="b" * 64,
        routing_fingerprint="c" * 64,
        run_id="RUN_BABA",
        scan_id="SCAN_BABA",
    )
    lease = store.claim(item["work_item_id"], lease_seconds=300)
    assert lease is not None

    obs_context = {
        "canonical_name": "Alibaba Group Holding",
        "ticker": "BABA",
        "questions": {
            "IQS_24": {
                "metadata": {
                    "entity_id": "ENT_BABA_FIXTURE",
                    "question_id": "IQS_24",
                    "information_cutoff": "2026-10-08",
                    "field_id": "score.cloud_ai_growth",
                },
                "subject_binding": {
                    "question_contract": {
                        "id": "IQS_24",
                        "title": "Cloud AI revenue durability",
                    }
                },
            }
        },
    }

    captured_queries: list[str] = []
    mock_session = Mock()

    def _fake_request(method, url, *, params=None, headers=None, timeout=None, **kwargs):
        captured_queries.append(str((params or {}).get("q", "")))
        payload = {
            "web": {
                "results": [
                    {
                        "url": "https://ir.alibaba.example/fy26-cloud",
                        "title": "Alibaba Cloud AI update (in-window)",
                        "description": "Cloud AI demand remained robust before cutoff.",
                        "page_age": "2026-09-15T00:00:00Z",
                    },
                    {
                        "url": "https://news.example/post-cutoff-leak",
                        "title": "Future post-cutoff report",
                        "description": "Must be dropped by strict PiT filter.",
                        "page_age": "2026-10-20T00:00:00Z",
                    },
                ]
            }
        }
        return _search_http_response(
            json.dumps(payload).encode("utf-8"), request_id=f"req-{len(captured_queries)}"
        )

    mock_session.request.side_effect = _fake_request
    model_policy = _budget_policy()

    with patch(
        "src.utils.http_client.http_client_manager.get_metered_sync_session",
        return_value=mock_session,
    ):
        first = retrieve_external_question_context(
            store,
            item["work_item_id"],
            lease,
            policy,
            model_policy,
            question_manifest_sha256="d" * 64,
            health_store=health,
            unknown_reset_cooldown_seconds=60,
            rate_limit_cooldown_seconds=60,
            observation_context=obs_context,
        )
        # Second call MUST reuse cached search operations via lookup_external_search (0 new HTTP)
        second = retrieve_external_question_context(
            store,
            item["work_item_id"],
            lease,
            policy,
            model_policy,
            question_manifest_sha256="d" * 64,
            health_store=health,
            unknown_reset_cooldown_seconds=60,
            rate_limit_cooldown_seconds=60,
            observation_context=obs_context,
        )

    assert len(captured_queries) == 2
    assert all("Alibaba Group Holding" in q and "BABA" in q and "2026" in q for q in captured_queries)
    assert first == second
    assert first["information_as_of"] == "2026-10-08"
    urls = [src["url"] for src in first["sources"]]
    assert urls == ["https://ir.alibaba.example/fy26-cloud"]
    assert "https://news.example/post-cutoff-leak" not in urls


# ---------------------------------------------------------------------------
# 3. Ruthless over-gate cleanup (Alibaba IQS_24 & DuPont DUPONT_06 replays)
#    + proving all 4 ironclad safety rails are STILL enforced
# ---------------------------------------------------------------------------


def test_alibaba_iqs24_provisional_scored_and_valueless_pdf_query_flag():
    # Valueless query flag must NOT get a stray '=' appended
    raw_hkex = (
        "https://www.hkexnews.hk/listedco/listconews/sehk/2025/0410/2025041000123.pdf"
        "?1744279156000.pdf"
    )
    assert canonical_source_urls([raw_hkex]) == [raw_hkex]

    # Provisional scored answer with evidence=[] must pass validate_standard_answer,
    # build_observation, AND validate_checkpoint_binding end-to-end.
    body = obs_content()
    body["evidence"] = []
    body["score"] = 7
    body["status"] = "scored"
    saved = validate_standard_answer(
        body,
        metadata=OBS_CONTEXT["questions"][OBS_QID]["metadata"],
        normalized_answer=obs_normalized(body),
        source_urls=[],
    )
    assert saved == body

    cp = obs_checkpoint()
    cp["answer"]["score"] = 7
    observation = build_observation(
        cp,
        context=obs_bound(),
        standard_answer=body,
        started_at="2026-09-22T09:00:00Z",
    )
    assert observation["answer"]["evidence"] == []
    validate_checkpoint_binding(
        {"items": [{"observation": observation}]},
        {"payload": cp},
    )


def test_dupont_06_relaxed_optional_metric_metadata_accepted_while_pit_enforced():
    body = obs_content()
    body["metrics"] = [
        {
            "metric_id": "financial.operating_margin",
            "value": 24.5,
            "unit": "currency",  # intentionally non-canonical + missing currency
            "currency": None,
            "unit_detail": None,
            "period_start": None,
            "period_end": None,
            "basis": "current",
            "definition": "ElectronicsCo pro-forma operating margin",
            "evidence_ids": [],  # numeric metric without evidence_ids
        },
        {
            "metric_id": "financial.operating_margin",  # repeated without period_end
            "value": 18.2,
            "unit": "other",  # missing unit_detail
            "currency": None,
            "unit_detail": None,
            "period_start": None,
            "period_end": None,
            "basis": "current",
            "definition": "IndustrialsCo pro-forma operating margin",
            "evidence_ids": [],
        },
    ]
    assert (
        validate_standard_answer(
            body,
            metadata=OBS_CONTEXT["questions"][OBS_QID]["metadata"],
            normalized_answer=obs_normalized(body),
            source_urls=["https://example.invalid/company"],
        )
        == body
    )

    # Strict PiT rail #4 MUST STILL REJECT post-cutoff non-forward metric period
    post_cutoff = copy.deepcopy(body)
    post_cutoff["metrics"][0]["period_end"] = "2099-12-31"
    with pytest.raises(ValueError, match="invalid metric period"):
        validate_standard_answer(
            post_cutoff,
            metadata=OBS_CONTEXT["questions"][OBS_QID]["metadata"],
            normalized_answer=obs_normalized(post_cutoff),
            source_urls=["https://example.invalid/company"],
        )


def test_pack_member_accepts_dict_description_merges_outer_fields_and_adopts_non_null_date():
    full_body = obs_content()
    outer_moved = {
        "missing_fields": full_body.pop("missing_fields"),
        "coverage": full_body.pop("coverage"),
        "evidence": full_body.pop("evidence"),
        "watch_triggers": full_body.pop("watch_triggers"),
        "counterevidence": full_body.pop("counterevidence"),
    }
    full_body["information_as_of"] = None  # inner None, outer non-None -> adopt outer

    member = {
        "entity_id": OBS_CONTEXT["questions"][OBS_QID]["metadata"]["entity_id"],
        "question_id": OBS_QID,
        "status": full_body["status"],
        "score": full_body["score"],
        "information_as_of": "2026-09-01",
        "description": full_body,  # dict instead of JSON string
        **outer_moved,
    }
    parsed = parse_standard_pack_member(
        member,
        context=obs_bound(),
        source_urls=[],
    )
    assert parsed["information_as_of"] == "2026-09-01"
    assert parsed["coverage"] == outer_moved["coverage"]
    assert parsed["evidence"] == outer_moved["evidence"]

    # Diagnostic helper produces compact sanitized reason code
    assert (
        _sanitized_standard_answer_diagnostic(ValueError("answer information after cutoff"))
        == "full_standard_answer_invalid:information_after_cutoff"
    )


def test_single_entity_parser_normalizes_omitted_or_minor_typo_uuid_and_rejects_foreign():
    parser = LLMResponseParser()
    expected_id = "ENT_a1b2c3d4-1111-4222-8333-1234567890ab"
    for candidate_id in (
        None,  # omitted
        "ENT_a1b2c3d4-1111-4222-8333-1234567890ac",  # 1-char typo
        "ENT_a1b2c3d4-1111-4222-8333-1234567890ba",  # transposition (edit distance 1)
        "ENT_a1b2c3d4-1111-4222-8333-1234567890xy",  # 2-char typo
    ):
        item = {
            "question_id": "IQS_01",
            "company_name": "Synthetic Co",
            "status": "scored",
            "score": 8,
            "description": "Valid answer body.",
        }
        if candidate_id is not None:
            item["entity_id"] = candidate_id
        pack = parser.parse_question_pack_response(
            json.dumps({"answers": [item]}),
            ["IQS_01"],
            expected_entity_id=expected_id,
            expected_company_name="Synthetic Co",
        )
        assert pack is not None
        assert pack.invalid_question_ids == ()
        assert len(pack.answers) == 1
        assert pack.answers[0].entity_id == expected_id

    # Completely different issuer MUST still be rejected (Rail #4)
    foreign_item = {
        "entity_id": "ENT_99999999-9999-4999-8999-999999999999",
        "question_id": "IQS_01",
        "company_name": "Synthetic Co",
        "status": "scored",
        "score": 8,
        "description": "Foreign issuer answer.",
    }
    foreign_pack = parser.parse_question_pack_response(
        json.dumps({"answers": [foreign_item]}),
        ["IQS_01"],
        expected_entity_id=expected_id,
        expected_company_name="Synthetic Co",
    )
    assert foreign_pack is None or (
        foreign_pack.answers == () and foreign_pack.invalid_question_ids == ("IQS_01",)
    )


def test_safety_rails_still_reject_pit_violations_foreign_identity_raw_html_and_credentials():
    meta = OBS_CONTEXT["questions"][OBS_QID]["metadata"]

    # 1. Post-cutoff evidence published_at
    future_ev = obs_content()
    future_ev["evidence"][0]["published_at"] = "2026-09-23"
    with pytest.raises(ValueError, match="after cutoff"):
        validate_standard_answer(
            future_ev, metadata=meta, normalized_answer=obs_normalized(future_ev), source_urls=[]
        )

    # 2. Foreign issuer entity_id in body
    wrong_issuer = obs_content()
    wrong_issuer["entity_id"] = "ENT_COMPLETELY_DIFFERENT"
    with pytest.raises(ValueError, match="subject mismatch"):
        validate_standard_answer(
            wrong_issuer,
            metadata=meta,
            normalized_answer=obs_normalized(wrong_issuer),
            source_urls=[],
        )

    # 3. raw_html ban
    with_html = obs_content()
    with_html["raw_html"] = "<html>forbidden</html>"
    with pytest.raises(ValueError, match="lightweight"):
        validate_standard_answer(
            with_html, metadata=meta, normalized_answer=obs_normalized(with_html), source_urls=[]
        )

    # 4. Embedded credential / sensitive query param in evidence URL
    cred_ev = obs_content()
    cred_ev["evidence"][0]["url"] = "https://example.invalid/doc?api_key=test-secret"
    with pytest.raises(ValueError, match="sensitive"):
        validate_standard_answer(
            cred_ev, metadata=meta, normalized_answer=obs_normalized(cred_ev), source_urls=[]
        )


# ---------------------------------------------------------------------------
# 4. Additive Hard Daily UTC USD Cap + SHA-256 backward compatibility
# ---------------------------------------------------------------------------


def test_daily_utc_usd_cap_enforced_atomically_resets_at_midnight_and_preserves_sha256(tmp_path):
    base_policy = _budget_policy(max_cost=10.0, max_cost_per_attempt=0.05)
    none_policy = copy.deepcopy(base_policy)
    none_policy["budget"]["max_daily_utc_cost"] = None

    # Omitting vs explicit None produces byte-identical policy_snapshot_sha256!
    base_proj = budget_policy_projection(base_policy)
    none_proj = budget_policy_projection(none_policy)
    assert base_proj["max_daily_utc_cost_micros"] is None
    assert none_proj["max_daily_utc_cost_micros"] is None
    assert base_proj["policy_snapshot_sha256"] == none_proj["policy_snapshot_sha256"]

    # Read-only helper returns 0 when DB does not exist WITHOUT creating the file
    missing_db = tmp_path / "does_not_exist.sqlite"
    assert read_daily_utc_spend_micros(missing_db) == 0
    assert not missing_db.exists()

    # Configure policy with hard daily UTC cap of $0.05 (50,000 micros), attempt cap $0.03 (30,000 micros)
    capped_policy = _budget_policy(max_cost=10.0, max_cost_per_attempt=0.03)
    capped_policy["budget"]["max_daily_utc_cost"] = 0.05
    assert budget_policy_projection(capped_policy)["max_daily_utc_cost_micros"] == 50_000

    # Day 1: 2026-12-16 12:00:00 UTC
    day1_noon = 1_797_422_400.0
    clock = [day1_noon]
    db_path = tmp_path / "daily_cap.sqlite"
    store = QuickScanWorkStore(db_path, clock=lambda: clock[0])

    # Attempt 1: reserves 30,000 micros -> allowed; settle at 40,000 micros ($0.04)
    res1 = store.reserve_budget_attempt(
        capped_policy,
        budget_attempt_id="ATT_DAY1_1",
        route_id="route-a1",
        provider="provider-a1",
        model_requested="fixture-a",
        quota_group="A",
    )
    assert res1["reserved_cost_micros"] == 30_000
    assert read_daily_utc_spend_micros(db_path, now_epoch=clock[0]) == 30_000
    store.record_budget_outcome(
        "ATT_DAY1_1",
        outcome="response_available",
        http_status_code=200,
        actual_cost=Decimal("0.04"),
        cost_source_ref="fixture-price-v1",
    )
    assert read_daily_utc_spend_micros(db_path, now_epoch=clock[0]) == 40_000

    # Attempt 2 same UTC day: 40,000 + 30,000 = 70,000 > 50,000 -> daily_budget_exhausted!
    with pytest.raises(BudgetAdmissionError) as exc_info:
        store.reserve_budget_attempt(
            capped_policy,
            budget_attempt_id="ATT_DAY1_2",
            route_id="route-a1",
            provider="provider-a1",
            model_requested="fixture-a",
            quota_group="A",
        )
    assert exc_info.value.reason == "daily_budget_exhausted"

    # Advance clock past UTC midnight -> daily spend resets to 0, new reservation admitted!
    clock[0] = day1_noon + 86_400.0
    assert read_daily_utc_spend_micros(db_path, now_epoch=clock[0]) == 0
    res2 = store.reserve_budget_attempt(
        capped_policy,
        budget_attempt_id="ATT_DAY2_1",
        route_id="route-a1",
        provider="provider-a1",
        model_requested="fixture-a",
        quota_group="A",
    )
    assert res2["reserved_cost_micros"] == 30_000
    assert read_daily_utc_spend_micros(db_path, now_epoch=clock[0]) == 30_000

    # P2-1: Upper UTC day bound ensures Day 2 spend is NOT included in Day 1 window!
    assert read_daily_utc_spend_micros(db_path, now_epoch=day1_noon) == 40_000


# ---------------------------------------------------------------------------
# 5. Round 1 adversarial audit regressions (P0-1, P1-1..P1-4, P2-1..P2-4)
# ---------------------------------------------------------------------------


def test_p0_durable_three_tier_http_402_failover_completes_without_uncertain(tmp_path, monkeypatch):
    """P0-1: Tier 1 (minimax 402) -> Tier 2 (glm 402) -> Tier 3 (mimo 200) succeeds durably."""
    monkeypatch.setenv("MINIMAX_API_KEY", "test-minimax-key")
    monkeypatch.setenv("ZAI_API_KEY", "test-zai-key")
    monkeypatch.setenv("MIMO_API_KEY", "test-mimo-key")
    monkeypatch.setenv("BRAVE_API_KEY", "test-brave-key")

    config_path = tmp_path / "llm_apis.json"
    config_path.write_text(
        json.dumps(
            {
                "default_provider": "minimax",
                "providers": {
                    "minimax": {
                        "enabled": True,
                        "api_key": "",
                        "model": "MiniMax-M3.1-Flash",
                        "base_url": "https://api.minimaxi.com/v1/chat/completions",
                        "reasoning_effort": "low",
                    },
                    "glm": {
                        "enabled": True,
                        "api_key": "",
                        "model": "glm-5.3-flash",
                        "base_url": "https://api.z.ai/api/coding/paas/v4/chat/completions",
                        "reasoning_effort": "low",
                    },
                    "mimo": {
                        "enabled": True,
                        "api_key": "",
                        "model": "mimo-v2.6-flash",
                        "base_url": "https://api.xiaomimimo.com/v1/chat/completions",
                        "thinking": "disabled",
                    },
                },
                "quick_scan_model_policy": {
                    "schema_version": "2.0.0",
                    "policy_id": "three-tier-402-failover",
                    "execution_owner": "StockQAbyLLM",
                    "configured": True,
                    "budget": {
                        "currency": "USD",
                        "max_cost": 10.0,
                        "max_requests": 20,
                        "max_cost_per_attempt": 0.5,
                    },
                    "cost_policy": {
                        "pricing_basis": "verified_rate_card",
                        "pricing_ref": "test-card",
                        "reserve_before_dispatch": True,
                        "unknown_actual_cost_action": "retain_reservation_and_pause",
                    },
                    "dispatch": {"max_in_flight_total": 4},
                    "quota_groups": [
                        {"id": "minimax-group", "max_in_flight": 2},
                        {"id": "glm-group", "max_in_flight": 2},
                        {"id": "mimo-group", "max_in_flight": 2},
                    ],
                    "models": [
                        {
                            "id": "tier-1-minimax",
                            "enabled": True,
                            "provider_config_ref": "minimax",
                            "model": "MiniMax-M3.1-Flash",
                            "quota_group": "minimax-group",
                            "max_in_flight": 2,
                        },
                        {
                            "id": "tier-2-glm",
                            "enabled": True,
                            "provider_config_ref": "glm",
                            "model": "glm-5.3-flash",
                            "quota_group": "glm-group",
                            "max_in_flight": 2,
                        },
                        {
                            "id": "tier-3-mimo",
                            "enabled": True,
                            "provider_config_ref": "mimo",
                            "model": "mimo-v2.6-flash",
                            "quota_group": "mimo-group",
                            "max_in_flight": 2,
                        },
                    ],
                    "fallback": {"max_attempts_per_dispatch_round": 3},
                },
            }
        ),
        encoding="utf-8",
    )
    cfg = LLMConfig(str(config_path))
    model_policy = cfg.get_quick_scan_model_policy()
    route_providers = LLMRunner._build_route_providers(
        model_policy,
        company="Synthetic Corp",
        entity_id="ENT_402_FIXTURE",
        config_file=config_path,
    )

    clock = [1_800_000_000.0]
    store = QuickScanWorkStore(tmp_path / "work.sqlite", clock=lambda: clock[0])
    health = QuickScanProviderHealth(tmp_path / "health.sqlite", clock=lambda: clock[0])

    # Retrieve durable external context so minimax/glm tool-less chat_completions are admitted
    search_doc = _execution_policy_document()
    search_doc.pop("execution_plan")
    search_policy_path = tmp_path / "search-policy.json"
    search_policy_path.write_text(json.dumps(search_doc), encoding="utf-8")
    search_policy = load_search_policy(search_policy_path)

    item = store.create_or_attach(
        entity_id="ENT_402_FIXTURE",
        question_id="IQS_01",
        generation=1,
        scope="entity",
        scope_id="ENT_402_FIXTURE",
        identity_revision=1,
        source_binding_version=1,
        identity_state="verified",
        source_binding_ref="BND_402",
        source_binding_refs=["BND_402"],
        identity_snapshot_sha256="a" * 64,
        question_fingerprint="b" * 64,
        routing_fingerprint="c" * 64,
        run_id="RUN_402",
        scan_id="SCAN_402",
    )
    lease = store.claim(item["work_item_id"], lease_seconds=300)
    assert lease is not None

    search_session = Mock()
    search_session.request.return_value = _search_http_response(
        json.dumps(
            {
                "web": {
                    "results": [
                        {
                            "url": "https://ir.synthetic.example/annual",
                            "title": "Synthetic annual report",
                            "description": "Revenue grew 20% before cutoff.",
                            "page_age": "2026-09-15T00:00:00Z",
                        }
                    ]
                }
            }
        ).encode("utf-8"),
        request_id="req-ext-1",
    )
    with patch(
        "src.utils.http_client.http_client_manager.get_metered_sync_session",
        return_value=search_session,
    ):
        retrieved = retrieve_external_question_context(
            store,
            item["work_item_id"],
            lease,
            search_policy,
            model_policy,
            question_manifest_sha256="d" * 64,
            health_store=health,
            unknown_reset_cooldown_seconds=60,
            rate_limit_cooldown_seconds=60,
            observation_context={
                "canonical_name": "Synthetic Corp",
                "questions": {
                    "IQS_01": {
                        "metadata": {
                            "entity_id": "ENT_402_FIXTURE",
                            "question_id": "IQS_01",
                            "information_cutoff": "2026-10-08",
                        }
                    }
                },
            },
        )
    ext_binding = build_external_question_context_binding(
        store,
        item["work_item_id"],
        lease,
        search_policy,
        [r["operation_id"] for r in retrieved["retrievals"]],
        question_manifest_sha256="d" * 64,
    )

    sent_payloads: list[tuple[str, dict]] = []
    llm_session = Mock()

    import requests as _requests

    def _fake_llm_post(url, *, headers=None, json=None, timeout=None, **kwargs):
        sent_payloads.append((url, dict(json or {})))
        resp = Mock()
        if "minimaxi.com" in url:
            body = {"error": {"code": "insufficient_balance", "message": "payment required"}}
            raw = __import__("json").dumps(body).encode("utf-8")
            resp.status_code = 402
            resp.headers = {"x-request-id": "req-mm-402"}
            resp.content = raw
            resp.text = raw.decode("utf-8")
            resp.json.return_value = body
            resp.raise_for_status.side_effect = _requests.HTTPError("402", response=resp)
            return resp
        if "api.z.ai" in url:
            body = {"error": {"code": "quota_exceeded", "message": "payment required"}}
            raw = __import__("json").dumps(body).encode("utf-8")
            resp.status_code = 402
            resp.headers = {"x-request-id": "req-glm-402"}
            resp.content = raw
            resp.text = raw.decode("utf-8")
            resp.json.return_value = body
            resp.raise_for_status.side_effect = _requests.HTTPError("402", response=resp)
            return resp
        answer_json = __import__("json").dumps(
            {
                "entity_id": "ENT_402_FIXTURE",
                "question_id": "IQS_01",
                "company_name": "Synthetic Corp",
                "status": "scored",
                "score": 8,
                "description": "Durable tier-3 mimo answer after tier-1 and tier-2 HTTP 402.",
                "information_as_of": "2026-09-15",
            }
        )
        body = {
            "id": "resp-mimo-200",
            "model": "mimo-v2.6-flash",
            "choices": [
                {
                    "finish_reason": "stop",
                    "message": {"role": "assistant", "content": answer_json},
                }
            ],
            "usage": {"prompt_tokens": 100, "completion_tokens": 50, "total_tokens": 150},
        }
        raw = __import__("json").dumps(body).encode("utf-8")
        resp.status_code = 200
        resp.headers = {"x-request-id": "req-mimo-200"}
        resp.content = raw
        resp.text = raw.decode("utf-8")
        resp.json.return_value = body
        resp.raise_for_status.return_value = None
        return resp

    llm_session.post.side_effect = _fake_llm_post
    cascade = OrderedSearchProviderCascade(
        route_providers,
        model_policy["routes"],
        require_search=True,
        policy_version=model_policy["policy_version"],
        quota_groups=model_policy["quota_groups"],
        health_store=health,
        max_attempts_per_dispatch_round=3,
    )
    dispatch = DispatchContext(
        work=WorkBinding(
            store,
            item["work_item_id"],
            lease,
            budget_authority=WorkBudgetAuthority.TRANSPORT,
        ),
        budget=BudgetBinding(
            store,
            model_policy,
            cost_resolver=lambda receipt: {
                "actual_cost": Decimal("0")
                if receipt.get("http_status_code") == 402
                else Decimal("0.001"),
                "pricing_ref": "test-card",
                "source_ref": "test-card",
            },
        ),
        external_context=ext_binding,
    )

    with patch(
        "src.providers.llm_client.http_client_manager.get_sync_session",
        return_value=llm_session,
    ):
        results = cascade.search_question(
            Question("Evaluate revenue durability", question_id="IQS_01"),
            dispatch_context=dispatch,
        )

    assert len(results) == 1
    assert results[0].status == "scored"
    assert results[0].score == 8
    assert store.get_item(item["work_item_id"])["status"] == "leased"

    attempts = store.list_attempts(item["work_item_id"])
    assert len(attempts) == 3
    assert [a["phase"] for a in attempts] == [
        "confirmed_failure",
        "confirmed_failure",
        "response_available",
    ]
    assert [a["http_status_code"] for a in attempts] == [402, 402, 200]
    assert [a["failure_category"] for a in attempts[:2]] == ["quota_exhausted", "quota_exhausted"]

    # Verify per-tier payload mutual exclusion across all 3 tiers
    assert len(sent_payloads) == 3
    mm_url, mm_payload = sent_payloads[0]
    glm_url, glm_payload = sent_payloads[1]
    mimo_url, mimo_payload = sent_payloads[2]
    assert "minimaxi.com" in mm_url
    assert mm_payload["reasoning_effort"] == "low" and "thinking" not in mm_payload
    assert "api.z.ai" in glm_url
    assert glm_payload["reasoning_effort"] == "low" and "thinking" not in glm_payload
    assert "xiaomimimo.com" in mimo_url
    assert mimo_payload["thinking"] == {"type": "disabled"} and "reasoning_effort" not in mimo_payload


def test_p1_1_mutual_exclusion_across_config_runner_pack_and_client(tmp_path, monkeypatch):
    """P1-1: reasoning_effort and thinking are strictly mutually exclusive across every layer."""
    monkeypatch.setenv("MINIMAX_API_KEY", "test-minimax-key")
    monkeypatch.setenv("ZAI_API_KEY", "test-zai-key")
    monkeypatch.setenv("MIMO_API_KEY", "test-mimo-key")

    # 1. Fail-closed on simultaneous reasoning_effort + thinking in validation & payload
    with pytest.raises(ValueError, match="mutually exclusive"):
        validate_search_generation_controls(True, None, reasoning_effort="low")
    with pytest.raises(ValueError, match="mutually exclusive"):
        _search_request_payload(
            "q",
            "sys",
            "MiniMax-M3.1-Flash",
            "minimax",
            "chat_completions",
            thinking_enabled=True,
            reasoning_effort="low",
        )

    # 2. Config rejects provider or route declaring BOTH reasoning_effort and thinking
    bad_route_cfg = tmp_path / "bad_route.json"
    bad_route_cfg.write_text(
        json.dumps(
            {
                "default_provider": "glm",
                "providers": {
                    "glm": {
                        "enabled": True,
                        "api_key": "",
                        "model": "glm-5.3-flash",
                        "base_url": "https://api.z.ai/api/coding/paas/v4/chat/completions",
                    }
                },
                "quick_scan_model_policy": {
                    "schema_version": "2.0.0",
                    "policy_id": "bad-both",
                    "execution_owner": "StockQAbyLLM",
                    "configured": True,
                    "budget": {
                        "currency": "USD",
                        "max_cost": 1.0,
                        "max_requests": 10,
                        "max_cost_per_attempt": 0.1,
                    },
                    "cost_policy": {
                        "pricing_basis": "verified_rate_card",
                        "pricing_ref": "test",
                        "reserve_before_dispatch": True,
                        "unknown_actual_cost_action": "retain_reservation_and_pause",
                    },
                    "dispatch": {"max_in_flight_total": 1},
                    "quota_groups": [{"id": "g", "max_in_flight": 1}],
                    "models": [
                        {
                            "id": "bad",
                            "enabled": True,
                            "provider_config_ref": "glm",
                            "model": "glm-5.3-flash",
                            "quota_group": "g",
                            "max_in_flight": 1,
                            "reasoning_effort": "low",
                            "thinking": "disabled",
                        }
                    ],
                },
            }
        ),
        encoding="utf-8",
    )
    with pytest.raises(ValueError, match="不能同时配置"):
        LLMConfig(str(bad_route_cfg)).get_quick_scan_model_policy()

    # 3. Route override clears conflicting inherited provider field
    override_cfg = tmp_path / "override.json"
    override_cfg.write_text(
        json.dumps(
            {
                "default_provider": "minimax",
                "providers": {
                    "minimax": {
                        "enabled": True,
                        "api_key": "",
                        "model": "MiniMax-M3.1-Flash",
                        "base_url": "https://api.minimaxi.com/v1/chat/completions",
                        "thinking": "disabled",  # provider has thinking, route overrides with reasoning_effort
                    },
                    "glm": {
                        "enabled": True,
                        "api_key": "",
                        "model": "glm-5.3-flash",
                        "base_url": "https://api.z.ai/api/coding/paas/v4/chat/completions",
                        "reasoning_effort": "low",
                    },
                    "mimo": {
                        "enabled": True,
                        "api_key": "",
                        "model": "mimo-v2.6-flash",
                        "base_url": "https://api.xiaomimimo.com/v1/chat/completions",
                        "reasoning_effort": "medium",  # provider has reasoning_effort, route overrides with thinking
                    },
                },
                "quick_scan_model_policy": {
                    "schema_version": "2.0.0",
                    "policy_id": "three-tier-override",
                    "execution_owner": "StockQAbyLLM",
                    "configured": True,
                    "budget": {
                        "currency": "USD",
                        "max_cost": 5.0,
                        "max_requests": 20,
                        "max_cost_per_attempt": 0.5,
                    },
                    "cost_policy": {
                        "pricing_basis": "verified_rate_card",
                        "pricing_ref": "test",
                        "reserve_before_dispatch": True,
                        "unknown_actual_cost_action": "retain_reservation_and_pause",
                    },
                    "dispatch": {"max_in_flight_total": 4},
                    "quota_groups": [{"id": "g", "max_in_flight": 2}],
                    "models": [
                        {
                            "id": "r-mm",
                            "enabled": True,
                            "provider_config_ref": "minimax",
                            "model": "MiniMax-M3.1-Flash",
                            "quota_group": "g",
                            "max_in_flight": 1,
                            "reasoning_effort": "low",
                        },
                        {
                            "id": "r-glm",
                            "enabled": True,
                            "provider_config_ref": "glm",
                            "model": "glm-5.3-flash",
                            "quota_group": "g",
                            "max_in_flight": 1,
                        },
                        {
                            "id": "r-mimo",
                            "enabled": True,
                            "provider_config_ref": "mimo",
                            "model": "mimo-v2.6-flash",
                            "quota_group": "g",
                            "max_in_flight": 1,
                            "thinking": "disabled",
                        },
                    ],
                },
            }
        ),
        encoding="utf-8",
    )
    policy = LLMConfig(str(override_cfg)).get_quick_scan_model_policy()
    assert policy["routes"][0].get("reasoning_effort") == "low"
    assert "thinking" not in policy["routes"][0]
    assert policy["routes"][1].get("reasoning_effort") == "low"
    assert "thinking" not in policy["routes"][1]
    assert policy["routes"][2].get("thinking") is False
    assert "reasoning_effort" not in policy["routes"][2]

    # 4. _build_route_providers preserves per-tier controls even if default thinking_enabled=True is passed
    providers = LLMRunner._build_route_providers(
        policy,
        company="Synthetic Co",
        entity_id="ENT_1",
        config_file=override_cfg,
        thinking_enabled=True,
    )
    mm_p, glm_p, mimo_p = providers
    assert mm_p is not None and mm_p.reasoning_effort == "low" and mm_p.thinking_enabled is None
    assert glm_p is not None and glm_p.reasoning_effort == "low" and glm_p.thinking_enabled is None
    assert mimo_p is not None and mimo_p.thinking_enabled is False and mimo_p.reasoning_effort is None

    # 5. search_question_pack respects each tier without emitting both or overriding mimo thinking=False
    questions = [Question("Q1 text", question_id="IQS_01")]
    pack_answer_json = json.dumps(
        {
            "answers": [
                {
                    "entity_id": "ENT_1",
                    "question_id": "IQS_01",
                    "company_name": "Synthetic Co",
                    "status": "scored",
                    "score": 7,
                    "description": "Synthetic pack answer.",
                }
            ]
        }
    )
    # Tool-less chat tiers (minimax, glm) via standalone non-search pack -> send_request
    for provider in (mm_p, glm_p):
        provider.require_search = False
        mock_req = Mock(return_value=pack_answer_json)
        provider.client.send_request = mock_req
        provider.search_question_pack(questions, standalone=True)
        call_kwargs = mock_req.call_args.kwargs
        assert call_kwargs["reasoning_effort"] == "low"
        assert "thinking_enabled" not in call_kwargs
    # Native-search tier (mimo with thinking: "disabled") -> send_search_request
    mock_send = Mock(
        return_value=LLMSearchResponse(
            content=pack_answer_json,
            request_id="req-1",
            response_id="resp-1",
            actual_model=mimo_p.model,
            source_urls=(),
            execution_metadata={"provider": mimo_p.provider_name, "search_status": "executed"},
        )
    )
    mimo_p.client.send_search_request = mock_send
    mimo_p.search_question_pack(questions, standalone=True)
    mimo_kwargs = mock_send.call_args.kwargs
    assert mimo_kwargs["thinking_enabled"] is False
    assert "reasoning_effort" not in mimo_kwargs


def test_p1_2_entity_id_typo_tolerance_restricted_to_uuid_tail_only():
    """P1-2: non-UUID IDs and prefix mismatches must NEVER be normalized across entities."""
    parser = LLMResponseParser()

    # Non-UUID 25-char stock code: 1-char diff is a DIFFERENT company -> MUST reject!
    stock_item = {
        "entity_id": "ENT_CN_SSE_COMPANY_600518",
        "question_id": "IQS_01",
        "company_name": "Synthetic Co",
        "status": "scored",
        "score": 8,
        "description": "Different ticker 600518.",
    }
    res_stock = parser.parse_question_pack_response(
        json.dumps({"answers": [stock_item]}),
        ["IQS_01"],
        expected_entity_id="ENT_CN_SSE_COMPANY_600519",
        expected_company_name="Synthetic Co",
    )
    assert res_stock is None or res_stock.answers == ()

    # Prefix mismatch on UUID entity_id -> MUST reject!
    prefix_item = {
        "entity_id": "INS_a1b2c3d4-1111-4222-8333-1234567890ab",
        "question_id": "IQS_01",
        "company_name": "Synthetic Co",
        "status": "scored",
        "score": 8,
        "description": "Wrong prefix INS_.",
    }
    res_prefix = parser.parse_question_pack_response(
        json.dumps({"answers": [prefix_item]}),
        ["IQS_01"],
        expected_entity_id="ENT_a1b2c3d4-1111-4222-8333-1234567890ab",
        expected_company_name="Synthetic Co",
    )
    assert res_prefix is None or res_prefix.answers == ()


def test_p1_3_count_eligible_routes_respects_external_context_only():
    """P1-3: _count_eligible_routes skips tool-less minimax/glm in native mode, includes in external mode."""
    mm_client = LLMClient(
        "test-mm",
        "MiniMax-M3.1-Flash",
        "https://api.minimaxi.com/v1/chat/completions",
        provider_name="minimax",
    )
    glm_client = LLMClient(
        "test-glm",
        "glm-5.3-flash",
        "https://api.z.ai/api/coding/paas/v4/chat/completions",
        provider_name="glm",
    )
    mimo_client = LLMClient(
        "test-mimo",
        "mimo-v2.6-flash",
        "https://api.xiaomimimo.com/v1/chat/completions",
        provider_name="mimo",
    )
    assert mm_client.supports_web_search is False
    assert glm_client.supports_web_search is False
    assert mimo_client.supports_web_search is True

    routes = [
        {"id": "r1", "quota_group": "g1", "eligible": True},
        {"id": "r2", "quota_group": "g2", "eligible": True},
        {"id": "r3", "quota_group": "g3", "eligible": True},
    ]
    providers = [Mock(client=mm_client), Mock(client=glm_client), Mock(client=mimo_client)]
    cascade = OrderedSearchProviderCascade(
        providers,
        routes,
        require_search=True,
        policy_version="test-v1",
        max_attempts_per_dispatch_round=3,
    )
    assert cascade._count_eligible_routes(0, set(), set(), external_context_only=False) == 1
    assert cascade._count_eligible_routes(0, set(), set(), external_context_only=True) == 3


def test_p1_4_persisted_daily_cap_cannot_be_bypassed_by_omitting_or_raising_in_caller(tmp_path):
    """P1-4: DB-persisted max_daily_utc_cost_micros still blocks callers omitting/raising the cap."""
    day1_noon = 1_797_422_400.0
    db_path = tmp_path / "persisted_daily_cap.sqlite"
    store = QuickScanWorkStore(db_path, clock=lambda: day1_noon)

    capped_policy = _budget_policy(max_cost=10.0, max_cost_per_attempt=0.03)
    capped_policy["budget"]["max_daily_utc_cost"] = 0.05
    store.configure_quick_scan_budget(capped_policy)

    store.reserve_budget_attempt(
        capped_policy,
        budget_attempt_id="ATT_PERSIST_1",
        route_id="route-a1",
        provider="provider-a1",
        model_requested="fixture-a",
        quota_group="A",
    )
    store.record_budget_outcome(
        "ATT_PERSIST_1",
        outcome="response_available",
        http_status_code=200,
        actual_cost=Decimal("0.04"),
        cost_source_ref="fixture-price-v1",
    )

    # Caller submits a policy dict OMITTING max_daily_utc_cost -> MUST still be blocked by DB cap!
    uncapped_caller_policy = _budget_policy(max_cost=10.0, max_cost_per_attempt=0.03)
    with pytest.raises(BudgetAdmissionError) as exc_omitted:
        store.reserve_budget_attempt(
            uncapped_caller_policy,
            budget_attempt_id="ATT_PERSIST_BYPASS_OMIT",
            route_id="route-a1",
            provider="provider-a1",
            model_requested="fixture-a",
            quota_group="A",
        )
    assert exc_omitted.value.reason == "daily_budget_exhausted"

    # Caller submits a policy dict RAISING max_daily_utc_cost to $10 -> MUST still be blocked by DB cap!
    raised_caller_policy = _budget_policy(max_cost=10.0, max_cost_per_attempt=0.03)
    raised_caller_policy["budget"]["max_daily_utc_cost"] = 10.0
    with pytest.raises(BudgetAdmissionError) as exc_raised:
        store.reserve_budget_attempt(
            raised_caller_policy,
            budget_attempt_id="ATT_PERSIST_BYPASS_RAISE",
            route_id="route-a1",
            provider="provider-a1",
            model_requested="fixture-a",
            quota_group="A",
        )
    assert exc_raised.value.reason == "daily_budget_exhausted"


def test_p2_2_research_channel_capabilities_for_all_three_flash_tiers():
    """P2-2: research_channel_capabilities reports external_final_json=True for all 3 Flash tiers."""
    for provider, url, model, expected in (
        ("minimax", "https://api.minimaxi.com/v1/chat/completions", "MiniMax-M3.1-Flash", True),
        ("minimax", "https://api.minimax.io/v1/chat/completions", "MiniMax-M3.1-Flash", True),
        ("glm", "https://api.z.ai/api/coding/paas/v4/chat/completions", "glm-5.3-flash", True),
        ("glm", "https://api.z.ai/api/paas/v4/chat/completions", "glm-5.3-flash", True),
        ("mimo", "https://api.xiaomimimo.com/v1/chat/completions", "mimo-v2.6-flash", True),
        ("glm", "https://api.z.ai/v1/chat/completions", "glm-5.3-flash", False),
    ):
        client = LLMClient("test-key", model, url, provider_name=provider)
        caps = research_channel_capabilities(client)
        assert caps["external_final_json"] is expected
        assert caps["tools"] is expected


def test_p2_3_model_policy_schema_declares_reasoning_effort_and_thinking():
    """P2-3: quick_scan_model_policy.schema.json declares reasoning_effort and thinking on models."""
    schema_path = (
        Path(__file__).resolve().parents[2]
        / "src"
        / "config"
        / "quick_scan_model_policy.schema.json"
    )
    schema = json.loads(schema_path.read_text(encoding="utf-8"))
    model_props = schema["properties"]["models"]["items"]["properties"]
    assert "reasoning_effort" in model_props
    assert "thinking" in model_props
    assert set(model_props["reasoning_effort"]["enum"]) == {
        "none",
        "minimal",
        "low",
        "medium",
        "high",
        None,
    }
    assert set(model_props["thinking"]["enum"]) == {"enabled", "disabled", True, False, None}


@pytest.mark.parametrize(
    "bad_url",
    [
        " https://example.invalid/report",
        "https://example.invalid/report ",
        "https://example.invalid/report\n",
        "https://example.invalid/report\t1",
        "https://example.invalid/report\x00",
        "https://example.invalid/report\x7f",
    ],
)
def test_p2_4_evidence_url_rejects_unstripped_whitespace_and_control_chars(bad_url):
    """P2-4: _validate_evidence_url, validate_standard_answer, and validate_checkpoint_binding reject dirty URLs."""
    with pytest.raises(ValueError, match="URL"):
        _validate_evidence_url(bad_url)

    meta = OBS_CONTEXT["questions"][OBS_QID]["metadata"]
    body = obs_content()
    body["evidence"][0]["url"] = bad_url
    with pytest.raises(ValueError):
        validate_standard_answer(
            body, metadata=meta, normalized_answer=obs_normalized(body), source_urls=[]
        )

    cp = obs_checkpoint()
    obs = build_observation(
        cp,
        context=obs_bound(),
        standard_answer=obs_content(),
        started_at="2026-09-22T09:00:00Z",
    )
    obs["answer"]["evidence"][0]["url"] = bad_url
    with pytest.raises(ValueError, match="evidence URL is invalid"):
        validate_checkpoint_binding({"items": [{"observation": obs}]}, {"payload": cp})
