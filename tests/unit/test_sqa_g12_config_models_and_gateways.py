"""SQA-G12 regressions: config-driven protocol/capabilities for newer models and custom HTTPS gateways."""

from __future__ import annotations

import json
from unittest.mock import Mock, patch

import pytest

from src.providers.llm_client import (
    AsyncLLMClient,
    LLMClient,
    SearchCapabilityUnavailable,
    resolve_search_endpoint,
)
from src.providers.llm_provider import LLMProvider
from src.providers.llm_research_client import (
    ResearchChatSession,
    research_channel_capabilities,
)


def _mock_mimo_response(model: str, url: str = "https://example.com/filing") -> Mock:
    response = Mock()
    response.status_code = 200
    response.headers = {"x-request-id": "req_g12_01"}
    body = {
        "id": "chatcmpl_g12_01",
        "model": model,
        "choices": [
            {
                "finish_reason": "stop",
                "message": {
                    "role": "assistant",
                    "content": '{"score":8,"description":"Verified newer model answer"}',
                    "annotations": [{"type": "url_citation", "url": url}],
                },
            }
        ],
    }
    response.text = json.dumps(body)
    response.content = response.text.encode("utf-8")
    response.json.return_value = body
    return response


@patch("src.providers.llm_client.http_client_manager")
def test_mimo_v27_pro_works_without_hardcoded_model_allowlist(mock_manager, tmp_path):
    """SQA-G12 regression: newer model mimo-v2.7-pro is accepted without code changes."""
    cfg_path = tmp_path / "llm_apis.json"
    cfg_path.write_text(
        json.dumps(
            {
                "default_provider": "mimo",
                "providers": {
                    "mimo": {
                        "enabled": True,
                        "api_key": "synthetic-mimo-key",
                        "model": "mimo-v2.7-pro",
                        "base_url": "https://api.xiaomimimo.com/v1/chat/completions",
                    }
                },
            }
        ),
        encoding="utf-8",
    )
    provider = LLMProvider(provider_name="mimo", config_file=str(cfg_path), require_search=True)
    assert provider.client.supports_web_search is True
    assert provider.client.supports_search_json_mode is True

    session = Mock()
    session.post.return_value = _mock_mimo_response("mimo-v2.7-pro")
    mock_manager.get_sync_session.return_value = session

    result = provider.client.send_search_request("Analyze Company X")
    assert result.actual_model == "mimo-v2.7-pro"
    assert result.execution_metadata["search_status"] == "executed"

    # ResearchChatSession also accepts mimo-v2.7-pro without hardcoded v2.6 allowlist.
    caps = research_channel_capabilities(provider.client)
    assert caps["native_final_json"] is True
    assert caps["external_final_json"] is True
    assert caps["tools"] is True
    ResearchChatSession(
        provider.client,
        system_prefix="rules",
        tools=[],
        response_channel="final_json",
        native_search=True,
    )


@patch("src.providers.llm_client.http_client_manager")
def test_custom_https_gateway_declared_in_llm_apis_json_succeeds(mock_manager, tmp_path):
    """SQA-G12 regression: custom HTTPS gateway with protocol & capabilities in llm_apis.json works."""
    cfg_path = tmp_path / "llm_apis.json"
    cfg_path.write_text(
        json.dumps(
            {
                "default_provider": "corp_gateway",
                "providers": {
                    "corp_gateway": {
                        "enabled": True,
                        "api_key": "synthetic-gw-key",
                        "model": "mimo-v2.7-pro",
                        "base_url": "https://gateway.corp.example:8443/v1/chat/completions",
                        "protocol": "mimo_chat_completions",
                        "capabilities": {
                            "web_search": True,
                            "json_mode": True,
                            "thinking": True,
                            "tools": True,
                            "native_final_json": True,
                        },
                    }
                },
            }
        ),
        encoding="utf-8",
    )
    provider = LLMProvider(
        provider_name="corp_gateway", config_file=str(cfg_path), require_search=True
    )
    assert provider.client.supports_web_search is True
    assert provider.client.supports_search_json_mode is True
    endpoint, resolved_provider, resolved_protocol = resolve_search_endpoint(
        provider.client.base_url,
        provider.client.model,
        provider.client.provider_name,
        protocol=provider.client.protocol,
        capabilities=provider.client.capabilities,
    )
    assert endpoint == "https://gateway.corp.example:8443/v1/chat/completions"
    assert resolved_provider == "corp_gateway"
    assert resolved_protocol == "mimo_chat_completions"

    session = Mock()
    session.post.return_value = _mock_mimo_response("mimo-v2.7-pro")
    mock_manager.get_sync_session.return_value = session

    res = provider.client.send_search_request("Analyze Company Y", json_mode=True)
    assert res.actual_model == "mimo-v2.7-pro"
    assert res.execution_metadata["provider"] == "corp_gateway"
    assert res.execution_metadata["search_status"] == "executed"
    assert provider._evidenced_search_provider(res.execution_metadata) == "corp_gateway"

    # Async client also honors declared protocol and capabilities.
    async_client = AsyncLLMClient(
        "synthetic-gw-key",
        "mimo-v2.7-pro",
        "https://gateway.corp.example:8443/v1/chat/completions",
        provider_name="corp_gateway",
        protocol="mimo_chat_completions",
        capabilities=["web_search", "json_mode"],
    )
    assert async_client.supports_web_search is True

    # ResearchChatSession accepts the custom HTTPS gateway too.
    caps = research_channel_capabilities(provider.client)
    assert caps["tools"] is True
    assert caps["native_final_json"] is True


@pytest.mark.parametrize(
    "bad_url",
    [
        "http://gateway.corp.example/v1/chat/completions",
        "https://user:pass@gateway.corp.example/v1/chat/completions",
        "https://gateway.corp.example/v1/chat/completions?api_key=leak",
    ],
)
def test_insecure_gateway_urls_remain_rejected(bad_url):
    client = LLMClient(
        "synthetic-key",
        "mimo-v2.7-pro",
        bad_url,
        provider_name="corp_gateway",
        protocol="mimo_chat_completions",
        capabilities={"web_search": True},
    )
    assert client.supports_web_search is False
    with pytest.raises(SearchCapabilityUnavailable):
        client.send_search_request("Should never send")
