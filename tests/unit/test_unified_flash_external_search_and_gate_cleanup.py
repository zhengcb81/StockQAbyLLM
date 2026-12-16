"""Step 3 regressions: unified 3-tier Flash, dynamic external search, daily UTC USD cap, and over-gate cleanup.

All API keys use the `test-` prefix and all company/financial payloads are synthetic.
"""

from __future__ import annotations

import copy
import json
from decimal import Decimal
from unittest.mock import Mock, patch

import pytest

from src.config.llm_config import LLMConfig, provider_credential_env_names
from src.config.quick_scan_search_policy import load_search_policy
from src.core.models import SearchResult
from src.interfaces.model_resolution import model_resolution_allowed
from src.interfaces.quick_scan_work_values import (
    BudgetAdmissionError,
    budget_policy_projection,
    canonical_source_urls,
)
from src.interfaces.search_controls import (
    EXECUTION_PROVIDERS,
    resolve_search_endpoint,
    validate_search_generation_controls,
)
from src.providers.llm_client import (
    LLMClient,
    _request_generation_metadata,
    _search_request_payload,
)
from src.providers.llm_provider import LLMProvider
from src.providers.llm_response_parser import LLMResponseParser
from src.storage.budget_journal import read_daily_utc_spend_micros
from src.utils.llm_integration import OrderedSearchProviderCascade
from src.utils.quick_scan_external_context import retrieve_external_question_context
from src.utils.quick_scan_observation_context import (
    build_observation,
    validate_standard_answer,
)
from src.utils.quick_scan_provider_health import QuickScanProviderHealth
from src.utils.quick_scan_result_outbox import validate_checkpoint_binding
from src.utils.quick_scan_work_store import QuickScanWorkStore
from src.utils.quick_scan_work_transport import (
    _sanitized_standard_answer_diagnostic,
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

    # Endpoint resolution accepts both coding/paas/v4 and paas/v4
    for url in (
        "https://api.z.ai/api/coding/paas/v4/chat/completions",
        "https://api.z.ai/api/paas/v4/chat/completions",
    ):
        resolved_url, provider, protocol = resolve_search_endpoint(url, "glm-5.3-flash", "glm")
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
        resolved_url, provider, protocol = resolve_search_endpoint(
            url, "MiniMax-M3.1-Flash", "minimax"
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
    assert client.supports_web_search is True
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
