"""Metered thinking/tool conversation for research adapters.

No orchestration, search implementation, queue or cost ledger lives here.
Only provider-produced assistant messages enter private in-memory history.
Hidden reasoning must be returned to these providers during tool rounds, but
is deliberately absent from all public results and durable receipts.
"""

from __future__ import annotations

import copy
import hashlib
import json
import threading
import time
import uuid
from typing import Any, Optional
from urllib.parse import urlsplit

from jsonschema import Draft202012Validator, ValidationError

from src.interfaces.dispatch_context import DispatchContext
from src.interfaces.json_fields import loads_strict_json
from src.interfaces.model_resolution import model_resolution_sha256
from src.interfaces.research_visible_output import (
    normalize_visible_output,
    visible_output_sha256,
)
from src.providers.llm_client import (
    SEARCH_MAX_OUTPUT_TOKENS,
    LLMTransportAttemptError,
    canonical_http_json,
    failed_attempt_receipt,
    response_request_id,
    response_status_code,
    utc_now,
    validate_search_generation_controls,
)
from src.utils.http_client import http_client_manager
from src.utils.quick_scan_work_transport import (
    QuickScanWorkPersistenceError,
    QuickScanWorkUncertainError,
    assert_controlled_generation_payload,
    attach_external_use_proof,
    begin_quick_scan_send,
    external_answer_search_mode,
    render_external_request,
    require_budgeted_research_send,
)


def _encode(value):
    return json.dumps(
        value,
        ensure_ascii=False,
        sort_keys=True,
        separators=(",", ":"),
        allow_nan=False,
    )


def _sha(value):
    return hashlib.sha256(_encode(value).encode()).hexdigest()


def _count(value):
    return value if type(value) is int and value >= 0 else None


_RESPONSE_VALIDATION_CODES = frozenset(
    {
        "research_actual_model_mismatch",
        "research_choices_invalid",
        "research_role_invalid",
        "research_incomplete_output",
        "research_final_content_invalid",
        "research_tool_calls_invalid",
        "research_tool_identity_invalid",
        "research_reasoning_protocol_invalid",
        "research_tool_arguments_object_required",
    }
)
_SCHEMA_VALIDATORS = frozenset(
    {
        "type",
        "required",
        "additionalProperties",
        "enum",
        "const",
        "minItems",
        "maxItems",
        "minLength",
        "maxLength",
        "minimum",
        "maximum",
        "exclusiveMinimum",
        "exclusiveMaximum",
        "multipleOf",
        "pattern",
        "format",
        "anyOf",
        "oneOf",
        "allOf",
        "not",
        "uniqueItems",
        "contains",
        "minContains",
        "maxContains",
        "minProperties",
        "maxProperties",
        "dependentRequired",
        "dependentSchemas",
        "propertyNames",
        "unevaluatedProperties",
    }
)


def _declared_schema_fields(value):
    fields: set[str] = set()
    if isinstance(value, dict):
        properties = value.get("properties")
        if isinstance(properties, dict):
            fields.update(
                key
                for key in properties
                if isinstance(key, str) and key.isidentifier() and len(key) <= 80
            )
        for nested in value.values():
            fields.update(_declared_schema_fields(nested))
    elif isinstance(value, list):
        for nested in value:
            fields.update(_declared_schema_fields(nested))
    return fields


def _response_validation_diagnostic(error, fields):
    """Stable code/schema path only; never format jsonschema's raw instance."""
    if isinstance(error, ValidationError):
        path = [
            (
                str(part)
                if type(part) is int and 0 <= part < 100000
                else part if isinstance(part, str) and part in fields else "unknown_field"
            )
            for part in list(error.absolute_path)[:24]
        ]
        return {
            "code": "research_tool_arguments_schema_invalid",
            "validator": error.validator if error.validator in _SCHEMA_VALIDATORS else "schema",
            "field_path": "/".join(path),
        }
    if isinstance(error, json.JSONDecodeError):
        return {"code": "research_tool_arguments_json_invalid"}
    code = error.args[0] if len(error.args) == 1 and isinstance(error.args[0], str) else None
    return {
        "code": (
            code if code in _RESPONSE_VALIDATION_CODES else "research_response_validation_failed"
        )
    }


class ResearchResponseValidationError(LLMTransportAttemptError):
    """A received/charged response failed protocol or strict schema validation."""

    def __init__(self, failure_type, receipt, diagnostic):
        super().__init__(failure_type, receipt)
        self.validation_diagnostic = diagnostic


def _usage(payload):
    """Missing counters stay unknown; reasoning is already inside completion."""
    raw = payload.get("usage") if isinstance(payload, dict) else None
    raw = raw if isinstance(raw, dict) else {}
    prompt = _count(raw.get("prompt_tokens"))
    output = _count(raw.get("completion_tokens"))
    details = raw.get("prompt_tokens_details")
    details = details if isinstance(details, dict) else {}
    cache = _count(raw.get("prompt_cache_hit_tokens", details.get("cached_tokens")))
    detail_cache = _count(details.get("cached_tokens"))
    reasoning_details = raw.get("completion_tokens_details")
    reasoning_details = reasoning_details if isinstance(reasoning_details, dict) else {}
    reasoning = _count(reasoning_details.get("reasoning_tokens"))
    observation = {
        "prompt_tokens": prompt,
        "cached_input_tokens": cache,
        "output_tokens_including_reasoning": output,
        "reasoning_output_tokens": reasoning,
    }
    coherent = all(v is not None for v in (prompt, output, cache, reasoning))
    coherent = coherent and cache <= prompt and reasoning <= output
    if "cached_tokens" in details and detail_cache != cache:
        coherent = False
    if "prompt_cache_miss_tokens" in raw and (
        prompt is None or cache is None or _count(raw["prompt_cache_miss_tokens"]) != prompt - cache
    ):
        coherent = False
    if "total_tokens" in raw and (
        prompt is None or output is None or _count(raw["total_tokens"]) != prompt + output
    ):
        coherent = False
    usage = None
    if coherent:
        usage = {
            "schema": "quick-scan-usage-v1",
            "input_tokens": prompt - cache,
            "cached_input_tokens": cache,
            "cache_creation_input_tokens": 0,
            "output_tokens": output,
            "reasoning_output_tokens": reasoning,
            "search_tool_calls": 0,
        }  # These requests declare function tools only.
    return observation, usage


_RESEARCH_TOOLS_MAX_OUTPUT_TOKENS = SEARCH_MAX_OUTPUT_TOKENS
_DEFAULT_RESEARCH_CHAT_HOSTS = frozenset(
    {
        ("deepseek", "api.deepseek.com"),
        ("mimo", "api.xiaomimimo.com"),
        ("mimo", "token-plan-cn.xiaomimimo.com"),
        ("minimax", "api.minimaxi.com"),
        ("minimax", "api.minimax.io"),
        ("glm", "api.z.ai"),
    }
)
_RESEARCH_CHAT_PATHS = frozenset({"/chat/completions", "/v1/chat/completions"})
_DEFAULT_RESEARCH_CHAT_PATHS_BY_PROVIDER = {
    "minimax": frozenset({"/v1/chat/completions"}),
    "glm": frozenset({"/api/coding/paas/v4/chat/completions", "/api/paas/v4/chat/completions"}),
}


def research_channel_capabilities(client):
    """Describe implemented research protocols without hardcoded model-name allowlists.

    Official hosts work for any configured model (including newer versions like
    mimo-v2.7-pro); custom HTTPS gateways qualify when protocol or capabilities
    are declared in llm_apis.json.
    """
    try:
        endpoint = urlsplit(client.base_url)
        model_ok = isinstance(client.model, str) and bool(client.model.strip())
        declared_protocol = getattr(client, "protocol", None)
        declared_caps = getattr(client, "capabilities", None) or {}
        has_declared = bool(declared_protocol or declared_caps)
        url_ok = (
            endpoint.scheme == "https"
            and bool(endpoint.hostname)
            and endpoint.username is None
            and endpoint.password is None
            and not endpoint.query
            and not endpoint.fragment
            and (has_declared or endpoint.netloc == endpoint.hostname)
        )
        if not (model_ok and url_ok):
            chat = native = False
        elif has_declared:
            chat = (
                declared_protocol in {"chat_completions", "mimo_chat_completions"}
                or bool(declared_caps.get("tools"))
                or bool(declared_caps.get("external_final_json"))
                or endpoint.path in _RESEARCH_CHAT_PATHS
            )
            native = bool(client.supports_web_search) and (
                declared_protocol == "mimo_chat_completions"
                or bool(declared_caps.get("native_final_json"))
                or client.provider_name == "mimo"
            )
        else:
            allowed_paths = _DEFAULT_RESEARCH_CHAT_PATHS_BY_PROVIDER.get(
                client.provider_name, _RESEARCH_CHAT_PATHS
            )
            chat = (
                client.provider_name,
                endpoint.hostname,
            ) in _DEFAULT_RESEARCH_CHAT_HOSTS and endpoint.path in allowed_paths
            native = client.provider_name == "mimo" and bool(client.supports_web_search)
    except (TypeError, ValueError):
        chat = native = False
    return dict(
        native_final_json=native,
        external_final_json=chat,
        tools=chat,
        final_json_max_output_tokens=SEARCH_MAX_OUTPUT_TOKENS,
        tools_max_output_tokens=_RESEARCH_TOOLS_MAX_OUTPUT_TOKENS,
    )


class ResearchChatSession:
    """One company/strategy's opaque, non-persistable provider conversation.

    Endpoint/model qualification is intentionally explicit. Owner-controlled
    generation guards still run; this class does not grant identity authority.
    A failed or uncertain step blocks this session, never automatically retries.
    """

    def __init__(
        self,
        client,
        *,
        system_prefix,
        tools,
        max_output_tokens=4096,
        session_input_tokens=240000,
        session_output_tokens=48000,
        wall_seconds=900,
        tool_argument_validation="strict",
        response_channel="tools",
        native_search=False,
    ):
        if type(native_search) is not bool or native_search and response_channel != "final_json":
            raise ValueError("research_native_search_requires_final_json")
        capabilities = research_channel_capabilities(client)
        if native_search:
            if not capabilities["native_final_json"]:
                raise ValueError("research_native_search_endpoint_not_qualified")
        elif not capabilities["external_final_json"]:
            raise ValueError("research_endpoint_not_qualified")
        if not isinstance(system_prefix, str) or not system_prefix.strip():
            raise ValueError("research_system_prefix_required")
        if any(
            type(v) is not int or v < 1
            for v in (
                max_output_tokens,
                session_input_tokens,
                session_output_tokens,
                wall_seconds,
            )
        ):
            raise ValueError("research_limits_invalid")
        if response_channel == "final_json":
            # The production batch channel uses the same application bound
            # as its original SDK send; frozen tool conversations stay 16k.
            try:
                validate_search_generation_controls(True, max_output_tokens)
            except ValueError as error:
                raise ValueError("research_limits_invalid") from error
        elif response_channel == "tools" and max_output_tokens > _RESEARCH_TOOLS_MAX_OUTPUT_TOKENS:
            raise ValueError("research_limits_invalid")
        if response_channel not in {"tools", "final_json"}:
            raise ValueError("research_response_channel_invalid")
        if (
            not isinstance(tools, list)
            or len(tools) > 20
            or (response_channel == "tools" and not tools)
            or (response_channel == "final_json" and tools)
        ):
            raise ValueError("research_function_tools_required")
        self._native_search = native_search
        self._client = client
        self._response_channel = response_channel
        if not isinstance(tool_argument_validation, str) or tool_argument_validation not in {
            "strict",
            "controller",
        }:
            raise ValueError("research_tool_argument_validation_invalid")
        self._validators: dict[str, Any] = {}
        for tool in tools:
            if not isinstance(tool, dict) or tool.get("type") != "function":
                raise ValueError("research_only_function_tools")
            function = tool["function"]
            name = function["name"]
            schema = function["parameters"]
            if (
                not isinstance(name, str)
                or name in self._validators
                or schema.get("type") != "object"
            ):
                raise ValueError("research_tool_definition_invalid")
            if schema.get("additionalProperties") is not False:
                raise ValueError("research_tools_must_reject_undeclared_fields")

            def local_references(value):
                if isinstance(value, dict):
                    for key, nested in value.items():
                        if key in {"$ref", "$dynamicRef"} and (
                            not isinstance(nested, str) or not nested.startswith("#")
                        ):
                            raise ValueError("research_remote_schema_references_forbidden")
                        local_references(nested)
                elif isinstance(value, list):
                    for nested in value:
                        local_references(nested)

            local_references(schema)
            Draft202012Validator.check_schema(schema)
            self._validators[name] = Draft202012Validator(schema)
        if tool_argument_validation == "controller" and "submit_answers" not in self._validators:
            raise ValueError("research_controller_submit_answers_required")
        self._tool_argument_validation = tool_argument_validation
        self._validation_fields = _declared_schema_fields(tools)
        self._endpoint, self._provider, self._model = (
            client.base_url,
            client.provider_name,
            client.model,
        )
        self._api_key, self._timeout = client.api_key, client.timeout
        self._resolution = copy.deepcopy(client.model_resolution)
        self._lock = threading.Lock()
        self._tools = copy.deepcopy(tools)
        self._system_prefix = system_prefix
        self._messages: list[dict[str, Any]] = [{"role": "system", "content": system_prefix}]
        self._pending = ()
        self._blocked = False
        self._started = time.monotonic()
        self._max_output = max_output_tokens
        self._input_limit, self._output_limit = (
            session_input_tokens,
            session_output_tokens,
        )
        self._input_used, self._output_used = 0, 0
        self._wall = wall_seconds
        self.stable_prefix_sha256 = _sha({"system_prefix": system_prefix, "tools": tools})

    def __getstate__(self):
        raise TypeError("research_session_is_memory_only")

    def close(self):
        with self._lock:
            self._messages.clear()
            self._pending = ()
            self._api_key = None
            self._blocked = True

    def step(
        self,
        *,
        user_context=None,
        tool_results=None,
        continuation_context=None,
        dispatch_context: Optional[DispatchContext] = None,
    ):
        if not self._lock.acquire(blocking=False):
            raise RuntimeError("research_session_step_already_running")
        try:
            return self._step(
                user_context=user_context,
                tool_results=tool_results,
                continuation_context=continuation_context,
                dispatch_context=dispatch_context,
            )
        finally:
            self._lock.release()

    def _native_final_step(
        self, user_context, *, dispatch_context: Optional[DispatchContext] = None
    ):
        # One physical send through the original search parser and transport.
        reserve = len(user_context.encode("utf8")) + len(self._system_prefix.encode("utf8")) + 2048
        remaining = self._wall - (time.monotonic() - self._started)
        if (
            remaining <= 0
            or self._input_used + reserve > self._input_limit
            or self._output_used + self._max_output > self._output_limit
        ):
            raise RuntimeError("research_session_resource_limit")
        require_budgeted_research_send(dispatch_context)
        started = time.monotonic()
        try:
            result = self._client.send_search_request(
                user_context,
                self._system_prefix,
                thinking_enabled=True,
                max_output_tokens=self._max_output,
                json_mode=self._provider == "mimo",
                research_final_json=True,
                dispatch_context=dispatch_context,
            )
        except Exception:
            self._blocked = True
            raise
        receipt = copy.deepcopy(result.execution_metadata)
        receipt.pop("work_transport", None)
        usage = receipt.get("usage")
        observation = dict(
            prompt_tokens=None,
            cached_input_tokens=None,
            output_tokens_including_reasoning=None,
            reasoning_output_tokens=None,
        )
        if isinstance(usage, dict):
            observation = dict(
                prompt_tokens=usage["input_tokens"]
                + usage["cached_input_tokens"]
                + usage["cache_creation_input_tokens"],
                cached_input_tokens=usage["cached_input_tokens"],
                output_tokens_including_reasoning=usage["output_tokens"],
                reasoning_output_tokens=usage["reasoning_output_tokens"],
            )
            self._input_used += (
                usage["input_tokens"]
                + usage["cached_input_tokens"]
                + usage["cache_creation_input_tokens"]
            )
            self._output_used += usage["output_tokens"]
        else:
            self._blocked = True
        return dict(
            protocol="stockqa.research-step/1.0.0",
            content=result.content,
            tool_calls=[],
            finish_reason="stop",
            receipt=receipt,
            usage_observation=observation,
            elapsed_seconds=time.monotonic() - started,
            stable_prefix_sha256=self.stable_prefix_sha256,
        )

    def _step(
        self,
        *,
        user_context=None,
        tool_results=None,
        continuation_context=None,
        dispatch_context: Optional[DispatchContext] = None,
    ):
        if self._blocked:
            raise RuntimeError("research_session_requires_inspection_or_new_admission")
        if continuation_context is not None and (
            not self._pending
            or not isinstance(continuation_context, str)
            or not continuation_context.strip()
            or len(continuation_context) > 60000
        ):
            raise ValueError("research_continuation_context_invalid")
        messages = copy.deepcopy(self._messages)
        if self._pending:
            if (
                user_context is not None
                or not isinstance(tool_results, dict)
                or set(tool_results) != set(self._pending)
            ):
                raise ValueError("research_tool_results_do_not_match_actual_calls")
            for call_id in self._pending:
                text = tool_results[call_id]
                if not isinstance(text, str) or len(text) > 60000:
                    raise ValueError("research_tool_result_invalid")
                messages.append({"role": "tool", "tool_call_id": call_id, "content": text})
            if continuation_context is not None:
                messages.append({"role": "user", "content": continuation_context})
        else:
            if (
                tool_results is not None
                or not isinstance(user_context, str)
                or not user_context.strip()
            ):
                raise ValueError("research_user_context_required")
            messages.append({"role": "user", "content": user_context})
        if self._native_search:
            if external_answer_search_mode(dispatch_context) is not None:
                raise ValueError("research_native_search_cannot_override_external_context")
            return self._native_final_step(user_context, dispatch_context=dispatch_context)
        if external_answer_search_mode(dispatch_context) is not None:
            if external_answer_search_mode(dispatch_context) != "external_context_only":
                raise QuickScanWorkPersistenceError("research_native_hybrid_search_unsupported")
            # Reuse the original native untrusted-context renderer. On tool-only
            # rounds an explicit user continuation carries the same frozen
            # evidence, so the durable use proof describes actual sent bytes.
            if messages[-1]["role"] != "user":
                messages.append({"role": "user", "content": "Continue using the bound evidence."})
            rendered, system, _ = render_external_request(
                messages[-1]["content"],
                self._system_prefix,
                dispatch_context=dispatch_context,
            )
            messages[-1]["content"] = rendered
            messages[0]["content"] = system
        body = {
            "model": self._model,
            "messages": messages,
            "tools": copy.deepcopy(self._tools),
            "stream": False,
            "thinking": {"type": "enabled"},
            "tool_choice": "auto",
        }
        if self._response_channel == "final_json":
            # The original typed batch channel declares no executable tools.
            body.pop("tools")
            body.pop("tool_choice")
        protocol = (
            "mimo_chat_completions" if self._provider == "mimo" else "deepseek_chat_completions"
        )
        body["max_completion_tokens" if self._provider == "mimo" else "max_tokens"] = (
            self._max_output
        )
        # Byte-level conservative reservation includes message framing allowance;
        # exact actual usage replaces the reservation only after a real response.
        input_reserve = len(_encode(body).encode()) + 1024 + len(messages) * 64
        remaining = self._wall - (time.monotonic() - self._started)
        if (
            remaining <= 0
            or self._input_used + input_reserve > self._input_limit
            or self._output_used + self._max_output > self._output_limit
        ):
            raise RuntimeError("research_session_resource_limit")
        require_budgeted_research_send(dispatch_context)
        assert_controlled_generation_payload(body, provider=self._provider, protocol=protocol)
        attempt_id = str(uuid.uuid4())
        prompt = _encode(messages)
        permit = begin_quick_scan_send(
            prompt,
            messages[0]["content"],
            model_requested=self._model,
            model_resolution=self._resolution,
            execution_attempt_id=attempt_id,
            provider_actual=self._provider,
            request_payload_sha256=_sha(body),
            dispatch_context=dispatch_context,
        )
        if permit is None or permit.budget_binding is None:
            raise RuntimeError("research_send_permit_missing")
        resolution = permit.model_resolution
        wire = http_client_manager.get_metered_sync_session()
        headers = {"Content-Type": "application/json"}
        headers["api-key" if self._provider == "mimo" else "Authorization"] = (
            self._api_key if self._provider == "mimo" else "Bearer " + self._api_key
        )
        response = None
        started = utc_now()
        http_start = time.monotonic()
        permit.consume_for_post()
        self._blocked = True  # Ambiguous/post-send exceptions must never permit a resend.
        try:
            response = wire.post(
                self._endpoint,
                headers=headers,
                json=body,
                timeout=min(self._timeout, remaining),
                allow_redirects=False,
            )
            response.raise_for_status()
            status_code = response_status_code(response)
            if status_code is None or not 200 <= status_code < 300:
                raise ValueError("research_http_not_successful")
            payload, digest, basis = canonical_http_json(response)
        except Exception as error:
            receipt = failed_attempt_receipt(
                response,
                attempt_id,
                started,
                prompt,
                error,
                provider=self._provider,
                protocol=protocol,
                requested_model=self._model,
                model_resolution=resolution,
            )
            # The legacy normalizer assumes missing cache counters are zero.
            # Do not import that assumption into this experiment's failure price.
            receipt.pop("usage", None)
            if response is not None:
                try:
                    _, failed_usage = _usage(canonical_http_json(response)[0])
                    if failed_usage is not None:
                        receipt["usage"] = failed_usage
                except (TypeError, ValueError, KeyError, IndexError) as usage_error:
                    receipt["usage_parse_error"] = type(usage_error).__name__
            receipt["request_payload_sha256"] = _sha(body)
            permit.record_failure(receipt)
            raise LLMTransportAttemptError(type(error).__name__, receipt) from error
        observation, usage = _usage(payload)
        reported_model = payload.get("model") if isinstance(payload, dict) else None
        reported_id = payload.get("id") if isinstance(payload, dict) else None
        if (
            not isinstance(reported_model, str)
            or len(reported_model) > 160
            or any(ord(c) < 32 for c in reported_model)
        ):
            reported_model = None
        if (
            not isinstance(reported_id, str)
            or len(reported_id) > 300
            or any(ord(c) < 32 for c in reported_id)
        ):
            reported_id = None
        receipt = {
            "provider": self._provider,
            "attempt_id": attempt_id,
            "work_attempt_id": permit.attempt_id,
            "requested_model": self._model,
            "actual_model": reported_model,
            "response_id": reported_id,
            "request_id": response_request_id(response),
            "http_status_code": response_status_code(response),
            "search_protocol": protocol,
            "search_status": "not_requested",
            "started_at": started,
            "completed_at": utc_now(),
            "request_payload_sha256": _sha(body),
            "prompt_sha256": hashlib.sha256(prompt.encode()).hexdigest(),
            "response_sha256": digest,
            "response_json_basis": basis,
        }
        if external_answer_search_mode(dispatch_context) is not None:
            # No native search is claimed. This is the original external-only
            # receipt classification required by its verified use journal.
            receipt["search_status"] = "unverified"
        receipt["model_resolution_sha256"] = model_resolution_sha256(resolution)
        if usage is not None:
            receipt["usage"] = usage
        try:
            if reported_model != self._model:
                raise ValueError("research_actual_model_mismatch")
            choices = payload["choices"]
            if not isinstance(choices, list) or len(choices) != 1:
                raise ValueError("research_choices_invalid")
            choice = choices[0]
            message = choice["message"]
            if message.get("role") != "assistant":
                raise ValueError("research_role_invalid")
            finish = choice["finish_reason"]
            if finish not in {"stop", "tool_calls"}:
                raise ValueError("research_incomplete_output")
            content = message.get("content") or ""
            if (
                not isinstance(content, str)
                or "<think" in content.lower()
                or "</think" in content.lower()
            ):
                raise ValueError("research_final_content_invalid")
            calls = message.get("tool_calls") or []
            if (
                not isinstance(calls, list)
                or len(calls) > 20
                or bool(calls) != (finish == "tool_calls")
            ):
                raise ValueError("research_tool_calls_invalid")
            tools, seen = [], set()
            for call in calls:
                call_id = call["id"]
                function = call["function"]
                name = function["name"]
                if (
                    not isinstance(call_id, str)
                    or not call_id
                    or len(call_id) > 200
                    or call_id in seen
                    or call.get("type") != "function"
                    or name not in self._validators
                ):
                    raise ValueError("research_tool_identity_invalid")
                arguments = loads_strict_json(
                    function["arguments"],
                    reject_nonfinite=True,
                    allow_identical_duplicates=False,
                    duplicate_error="duplicate_json_key",
                    nonfinite_error="nonfinite_json",
                )
                if not isinstance(arguments, dict):
                    raise ValueError("research_tool_arguments_object_required")
                if not (
                    self._tool_argument_validation == "controller" and name == "submit_answers"
                ):
                    self._validators[name].validate(arguments)
                tools.append({"id": call_id, "name": name, "arguments": arguments})
                seen.add(call_id)
            private: dict[str, Any] = {
                "role": "assistant",
                "content": content,
                "tool_calls": copy.deepcopy(calls),
            }
            if "reasoning_content" in message:
                if not isinstance(message["reasoning_content"], (str, type(None))):
                    raise ValueError("research_reasoning_protocol_invalid")
                private["reasoning_content"] = message["reasoning_content"]
            normalize_visible_output(
                {"content": content, "tool_calls": tools, "finish_reason": finish}
            )
            # Endpoint credentials are never a visible answer artifact even if
            # a broken provider echoes them into otherwise valid output.
            if self._api_key and self._api_key in _encode(
                {"content": content, "tool_calls": tools, "finish_reason": finish}
            ):
                raise ValueError("research_visible_credential_forbidden")
            self._messages = messages + [private]
            self._pending = tuple(tool["id"] for tool in tools)
        except Exception as error:
            # A malformed answer still consumed its physical request and tokens,
            # but cannot acquire a replayable visible-output artifact.
            diagnostic = _response_validation_diagnostic(error, self._validation_fields)
            # Persist a bounded code before native bookkeeping can replace the
            # exception with an uncertainty barrier. No provider text or field
            # names enter the durable receipt through this diagnostic.
            receipt["research_validation_code"] = diagnostic["code"]
            if reported_model != self._model and permit.question_pack_binding is not None:
                # The original pack journal must not classify a foreign model
                # as response_available. Its existing unknown/failure path can
                # still retain the actually received receipt and known charge.
                try:
                    permit.record_failure(receipt)
                except QuickScanWorkUncertainError:
                    pass  # Durable unknown barrier retained; no resend/output.
            else:
                permit.record_response(
                    http_status_code=response_status_code(response),
                    request_id=receipt["request_id"],
                    receipt=receipt,
                )
            raise ResearchResponseValidationError(
                type(error).__name__,
                receipt,
                diagnostic,
            ) from error
        receipt["research_visible_output_sha256"] = visible_output_sha256(
            {"content": content, "tool_calls": tools, "finish_reason": finish}
        )
        receipt["response_status"] = "completed"
        permit.record_response(
            http_status_code=response_status_code(response),
            request_id=receipt["request_id"],
            receipt=receipt,
            research_visible_output={
                "content": content,
                "tool_calls": tools,
                "finish_reason": finish,
            },
        )
        if usage is not None:
            self._input_used += observation["prompt_tokens"]
            self._output_used += observation["output_tokens_including_reasoning"]
            # This response and its usage are durable. The next step acquires
            # its own reservation; unpaid invoices for other work stay in the ledger.
            self._blocked = False
        result = {
            "protocol": "stockqa.research-step/1.0.0",
            "content": content,
            "tool_calls": tools,
            "finish_reason": finish,
            "receipt": receipt,
            "usage_observation": observation,
            "elapsed_seconds": time.monotonic() - http_start,
            "stable_prefix_sha256": self.stable_prefix_sha256,
        }
        if external_answer_search_mode(dispatch_context) is not None:
            metadata = copy.deepcopy(receipt)
            # This proof is a public projection, never injected into the native
            # immutable provider receipt or the visible-output payload.
            attach_external_use_proof(permit, metadata, dispatch_context=dispatch_context)
            if not isinstance(metadata.get("external_context_use"), dict):
                raise QuickScanWorkPersistenceError(
                    "research_external_use_proof_unavailable", receipt
                )
            result["execution_metadata"] = metadata
        if self._tool_argument_validation == "controller":
            result["tool_argument_validation"] = "controller"
        return result


# Versioned capability export consumed by the Quick Scan composition layer.
MODULE_API_PROTOCOL = "stockqa.llm-research-client-module/1.0.0"
MODULE_API_EXPORTS = frozenset({"research_channel_capabilities"})
