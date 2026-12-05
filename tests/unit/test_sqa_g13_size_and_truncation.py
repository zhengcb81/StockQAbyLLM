"""SQA-G13 regressions: 32 MiB search response cap, lossless persistence, 65536 tokens, pack>30, top_k>10."""

from __future__ import annotations

import json
from pathlib import Path
from unittest.mock import Mock, patch

import pytest

from src.config.quick_scan_external_values import validate_external_plan
from src.config.quick_scan_search_policy import load_search_policy
from src.core.quick_scan_locale_values import parse_external_locale
from src.providers.external_search_parsers import (
    DEFAULT_MAX_IN_MEMORY_BYTES,
    parse_tavily,
    unwrap_json_text,
)
from src.providers.llm_client import LLMClient, validate_search_generation_controls
from src.providers.llm_research_client import ResearchChatSession
from src.utils.quick_scan_evidence import build_evidence_package
from src.utils.quick_scan_observation_context import split_standard_answer_transport
from tests.unit.test_quick_scan_external_context import (
    _begin_search,
    _journal,
    _journal_budget,
    _journal_plan,
    _search_receipt,
)


def test_2_5mb_search_result_and_50k_evidence_preserved_losslessly(tmp_path):
    """SQA-G13 regression: 2.5 MB search JSON + 50,000-char evidence snippet preserved without truncation."""
    assert DEFAULT_MAX_IN_MEMORY_BYTES >= 32 * 1024 * 1024

    sentinel_tail = "SENTINEL_END_OF_50K_EVIDENCE"
    snippet_50k = ("A" * (50_000 - len(sentinel_tail))) + sentinel_tail
    assert len(snippet_50k) == 50_000

    # Pad payload to ~2.5 MB across multiple results.
    filler = "B" * 50_000
    payload = {
        "results": [
            {
                "title": "Primary 50k Filing Extract",
                "url": "https://fixture.example/filing-0",
                "content": snippet_50k,
                "published_date": "2026-09-15",
            },
            *[
                {
                    "title": f"Extra Result {i}",
                    "url": f"https://fixture.example/extra-{i}",
                    "content": filler,
                    "published_date": "2026-09-14",
                }
                for i in range(1, 52)
            ],
        ]
    }
    raw_bytes = json.dumps(payload, ensure_ascii=False).encode("utf-8")
    assert len(raw_bytes) > 2_500_000

    parsed = parse_tavily(raw_bytes)
    assert parsed["status"] == "ok"
    assert len(parsed["entries"]) == 52
    assert len(parsed["entries"][0]["snippet"]) == 50_000
    assert parsed["entries"][0]["snippet"].endswith(sentinel_tail)

    # Evidence package preserves full 50k snippet & all entries without silent 500/30k truncation.
    candidates = [
        {**entry, "entity_id": "ENT_BYD", "query": "annual revenue breakdown"}
        for entry in parsed["entries"]
    ]
    package = build_evidence_package(
        candidates,
        entity_id="ENT_BYD",
        as_of="2026-10-08",
        retrieved_at="2026-10-08T12:00:00Z",
        adapter_version="tavily/1.0",
        request_id="req_g13_2_5mb",
        query_bindings={"annual revenue breakdown": ["IQS_01"]},
        question_ids=["IQS_01"],
    )
    assert package["stats"]["truncated"] is False
    assert len(package["entries"]) == 52
    assert len(package["entries"][0]["short_snippet"]) == 50_000
    assert package["entries"][0]["short_snippet"].endswith(sentinel_tail)

    # Durable SQLite external journal persists the full 50k snippet losslessly.
    store, item, lease, _clock = _journal(tmp_path)
    plan = _journal_plan()
    plan["top_k"] = 25
    plan["company_limit"] = 100_000
    plan["snippet_limit"] = 60_000
    validated_plan = validate_external_plan(plan)
    assert validated_plan["top_k"] == 25

    op = _begin_search(store, item, lease, policy=_journal_budget(), plan=plan)
    receipt = _search_receipt(op)
    receipt["entries"] = [
        {
            "url": "https://fixture.example/filing-0",
            "title": "Primary 50k Filing Extract",
            "snippet": snippet_50k,
            "publisher": "Issuer IR",
            "published_at": "2026-09-15",
            "query": plan["query"],
        }
    ]
    saved = store.record_external_search(op["operation_id"], receipt=receipt)
    stored_snippet = saved["result"]["receipt"]["entries"][0]["snippet"]
    assert len(stored_snippet) == 50_000
    assert stored_snippet.endswith(sentinel_tail)
    assert saved["result"]["entries_retention_truncated"] is False


@patch("src.providers.llm_client.http_client_manager")
def test_65536_max_output_tokens_request_and_research_session_succeed(mock_manager):
    """SQA-G13 regression: 65536 max_output_tokens is accepted without 32768 ceiling."""
    validate_search_generation_controls(True, 65536)

    client = LLMClient(
        "synthetic-key",
        "mimo-v2.7-pro",
        "https://api.xiaomimimo.com/v1/chat/completions",
        provider_name="mimo",
    )
    session_http = Mock()
    response = Mock()
    response.status_code = 200
    response.headers = {"x-request-id": "req_65536"}
    body = {
        "id": "chatcmpl_65536",
        "model": "mimo-v2.7-pro",
        "choices": [
            {
                "finish_reason": "stop",
                "message": {
                    "role": "assistant",
                    "content": '{"score":9,"description":"High-token response"}',
                    "annotations": [{"type": "url_citation", "url": "https://example.com/a"}],
                },
            }
        ],
    }
    response.text = json.dumps(body)
    response.content = response.text.encode("utf-8")
    response.json.return_value = body
    session_http.post.return_value = response
    mock_manager.get_sync_session.return_value = session_http

    result = client.send_search_request(
        "Deep company analysis", thinking_enabled=True, max_output_tokens=65536
    )
    assert result.execution_metadata["search_status"] == "executed"
    sent_json = session_http.post.call_args.kwargs["json"]
    assert sent_json["max_completion_tokens"] == 65536

    # ResearchChatSession also allows 65536 tokens on both tools and final_json channels.
    ResearchChatSession(
        client,
        system_prefix="rules",
        tools=[],
        response_channel="final_json",
        native_search=True,
        max_output_tokens=65536,
        session_output_tokens=131072,
    )


def test_search_policy_allows_32mib_response_and_large_limits_plus_bcp47_locales(
    tmp_path: Path, monkeypatch
):
    monkeypatch.setenv("TAVILY_API_KEY", "synthetic-key")
    doc = {
        "schema_version": "1.1.0",
        "policy_id": "g13-large-policy",
        "selection": {
            "mode": "external_context",
            "external_search_priority": [{"route_id": "tavily-1"}],
        },
        "external_routes": [
            {
                "route_id": "tavily-1",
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
            "max_snippet_unicode_characters": 100_000,
            "max_company_evidence_unicode_characters": 2_000_000,
            "max_json_unwrap_layers": 5,
            "max_in_memory_response_bytes": 32 * 1024 * 1024,
            "raw_response_persistence": False,
            "search_ttl_seconds": 3600,
        },
        "budget": {"source": "existing_stockqa_shared_budget"},
        "execution_plan": {
            "schema_version": "stockqa.external_execution_plan/1.0.0",
            "entity_id": "ENT_TEST",
            "identity_snapshot_sha256": "a" * 64,
            "question_manifest_sha256": "b" * 64,
            "information_as_of": "2026-10-01",
            "locale": "zh-Hant-TW",
            "answer_search_mode": "external_context_only",
            "queries": [
                {
                    "query_id": "q1",
                    "query": "TSMC CoWoS capacity expansion",
                    "question_ids": ["IQS_01"],
                    "top_k": 25,
                }
            ],
        },
    }
    path = tmp_path / "g13-policy.json"
    path.write_text(json.dumps(doc), encoding="utf-8")
    loaded = load_search_policy(path)
    assert loaded.admitted == ("tavily-1",)
    assert parse_external_locale("zh-Hant-TW") is not None
    assert parse_external_locale("ja-JP") is not None

    # Long standard answer summary (> 1 MiB) is not rejected by observation_context.
    long_summary = "Summary text " * 100_000
    encoded = json.dumps(
        {"question_id": "IQS_01", "response_kind": "fact", "summary": long_summary}
    )
    summary, body = split_standard_answer_transport(encoded)
    assert summary == long_summary and body is not None

    # SQA-G19 guardrail: non-finite JSON and explicit max_bytes overflow still rejected.
    with pytest.raises(ValueError):
        unwrap_json_text('{"x": NaN}')
    with pytest.raises(ValueError, match="response_exceeds_in_memory_cap"):
        unwrap_json_text('{"x": "' + ("z" * 2048) + '"}', max_bytes=1024)
