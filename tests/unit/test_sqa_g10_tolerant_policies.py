"""SQA-G10 regressions: tolerant config/policy/outbox readers without manual legal/pricing gates."""

from __future__ import annotations

import copy
import json
from pathlib import Path

import pytest

from src.config.llm_config import LLMConfig
from src.config.quick_scan_search_policy import SearchPolicyRejected, load_search_policy
from src.utils.quick_scan_result_outbox import (
    canonical_sha256,
    validate_exchange_package,
    validate_import_ack,
)
from tests.unit.test_llm_config import _llm_config_content, _quick_scan_policy
from tests.unit.test_quick_scan_result_outbox import _ack, _outbox, _package


def _write_json(path: Path, data: dict) -> Path:
    path.write_text(json.dumps(data, ensure_ascii=False), encoding="utf-8")
    return path


def test_tavily_and_brave_with_only_keys_budget_and_notes_are_admitted(tmp_path, monkeypatch):
    """SQA-G10 regression: pure Tavily/Brave keys + budget + unknown 'notes' key admit directly."""
    monkeypatch.setenv("TAVILY_API_KEY", "synthetic-tavily-key")
    monkeypatch.setenv("BRAVE_API_KEY", "synthetic-brave-key")
    policy_doc = {
        "schema_version": "1.0.0",
        "policy_id": "minimal-search-policy",
        "notes": "operator free-form annotation must be tolerated",
        "selection": {
            "mode": "external_context",
            "external_search_priority": [
                {"route_id": "tavily-main", "notes": "primary"},
                {"route_id": "brave-backup"},
            ],
            "notes": "selection extension",
        },
        "external_routes": [
            {
                "route_id": "tavily-main",
                "kind": "tavily",
                "endpoint": "https://api.tavily.com/search",
                "credential_env": "TAVILY_API_KEY",
                "enabled": True,
                "notes": "no manual cost_bound_verified or storage_rights required",
            },
            {
                "route_id": "brave-backup",
                "kind": "brave",
                "endpoint": "https://api.search.brave.com/res/v1/web/search",
                "credential_env": "BRAVE_API_KEY",
                "enabled": True,
                "cost_bound_verified": False,
                "storage_rights": {"confirmed": False, "entitlement_ref": None},
            },
        ],
        "retrieval": {
            "max_snippet_unicode_characters": 500,
            "max_company_evidence_unicode_characters": 30000,
            "max_json_unwrap_layers": 3,
            "max_in_memory_response_bytes": 1048576,
            "raw_response_persistence": False,
            "notes": "retrieval extension",
        },
        "budget": {
            "source": "existing_stockqa_shared_budget",
            "notes": "budget extension",
        },
    }
    loaded = load_search_policy(_write_json(tmp_path / "search.json", policy_doc))
    assert loaded.admitted == ("tavily-main", "brave-backup")
    assert loaded.rejections == ()


def test_execution_search_policy_allows_empty_or_omitted_domain_bindings(tmp_path, monkeypatch):
    """SQA-G10: 1..20 entity_domain_bindings gate is removed; empty/omitted bindings succeed."""
    monkeypatch.setenv("TAVILY_API_KEY", "synthetic-tavily-key")
    doc = {
        "schema_version": "1.1.0",
        "policy_id": "exec-no-domain-bindings",
        "notes": "extension allowed",
        "selection": {
            "mode": "external_context",
            "external_search_priority": [{"route_id": "tavily-main"}],
        },
        "external_routes": [
            {
                "route_id": "tavily-main",
                "kind": "tavily",
                "endpoint": "https://api.tavily.com/search",
                "credential_env": "TAVILY_API_KEY",
                "enabled": True,
                "pricing": {
                    "basis": "per_search",
                    "currency": "USD",
                    "unit_cost_micros": 1000,
                    "per_request_cap_micros": 1000,
                    "quota_group": None,
                },
                "dispatch": {
                    "quota_group": "search",
                    "max_in_flight": 1,
                    "quota_group_max_in_flight": 1,
                },
                "metering": {
                    "schema_version": "stockqa.external_metering/1.0.0",
                    "charge_policy": "provider_usage",
                    "rejected_request_cost_micros": 0,
                    "usage_unit": "credits",
                    "max_usage_units_per_request": 1,
                },
            }
        ],
        "retrieval": {
            "max_snippet_unicode_characters": 500,
            "max_company_evidence_unicode_characters": 30000,
            "max_json_unwrap_layers": 3,
            "max_in_memory_response_bytes": 1000000,
            "raw_response_persistence": False,
            "search_ttl_seconds": 3600,
        },
        "budget": {
            "source": "existing_stockqa_shared_budget",
        },
        "execution_plan": {
            "schema_version": "stockqa.external_execution_plan/1.0.0",
            "entity_id": "ENT_TEST",
            "identity_snapshot_sha256": "a" * 64,
            "question_manifest_sha256": "b" * 64,
            "information_as_of": "2026-10-01",
            "locale": "zh-CN",
            "answer_search_mode": "external_context_only",
            "queries": [
                {
                    "query_id": "q1",
                    "query": "Test Co annual revenue",
                    "question_ids": ["IQS_01"],
                    "top_k": 5,
                }
            ],
        },
    }
    loaded = load_search_policy(_write_json(tmp_path / "exec.json", doc))
    assert loaded.admitted == ("tavily-main",)


def test_model_policy_tolerates_notes_and_optional_pricing_ref_while_blocking_secrets(tmp_path):
    """SQA-G10 + SQA-G18: tolerant model policy accepts 'notes' and omits pricing_ref, but blocks secrets."""
    policy = _quick_scan_policy()
    policy["notes"] = "user note"
    policy["dispatch"]["notes"] = "dispatch note"
    policy["budget"]["notes"] = "budget note"
    policy["cost_policy"] = {"pricing_basis": "verified_rate_card", "notes": "no pricing_ref"}
    policy.pop("resume")
    config_path = _write_json(tmp_path / "llm_apis.json", _llm_config_content(policy))
    cfg = LLMConfig(str(config_path))
    loaded = cfg.get_quick_scan_model_policy()
    assert loaded["configured"] is True
    assert loaded["cost_policy"]["pricing_basis"] == "verified_rate_card"

    # SQA-G18 iron guardrail: secret fields even inside extension keys MUST be rejected!
    secret_policy = copy.deepcopy(policy)
    secret_policy["notes"] = {"api_key": "sk-forbidden-in-policy"}
    with pytest.raises(ValueError, match="API密钥|凭据"):
        LLMConfig.validate_quick_scan_model_policy(secret_policy)


def test_search_policy_still_blocks_credentials_and_missing_key(tmp_path, monkeypatch):
    """SQA-G18 & SQA-G19 iron guardrails: secrets in search policy and missing env keys stay blocked."""
    monkeypatch.delenv("MISSING_SEARCH_KEY", raising=False)
    doc = {
        "schema_version": "1.0.0",
        "policy_id": "guard-check",
        "selection": {
            "mode": "external_context",
            "external_search_priority": [{"route_id": "r1"}],
        },
        "external_routes": [
            {
                "route_id": "r1",
                "kind": "tavily",
                "endpoint": "https://api.tavily.com/search",
                "credential_env": "MISSING_SEARCH_KEY",
                "enabled": True,
            }
        ],
        "retrieval": {
            "max_snippet_unicode_characters": 500,
            "max_company_evidence_unicode_characters": 30000,
            "max_json_unwrap_layers": 3,
            "max_in_memory_response_bytes": 1048576,
            "raw_response_persistence": False,
        },
        "budget": {"source": "existing_stockqa_shared_budget"},
    }
    loaded = load_search_policy(_write_json(tmp_path / "missing.json", doc))
    assert loaded.admitted == ()
    assert loaded.rejections[0]["reason"] == "credential_env_unset"

    secret_doc = copy.deepcopy(doc)
    secret_doc["notes"] = {"api_key": "leaked-key"}
    with pytest.raises(SearchPolicyRejected, match="policy_contains_secret_field"):
        load_search_policy(_write_json(tmp_path / "secret.json", secret_doc))


def test_outbox_package_and_ack_tolerate_extension_keys():
    """SQA-G10: exchange package and import ACK tolerate unknown extension keys like 'notes'."""
    pkg = _package()
    body = {k: v for k, v in pkg.items() if k not in {"package_id", "package_sha256"}}
    body["notes"] = "delivery annotation"
    body["extensions"] = [{"kind": "custom_meta"}]
    body["producer"]["notes"] = "producer note"
    body["package_sha256"] = canonical_sha256(body)
    body["package_id"] = "pkg_" + body["package_sha256"]
    validated = validate_exchange_package(body)
    assert validated["notes"] == "delivery annotation"

    ack = _ack(validated)
    ack["notes"] = "ack annotation"
    ack["consumer"]["notes"] = "consumer note"
    target = {
        "component": "StockWiki",
        "namespace": "quick_scan",
        "store_id": "test-store",
        "notes": "consumer note",
    }
    assert validate_import_ack(ack, _outbox(validated), expected_consumer=target)["notes"] == (
        "ack annotation"
    )
