#!/usr/bin/env python3
# -*- coding: utf-8 -*-
"""测试 LLM 客户端。"""

import asyncio
import io
import json
from unittest.mock import AsyncMock, Mock, patch

import httpx
import pytest
import requests
from urllib3.response import HTTPResponse

from src.providers.llm_client import (
    AsyncLLMClient,
    LLMClient,
    LLMTransportAttemptError,
    SearchCapabilityUnavailable,
)
from src.utils.http_client import SyncHTTPClient


def _q10_response(model):
    response = Mock(status_code=200)
    response.headers = {"x-request-id": "q10-request"}
    response.json.return_value = {
        "id": "q10-response",
        "status": "completed",
        "model": model,
        "output": [
            {
                "type": "web_search_call",
                "id": "q10-search",
                "status": "completed",
                "action": {
                    "type": "search",
                    "sources": [{"url": "https://example.org/source"}],
                },
            },
            {
                "type": "message",
                "status": "completed",
                "content": [{"type": "output_text", "text": "synthetic answer"}],
            },
        ],
    }
    return response


def test_q10_unregistered_openai_model_does_not_verify(monkeypatch):
    session = Mock()
    session.post.return_value = _q10_response("fixture-resolved")
    monkeypatch.setattr(
        "src.providers.llm_client.http_client_manager.get_sync_session", lambda: session
    )
    result = LLMClient(
        "synthetic", "fixture-requested", "https://api.openai.com/v1/responses"
    ).send_search_request("synthetic")
    assert result.actual_model == "fixture-resolved"
    assert result.search_verified is False


def test_q10_registered_openai_alias_preserves_both_models(monkeypatch):
    session = Mock()
    session.post.return_value = _q10_response("fixture-resolved")
    monkeypatch.setattr(
        "src.providers.llm_client.http_client_manager.get_sync_session", lambda: session
    )
    policy = {
        "schema_version": "1.0.0",
        "aliases": [
            {
                "provider": "openai",
                "protocol": "responses",
                "requested_model": "fixture-requested",
                "resolved_model": "fixture-resolved",
            }
        ],
    }
    client = LLMClient(
        "synthetic",
        "fixture-requested",
        "https://api.openai.com/v1/responses",
        model_resolution=policy,
    )
    result = client.send_search_request("synthetic")
    assert result.search_verified is True
    assert session.post.call_args.kwargs["json"]["model"] == "fixture-requested"
    assert result.execution_metadata["actual_model"] == "fixture-resolved"
    assert len(result.execution_metadata["response_sha256"]) == 64


@pytest.mark.parametrize("asynchronous", [False, True])
@pytest.mark.parametrize(
    "provider,protocol,requested,url",
    [
        (
            "openai",
            "responses",
            "synthetic-requested",
            "https://api.openai.com/v1/responses",
        ),
        ("minimax", "responses", "MiniMax-M3.1-Flash", "https://api.minimax.io/v1/responses"),
        (
            "minimax",
            "anthropic_messages",
            "MiniMax-M3.1-Flash",
            "https://api.minimax.io/anthropic/v1/messages",
        ),
        (
            "mimo",
            "mimo_chat_completions",
            "mimo-v2.6-flash",
            "https://api.xiaomimimo.com/v1/chat/completions",
        ),
    ],
)
@pytest.mark.parametrize("case", ["exact", "registered", "unregistered", "wrong_scope"])
def test_q10_native_protocols_share_exact_or_registered_resolution(
    monkeypatch, asynchronous, provider, protocol, requested, url, case
):
    resolved = requested if case == "exact" else "synthetic-resolved"
    response = _q10_response(resolved)
    if protocol == "anthropic_messages":
        response.json.return_value = {
            "id": "q10-response",
            "model": resolved,
            "stop_reason": "end_turn",
            "content": [
                {"type": "server_tool_use", "id": "q10-search", "name": "web_search"},
                {
                    "type": "web_search_tool_result",
                    "tool_use_id": "q10-search",
                    "content": [
                        {
                            "type": "web_search_result",
                            "url": "https://example.org/source",
                        }
                    ],
                },
                {"type": "text", "text": "synthetic answer"},
            ],
        }
    elif protocol == "mimo_chat_completions":
        response.json.return_value = {
            "id": "q10-response",
            "model": resolved,
            "choices": [
                {
                    "finish_reason": "stop",
                    "message": {
                        "content": "synthetic answer",
                        "annotations": [
                            {
                                "type": "url_citation",
                                "url": "https://example.org/source",
                            }
                        ],
                    },
                }
            ],
        }
    aliases = []
    if case in {"registered", "wrong_scope"}:
        mapped_provider, mapped_protocol = provider, protocol
        if case == "wrong_scope":
            mapped_provider, mapped_protocol = (
                ("minimax", "anthropic_messages")
                if provider != "minimax"
                else (
                    "minimax",
                    ("responses" if protocol == "anthropic_messages" else "anthropic_messages"),
                )
            )
        aliases = [
            {
                "provider": mapped_provider,
                "protocol": mapped_protocol,
                "requested_model": requested,
                "resolved_model": resolved,
            }
        ]
    policy = {"schema_version": "1.0.0", "aliases": aliases}
    session = Mock()
    if asynchronous:
        session.post = AsyncMock(return_value=response)
        monkeypatch.setattr(
            "src.providers.llm_client.http_client_manager.get_async_client",
            AsyncMock(return_value=session),
        )
        client = AsyncLLMClient(
            "synthetic", requested, url, provider_name=provider, model_resolution=policy
        )
        result = asyncio.run(client.send_search_request_async("synthetic"))
        assert session.post.await_count == 1
    else:
        session.post.return_value = response
        monkeypatch.setattr(
            "src.providers.llm_client.http_client_manager.get_sync_session",
            lambda: session,
        )
        client = LLMClient(
            "synthetic", requested, url, provider_name=provider, model_resolution=policy
        )
        result = client.send_search_request("synthetic")
        assert session.post.call_count == 1
    assert result.search_verified is (case in {"exact", "registered"})
    assert result.actual_model == resolved
    assert result.execution_metadata["requested_model"] == requested
    assert len(result.execution_metadata["response_sha256"]) == 64


@pytest.mark.parametrize(
    "raw",
    [
        b'{"model":"a","model":"b"}',
        b'{"model":"a","number":NaN}',
        b'{"model":"a","number":1e999}',
    ],
)
def test_q10_raw_duplicate_or_nonfinite_json_cannot_be_success(monkeypatch, raw):
    response = _q10_response("fixture-requested")
    response.content = raw
    session = Mock()
    session.post.return_value = response
    monkeypatch.setattr(
        "src.providers.llm_client.http_client_manager.get_sync_session", lambda: session
    )
    with pytest.raises(LLMTransportAttemptError):
        LLMClient(
            "synthetic", "fixture-requested", "https://api.openai.com/v1/responses"
        ).send_search_request("synthetic")


def test_q10_strict_raw_json_is_the_model_source_even_if_json_method_disagrees(
    monkeypatch,
):
    response = _q10_response("forged-json-method-model")
    payload = dict(response.json.return_value)
    payload["model"] = "fixture-requested"
    response.content = json.dumps(payload).encode("utf-8")
    session = Mock()
    session.post.return_value = response
    monkeypatch.setattr(
        "src.providers.llm_client.http_client_manager.get_sync_session", lambda: session
    )
    result = LLMClient(
        "synthetic", "fixture-requested", "https://api.openai.com/v1/responses"
    ).send_search_request("synthetic")
    assert result.search_verified is True
    assert result.actual_model == "fixture-requested"
    assert result.execution_metadata["response_json_basis"] == "strict_http_json"


def test_q10_async_model_mutation_after_begin_cannot_change_frozen_http_request(
    tmp_path, monkeypatch
):
    from src.interfaces.dispatch_context import (
        DispatchContext,
        RouteBinding,
        WorkBinding,
    )
    from src.utils.quick_scan_work_store import QuickScanWorkStore
    from src.utils.quick_scan_work_transport import configure_budget_binding

    requested = "fixture-requested"
    store = QuickScanWorkStore(tmp_path / "synthetic-model-mutation.sqlite")
    item = store.create_or_attach(
        entity_id="ENT_SYNTHETIC",
        question_id="CORE_01",
        generation=1,
        scope="entity",
        scope_id="ENT_SYNTHETIC",
        identity_revision=1,
        source_binding_version=1,
        identity_state="verified",
        source_binding_ref="BND_SYNTHETIC",
        source_binding_refs=["BND_SYNTHETIC"],
        identity_snapshot_sha256="a" * 64,
        question_fingerprint="b" * 64,
        routing_fingerprint="c" * 64,
        run_id="RUN_SYNTHETIC",
        scan_id="SCAN_SYNTHETIC",
    )
    work_id = item["work_item_id"]
    lease = store.claim(work_id, lease_seconds=60)
    assert lease is not None
    route = {
        "id": "mutation-route",
        "provider_config_ref": "openai",
        "model": requested,
        "quota_group": "synthetic-account",
        "max_in_flight": 1,
        "eligible": True,
    }
    policy = {
        "configured": True,
        "policy_id": "synthetic-mutation-budget",
        "policy_version": "synthetic-mutation-budget@v1",
        "budget": {
            "currency": "USD",
            "max_cost": 20,
            "max_requests": 5,
            "max_cost_per_attempt": 2,
        },
        "cost_policy": {
            "pricing_basis": "verified_rate_card",
            "pricing_ref": "synthetic-rates",
            "reserve_before_dispatch": True,
            "unknown_actual_cost_action": "retain_reservation_and_pause",
        },
        "dispatch": {"max_in_flight_total": 1},
        "quota_groups": [{"id": "synthetic-account", "max_in_flight": 1}],
        "routes": [route],
    }
    client = AsyncLLMClient("synthetic", requested, "https://api.openai.com/v1/responses")
    session = Mock()
    session.post = AsyncMock(return_value=_q10_response(requested))

    async def get_client():
        attempt = store.list_attempts(work_id)[0]
        assert attempt["phase"] == "send_intent"
        assert attempt["model_requested"] == requested
        assert store.get_quick_scan_budget_status(policy["policy_id"])["requests"] == 1
        client.model = "mutated-after-durable-intent"
        return session

    monkeypatch.setattr("src.providers.llm_client.http_client_manager.get_async_client", get_client)
    try:
        dispatch = DispatchContext(
            work=WorkBinding(store=store, work_item_id=work_id, lease=lease),
            budget=configure_budget_binding(store, policy),
            route=RouteBinding(
                route_id=route["id"],
                provider="openai",
                model_requested=requested,
                quota_group="synthetic-account",
            ),
        )
        result = asyncio.run(
            client.send_search_request_async("synthetic prompt", dispatch_context=dispatch)
        )
    finally:
        assert session.post.await_count == 1
        assert session.post.call_args.kwargs["json"]["model"] == requested
    assert result.search_verified
    assert result.execution_metadata["requested_model"] == requested
    attempt = store.list_attempts(work_id)[0]
    response = store.get_attempt_response(attempt["attempt_id"])
    assert response["model_requested"] == requested
    assert response["model_resolved"] == requested


class TestLLMClient:
    """测试同步 LLM 客户端。"""

    @pytest.fixture
    def client(self):
        return LLMClient(
            api_key="test_key",
            model="test_model",
            base_url="https://api.example.com/v1/chat/completions",
        )

    @patch("src.providers.llm_client.http_client_manager")
    def test_send_request_success(self, mock_http_manager, client):
        """测试成功发送请求。"""
        # 模拟 HTTP 响应
        mock_session = Mock()
        mock_response = Mock()
        mock_response.status_code = 200
        mock_response.json.return_value = {"choices": [{"message": {"content": "测试回答"}}]}
        mock_session.post.return_value = mock_response
        mock_http_manager.get_sync_session.return_value = mock_session

        result = client.send_request("测试问题")

        assert result == "测试回答"
        mock_session.post.assert_called_once()

    @patch("src.providers.llm_client.http_client_manager")
    def test_send_request_with_custom_system_prompt(self, mock_http_manager, client):
        """测试使用自定义系统提示词。"""
        mock_session = Mock()
        mock_response = Mock()
        mock_response.status_code = 200
        mock_response.json.return_value = {"choices": [{"message": {"content": "回答"}}]}
        mock_session.post.return_value = mock_response
        mock_http_manager.get_sync_session.return_value = mock_session

        client.send_request("问题", system_prompt="自定义系统提示")

        # 验证请求包含自定义系统提示
        call_args = mock_session.post.call_args
        assert call_args.kwargs["json"]["messages"][0]["content"] == "自定义系统提示"

    @patch("src.providers.llm_client.http_client_manager")
    def test_send_request_http_error(self, mock_http_manager, client):
        """测试HTTP错误处理。"""
        mock_session = Mock()
        mock_response = Mock()
        mock_response.raise_for_status.side_effect = RuntimeError("HTTP 500")
        mock_session.post.return_value = mock_response
        mock_http_manager.get_sync_session.return_value = mock_session

        with pytest.raises(RuntimeError):
            client.send_request("问题")

    @patch("src.providers.llm_client.http_client_manager")
    def test_send_request_timeout(self, mock_http_manager, client):
        """测试请求超时。"""
        mock_session = Mock()
        mock_session.post.side_effect = Exception("Timeout")
        mock_http_manager.get_sync_session.return_value = mock_session

        with pytest.raises(Exception, match="Timeout"):
            client.send_request("问题")

    def test_init_with_custom_timeout(self):
        """测试使用自定义超时时间初始化。"""
        client = LLMClient(
            api_key="test_key",
            model="test_model",
            base_url="https://api.example.com/v1",
            timeout=60.0,
        )
        assert client.timeout == 60.0

    def test_search_429_is_one_transport_post_and_retains_attempt_receipt(self):
        session = SyncHTTPClient.get_session()
        session.trust_env = False
        response = HTTPResponse(
            body=io.BytesIO(b'{"error":{"code":"rate_limit_exceeded"}}'),
            status=429,
            headers={"Retry-After": "18000", "x-request-id": "req-once"},
            preload_content=False,
        )
        client = LLMClient(
            api_key="fixture-key",
            model="fixture-model",
            base_url="https://api.openai.com/v1/responses",
            provider_name="openai",
        )
        try:
            with (
                patch(
                    "src.providers.llm_client.http_client_manager.get_sync_session",
                    return_value=session,
                ),
                patch(
                    "urllib3.connectionpool.HTTPSConnectionPool._make_request",
                    return_value=response,
                ) as send,
                patch(
                    "urllib3.util.retry.Retry.sleep",
                    side_effect=AssertionError("hidden transport sleep"),
                ),
            ):
                with pytest.raises(LLMTransportAttemptError) as error:
                    client.send_search_request("fixture question")
            assert send.call_count == 1
            receipt = error.value.attempt_receipt
            assert receipt["http_status_code"] == 429
            assert receipt["request_id"] == "req-once"
            assert receipt["retry_after_seconds"] == 18000
        finally:
            SyncHTTPClient.close_session()

    @patch("src.providers.llm_client.http_client_manager")
    def test_search_request_uses_openai_responses_tool_and_keeps_receipt(self, mock_manager):
        session = Mock()
        response = Mock()
        response.headers = {"x-request-id": "req_fixture_01"}
        response.status_code = 200
        response.json.return_value = {
            "id": "resp_fixture_01",
            "status": "completed",
            "model": "fixture-model",
            "usage": {
                "input_tokens": 15,
                "input_tokens_details": {"cached_tokens": 5},
                "output_tokens": 9,
                "output_tokens_details": {"reasoning_tokens": 2},
            },
            "output": [
                {
                    "type": "web_search_call",
                    "id": "ws_fixture_01",
                    "status": "completed",
                    "action": {
                        "type": "search",
                        "queries": ["Example Corp latest annual report"],
                        "sources": [{"type": "url", "url": "https://example.com/filing"}],
                    },
                },
                {
                    "type": "message",
                    "content": [
                        {
                            "type": "output_text",
                            "text": '{"score":8,"description":"基于公开来源"}',
                            "annotations": [
                                {
                                    "type": "url_citation",
                                    "url": "https://example.com/filing",
                                }
                            ],
                        }
                    ],
                },
            ],
        }
        session.post.return_value = response
        mock_manager.get_sync_session.return_value = session
        client = LLMClient(
            "fixture-key", "fixture-model", "https://api.openai.com/v1/chat/completions"
        )

        result = client.send_search_request("公司问题")

        assert result.content == '{"score":8,"description":"基于公开来源"}'
        assert result.search_verified is True
        assert result.request_id == "req_fixture_01"
        assert result.response_id == "resp_fixture_01"
        assert result.source_urls == ("https://example.com/filing",)
        call = session.post.call_args
        assert call.args[0] == "https://api.openai.com/v1/responses"
        assert call.kwargs["allow_redirects"] is False
        assert call.kwargs["json"]["tools"] == [{"type": "web_search"}]
        assert call.kwargs["json"]["tool_choice"] == "required"
        assert call.kwargs["json"]["include"] == ["web_search_call.action.sources"]
        assert "messages" not in call.kwargs["json"]
        assert result.execution_metadata["response_status"] == "completed"
        assert result.execution_metadata["http_status_code"] == 200
        assert result.execution_metadata["attempts"][-1]["http_status_code"] == 200
        assert result.execution_metadata["started_at"].endswith("Z")
        assert result.execution_metadata["completed_at"].endswith("Z")
        assert len(result.execution_metadata["prompt_sha256"]) == 64
        assert result.execution_metadata["attempt_id"]
        assert result.execution_metadata["search_receipt_id"] == "ws_fixture_01"
        assert result.execution_metadata["usage"] == {
            "schema": "quick-scan-usage-v1",
            "input_tokens": 10,
            "cached_input_tokens": 5,
            "cache_creation_input_tokens": 0,
            "output_tokens": 9,
            "reasoning_output_tokens": 2,
            "search_tool_calls": 1,
        }
        assert (
            result.execution_metadata["attempts"][-1]["usage"] == result.execution_metadata["usage"]
        )

    @patch("src.providers.llm_client.http_client_manager")
    def test_responses_usage_counts_search_event_without_provider_event_id(self, mock_manager):
        session = Mock()
        response = Mock()
        response.headers = {"x-request-id": "req_missing_search_id"}
        response.status_code = 200
        response.json.return_value = {
            "id": "resp_missing_search_id",
            "status": "completed",
            "model": "fixture-model",
            "usage": {"input_tokens": 10, "output_tokens": 2},
            "output": [
                {
                    "type": "web_search_call",
                    "status": "completed",
                    "action": {"type": "search", "sources": []},
                },
                {
                    "type": "message",
                    "content": [{"type": "output_text", "text": "answer"}],
                },
            ],
        }
        session.post.return_value = response
        mock_manager.get_sync_session.return_value = session
        client = LLMClient(
            "fixture-key", "fixture-model", "https://api.openai.com/v1/chat/completions"
        )

        result = client.send_search_request("公司问题")

        assert result.search_verified is False
        assert result.execution_metadata["usage"]["search_tool_calls"] == 1

    @patch("src.providers.llm_client.http_client_manager")
    def test_responses_usage_rejects_search_total_below_observed_calls(self, mock_manager):
        session = Mock()
        response = Mock()
        response.headers = {"x-request-id": "req_inconsistent_search_usage"}
        response.status_code = 200
        response.json.return_value = {
            "id": "resp_inconsistent_search_usage",
            "status": "completed",
            "model": "fixture-model",
            "usage": {
                "input_tokens": 10,
                "output_tokens": 2,
                "web_search_usage": {"tool_usage": 0},
            },
            "output": [
                {
                    "type": "web_search_call",
                    "status": "completed",
                    "action": {"type": "search", "sources": []},
                }
            ],
        }
        session.post.return_value = response
        mock_manager.get_sync_session.return_value = session
        client = LLMClient(
            "fixture-key", "fixture-model", "https://api.openai.com/v1/chat/completions"
        )

        result = client.send_search_request("公司问题")

        assert "usage" not in result.execution_metadata

    @patch("src.providers.llm_client.http_client_manager")
    def test_responses_usage_stays_unknown_for_unclassified_search_event(self, mock_manager):
        session = Mock()
        response = Mock()
        response.headers = {"x-request-id": "req_unknown_search_action"}
        response.status_code = 200
        response.json.return_value = {
            "id": "resp_unknown_search_action",
            "status": "completed",
            "model": "fixture-model",
            "usage": {"input_tokens": 10, "output_tokens": 2},
            "output": [{"type": "web_search_call", "status": "completed", "action": {}}],
        }
        session.post.return_value = response
        mock_manager.get_sync_session.return_value = session
        client = LLMClient(
            "fixture-key", "fixture-model", "https://api.openai.com/v1/chat/completions"
        )

        result = client.send_search_request("公司问题")

        assert "usage" not in result.execution_metadata

    @patch("src.providers.llm_client.http_client_manager")
    def test_search_request_without_execution_evidence_is_unverified(self, mock_manager):
        session = Mock()
        response = Mock()
        response.status_code = 200
        response.headers = {}
        response.json.return_value = {
            "id": "resp_without_search",
            "status": "completed",
            "output": [
                {
                    "type": "message",
                    "content": [
                        {
                            "type": "output_text",
                            "text": '{"score":9,"description":"像是搜过"}',
                        }
                    ],
                }
            ],
        }
        session.post.return_value = response
        mock_manager.get_sync_session.return_value = session
        client = LLMClient(
            "fixture-key", "fixture-model", "https://api.openai.com/v1/chat/completions"
        )

        result = client.send_search_request("公司问题")

        assert result.search_verified is False
        assert result.execution_metadata["search_status"] == "unverified"

    @patch("src.providers.llm_client.http_client_manager")
    def test_malformed_provider_usage_is_not_published_as_billable_usage(self, mock_manager):
        session = Mock()
        response = Mock()
        response.headers = {"x-request-id": "req_bad_usage"}
        response.status_code = 200
        response.json.return_value = {
            "id": "resp_bad_usage",
            "status": "completed",
            "model": "fixture-model",
            "usage": {
                "input_tokens": 10,
                "input_tokens_details": {"cached_tokens": -1},
                "output_tokens": 5,
            },
            "output": [
                {
                    "type": "web_search_call",
                    "id": "search_bad_usage",
                    "status": "completed",
                    "action": {
                        "type": "search",
                        "sources": [{"type": "url", "url": "https://example.com/source"}],
                    },
                },
                {
                    "type": "message",
                    "content": [{"type": "output_text", "text": "A verified answer."}],
                },
            ],
        }
        session.post.return_value = response
        mock_manager.get_sync_session.return_value = session
        client = LLMClient("fixture-key", "fixture-model", "https://api.openai.com/v1/responses")

        result = client.send_search_request("question")

        assert result.search_verified
        assert "usage" not in result.execution_metadata

    @patch("src.providers.llm_client.http_client_manager")
    def test_search_timeout_retains_sanitized_attempt_receipt(self, mock_manager):
        session = Mock()
        session.post.side_effect = requests.Timeout("private timeout detail")
        mock_manager.get_sync_session.return_value = session
        client = LLMClient("fixture-key", "fixture-model", "https://api.openai.com/v1/responses")

        with pytest.raises(LLMTransportAttemptError) as raised:
            client.send_search_request("private prompt text")

        receipt = raised.value.attempt_receipt
        assert raised.value.failure_type == "Timeout"
        assert "private timeout detail" not in str(raised.value)
        assert "private prompt text" not in str(receipt)
        assert receipt["attempt_id"]
        assert receipt["started_at"].endswith("Z")
        assert receipt["completed_at"].endswith("Z")
        assert len(receipt["prompt_sha256"]) == 64
        assert receipt["search_status"] == "unverified"
        assert receipt["failure_type"] == "Timeout"

    @patch("src.providers.llm_client.http_client_manager")
    def test_search_http_error_keeps_request_id_and_status_without_body(self, mock_manager):
        session = Mock()
        response = Mock()
        response.headers = {"x-request-id": "req_rate_limited"}
        response.status_code = 429
        response.raise_for_status.side_effect = requests.HTTPError("secret response body")
        session.post.return_value = response
        mock_manager.get_sync_session.return_value = session
        client = LLMClient("fixture-key", "fixture-model", "https://api.openai.com/v1/responses")

        with pytest.raises(LLMTransportAttemptError) as raised:
            client.send_search_request("question")

        receipt = raised.value.attempt_receipt
        assert receipt["request_id"] == "req_rate_limited"
        assert receipt["http_status_code"] == 429
        assert receipt["failure_type"] == "HTTPError"
        assert "secret response body" not in str(raised.value)

    @patch("src.providers.llm_client.http_client_manager")
    def test_search_response_incomplete_is_not_verified(self, mock_manager):
        session = Mock()
        response = Mock()
        response.status_code = 200
        response.headers = {"x-request-id": "req_incomplete"}
        response.json.return_value = {
            "id": "resp_incomplete",
            "status": "incomplete",
            "output": [
                {
                    "type": "web_search_call",
                    "id": "ws_completed_but_response_incomplete",
                    "status": "completed",
                    "action": {
                        "type": "search",
                        "sources": [{"type": "url", "url": "https://example.com/source"}],
                    },
                }
            ],
        }
        session.post.return_value = response
        mock_manager.get_sync_session.return_value = session
        client = LLMClient("fixture-key", "fixture-model", "https://api.openai.com/v1/responses")

        result = client.send_search_request("question")

        assert result.search_verified is False
        assert result.execution_metadata["response_status"] == "incomplete"

    @patch("src.providers.llm_client.http_client_manager")
    def test_search_sources_must_belong_to_a_completed_search_call(self, mock_manager):
        session = Mock()
        response = Mock()
        response.status_code = 200
        response.headers = {"x-request-id": "req_cross_call"}
        response.json.return_value = {
            "id": "resp_cross_call",
            "status": "completed",
            "output": [
                {
                    "type": "web_search_call",
                    "id": "ws_failed_with_sources",
                    "status": "incomplete",
                    "action": {
                        "type": "search",
                        "sources": [{"type": "url", "url": "https://example.com/failed"}],
                    },
                },
                {
                    "type": "web_search_call",
                    "id": "ws_completed_without_sources",
                    "status": "completed",
                    "action": {"type": "open_page", "url": "https://example.com/page"},
                },
            ],
        }
        session.post.return_value = response
        mock_manager.get_sync_session.return_value = session
        client = LLMClient("fixture-key", "fixture-model", "https://api.openai.com/v1/responses")

        result = client.send_search_request("question")

        assert result.search_verified is False
        assert result.source_urls == ()

    @pytest.mark.parametrize(
        "endpoint_url",
        [
            "https://user:pass@api.openai.com/v1/chat/completions",
            "https://api.openai.com:8443/v1/chat/completions",
            "https://api.openai.com/proxy/v1/chat/completions",
        ],
    )
    def test_ambiguous_openai_search_endpoint_is_rejected_before_transport(
        self, endpoint_url, monkeypatch
    ):
        mock_manager = Mock()
        monkeypatch.setattr("src.providers.llm_client.http_client_manager", mock_manager)
        client = LLMClient("fixture-key", "fixture-model", endpoint_url)
        assert not client.supports_web_search
        with pytest.raises(SearchCapabilityUnavailable):
            client.send_search_request("query")
        mock_manager.get_sync_session.assert_not_called()

    @patch("src.providers.llm_client.http_client_manager")
    def test_unsupported_endpoint_does_not_send_request(self, mock_manager):
        client = LLMClient(
            "fixture-key",
            "fixture-model",
            "https://api.example.com/v1/chat/completions",
        )
        with pytest.raises(SearchCapabilityUnavailable):
            client.send_search_request("公司问题")
        mock_manager.get_sync_session.assert_not_called()


class TestAsyncLLMClient:
    """测试异步 LLM 客户端。"""

    @pytest.fixture
    def client(self):
        return AsyncLLMClient(
            api_key="test_key",
            model="test_model",
            base_url="https://api.example.com/v1/chat/completions",
        )

    @pytest.mark.asyncio
    @patch("src.providers.llm_client.http_client_manager")
    async def test_send_request_async_success(self, mock_http_manager, client):
        """测试异步请求成功。"""
        # 模拟异步 HTTP 客户端
        mock_async_client = AsyncMock()
        mock_response = Mock()
        mock_response.status_code = 200
        mock_response.json.return_value = {"choices": [{"message": {"content": "异步回答"}}]}

        # 创建协程返回值的 mock
        async def mock_post(*args, **kwargs):
            return mock_response

        mock_async_client.post = mock_post
        mock_http_manager.get_async_client = AsyncMock(return_value=mock_async_client)

        result = await client.send_request_async("测试问题")

        assert result == "异步回答"

    @pytest.mark.asyncio
    @patch("src.providers.llm_client.http_client_manager")
    async def test_send_request_async_with_custom_system_prompt(self, mock_http_manager, client):
        """测试异步请求使用自定义系统提示。"""
        mock_async_client = AsyncMock()
        mock_response = Mock()
        mock_response.status_code = 200
        mock_response.json.return_value = {"choices": [{"message": {"content": "回答"}}]}

        # 记录调用参数
        call_params = {}

        async def mock_post(*args, **kwargs):
            call_params.update(kwargs)
            return mock_response

        mock_async_client.post = mock_post
        mock_http_manager.get_async_client = AsyncMock(return_value=mock_async_client)

        await client.send_request_async("问题", system_prompt="自定义系统提示")

        # 验证请求包含自定义系统提示
        assert call_params["json"]["messages"][0]["content"] == "自定义系统提示"

    @pytest.mark.asyncio
    @patch("src.providers.llm_client.http_client_manager")
    async def test_send_request_async_http_error(self, mock_http_manager, client):
        """测试异步请求HTTP错误。"""
        mock_async_client = AsyncMock()
        mock_response = Mock()
        mock_response.raise_for_status.side_effect = RuntimeError("HTTP 500")

        async def mock_post_with_error(*args, **kwargs):
            return mock_response

        mock_async_client.post = mock_post_with_error
        mock_http_manager.get_async_client = AsyncMock(return_value=mock_async_client)

        with pytest.raises(RuntimeError):
            await client.send_request_async("问题")

    @pytest.mark.asyncio
    @patch("src.providers.llm_client.http_client_manager")
    async def test_send_request_async_timeout(self, mock_http_manager, client):
        """测试异步请求超时。"""
        mock_async_client = AsyncMock()
        mock_async_client.post = Mock(side_effect=Exception("Async Timeout"))
        mock_http_manager.get_async_client = AsyncMock(return_value=mock_async_client)

        with pytest.raises(Exception, match="Async Timeout"):
            await client.send_request_async("问题")

    def test_async_init_with_custom_timeout(self):
        """测试异步客户端使用自定义超时初始化。"""
        client = AsyncLLMClient(
            api_key="test_key",
            model="test_model",
            base_url="https://api.example.com/v1",
            timeout=120.0,
        )
        assert client.timeout == 120.0

    @pytest.mark.asyncio
    @patch("src.providers.llm_client.http_client_manager")
    async def test_async_search_timeout_retains_sanitized_attempt_receipt(self, mock_manager):
        client = AsyncLLMClient(
            "fixture-key", "fixture-model", "https://api.openai.com/v1/responses"
        )
        http_client = AsyncMock()
        request = httpx.Request("POST", "https://api.openai.com/v1/responses?secret=token")
        http_client.post.side_effect = httpx.TimeoutException(
            "private async timeout detail", request=request
        )
        mock_manager.get_async_client = AsyncMock(return_value=http_client)

        with pytest.raises(LLMTransportAttemptError) as raised:
            await client.send_search_request_async("private prompt text")

        receipt = raised.value.attempt_receipt
        assert raised.value.failure_type == "TimeoutException"
        assert "private async timeout detail" not in str(raised.value)
        assert "secret=token" not in str(receipt)
        assert "private prompt text" not in str(receipt)
        assert receipt["attempt_id"]
        assert len(receipt["prompt_sha256"]) == 64
        assert receipt["search_status"] == "unverified"

    @pytest.mark.asyncio
    @patch("src.providers.llm_client.http_client_manager")
    async def test_async_search_uses_same_execution_semantics(self, mock_manager):
        client = AsyncLLMClient(
            "fixture-key", "fixture-model", "https://api.openai.com/v1/chat/completions"
        )
        http_client = AsyncMock()
        response = Mock()
        response.headers = {"x-request-id": "req_async_01"}
        response.status_code = 200
        response.json.return_value = {
            "id": "resp_async_01",
            "status": "completed",
            "model": "fixture-model",
            "output": [
                {
                    "type": "web_search_call",
                    "id": "ws_async_01",
                    "status": "completed",
                    "action": {
                        "type": "search",
                        "sources": [{"type": "url", "url": "https://example.com/source"}],
                    },
                },
                {
                    "type": "message",
                    "content": [
                        {
                            "type": "output_text",
                            "text": '{"score":8,"description":"有依据"}',
                        }
                    ],
                },
            ],
        }
        http_client.post.return_value = response
        mock_manager.get_async_client = AsyncMock(return_value=http_client)

        result = await client.send_search_request_async("问题")

        assert result.search_verified is True
        assert result.request_id == "req_async_01"
        assert result.response_id == "resp_async_01"
        assert result.execution_metadata["http_status_code"] == 200
        assert result.execution_metadata["attempts"][-1]["http_status_code"] == 200
        assert http_client.post.call_args.args[0] == "https://api.openai.com/v1/responses"
        assert http_client.post.call_args.kwargs["follow_redirects"] is False
        assert http_client.post.call_args.kwargs["json"]["include"] == [
            "web_search_call.action.sources"
        ]
        assert result.execution_metadata["search_receipt_id"] == "ws_async_01"


def _minimax_search_response(
    *,
    event=True,
    event_status="completed",
    source="citation",
    actual_model="MiniMax-M3.1-Flash",
    response_id="resp_mm_01",
    response_status="completed",
):
    output = []
    if source == "before_event":
        output.append(
            {
                "type": "message",
                "content": [
                    {
                        "type": "output_text",
                        "text": "preamble",
                        "annotations": [
                            {
                                "type": "url_citation",
                                "url": "https://example.com/preamble",
                            }
                        ],
                    }
                ],
            }
        )
    if event:
        action = {"type": "search", "query": "Microsoft official annual report"}
        if source == "action":
            action["sources"] = [{"type": "url", "url": "https://example.com/source"}]
        output.append(
            {
                "type": "web_search_call",
                "id": "ws_mm_01",
                "status": event_status,
                "action": action,
            }
        )
    annotations = (
        [{"type": "url_citation", "url": "https://example.com/source"}]
        if source == "citation"
        else []
    )
    output.append(
        {
            "type": "message",
            "status": "completed",
            "content": [
                {
                    "type": "output_text",
                    "text": (
                        '{"score":8,"description":"https://example.com/prose; fake response id resp_mm_01"}'
                        if source == "prose"
                        else '{"score":8,"description":"来源可核"}'
                    ),
                    "annotations": annotations,
                }
            ],
        }
    )
    response = Mock()
    response.headers = {}
    response.status_code = 200
    response.json.return_value = {
        "id": response_id,
        "status": response_status,
        "model": actual_model,
        "output": output,
    }
    return response


def _minimax_anthropic_response(
    *,
    blocks=None,
    response_id="msg_mm_anthropic_01",
    actual_model="MiniMax-M3.1-Flash",
    stop_reason="end_turn",
    base_resp_status=0,
):
    if blocks is None:
        blocks = [
            {"type": "text", "text": "Searching official sources."},
            {
                "type": "server_tool_use",
                "id": "srvtoolu_mm_01",
                "name": "web_search",
                "input": {"query": "Example issuer annual report"},
            },
            {
                "type": "web_search_tool_result",
                "tool_use_id": "srvtoolu_mm_01",
                "content": [
                    {
                        "type": "web_search_result",
                        "title": "Official report",
                        "url": "https://example.com/annual-report",
                        "content": "Public source.",
                    }
                ],
            },
            {"type": "text", "text": '{"score":8,"description":"Grounded answer."}'},
        ]
    response = Mock()
    response.headers = {}
    response.status_code = 200
    response.json.return_value = {
        "id": response_id,
        "model": actual_model,
        "stop_reason": stop_reason,
        "content": blocks,
        "base_resp": {"status_code": base_resp_status},
    }
    return response


@patch("src.providers.llm_client.http_client_manager")
def test_sync_redirect_with_fake_completed_search_body_is_not_verified(mock_manager):
    payload = _minimax_search_response(source="action").json()
    payload["output"][-1]["content"][0]["text"] = '{"score":8,"description":"secret redirect body"}'
    response = requests.Response()
    response.status_code = 302
    response.url = "https://api.minimaxi.com/v1/responses"
    response.headers["Location"] = "https://example.invalid/redirected"
    response._content = json.dumps(payload).encode("utf-8")
    session = Mock()
    session.post.return_value = response
    mock_manager.get_sync_session.return_value = session

    client = LLMClient(
        "offline-fixture-key",
        "MiniMax-M3.1-Flash",
        "https://api.minimaxi.com/v1/responses",
        provider_name="minimax",
    )
    with pytest.raises(LLMTransportAttemptError) as raised:
        client.send_search_request("fixture")

    receipt = raised.value.attempt_receipt
    assert receipt["provider"] == "minimax"
    assert receipt["http_status_code"] == 302
    assert receipt["search_status"] == "unverified"
    assert receipt["response_id"] is None
    assert receipt["source_urls"] == []
    assert receipt["attempt_id"]
    assert session.post.call_args.kwargs["allow_redirects"] is False
    assert "offline-fixture-key" not in str(receipt)
    assert "secret redirect body" not in str(receipt)
    assert "https://example.invalid/redirected" not in str(receipt)
    assert "offline-fixture-key" not in str(raised.value)
    assert "secret redirect body" not in str(raised.value)


@pytest.mark.asyncio
@patch("src.providers.llm_client.http_client_manager")
async def test_async_redirect_with_fake_completed_search_body_is_not_verified(
    mock_manager,
):
    payload = _minimax_search_response(source="action").json()
    payload["output"][-1]["content"][0]["text"] = '{"score":8,"description":"secret redirect body"}'
    response = httpx.Response(
        302,
        headers={"Location": "https://example.invalid/redirected"},
        json=payload,
        request=httpx.Request("POST", "https://api.minimaxi.com/v1/responses"),
    )
    http_client = AsyncMock()
    http_client.post.return_value = response
    mock_manager.get_async_client = AsyncMock(return_value=http_client)

    client = AsyncLLMClient(
        "offline-fixture-key",
        "MiniMax-M3.1-Flash",
        "https://api.minimaxi.com/v1/responses",
        provider_name="minimax",
    )
    with pytest.raises(LLMTransportAttemptError) as raised:
        await client.send_search_request_async("fixture")

    receipt = raised.value.attempt_receipt
    assert receipt["provider"] == "minimax"
    assert receipt["http_status_code"] == 302
    assert receipt["search_status"] == "unverified"
    assert receipt["response_id"] is None
    assert receipt["source_urls"] == []
    assert receipt["attempt_id"]
    assert http_client.post.call_args.kwargs["follow_redirects"] is False
    assert "offline-fixture-key" not in str(receipt)
    assert "secret redirect body" not in str(receipt)
    assert "https://example.invalid/redirected" not in str(receipt)
    assert "offline-fixture-key" not in str(raised.value)
    assert "secret redirect body" not in str(raised.value)


@pytest.mark.parametrize("source", ["citation", "action"])
@patch("src.providers.llm_client.http_client_manager")
def test_minimax_search_requires_event_and_same_response_source(mock_manager, source):
    session = Mock()
    session.post.return_value = _minimax_search_response(source=source)
    mock_manager.get_sync_session.return_value = session
    result = LLMClient(
        "fixture-key", "MiniMax-M3.1-Flash", "https://api.minimaxi.com/v1/responses"
    ).send_search_request("Microsoft")
    assert result.search_verified
    assert result.execution_metadata["provider"] == "minimax"
    assert result.response_id == "resp_mm_01"
    assert result.request_id is None
    assert result.execution_metadata["attempt_id"]
    assert result.execution_metadata["search_receipt_id"] == "ws_mm_01"
    assert (
        result.execution_metadata["attempts"][0]["attempt_id"]
        == result.execution_metadata["attempt_id"]
    )
    assert result.execution_metadata["attempts"][0]["response_id"] == result.response_id
    assert result.execution_metadata["attempts"][0]["search_receipt_id"] == "ws_mm_01"
    assert result.source_urls == ("https://example.com/source",)
    assert session.post.call_args.args[0] == "https://api.minimaxi.com/v1/responses"
    assert session.post.call_args.kwargs["json"]["tools"] == [{"type": "web_search"}]


@patch("src.providers.llm_client.http_client_manager")
def test_minimax_responses_payload_keeps_system_text_out_of_input(mock_manager):
    """Q02 官方契约：system 走 instructions 字段，绝不拼进 input。

    回归锁定：曾把中文 system 行拼进 input 导致 web_search 被抑制（3/3 零搜索）。
    """
    session = Mock()
    session.post.return_value = _minimax_search_response(source="citation")
    mock_manager.get_sync_session.return_value = session

    LLMClient(
        "fixture-key", "MiniMax-M3.1-Flash", "https://api.minimaxi.com/v1/responses"
    ).send_search_request("Microsoft")

    payload = session.post.call_args.kwargs["json"]
    assert set(payload) == {"model", "instructions", "input", "tools"}
    assert payload["instructions"] == "你是一位专业的投资分析师，擅长分析公司的投资价值。"
    assert payload["input"] == "Microsoft"
    assert "投资分析师" not in payload["input"]
    assert payload["tools"] == [{"type": "web_search"}]
    # 官方 Responses tool_choice 枚举仅 none|auto；minimax 分支不发送该字段。
    assert "tool_choice" not in payload


@patch("src.providers.llm_client.http_client_manager")
def test_minimax_anthropic_messages_search_binds_tool_result_and_keeps_null_request_id(
    mock_manager,
):
    session = Mock()
    session.post.return_value = _minimax_anthropic_response()
    session.post.return_value.json.return_value["usage"] = {
        "input_tokens": 50,
        "cache_read_input_tokens": 20,
        "cache_creation_input_tokens": 10,
        "output_tokens": 30,
    }
    mock_manager.get_sync_session.return_value = session
    endpoint = "https://api.minimaxi.com/anthropic/v1/messages"
    client = LLMClient("fixture-key", "MiniMax-M3.1-Flash", endpoint, provider_name="minimax")

    result = client.send_search_request("Example issuer question", "Investment analyst.")

    assert result.search_verified
    assert result.request_id is None
    assert result.response_id == "msg_mm_anthropic_01"
    assert result.actual_model == "MiniMax-M3.1-Flash"
    assert result.source_urls == ("https://example.com/annual-report",)
    assert result.content == '{"score":8,"description":"Grounded answer."}'
    metadata = result.execution_metadata
    assert metadata["provider"] == "minimax"
    assert metadata["response_status"] == "completed"
    assert metadata["stop_reason"] == "end_turn"
    assert metadata["search_receipt_id"] == "srvtoolu_mm_01"
    assert metadata["usage"] == {
        "schema": "quick-scan-usage-v1",
        "input_tokens": 50,
        "cached_input_tokens": 20,
        "cache_creation_input_tokens": 10,
        "output_tokens": 30,
        "reasoning_output_tokens": 0,
        "search_tool_calls": 1,
    }
    assert metadata["attempt_id"]
    assert metadata["web_search_calls"] == [
        {
            "id": "srvtoolu_mm_01",
            "status": "completed",
            "action_type": "search",
            "source_urls": ["https://example.com/annual-report"],
            "sources": [
                {
                    "url": "https://example.com/annual-report",
                    "title": "Official report",
                    "published_date": None,
                }
            ],
        }
    ]
    call = session.post.call_args
    assert call.args[0] == endpoint
    assert call.kwargs["headers"]["x-api-key"] == "fixture-key"
    assert call.kwargs["headers"]["anthropic-version"] == "2023-06-01"
    assert "Authorization" not in call.kwargs["headers"]
    assert call.kwargs["json"]["system"] == "Investment analyst."
    assert call.kwargs["json"]["messages"] == [
        {"role": "user", "content": "Example issuer question"}
    ]
    assert call.kwargs["json"]["max_tokens"] == 2048
    assert call.kwargs["json"]["tools"] == [
        {"type": "web_search_20250305", "name": "web_search", "max_uses": 1}
    ]
    # Official Messages API ToolChoice: only auto/none (Q02 conformance).
    assert call.kwargs["json"]["tool_choice"] == {"type": "auto"}


@pytest.mark.parametrize(
    ("actual_model", "response_id", "stop_reason", "base_resp_status"),
    [
        ("MiniMax-M3.1-Flash", "msg_mm_anthropic_01", "max_tokens", 0),
        ("MiniMax-M2.7", "msg_mm_anthropic_01", "end_turn", 0),
        ("MiniMax-M3.1-Flash", None, "end_turn", 0),
        ("MiniMax-M3.1-Flash", "msg_mm_anthropic_01", "end_turn", 1004),
        ("MiniMax-M3.1-Flash", "msg_mm_anthropic_01", "end_turn", False),
    ],
    ids=[
        "truncated",
        "wrong-model",
        "missing-response-id",
        "provider-error",
        "boolean-provider-status",
    ],
)
@patch("src.providers.llm_client.http_client_manager")
def test_minimax_anthropic_incomplete_or_mismatched_response_never_verifies(
    mock_manager, actual_model, response_id, stop_reason, base_resp_status
):
    session = Mock()
    session.post.return_value = _minimax_anthropic_response(
        actual_model=actual_model,
        response_id=response_id,
        stop_reason=stop_reason,
        base_resp_status=base_resp_status,
    )
    mock_manager.get_sync_session.return_value = session
    result = LLMClient(
        "fixture-key",
        "MiniMax-M3.1-Flash",
        "https://api.minimaxi.com/anthropic/v1/messages",
        provider_name="minimax",
    ).send_search_request("Example issuer question")
    assert not result.search_verified
    assert result.execution_metadata["search_status"] == "unverified"
    assert result.execution_metadata["search_receipt_id"] is None


@patch("src.providers.llm_client.http_client_manager")
def test_minimax_anthropic_unknown_server_tool_prevents_search_verification(
    mock_manager,
):
    response = _minimax_anthropic_response()
    payload = response.json.return_value
    payload["content"].insert(
        -1,
        {
            "type": "server_tool_use",
            "id": "srvtoolu_mm_unknown",
            "name": "web_fetch",
            "input": {"url": "https://example.com/annual-report"},
        },
    )
    session = Mock()
    session.post.return_value = response
    mock_manager.get_sync_session.return_value = session

    result = LLMClient(
        "fixture-key",
        "MiniMax-M3.1-Flash",
        "https://api.minimaxi.com/anthropic/v1/messages",
        provider_name="minimax",
    ).send_search_request("Example issuer question")

    assert not result.search_verified
    assert result.execution_metadata["search_status"] == "unverified"
    assert result.execution_metadata["search_receipt_id"] is None
    assert result.execution_metadata["web_search_calls"][0]["status"] == "completed"


@patch("src.providers.llm_client.http_client_manager")
def test_minimax_anthropic_multiple_search_calls_exceed_one_call_policy(mock_manager):
    blocks = [
        {
            "type": "server_tool_use",
            "id": "srvtoolu_mm_first",
            "name": "web_search",
            "input": {"query": "first query"},
        },
        {
            "type": "web_search_tool_result",
            "tool_use_id": "srvtoolu_mm_first",
            "content": [{"type": "web_search_result", "url": "https://example.com/first"}],
        },
        {
            "type": "server_tool_use",
            "id": "srvtoolu_mm_second",
            "name": "web_search",
            "input": {"query": "second query"},
        },
        {
            "type": "web_search_tool_result",
            "tool_use_id": "srvtoolu_mm_second",
            "content": [{"type": "web_search_result", "url": "https://example.com/second"}],
        },
        {"type": "text", "text": '{"score":8,"description":"Grounded answer."}'},
    ]
    session = Mock()
    session.post.return_value = _minimax_anthropic_response(blocks=blocks)
    mock_manager.get_sync_session.return_value = session

    result = LLMClient(
        "fixture-key",
        "MiniMax-M3.1-Flash",
        "https://api.minimaxi.com/anthropic/v1/messages",
        provider_name="minimax",
    ).send_search_request("Example issuer question")

    assert len(result.execution_metadata["web_search_calls"]) == 2
    assert all(
        call["status"] == "completed" for call in result.execution_metadata["web_search_calls"]
    )
    assert not result.search_verified
    assert result.execution_metadata["search_status"] == "unverified"


@pytest.mark.parametrize("malformed_base_resp", [None, "ok", [], 0])
@patch("src.providers.llm_client.http_client_manager")
def test_minimax_anthropic_malformed_present_base_resp_never_verifies(
    mock_manager, malformed_base_resp
):
    response = _minimax_anthropic_response()
    response.json.return_value["base_resp"] = malformed_base_resp
    session = Mock()
    session.post.return_value = response
    mock_manager.get_sync_session.return_value = session

    result = LLMClient(
        "fixture-key",
        "MiniMax-M3.1-Flash",
        "https://api.minimaxi.com/anthropic/v1/messages",
        provider_name="minimax",
    ).send_search_request("Example issuer question")

    assert not result.search_verified
    assert result.execution_metadata["search_status"] == "unverified"


@patch("src.providers.llm_client.http_client_manager")
def test_minimax_anthropic_absent_optional_base_resp_can_verify(mock_manager):
    response = _minimax_anthropic_response()
    response.json.return_value.pop("base_resp")
    session = Mock()
    session.post.return_value = response
    mock_manager.get_sync_session.return_value = session

    result = LLMClient(
        "fixture-key",
        "MiniMax-M3.1-Flash",
        "https://api.minimaxi.com/anthropic/v1/messages",
        provider_name="minimax",
    ).send_search_request("Example issuer question")

    assert result.search_verified


@pytest.mark.parametrize(
    "blocks",
    [
        [
            {
                "type": "server_tool_use",
                "id": "srvtoolu_mm_01",
                "name": "web_search",
                "input": {"query": "q"},
            },
            {
                "type": "web_search_tool_result",
                "tool_use_id": "foreign-id",
                "content": [{"type": "web_search_result", "url": "https://example.com/foreign"}],
            },
            {"type": "text", "text": "A result from another call."},
        ],
        [
            {
                "type": "server_tool_use",
                "id": "srvtoolu_mm_01",
                "name": "web_search",
                "input": {"query": "q"},
            },
            {
                "type": "web_search_tool_result",
                "tool_use_id": "srvtoolu_mm_01",
                "content": {
                    "type": "web_search_tool_result_error",
                    "error_code": "max_uses_exceeded",
                },
            },
            {"type": "text", "text": "No verified search."},
        ],
        [
            {
                "type": "server_tool_use",
                "id": "srvtoolu_mm_01",
                "name": "web_search",
                "input": {"query": "q"},
            },
            {
                "type": "web_search_tool_result",
                "tool_use_id": "srvtoolu_mm_01",
                "content": [],
            },
            {"type": "text", "text": "No sources."},
        ],
    ],
    ids=["unbound-result", "server-tool-error", "empty-sources"],
)
@patch("src.providers.llm_client.http_client_manager")
def test_minimax_anthropic_requires_correlated_search_result_sources(mock_manager, blocks):
    session = Mock()
    session.post.return_value = _minimax_anthropic_response(blocks=blocks)
    mock_manager.get_sync_session.return_value = session
    result = LLMClient(
        "fixture-key",
        "MiniMax-M3.1-Flash",
        "https://api.minimaxi.com/anthropic/v1/messages",
        provider_name="minimax",
    ).send_search_request("Example issuer question")
    assert not result.search_verified
    assert result.execution_metadata["search_status"] == "unverified"
    if isinstance(blocks[1].get("content"), dict):
        assert result.execution_metadata["web_search_calls"][0]["error_code"] == "max_uses_exceeded"


@pytest.mark.parametrize(
    ("base_url", "expected_support"),
    [
        ("https://api.minimaxi.com/v1/responses", True),
        ("https://api.minimax.io/v1/responses", True),
        ("https://api.minimaxi.com/anthropic/v1/messages", True),
        ("https://api.minimax.io/anthropic/v1/messages", True),
        ("https://api.minimax.cn/anthropic/v1/messages", False),
        ("https://api.minimax.cn:invalid/anthropic/v1/messages", False),
    ],
)
def test_minimax_search_capabilities_are_limited_to_allowlisted_routes(base_url, expected_support):
    assert (
        LLMClient(
            "fixture-key", "MiniMax-M3.1-Flash", base_url, provider_name="minimax"
        ).supports_web_search
        is expected_support
    )


@pytest.mark.parametrize(
    "kwargs",
    [
        {"event": False, "source": "citation"},
        {"event": True, "source": "none"},
        {"event": True, "source": "prose", "response_id": None},
        {"event": True, "source": "before_event"},
        {"event": True, "source": "action", "event_status": "incomplete"},
        {"event": True, "source": "citation", "actual_model": "Other-M3"},
        {"event": True, "source": "citation", "response_id": None},
        {"event": True, "source": "citation", "response_status": "incomplete"},
    ],
)
@patch("src.providers.llm_client.http_client_manager")
def test_minimax_search_fails_closed_without_correlated_evidence(mock_manager, kwargs):
    session = Mock()
    session.post.return_value = _minimax_search_response(**kwargs)
    mock_manager.get_sync_session.return_value = session
    result = LLMClient(
        "fixture-key", "MiniMax-M3.1-Flash", "https://api.minimaxi.com/v1/responses"
    ).send_search_request("Microsoft")
    assert not result.search_verified
    assert result.execution_metadata["search_status"] == "unverified"


@patch("src.providers.llm_client.http_client_manager")
def test_minimax_citation_is_attributed_to_the_preceding_completed_call(mock_manager):
    response = _minimax_search_response(source="citation")
    response.json.return_value["output"].insert(
        0,
        {
            "type": "web_search_call",
            "id": "ws_earlier_without_source",
            "status": "completed",
            "action": {"type": "search", "query": "earlier search"},
        },
    )
    session = Mock()
    session.post.return_value = response
    mock_manager.get_sync_session.return_value = session
    result = LLMClient(
        "fixture-key", "MiniMax-M3.1-Flash", "https://api.minimaxi.com/v1/responses"
    ).send_search_request("Microsoft")
    assert result.search_verified
    assert result.execution_metadata["search_receipt_id"] == "ws_mm_01"
    assert result.execution_metadata["web_search_calls"][0]["source_urls"] == []
    assert result.execution_metadata["web_search_calls"][1]["source_urls"] == [
        "https://example.com/source"
    ]


@patch("src.providers.llm_client.http_client_manager")
def test_minimax_citation_after_incomplete_search_is_not_reused(mock_manager):
    response = _minimax_search_response(source="citation")
    response.json.return_value["output"].insert(
        1,
        {
            "type": "web_search_call",
            "id": "ws_failed_after_valid_call",
            "status": "incomplete",
            "action": {"type": "search", "query": "failed search"},
        },
    )
    session = Mock()
    session.post.return_value = response
    mock_manager.get_sync_session.return_value = session
    result = LLMClient(
        "fixture-key", "MiniMax-M3.1-Flash", "https://api.minimaxi.com/v1/responses"
    ).send_search_request("Microsoft")
    assert not result.search_verified
    assert result.source_urls == ()


@pytest.mark.parametrize(
    "url,model",
    [
        ("https://api.example.invalid/v1/responses", "MiniMax-M3.1-Flash"),
        ("https://api.minimaxi.com/v1/chat/completions", "MiniMax-M3.1-Flash"),
        ("https://api.minimaxi.com:8443/v1/responses", "MiniMax-M3.1-Flash"),
        ("https://user:pass@api.minimaxi.com/v1/responses", "MiniMax-M3.1-Flash"),
        ("https://api.minimax.cn/v1/messages", "MiniMax-M3.1-Flash"),
        ("https://api.minimax.cn/anthropic/v1/messages", "MiniMax-M3.1-Flash"),
    ],
)
@patch("src.providers.llm_client.http_client_manager")
def test_minimax_unsupported_host_or_model_never_sends(mock_manager, url, model):
    client = LLMClient("fixture-key", model, url)
    assert not client.supports_web_search
    with pytest.raises(SearchCapabilityUnavailable):
        client.send_search_request("Microsoft")
    mock_manager.get_sync_session.assert_not_called()


@pytest.mark.parametrize(
    "configured_provider,url,model",
    [
        ("openai", "https://api.minimaxi.com/v1/responses", "MiniMax-M3.1-Flash"),
        ("minimax", "https://api.openai.com/v1/responses", "gpt-4.1-mini"),
    ],
)
@patch("src.providers.llm_client.http_client_manager")
def test_canonical_provider_endpoint_mismatch_never_sends(
    mock_manager, configured_provider, url, model
):
    client = LLMClient("fixture-key", model, url, provider_name=configured_provider)
    assert not client.supports_web_search
    with pytest.raises(SearchCapabilityUnavailable):
        client.send_search_request("Microsoft")
    mock_manager.get_sync_session.assert_not_called()


@pytest.mark.parametrize("status", [400, 401, 429])
@patch("src.providers.llm_client.http_client_manager")
def test_minimax_http_failure_keeps_sanitized_provider_attempt(mock_manager, status):
    session = Mock()
    response = Mock()
    response.headers = {"x-request-id": f"failed-{status}"}
    response.status_code = status
    response.json.return_value = {"error": {"code": "rate_limit_exceeded"}} if status == 429 else {}
    response.raise_for_status.side_effect = requests.HTTPError("secret response body")
    session.post.return_value = response
    mock_manager.get_sync_session.return_value = session
    client = LLMClient("fixture-key", "MiniMax-M3.1-Flash", "https://api.minimaxi.com/v1/responses")
    with pytest.raises(LLMTransportAttemptError) as raised:
        client.send_search_request("private prompt")
    receipt = raised.value.attempt_receipt
    assert receipt["provider"] == "minimax"
    assert receipt["http_status_code"] == status
    assert receipt["request_id"] == f"failed-{status}"
    assert "private prompt" not in str(receipt)
    assert "secret response body" not in str(raised.value)


@pytest.mark.asyncio
@patch("src.providers.llm_client.http_client_manager")
async def test_async_minimax_search_uses_same_receipt_semantics(mock_manager):
    client = AsyncLLMClient(
        "fixture-key", "MiniMax-M3.1-Flash", "https://api.minimaxi.com/v1/responses"
    )
    http_client = AsyncMock()
    http_client.post.return_value = _minimax_search_response(source="citation")
    mock_manager.get_async_client = AsyncMock(return_value=http_client)
    result = await client.send_search_request_async("Microsoft")
    assert result.search_verified
    assert result.execution_metadata["provider"] == "minimax"
    assert result.execution_metadata["search_receipt_id"] == "ws_mm_01"
    assert http_client.post.call_args.args[0] == "https://api.minimaxi.com/v1/responses"


@pytest.mark.asyncio
@patch("src.providers.llm_client.http_client_manager")
async def test_async_minimax_anthropic_search_uses_same_receipt_semantics(mock_manager):
    endpoint = "https://api.minimaxi.com/anthropic/v1/messages"
    client = AsyncLLMClient("fixture-key", "MiniMax-M3.1-Flash", endpoint, provider_name="minimax")
    http_client = AsyncMock()
    http_client.post.return_value = _minimax_anthropic_response()
    mock_manager.get_async_client = AsyncMock(return_value=http_client)

    result = await client.send_search_request_async("Example issuer question")

    assert result.search_verified
    assert result.request_id is None
    assert result.execution_metadata["search_receipt_id"] == "srvtoolu_mm_01"
    assert http_client.post.call_args.args[0] == endpoint
    assert http_client.post.call_args.kwargs["headers"]["x-api-key"] == "fixture-key"
    assert http_client.post.call_args.kwargs["json"]["tools"][0]["max_uses"] == 1


@pytest.mark.parametrize(
    "base_url",
    [
        "https://api.xiaomimimo.com/v1",
        "https://token-plan-cn.xiaomimimo.com/v1",
        "https://api.xiaomimimo.com/v1/chat/completions",
    ],
)
@patch("src.providers.llm_client.http_client_manager")
def test_mimo_chat_search_binds_only_same_response_url_citations(mock_manager, base_url):
    response = Mock()
    response.headers = {"x-request-id": "req_mimo_01"}
    response.status_code = 200
    response.json.return_value = {
        "id": "chatcmpl_mimo_01",
        "object": "chat.completion",
        "model": "mimo-v2.6-flash",
        "usage": {
            "prompt_tokens": 100,
            "prompt_tokens_details": {"cached_tokens": 25},
            "completion_tokens": 40,
            "completion_tokens_details": {"reasoning_tokens": 5},
            "web_search_usage": {"tool_usage": 2, "page_usage": 3},
        },
        "choices": [
            {
                "finish_reason": "stop",
                "message": {
                    "role": "assistant",
                    "content": '{"score":8,"description":"来自联网来源"}',
                    "annotations": [
                        {"type": "url_citation", "url": "https://example.com/source"},
                        {"type": "url_citation", "url": "https://example.com/source"},
                        {"type": "other", "url": "https://example.com/not-a-citation"},
                    ],
                    "tool_calls": None,
                },
            }
        ],
    }
    session = Mock()
    session.post.return_value = response
    mock_manager.get_sync_session.return_value = session
    client = LLMClient("fixture-key", "mimo-v2.6-flash", base_url, provider_name="mimo")

    result = client.send_search_request("issuer question", system_prompt="system context")

    assert result.search_verified
    assert result.source_urls == ("https://example.com/source",)
    assert result.execution_metadata["provider"] == "mimo"
    assert result.execution_metadata["search_receipt_id"] == "chatcmpl_mimo_01"
    assert result.execution_metadata["usage"] == {
        "schema": "quick-scan-usage-v1",
        "input_tokens": 75,
        "cached_input_tokens": 25,
        "cache_creation_input_tokens": 0,
        "output_tokens": 40,
        "reasoning_output_tokens": 5,
        "search_tool_calls": 2,
    }
    assert result.execution_metadata["web_search_calls"] == [
        {
            "id": "chatcmpl_mimo_01",
            "status": "completed",
            "action_type": "search",
            "source_urls": ["https://example.com/source"],
            "sources": [
                {
                    "url": "https://example.com/source",
                    "title": None,
                    "published_date": None,
                }
            ],
            "evidence_basis": "url_citation_annotations",
        }
    ]
    request = session.post.call_args
    assert (
        request.args[0]
        == "https://"
        + ("token-plan-cn.xiaomimimo.com" if "token-plan" in base_url else "api.xiaomimimo.com")
        + "/v1/chat/completions"
    )
    assert request.kwargs["headers"]["Authorization"] == "Bearer fixture-key"
    assert request.kwargs["json"]["messages"] == [
        {"role": "system", "content": "system context"},
        {"role": "user", "content": "issuer question"},
    ]
    assert request.kwargs["json"]["tools"] == [
        {"type": "web_search", "max_keyword": 2, "force_search": True, "limit": 3}
    ]
    assert request.kwargs["json"]["tool_choice"] == "auto"
    assert request.kwargs["json"]["thinking"] == {"type": "disabled"}
    assert request.kwargs["allow_redirects"] is False


@pytest.mark.parametrize(
    "response_overrides",
    [
        {"annotations": []},
        {"actual_model": "mimo-v2.6-pro"},
        {"finish_reason": "length"},
        {"response_id": None},
    ],
)
@patch("src.providers.llm_client.http_client_manager")
def test_mimo_chat_search_without_full_same_response_evidence_is_unverified(
    mock_manager, response_overrides
):
    message = {
        "role": "assistant",
        "content": '{"score":9,"description":"I searched the web"}',
        "annotations": [{"type": "url_citation", "url": "https://example.com/source"}],
    }
    choice = {"finish_reason": "stop", "message": message}
    body = {"id": "chatcmpl_mimo_02", "model": "mimo-v2.6-flash", "choices": [choice]}
    if "annotations" in response_overrides:
        message["annotations"] = response_overrides["annotations"]
    if "actual_model" in response_overrides:
        body["model"] = response_overrides["actual_model"]
    if "finish_reason" in response_overrides:
        choice["finish_reason"] = response_overrides["finish_reason"]
    if "response_id" in response_overrides:
        body["id"] = response_overrides["response_id"]
    response = Mock()
    response.headers = {}
    response.status_code = 200
    response.json.return_value = body
    session = Mock()
    session.post.return_value = response
    mock_manager.get_sync_session.return_value = session
    client = LLMClient(
        "fixture-key",
        "mimo-v2.6-flash",
        "https://api.xiaomimimo.com/v1",
        provider_name="mimo",
    )

    result = client.send_search_request("issuer question")

    assert not result.search_verified
    assert result.execution_metadata["search_status"] == "unverified"
    assert result.execution_metadata["search_receipt_id"] is None


@pytest.mark.parametrize(
    "base_url,model,provider",
    [
        ("https://api.xiaomimimo.com/v1/responses", "mimo-v2.6-flash", "mimo"),
        ("https://api.xiaomimimo.com/v1/chat/completions", "", "mimo"),
        (
            "https://api.xiaomimimo.com/v1/chat/completions",
            "mimo-v2.6-flash",
            "deepseek",
        ),
    ],
)
@patch("src.providers.llm_client.http_client_manager")
def test_mimo_search_rejects_unsupported_path_model_or_provider_before_http(
    mock_manager, base_url, model, provider
):
    client = LLMClient("fixture-key", model, base_url, provider_name=provider)

    assert not client.supports_web_search
    with pytest.raises(SearchCapabilityUnavailable):
        client.send_search_request("issuer question")
    mock_manager.get_sync_session.assert_not_called()


@pytest.mark.asyncio
@patch("src.providers.llm_client.http_client_manager")
async def test_async_mimo_search_uses_same_citation_contract(mock_manager):
    response = Mock()
    response.headers = {"x-request-id": "req_mimo_async_01"}
    response.status_code = 200
    response.json.return_value = {
        "id": "chatcmpl_mimo_async_01",
        "model": "mimo-v2.6-flash",
        "choices": [
            {
                "finish_reason": "stop",
                "message": {
                    "role": "assistant",
                    "content": '{"score":7,"description":"引用可核验"}',
                    "annotations": [{"type": "url_citation", "url": "https://example.com/async"}],
                },
            }
        ],
    }
    http_client = AsyncMock()
    http_client.post.return_value = response
    mock_manager.get_async_client = AsyncMock(return_value=http_client)
    client = AsyncLLMClient(
        "fixture-key",
        "mimo-v2.6-flash",
        "https://api.xiaomimimo.com/v1",
        provider_name="mimo",
    )

    result = await client.send_search_request_async("issuer question")

    assert result.search_verified
    assert result.execution_metadata["provider"] == "mimo"
    assert result.source_urls == ("https://example.com/async",)
    assert http_client.post.call_args.args[0] == "https://api.xiaomimimo.com/v1/chat/completions"
    assert http_client.post.call_args.kwargs["json"]["tools"][0]["force_search"] is True
    assert http_client.post.call_args.kwargs["follow_redirects"] is False


def _b01_thinking_response(protocol, model, *, external=False, final='{"answers":[]}'):
    response = Mock(status_code=200)
    response.headers = {"x-request-id": "b01-thinking-request"}
    usage = {"input_tokens": 100, "output_tokens": 300}
    if protocol == "anthropic_messages":
        content = [{"type": "thinking", "thinking": "private synthetic reasoning"}]
        if not external:
            content.extend(
                [
                    {
                        "type": "server_tool_use",
                        "name": "web_search",
                        "id": "b01-search",
                    },
                    {
                        "type": "web_search_tool_result",
                        "tool_use_id": "b01-search",
                        "content": [
                            {
                                "type": "web_search_result",
                                "url": "https://example.org/source",
                            }
                        ],
                    },
                ]
            )
        content.extend(
            [
                {"type": "redacted_thinking", "data": "private redacted reasoning"},
                {"type": "text", "text": final},
            ]
        )
        payload = {
            "id": "b01-response",
            "model": model,
            "stop_reason": "end_turn",
            "content": content,
            "usage": usage,
        }
    elif protocol == "mimo_chat_completions":
        message = {
            "role": "assistant",
            "content": final,
            "reasoning_content": "private synthetic reasoning",
        }
        if not external:
            message["annotations"] = [{"type": "url_citation", "url": "https://example.org/source"}]
        payload = {
            "id": "b01-response",
            "model": model,
            "choices": [{"finish_reason": "stop", "message": message}],
            "usage": {
                "prompt_tokens": 100,
                "completion_tokens": 300,
                "completion_tokens_details": {"reasoning_tokens": 220},
                "web_search_usage": {"tool_usage": 0 if external else 1},
            },
        }
    else:
        output = [{"type": "reasoning", "summary": "private synthetic reasoning"}]
        if not external:
            output.append(
                {
                    "type": "web_search_call",
                    "id": "b01-search",
                    "status": "completed",
                    "action": {
                        "type": "search",
                        "sources": [{"url": "https://example.org/source"}],
                    },
                }
            )
        output.append(
            {
                "type": "message",
                "role": "assistant",
                "status": "completed",
                "content": [{"type": "output_text", "text": final}],
            }
        )
        payload = {
            "id": "b01-response",
            "model": model,
            "status": "completed",
            "output": output,
            "usage": usage,
        }
    response.json.return_value = payload
    return response


_B01_THINKING_ROUTES = [
    (
        "mimo",
        "mimo_chat_completions",
        "mimo-v2.6-flash",
        "https://api.xiaomimimo.com/v1",
    ),
    (
        "mimo",
        "mimo_chat_completions",
        "mimo-v2.6-pro",
        "https://token-plan-cn.xiaomimimo.com/v1",
    ),
    (
        "minimax",
        "anthropic_messages",
        "MiniMax-M3.1-Flash",
        "https://api.minimax.io/anthropic/v1/messages",
    ),
]


@pytest.mark.parametrize("asynchronous", [False, True])
@pytest.mark.parametrize("provider,protocol,model,url", _B01_THINKING_ROUTES)
@pytest.mark.parametrize("external", [False, True])
def test_b01_thinking_enabled_public_search_keeps_final_only(
    monkeypatch, asynchronous, provider, protocol, model, url, external
):
    response = _b01_thinking_response(protocol, model, external=external)
    session = AsyncMock() if asynchronous else Mock()
    session.post.return_value = response
    monkeypatch.setattr(
        "src.providers.llm_client.http_client_manager.get_sync_session", lambda: session
    )
    monkeypatch.setattr(
        "src.providers.llm_client.http_client_manager.get_async_client",
        AsyncMock(return_value=session),
    )
    if external:
        monkeypatch.setattr(
            "src.providers.llm_client.render_external_request",
            lambda prompt, system, **_kwargs: (prompt, system, "external_context_only"),
        )
    client_type = AsyncLLMClient if asynchronous else LLMClient
    client = client_type("synthetic", model, url, provider_name=provider)
    if asynchronous:
        result = asyncio.run(
            client.send_search_request_async(
                "synthetic", thinking_enabled=True, max_output_tokens=8192
            )
        )
    else:
        result = client.send_search_request(
            "synthetic", thinking_enabled=True, max_output_tokens=8192
        )
    sent = session.post.call_args.kwargs["json"]
    assert sent["thinking"] == {"type": "adaptive" if provider == "minimax" else "enabled"}
    assert sent["max_tokens" if provider == "minimax" else "max_completion_tokens"] == 8192
    assert result.content == '{"answers":[]}'
    assert "private" not in str(result.execution_metadata)
    assert result.execution_metadata["usage"]["output_tokens"] == 300
    assert result.execution_metadata["request_generation"]["thinking"] == sent["thinking"]
    assert result.execution_metadata["request_generation"]["max_output_tokens"] == 8192
    if external:
        assert not ({"tools", "tool_choice", "include"} & sent.keys())
    else:
        assert result.search_verified
        assert sent["tools"]


@pytest.mark.parametrize("asynchronous", [False, True])
@pytest.mark.parametrize(
    "kwargs",
    [
        {"thinking_enabled": "true"},
        {"thinking_enabled": 1},
        {"thinking_enabled": {}},
        {"max_output_tokens": 0},
        {"max_output_tokens": -1},
        {"max_output_tokens": True},
        {"max_output_tokens": 1.5},
        {"max_output_tokens": "8192"},
    ],
)
def test_b01_thinking_invalid_controls_reject_before_budget(monkeypatch, asynchronous, kwargs):
    begin = Mock()
    sync_session = Mock()
    async_session = AsyncMock()
    render = Mock(return_value=("synthetic", "system", None))
    monkeypatch.setattr("src.providers.llm_client.begin_quick_scan_send", begin)
    monkeypatch.setattr("src.providers.llm_client.render_external_request", render)
    monkeypatch.setattr(
        "src.providers.llm_client.http_client_manager.get_sync_session", sync_session
    )
    monkeypatch.setattr(
        "src.providers.llm_client.http_client_manager.get_async_client", async_session
    )
    cls = AsyncLLMClient if asynchronous else LLMClient
    client = cls("synthetic", "mimo-v2.6-pro", "https://api.xiaomimimo.com/v1")
    with pytest.raises(ValueError):
        if asynchronous:
            asyncio.run(client.send_search_request_async("synthetic", **kwargs))
        else:
            client.send_search_request("synthetic", **kwargs)
    begin.assert_not_called()
    sync_session.assert_not_called()
    async_session.assert_not_called()
    render.assert_not_called()


@pytest.mark.parametrize("asynchronous", [False, True])
def test_b01_thinking_unsupported_responses_reject_before_budget(monkeypatch, asynchronous):
    begin = Mock()
    sync_session = Mock()
    async_session = AsyncMock()
    monkeypatch.setattr("src.providers.llm_client.begin_quick_scan_send", begin)
    monkeypatch.setattr(
        "src.providers.llm_client.http_client_manager.get_sync_session", sync_session
    )
    monkeypatch.setattr(
        "src.providers.llm_client.http_client_manager.get_async_client", async_session
    )
    cls = AsyncLLMClient if asynchronous else LLMClient
    client = cls("synthetic", "MiniMax-M3.1-Flash", "https://api.minimax.io/v1/responses")
    with pytest.raises(SearchCapabilityUnavailable, match="thinking"):
        if asynchronous:
            asyncio.run(client.send_search_request_async("synthetic", thinking_enabled=True))
        else:
            client.send_search_request("synthetic", thinking_enabled=True)
    begin.assert_not_called()
    sync_session.assert_not_called()
    async_session.assert_not_called()


@pytest.mark.parametrize("provider,protocol,model,url", _B01_THINKING_ROUTES)
@pytest.mark.parametrize(
    "final",
    [
        '<think>private synthetic reasoning</think>{"answers":[]}',
        "<THINK>private synthetic reasoning",
        '{"answers":[]}<thinking>private synthetic reasoning</thinking>',
    ],
)
def test_b01_thinking_polluted_final_strips_reasoning_without_persisting_in_receipt(
    monkeypatch, provider, protocol, model, url, final
):
    session = Mock()
    session.post.return_value = _b01_thinking_response(protocol, model, final=final)
    monkeypatch.setattr(
        "src.providers.llm_client.http_client_manager.get_sync_session", lambda: session
    )
    client = LLMClient("synthetic", model, url, provider_name=provider)
    result = client.send_search_request("synthetic", thinking_enabled=True, max_output_tokens=8192)
    assert "private" not in result.content
    assert "private" not in str(result.execution_metadata)
    assert result.reasoning_content == "private synthetic reasoning"
    if '{"answers":[]}' in final:
        assert result.content == '{"answers":[]}'
    else:
        assert result.content == ""
    assert session.post.call_count == 1


@pytest.mark.parametrize("limit", [1, 32768])
def test_b01_thinking_output_application_boundaries(monkeypatch, limit):
    session = Mock()
    session.post.return_value = _b01_thinking_response("mimo_chat_completions", "mimo-v2.6-pro")
    monkeypatch.setattr(
        "src.providers.llm_client.http_client_manager.get_sync_session", lambda: session
    )
    LLMClient("synthetic", "mimo-v2.6-pro", "https://api.xiaomimimo.com/v1").send_search_request(
        "synthetic", thinking_enabled=True, max_output_tokens=limit
    )
    assert session.post.call_args.kwargs["json"]["max_completion_tokens"] == limit


def test_b01_thinking_deepseek_external_response_keeps_reasoning_high(monkeypatch):
    session = Mock()
    session.post.return_value = _b01_thinking_response("responses", "deepseek-flash", external=True)
    monkeypatch.setattr(
        "src.providers.llm_client.http_client_manager.get_sync_session", lambda: session
    )
    monkeypatch.setattr(
        "src.providers.llm_client.render_external_request",
        lambda prompt, system, **_kwargs: (prompt, system, "external_context_only"),
    )
    result = LLMClient(
        "synthetic", "deepseek-flash", "https://api.deepseek.com/v1/responses"
    ).send_search_request("synthetic", thinking_enabled=True, max_output_tokens=8192)
    sent = session.post.call_args.kwargs["json"]
    assert sent["reasoning"] == {"effort": "high"}
    assert sent["max_output_tokens"] == 8192
    assert result.content == '{"answers":[]}'
    assert "private" not in str(result.execution_metadata)


@pytest.mark.parametrize("asynchronous", [False, True])
@pytest.mark.parametrize("failure", [False, True])
def test_b01_thinking_payload_digest_binds_actual_generation_before_send(
    monkeypatch, asynchronous, failure
):
    import hashlib

    session = AsyncMock() if asynchronous else Mock()
    response = _b01_thinking_response("mimo_chat_completions", "mimo-v2.6-pro")
    if failure:
        response.raise_for_status.side_effect = requests.HTTPError("private synthetic body")
    session.post.return_value = response
    begin = Mock(return_value=None)
    monkeypatch.setattr("src.providers.llm_client.begin_quick_scan_send", begin)
    monkeypatch.setattr(
        "src.providers.llm_client.http_client_manager.get_sync_session", lambda: session
    )
    monkeypatch.setattr(
        "src.providers.llm_client.http_client_manager.get_async_client",
        AsyncMock(return_value=session),
    )
    cls = AsyncLLMClient if asynchronous else LLMClient
    client = cls("synthetic", "mimo-v2.6-pro", "https://api.xiaomimimo.com/v1")

    def invoke():
        if asynchronous:
            return asyncio.run(
                client.send_search_request_async(
                    "synthetic", thinking_enabled=True, max_output_tokens=8192
                )
            )
        return client.send_search_request(
            "synthetic", thinking_enabled=True, max_output_tokens=8192
        )

    if failure:
        with pytest.raises(LLMTransportAttemptError) as error:
            invoke()
        receipt = error.value.attempt_receipt
    else:
        receipt = invoke().execution_metadata
    data = session.post.call_args.kwargs["json"]
    actual_sha = hashlib.sha256(
        json.dumps(
            data,
            ensure_ascii=False,
            sort_keys=True,
            separators=(",", ":"),
            allow_nan=False,
        ).encode("utf-8")
    ).hexdigest()
    assert begin.call_args.kwargs["request_payload_sha256"] == actual_sha
    assert receipt["request_payload_sha256"] == actual_sha
    assert receipt["request_generation"]["max_output_tokens"] == 8192
    assert "private" not in str(receipt)


@pytest.mark.parametrize("provider,protocol,model,url", _B01_THINKING_ROUTES)
def test_b01_thinking_explicit_off_is_not_ignored(monkeypatch, provider, protocol, model, url):
    session = Mock()
    session.post.return_value = _b01_thinking_response(protocol, model)
    monkeypatch.setattr(
        "src.providers.llm_client.http_client_manager.get_sync_session", lambda: session
    )
    result = LLMClient("synthetic", model, url).send_search_request(
        "synthetic", thinking_enabled=False
    )
    assert session.post.call_args.kwargs["json"]["thinking"] == {"type": "disabled"}
    assert result.execution_metadata["request_generation"]["thinking"] == {"type": "disabled"}


def test_b01_thinking_default_does_not_change_legacy_request_or_receipt(monkeypatch):
    session = Mock()
    session.post.return_value = _b01_thinking_response("mimo_chat_completions", "mimo-v2.6-pro")
    begin = Mock(return_value=None)
    monkeypatch.setattr("src.providers.llm_client.begin_quick_scan_send", begin)
    monkeypatch.setattr(
        "src.providers.llm_client.http_client_manager.get_sync_session", lambda: session
    )
    result = LLMClient(
        "synthetic", "mimo-v2.6-pro", "https://api.xiaomimimo.com/v1"
    ).send_search_request("synthetic")
    assert "request_payload_sha256" not in begin.call_args.kwargs
    assert "request_payload_sha256" not in result.execution_metadata
    assert "request_generation" not in result.execution_metadata
    assert session.post.call_args.kwargs["json"]["thinking"] == {"type": "disabled"}


@pytest.mark.parametrize("asynchronous", [False, True])
@pytest.mark.parametrize("failure", [False, True])
def test_vendor_profile_default_call_captures_final_body_without_optional_controls(
    monkeypatch, asynchronous, failure
):
    """Protocol-unit input only; the real frozen-work selection is tested E2E."""
    import asyncio
    import hashlib
    import json

    session = AsyncMock() if asynchronous else Mock()
    response = _b01_thinking_response("mimo_chat_completions", "mimo-v2.6-pro")
    if failure:
        response.raise_for_status.side_effect = requests.HTTPError("synthetic only")
    session.post.return_value = response
    begin = Mock(return_value=None)
    monkeypatch.setattr("src.providers.llm_client.begin_quick_scan_send", begin)
    monkeypatch.setattr(
        "src.providers.llm_client.quick_scan_request_identity_required", lambda _ctx=None: True
    )
    monkeypatch.setattr(
        "src.providers.llm_client.http_client_manager.get_sync_session", lambda: session
    )
    monkeypatch.setattr(
        "src.providers.llm_client.http_client_manager.get_async_client",
        AsyncMock(return_value=session),
    )
    client = (AsyncLLMClient if asynchronous else LLMClient)(
        "synthetic", "mimo-v2.6-pro", "https://api.xiaomimimo.com/v1"
    )

    def invoke():
        return (
            asyncio.run(client.send_search_request_async("synthetic"))
            if asynchronous
            else client.send_search_request("synthetic")
        )

    if failure:
        with pytest.raises(LLMTransportAttemptError) as error:
            invoke()
        receipt = error.value.attempt_receipt
    else:
        receipt = invoke().execution_metadata
    posted = session.post.call_args.kwargs["json"]
    digest = hashlib.sha256(
        json.dumps(
            posted,
            ensure_ascii=False,
            sort_keys=True,
            separators=(",", ":"),
            allow_nan=False,
        ).encode()
    ).hexdigest()
    assert (
        receipt["request_payload_sha256"]
        == begin.call_args.kwargs["request_payload_sha256"]
        == digest
    )
    assert "request_generation" not in receipt
    assert posted["thinking"] == {"type": "disabled"}  # Default semantics unchanged.


@pytest.mark.parametrize("information_as_of", ["2025-12-31", None])
@pytest.mark.parametrize(
    "publication_time", ["2026-10-20T08:32:25.0000000", "2026-10-26T00:00:00Z"]
)
def test_mimo_native_publish_time_preserves_financial_information_date(
    information_as_of, publication_time
):
    """Provider publication time must survive without rewriting the answer's fact period."""
    from src.providers.llm_client import _parse_mimo_search_response
    from src.providers.llm_response_parser import LLMResponseParser

    answer = {
        "entity_id": "ENT_FIXTURE",
        "company_name": "Issuer fixture",
        "question_id": "IQS_05",
        "status": "scored" if information_as_of else "insufficient_evidence",
        "score": 7 if information_as_of else None,
        "information_as_of": information_as_of,
        "description": "Only the original answer can state its information period.",
    }
    content = json.dumps(answer)
    response = Mock(status_code=200)
    response.headers = {"x-request-id": "publish-time-fixture"}
    response.json.return_value = {
        "id": "publish-time-response",
        "model": "mimo-v2.6-pro",
        "choices": [
            {
                "finish_reason": "stop",
                "message": {
                    "content": content,
                    "annotations": [
                        {
                            "type": "url_citation",
                            "url": "https://example.com/issuer-source",
                            "title": "Issuer source",
                            "publish_time": publication_time,
                        }
                    ],
                },
            }
        ],
        "usage": {
            "prompt_tokens": 100,
            "completion_tokens": 30,
            "web_search_usage": {"tool_usage": 2, "page_usage": 3},
        },
    }

    result = _parse_mimo_search_response(response, requested_model="mimo-v2.6-pro")

    assert result.search_verified
    assert result.execution_metadata["web_search_calls"][0]["sources"] == [
        {
            "url": "https://example.com/issuer-source",
            "title": "Issuer source",
            "published_date": publication_time,
        }
    ]
    assert result.execution_metadata["usage"]["search_tool_calls"] == 2
    assert "information_as_of" not in result.execution_metadata
    assert result.content == content
    parsed = LLMResponseParser().parse_structured_response(
        result.content,
        expected_question_id="IQS_05",
        expected_entity_id="ENT_FIXTURE",
        expected_company_name="Issuer fixture",
        strict_json_only=True,
    )
    assert parsed is not None
    assert parsed.information_as_of == information_as_of


@pytest.mark.parametrize("invalid_time", [None, True, 20261020, [], {}, "  "])
def test_mimo_publish_time_nontext_values_remain_unknown(invalid_time):
    """Malformed metadata values cannot become a date or financial fact period."""
    from src.providers.llm_client import _extract_sources

    assert _extract_sources(
        [
            {
                "url": "https://example.com/issuer-source",
                "publish_time": invalid_time,
            }
        ]
    ) == [{"url": "https://example.com/issuer-source", "title": None, "published_date": None}]


def test_mimo_publish_time_alias_does_not_override_existing_publication_date():
    from src.providers.llm_client import _extract_sources

    assert (
        _extract_sources(
            [
                {
                    "url": "https://example.com/issuer-source",
                    "published_date": "2026-09-01",
                    "publish_time": "2026-10-20T00:00:00Z",
                }
            ]
        )[0]["published_date"]
        == "2026-09-01"
    )


@pytest.mark.parametrize("json_mode", [True, False])
def test_mimo_explicit_json_mode_binds_actual_request_without_changing_default(
    monkeypatch, json_mode
):
    import hashlib
    from unittest.mock import patch

    session = Mock()
    monkeypatch.setattr(
        "src.providers.llm_client.http_client_manager.get_sync_session", lambda: session
    )
    session.post.return_value = _b01_thinking_response("mimo_chat_completions", "mimo-v2.6-pro")
    with patch("src.providers.llm_client.begin_quick_scan_send", return_value=None) as begin:
        result = LLMClient(
            "synthetic", "mimo-v2.6-pro", "https://api.xiaomimimo.com/v1"
        ).send_search_request(
            "Return JSON only", thinking_enabled=True, max_output_tokens=32768, json_mode=json_mode
        )
    posted = session.post.call_args.kwargs["json"]
    assert posted["thinking"] == {"type": "enabled"}
    assert posted["max_completion_tokens"] == 32768
    if json_mode:
        assert posted["response_format"] == {"type": "json_object"}
        assert (
            result.execution_metadata["request_generation"]["response_format"]
            == posted["response_format"]
        )
    else:
        assert "response_format" not in posted
        assert "response_format" not in result.execution_metadata["request_generation"]
    digest = hashlib.sha256(
        json.dumps(
            posted, ensure_ascii=False, sort_keys=True, separators=(",", ":"), allow_nan=False
        ).encode()
    ).hexdigest()
    assert (
        begin.call_args.kwargs["request_payload_sha256"]
        == result.execution_metadata["request_payload_sha256"]
        == digest
    )


@pytest.mark.parametrize("invalid", [None, 1, "true", {}, []])
def test_json_mode_requires_explicit_boolean_before_http(monkeypatch, invalid):
    session = Mock()
    monkeypatch.setattr(
        "src.providers.llm_client.http_client_manager.get_sync_session", lambda: session
    )
    with pytest.raises(ValueError, match="json_mode"):
        LLMClient(
            "synthetic", "mimo-v2.6-pro", "https://api.xiaomimimo.com/v1"
        ).send_search_request("JSON", json_mode=invalid)
    session.post.assert_not_called()


def test_json_mode_rejects_unverified_provider_combination_before_http(monkeypatch):
    session = Mock()
    monkeypatch.setattr(
        "src.providers.llm_client.http_client_manager.get_sync_session", lambda: session
    )
    with pytest.raises(SearchCapabilityUnavailable, match="JSON mode"):
        LLMClient(
            "synthetic", "gpt-4.1", "https://api.openai.com/v1/responses"
        ).send_search_request("JSON", json_mode=True)
    session.post.assert_not_called()


@pytest.mark.asyncio
async def test_async_mimo_json_mode_keeps_final_only_and_real_payload_hash(monkeypatch):
    import hashlib

    response = _b01_thinking_response("mimo_chat_completions", "mimo-v2.6-pro")
    session = AsyncMock()
    session.post.return_value = response
    monkeypatch.setattr(
        "src.providers.llm_client.http_client_manager.get_async_client",
        AsyncMock(return_value=session),
    )
    result = await AsyncLLMClient(
        "synthetic", "mimo-v2.6-pro", "https://api.xiaomimimo.com/v1"
    ).send_search_request_async(
        "JSON only", thinking_enabled=True, max_output_tokens=32768, json_mode=True
    )
    posted = session.post.call_args.kwargs["json"]
    assert posted["response_format"] == {"type": "json_object"}
    assert posted["thinking"] == {"type": "enabled"}
    assert "private" not in result.content
    digest = hashlib.sha256(
        json.dumps(
            posted, ensure_ascii=False, sort_keys=True, separators=(",", ":"), allow_nan=False
        ).encode()
    ).hexdigest()
    assert result.execution_metadata["request_payload_sha256"] == digest


@pytest.mark.parametrize(
    "model,url,expected",
    [
        ("mimo-v2.6-pro", "https://api.xiaomimimo.com/v1", True),
        ("mimo-v2.6-flash", "https://token-plan-cn.xiaomimimo.com/v1", True),
        ("mimo-v2.7-pro", "https://api.xiaomimimo.com/v1", True),
        ("MiniMax-M3.1-Flash", "https://api.minimaxi.com/v1/chat/completions", True),
        ("glm-5.3-flash", "https://api.z.ai/api/coding/paas/v4/chat/completions", True),
        ("gpt-4.1", "https://api.openai.com/v1/responses", False),
        ("mimo-v2.6-pro", "https://example.com/v1", False),
    ],
)
def test_search_json_mode_capability_uses_original_route_not_label(model, url, expected):
    assert LLMClient("synthetic", model, url).supports_search_json_mode is expected


@pytest.mark.parametrize("finish", ["stop", "length"])
def test_research_final_native_search_keeps_source_and_public_output_digest(monkeypatch, finish):
    from src.utils.quick_scan_research_output import visible_output_sha256

    wire = Mock()
    response = _b01_thinking_response(
        "mimo_chat_completions", "mimo-v2.6-pro", final='{"answers":[]}'
    )
    response.json.return_value["choices"][0]["finish_reason"] = finish
    wire.post.return_value = response
    monkeypatch.setattr(
        "src.providers.llm_client.http_client_manager.get_sync_session", lambda: wire
    )
    monkeypatch.setattr("src.providers.llm_client.begin_quick_scan_send", lambda *a, **k: None)
    native = LLMClient(
        "SYNTHETIC", "mimo-v2.6-pro", "https://api.xiaomimimo.com/v1", provider_name="mimo"
    )
    if finish != "stop":
        with pytest.raises(LLMTransportAttemptError):
            native.send_search_request("exact original questions", research_final_json=True)
        return
    result = native.send_search_request("exact original questions", research_final_json=True)
    visible = dict(content=result.content, tool_calls=[], finish_reason="stop")
    assert result.execution_metadata["research_visible_output_sha256"] == visible_output_sha256(
        visible
    )
    assert result.search_verified and result.source_urls == ("https://example.org/source",)
    assert "private synthetic reasoning" not in json.dumps(result.execution_metadata)


def test_research_native_final_never_persists_credential_echo(monkeypatch):
    key = "SYNTHETIC-CREDENTIAL-CANARY"
    response = _b01_thinking_response(
        "mimo_chat_completions", "mimo-v2.6-pro", final=json.dumps({"answer": key})
    )
    wire = Mock()
    wire.post.return_value = response
    permit = Mock()
    permit.model_resolution = None
    monkeypatch.setattr(
        "src.providers.llm_client.http_client_manager.get_sync_session", lambda: wire
    )
    monkeypatch.setattr("src.providers.llm_client.begin_quick_scan_send", lambda *a, **k: permit)
    with pytest.raises(LLMTransportAttemptError):
        LLMClient(
            key, "mimo-v2.6-pro", "https://api.xiaomimimo.com/v1", provider_name="mimo"
        ).send_search_request("original", research_final_json=True)
    permit.record_response.assert_not_called()
    permit.record_failure.assert_called_once()
    assert key not in json.dumps(permit.record_failure.call_args.args[0])


@pytest.mark.parametrize(
    ("payload", "expected"),
    [
        # MiniMax Token Plan rolling-window exhaustion (actual live 429 shape)
        (
            {
                "type": "error",
                "error": {
                    "type": "rate_limit_error",
                    "message": "已达到 Token Plan 用量上限：请升级 Token Plan 套餐或购买积分补充用量。 (2056)",
                    "http_code": "429",
                },
            },
            "quota_exceeded",
        ),
        # MiniMax base_resp quota & rate-limit codes
        ({"base_resp": {"status_code": 2056, "status_msg": "usage limit exceeded"}}, "quota_exceeded"),
        ({"base_resp": {"status_code": 1008, "status_msg": "insufficient balance"}}, "quota_exceeded"),
        ({"base_resp": {"status_code": 1002, "status_msg": "rate limit"}}, "rate_limit_exceeded"),
        # MiniMax / Anthropic plain rate_limit_error (not quota exhaustion)
        (
            {"error": {"type": "rate_limit_error", "message": "too many requests per minute"}},
            "rate_limit_exceeded",
        ),
        # Z.AI GLM Coding Plan quota & concurrency codes (string and int)
        ({"error": {"code": "1113", "message": "余额不足或无可用资源包"}}, "quota_exceeded"),
        ({"error": {"code": 1308, "message": "usage limit reached"}}, "quota_exceeded"),
        ({"error": {"code": "1302", "message": "并发数过高"}}, "rate_limit_exceeded"),
        ({"error": {"code": 1305, "message": "请求频率过高"}}, "rate_limit_exceeded"),
        # Canonical OpenAI / MiMo / DeepSeek codes preserved verbatim
        ({"error": {"code": "insufficient_quota"}}, "insufficient_quota"),
        ({"error": {"code": "rate_limit_exceeded"}}, "rate_limit_exceeded"),
        ({"error": {"code": "too_many_requests"}}, "rate_limit_exceeded"),
        # Unrecognized or empty 429 stays None (fails closed; no blind retry)
        ({}, None),
        ({"error": {"code": "unrelated_error", "message": "something else"}}, None),
    ],
)
def test_response_provider_error_code_normalizes_vendor_quota_and_rate_limits(payload, expected):
    from src.providers.llm_client import _response_provider_error_code

    response = Mock()
    response.json.return_value = payload
    assert _response_provider_error_code(response) == expected
