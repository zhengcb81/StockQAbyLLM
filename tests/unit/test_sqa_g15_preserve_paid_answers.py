"""Regression tests for SQA-G15: never discard or overwrite paid HTTP 200 answers."""

from __future__ import annotations

import json
import uuid
from unittest.mock import MagicMock

from src.core.models import Question
from src.providers.llm_client import (
    LLMClient,
    _parse_external_answer_response,
    _parse_search_response,
)
from src.providers.llm_provider import LLMProvider
from src.utils.llm_integration import OrderedSearchProviderCascade
from src.utils.quick_scan_result_outbox import validate_checkpoint_binding


def _fake_http_response(payload: dict, *, headers: dict | None = None, status_code: int = 200):
    raw = json.dumps(payload, ensure_ascii=False).encode("utf-8")
    resp = MagicMock()
    resp.status_code = status_code
    resp.headers = {} if headers is None else dict(headers)
    resp.content = raw
    resp.text = raw.decode("utf-8")
    resp.json.return_value = payload
    resp.raise_for_status.return_value = None
    return resp


def test_sqa_g15_think_missing_request_id_and_unverified_search_preserved_end_to_end(
    tmp_path, monkeypatch
):
    """HTTP 200 with <think> + missing x-request-id + search_verified=False preserves full body."""
    cfg = tmp_path / "llm_apis.json"
    cfg.write_text(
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
    answer_json = json.dumps(
        {
            "entity_id": "ENT_TEST",
            "company_name": "测试科技",
            "question_id": "Q1",
            "status": "scored",
            "score": 8,
            "description": "主营业务护城河清晰，现金流稳健。",
        },
        ensure_ascii=False,
    )
    # Paid HTTP 200: has <think> block, NO x-request-id header, NO url_citation annotations (search_verified=False)
    http_resp = _fake_http_response(
        {
            "id": "chatcmpl-paid-200",
            "model": "mimo-v2.6-pro",
            "choices": [
                {
                    "finish_reason": "stop",
                    "message": {
                        "role": "assistant",
                        "content": f"<think>逐步分析测试科技的护城河和自由现金流。</think>\n{answer_json}",
                    },
                }
            ],
        },
        headers={},
    )
    session = MagicMock()
    session.post.return_value = http_resp
    monkeypatch.setattr(
        "src.providers.llm_client.http_client_manager.get_sync_session",
        lambda: session,
    )

    # 1) LLMClient preserves answer body, extracts <think>, sets request_id=None + local UUID
    client = LLMClient(
        api_key="test-key",
        model="mimo-v2.6-pro",
        base_url="https://api.xiaomimimo.com/v1",
        provider_name="mimo",
    )
    search_resp = client.send_search_request("测试提示词")
    assert search_resp.content == answer_json
    assert "<think" not in search_resp.content
    assert search_resp.reasoning_content == "逐步分析测试科技的护城河和自由现金流。"
    assert search_resp.request_id is None
    assert search_resp.local_request_id is not None
    uuid.UUID(search_resp.local_request_id)
    assert search_resp.search_verified is False
    assert search_resp.execution_metadata["search_status"] == "unverified"

    # 2) LLMProvider preserves the full paid answer body instead of overwriting with error prose
    provider = LLMProvider(
        api_key="test-key",
        provider_name="mimo",
        config_file=str(cfg),
        require_search=True,
        entity_id="ENT_TEST",
        company_name="测试科技",
    )
    results = provider.search_question(Question(text="公司护城河如何？", question_id="Q1"))
    assert len(results) == 1
    res = results[0]
    assert res.status == "scored"
    assert res.score == 8
    assert res.snippet == "主营业务护城河清晰，现金流稳健。"
    assert res.metadata["search_status"] == "unverified"
    assert res.metadata["request_id"] is None
    assert res.metadata["local_request_id"] is not None
    assert res.metadata["reasoning_content"] == "逐步分析测试科技的护城河和自由现金流。"

    # 3) OrderedSearchProviderCascade keeps paid unverified answer instead of discarding it
    cascade = OrderedSearchProviderCascade(
        providers=[provider],
        routes=[
            {
                "id": "route-mimo",
                "provider_config_ref": "mimo",
                "model": "mimo-v2.6-pro",
                "eligible": True,
                "quota_group": "mimo",
            }
        ],
        policy_version="test-v1",
        max_attempts_per_dispatch_round=1,
        require_search=True,
        quota_groups=[{"id": "mimo", "unknown_reset_cooldown_seconds": 60}],
    )
    cascade_results = cascade.search_question(Question(text="公司护城河如何？", question_id="Q1"))
    assert len(cascade_results) == 1
    assert cascade_results[0].status == "scored"
    assert cascade_results[0].score == 8
    assert cascade_results[0].snippet == "主营业务护城河清晰，现金流稳健。"
    assert cascade_results[0].metadata["search_status"] == "unverified"


def test_sqa_g15_question_pack_preserves_paid_unverified_and_think_body(tmp_path, monkeypatch):
    """Question pack preserves paid HTTP 200 member answers even with <think> & unverified search."""
    cfg = tmp_path / "llm_apis.json"
    cfg.write_text(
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
    pack_json = json.dumps(
        {
            "answers": [
                {
                    "question_id": "Q1",
                    "entity_id": "ENT_TEST",
                    "company_name": "测试科技",
                    "status": "scored",
                    "score": 7,
                    "description": "题包问题一完整回答。",
                },
                {
                    "question_id": "Q2",
                    "entity_id": "ENT_TEST",
                    "company_name": "测试科技",
                    "status": "scored",
                    "score": 9,
                    "description": "题包问题二完整回答。",
                },
            ]
        },
        ensure_ascii=False,
    )
    http_resp = _fake_http_response(
        {
            "id": "chatcmpl-pack-unverified",
            "model": "mimo-v2.6-pro",
            "choices": [
                {
                    "finish_reason": "stop",
                    "message": {
                        "role": "assistant",
                        "content": f"<thinking>隐藏推理步骤</thinking>{pack_json}",
                    },
                }
            ],
        },
        headers={},
    )
    session = MagicMock()
    session.post.return_value = http_resp
    monkeypatch.setattr(
        "src.providers.llm_client.http_client_manager.get_sync_session",
        lambda: session,
    )
    provider = LLMProvider(
        api_key="test-key",
        provider_name="mimo",
        config_file=str(cfg),
        require_search=True,
        entity_id="ENT_TEST",
        company_name="测试科技",
    )
    reply = provider.search_question_pack(
        [Question("问题一", question_id="Q1"), Question("问题二", question_id="Q2")],
        standalone=True,
    )
    assert len(reply.results) == 2
    assert [r.score for r in reply.results] == [7, 9]
    assert reply.execution_metadata["search_status"] == "unverified"
    assert reply.results[0].metadata["reasoning_content"] == "隐藏推理步骤"
    assert reply.execution_metadata["request_id"] is None
    assert reply.execution_metadata["local_request_id"] is not None


def test_sqa_g15_responses_and_external_answer_tolerate_absent_request_id_and_think():
    """Responses API and external-context-only tolerate absent x-request-id and <think> tags."""
    payload = {
        "id": "resp-no-req-id",
        "model": "gpt-4.1",
        "status": "completed",
        "output": [
            {
                "type": "web_search_call",
                "id": "ws_1",
                "status": "completed",
                "action": {
                    "type": "search",
                    "sources": [{"url": "https://example.org/r1"}],
                },
            },
            {
                "type": "message",
                "role": "assistant",
                "status": "completed",
                "content": [
                    {
                        "type": "output_text",
                        "text": '<think>思考中</think>{"score": 8}',
                    }
                ],
            },
        ],
    }
    parsed = _parse_search_response(
        _fake_http_response(payload, headers={}),
        provider="openai",
        requested_model="gpt-4.1",
        response_payload=payload,
    )
    assert parsed.content == '{"score": 8}'
    assert parsed.reasoning_content == "思考中"
    assert parsed.request_id is None
    assert parsed.local_request_id is not None
    assert parsed.search_verified is True

    ext_payload = {
        "id": "chatcmpl-ext-1",
        "model": "deepseek-chat",
        "choices": [
            {
                "finish_reason": "stop",
                "message": {
                    "role": "assistant",
                    "content": '<think>推理</think>{"score": 7}',
                },
            }
        ],
    }
    ext_parsed = _parse_external_answer_response(
        _fake_http_response(ext_payload, headers={}),
        provider="deepseek",
        protocol="chat_completions",
        requested_model="deepseek-chat",
        model_resolution=None,
        response_payload=ext_payload,
        allow_custom_provider=True,
    )
    assert ext_parsed.content == '{"score": 7}'
    assert ext_parsed.reasoning_content == "推理"
    assert ext_parsed.request_id is None
    assert ext_parsed.local_request_id is not None


def test_sqa_g15_outbox_accepts_none_request_id_and_unverified_search_status():
    """Outbox validation allows request_id=None (v1.1 & v1.2) and search_status='unverified'."""
    checkpoint = {
        "payload": {
            "checkpoint_schema": "quick-scan-answer",
            "checkpoint_schema_version": 1,
            "work": {
                "entity_id": "ENT_TEST",
                "question_id": "Q1",
                "scope": "entity",
                "scope_id": "ENT_TEST",
                "identity_revision": 1,
                "identity_snapshot_sha256": "a" * 64,
            },
            "answer": {
                "entity_id": "ENT_TEST",
                "question_id": "Q1",
                "status": "scored",
                "score": 8,
                "description": "保留的已付回答。",
            },
            "provenance": {
                "actual_provider": "mimo",
                "model_requested": "mimo-v2.6-pro",
                "actual_model": "mimo-v2.6-pro",
                "request_id": None,
                "provider_attempt_id": "att-1",
                "search_status": "unverified",
                "search_receipt_id": None,
                "provider_prompt_sha256": "b" * 64,
                "response_completed_at": "2026-12-05T12:00:00Z",
                "source_urls": [],
            },
        }
    }
    package = {
        "items": [
            {
                "observation": {
                    "schema_version": "1.1.0",
                    "entity_id": "ENT_TEST",
                    "question_id": "Q1",
                    "scope": "entity",
                    "security_id": None,
                    "segment_id": None,
                    "identity_revision": 1,
                    "answer": {
                        "question_id": "Q1",
                        "response_kind": "score",
                        "status": "scored",
                        "score": 8,
                        "summary": "保留的已付回答。",
                        "evidence": [],
                    },
                    "execution": {
                        "provider": "mimo",
                        "model_requested": "mimo-v2.6-pro",
                        "model_resolved": "mimo-v2.6-pro",
                        "request_id": None,
                        "attempt_id": "att-1",
                        "search_status": "unverified",
                        "search_receipt_id": None,
                        "prompt_sha256": "b" * 64,
                        "answered_at": "2026-12-05T12:00:00Z",
                    },
                }
            }
        ]
    }
    # Must NOT raise even though request_id is None, search_status is "unverified", and evidence is []
    validate_checkpoint_binding(package, checkpoint)
