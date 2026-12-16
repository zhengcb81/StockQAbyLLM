"""Pure search-generation controls and search-endpoint resolution contracts.

This module uses standard library code only with zero runtime imports from
storage, provider, utils, runner, sqlite3, or HTTP packages.
"""

from __future__ import annotations

from typing import Any, Dict, Optional, Tuple
from urllib.parse import urlsplit, urlunsplit

# This is an application-side bound for an explicit experimental request, not
# a claimed provider maximum. Callers must reserve the corresponding budget.
SEARCH_MAX_OUTPUT_TOKENS = 1_000_000

_CANONICAL_PROVIDER_NAMES = frozenset(
    {"openai", "minimax", "deepseek", "mimo", "anthropic", "glm", "kimi", "doubao"}
)
EXECUTION_PROVIDERS = frozenset({"openai", "minimax", "mimo", "deepseek", "glm"})
REASONING_EFFORT_VALUES = frozenset({"none", "minimal", "low", "medium", "high"})
_SUPPORTED_PROTOCOLS = frozenset(
    {"responses", "anthropic_messages", "mimo_chat_completions", "chat_completions"}
)


class SearchCapabilityUnavailable(RuntimeError):
    """Raised before transport when the configured endpoint cannot execute web search."""


def normalize_thinking_control(value: Any) -> Optional[bool]:
    """Normalize provider/route thinking setting ('enabled'|'disabled'|bool|None)."""
    if value is None:
        return None
    if type(value) is bool:
        return value
    if isinstance(value, str):
        lowered = value.strip().lower()
        if lowered == "enabled":
            return True
        if lowered == "disabled":
            return False
    if isinstance(value, dict) and set(value) == {"type"} and isinstance(value.get("type"), str):
        lowered = value["type"].strip().lower()
        if lowered == "enabled":
            return True
        if lowered == "disabled":
            return False
    raise ValueError("thinking must be 'enabled', 'disabled', a boolean, or None")


def normalize_reasoning_effort(value: Any) -> Optional[str]:
    """Normalize optional reasoning_effort setting."""
    if value is None:
        return None
    if type(value) is str and value in REASONING_EFFORT_VALUES:
        return value
    raise ValueError("reasoning_effort must be one of none, minimal, low, medium, high, or None")


def validate_search_generation_controls(
    thinking_enabled: Optional[bool],
    max_output_tokens: Optional[int],
    reasoning_effort: Optional[str] = None,
) -> None:
    if thinking_enabled is not None and type(thinking_enabled) is not bool:
        raise ValueError("thinking_enabled must be a boolean or None")
    if max_output_tokens is not None and (
        type(max_output_tokens) is not int or max_output_tokens < 1
    ):
        raise ValueError("max_output_tokens must be a positive integer or None")
    if reasoning_effort is not None and (
        type(reasoning_effort) is not str or reasoning_effort not in REASONING_EFFORT_VALUES
    ):
        raise ValueError(
            "reasoning_effort must be one of none, minimal, low, medium, high, or None"
        )
    if thinking_enabled is not None and reasoning_effort is not None:
        raise ValueError("thinking_enabled and reasoning_effort are mutually exclusive")


def normalize_capabilities(value: Any) -> Dict[str, Any]:
    if isinstance(value, dict):
        return {str(k): bool(v) for k, v in value.items()}
    if isinstance(value, (list, tuple, set, frozenset)):
        return {str(item).strip(): True for item in value if isinstance(item, str) and item.strip()}
    return {}


def _infer_gateway_protocol(path: str, configured_provider: Optional[str]) -> str:
    lower = path.lower()
    if lower.endswith("/responses") or lower == "/responses":
        return "responses"
    if lower.endswith("/messages") or lower == "/messages":
        return "anthropic_messages"
    if (configured_provider or "").casefold() == "mimo":
        return "mimo_chat_completions"
    return "chat_completions"


def resolve_search_endpoint(
    base_url: str,
    model: str,
    configured_provider: Optional[str] = None,
    *,
    external_context_only: bool = False,
    protocol: Optional[str] = None,
    capabilities: Any = None,
) -> Tuple[str, str, str]:
    """Resolve search/answer endpoint from known hosts or declared llm_apis.json protocol/capabilities."""
    if not isinstance(model, str) or not model.strip():
        raise SearchCapabilityUnavailable("web_search requires a non-empty model name")
    try:
        parsed = urlsplit(base_url)
        port = parsed.port
    except (TypeError, ValueError) as exc:
        raise SearchCapabilityUnavailable("web_search requires a valid API URL") from exc
    declared_protocol = protocol.strip() if isinstance(protocol, str) and protocol.strip() else None
    declared_caps = normalize_capabilities(capabilities)
    has_declared_config = bool(declared_protocol or declared_caps)
    if (
        parsed.scheme != "https"
        or not parsed.hostname
        or (not has_declared_config and port not in (None, 443))
        or parsed.username is not None
        or parsed.password is not None
        or parsed.query
        or parsed.fragment
    ):
        raise SearchCapabilityUnavailable("web_search requires an HTTPS API URL")

    if declared_protocol is not None and declared_protocol not in _SUPPORTED_PROTOCOLS:
        raise SearchCapabilityUnavailable(f"unsupported declared protocol: {declared_protocol}")

    if has_declared_config:
        resolved_protocol = declared_protocol or _infer_gateway_protocol(
            parsed.path, configured_provider
        )
        if not external_context_only and declared_caps and declared_caps.get("web_search") is False:
            raise SearchCapabilityUnavailable("web_search is disabled by provider capabilities")
        path = parsed.path or "/"
        if resolved_protocol == "mimo_chat_completions" and path == "/v1":
            path = "/v1/chat/completions"
        elif resolved_protocol == "responses" and path == "/v1/chat/completions":
            path = "/v1/responses"
        endpoint = urlunsplit((parsed.scheme, parsed.netloc, path, "", ""))
        provider = (
            configured_provider.strip()
            if isinstance(configured_provider, str) and configured_provider.strip()
            else parsed.hostname
        )
        return endpoint, provider, resolved_protocol

    if parsed.hostname == "api.openai.com":
        if parsed.path not in {"/v1/chat/completions", "/v1/responses"}:
            raise SearchCapabilityUnavailable(
                "configured OpenAI URL has no supported Responses API path"
            )
        endpoint, provider, resolved_protocol = (
            urlunsplit((parsed.scheme, parsed.netloc, "/v1/responses", "", "")),
            "openai",
            "responses",
        )
    elif parsed.hostname in {"api.minimaxi.com", "api.minimax.io"}:
        if parsed.path == "/v1/responses":
            resolved_protocol = "responses"
        elif parsed.path == "/anthropic/v1/messages":
            resolved_protocol = "anthropic_messages"
        elif parsed.path == "/v1/chat/completions" and external_context_only:
            resolved_protocol = "chat_completions"
        else:
            raise SearchCapabilityUnavailable("MiniMax web_search URL path is not supported")
        endpoint, provider = (
            urlunsplit((parsed.scheme, parsed.netloc, parsed.path, "", "")),
            "minimax",
        )
    elif parsed.hostname == "api.z.ai" and external_context_only:
        if parsed.path in {
            "/api/coding/paas/v4/chat/completions",
            "/api/paas/v4/chat/completions",
        }:
            resolved_protocol = "chat_completions"
        else:
            raise SearchCapabilityUnavailable("GLM API URL path is not supported")
        endpoint, provider = (
            urlunsplit((parsed.scheme, parsed.netloc, parsed.path, "", "")),
            "glm",
        )
    elif parsed.hostname in {"api.xiaomimimo.com", "token-plan-cn.xiaomimimo.com"}:
        if parsed.path not in {"/v1", "/v1/chat/completions"}:
            raise SearchCapabilityUnavailable("MiMo web_search URL path is not supported")
        endpoint, provider, resolved_protocol = (
            urlunsplit((parsed.scheme, parsed.netloc, "/v1/chat/completions", "", "")),
            "mimo",
            "mimo_chat_completions",
        )
    elif parsed.hostname == "api.deepseek.com" and external_context_only:
        if parsed.path in {"/responses", "/v1/responses"}:
            resolved_protocol = "responses"
        elif parsed.path in {"/chat/completions", "/v1/chat/completions"}:
            resolved_protocol = "chat_completions"
        else:
            raise SearchCapabilityUnavailable(
                "DeepSeek external answer requires a supported Responses or Chat path"
            )
        endpoint, provider = (
            urlunsplit((parsed.scheme, parsed.netloc, parsed.path, "", "")),
            "deepseek",
        )
    else:
        raise SearchCapabilityUnavailable("web_search is unavailable on this endpoint")

    canonical_name = (
        configured_provider.casefold() if isinstance(configured_provider, str) else None
    )
    if canonical_name in _CANONICAL_PROVIDER_NAMES and canonical_name != provider:
        raise SearchCapabilityUnavailable("configured provider does not match the search API host")
    return endpoint, provider, resolved_protocol


__all__ = [
    "EXECUTION_PROVIDERS",
    "REASONING_EFFORT_VALUES",
    "SEARCH_MAX_OUTPUT_TOKENS",
    "SearchCapabilityUnavailable",
    "normalize_capabilities",
    "normalize_reasoning_effort",
    "normalize_thinking_control",
    "resolve_search_endpoint",
    "validate_search_generation_controls",
]
