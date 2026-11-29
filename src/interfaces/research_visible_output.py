"""The provider-neutral projection of a replayable visible response."""

import hashlib
import json
from typing import cast

from src.interfaces.visible_answer_json import load_visible_answer_json


def canonical_visible_json(value: object) -> str:
    return json.dumps(
        value, ensure_ascii=True, sort_keys=True, separators=(",", ":"), allow_nan=False
    )


def visible_json_sha256(text: str) -> str:
    return hashlib.sha256(text.encode("utf8")).hexdigest()


def normalize_visible_output(value: object) -> dict:
    if not isinstance(value, dict) or set(value) != {"content", "tool_calls", "finish_reason"}:
        raise ValueError("research_visible_output_fields_invalid")
    if not isinstance(value["content"], str) or value["finish_reason"] not in {
        "stop",
        "tool_calls",
    }:
        raise ValueError("research_visible_output_invalid")
    calls = value["tool_calls"]
    if (
        not isinstance(calls, list)
        or len(calls) > 20
        or bool(calls) != (value["finish_reason"] == "tool_calls")
    ):
        raise ValueError("research_visible_tool_calls_invalid")
    ids = set()
    for call in calls:
        if not isinstance(call, dict) or set(call) != {"id", "name", "arguments"}:
            raise ValueError("research_visible_tool_fields_invalid")
        if (
            any(
                not isinstance(call[k], str) or not call[k] or len(call[k]) > 200
                for k in ("id", "name")
            )
            or call["id"] in ids
            or not isinstance(call["arguments"], dict)
        ):
            raise ValueError("research_visible_tool_invalid")
        ids.add(call["id"])

    def private_guard(node):
        if isinstance(node, dict):
            for key, item in node.items():
                if not isinstance(key, str) or key.casefold() in {
                    "reasoning_content",
                    "reflection_content",
                    "private_messages",
                    "api_key",
                    "authorization",
                }:
                    raise ValueError("research_visible_private_field_forbidden")
                private_guard(item)
        elif isinstance(node, list):
            for item in node:
                private_guard(item)
        elif isinstance(node, str):
            if any(
                marker in node.casefold() for marker in ("<think", "</think", "<antml:", "</antml:")
            ):
                raise ValueError("research_visible_hidden_thinking_forbidden")
        elif node is not None and type(node) not in {int, float, bool}:
            raise ValueError("research_visible_json_invalid")

    private_guard(value)
    try:
        load_visible_answer_json(value["content"])
    except (ValueError, TypeError) as error:
        if str(error) in {
            "private_channel_field_in_visible_answer",
            "private_thought_tag_in_visible_answer",
        }:
            raise ValueError("research_visible_private_field_forbidden") from error
    encoded = canonical_visible_json(value)
    if len(encoded.encode("utf8")) > 2000000:
        raise ValueError("research_visible_output_too_large")
    return cast(dict, json.loads(encoded))


def public_final_output(content: object, *, credential: str | None = None) -> dict | None:
    """Common visible final projection, before answer parsing, for every bound scan.

    Unsafe output keeps its charged native receipt but is never copied into
    the replay journal. This is data retention, not answer validation.
    """
    if not isinstance(content, str) or (credential and credential in content):
        return None
    output = {"content": content, "tool_calls": [], "finish_reason": "stop"}
    try:
        return normalize_visible_output(output)
    except (ValueError, TypeError, RecursionError):
        return None


def visible_output_sha256(value: object) -> str:
    """Digest the safe canonical output before native receipt persistence."""
    return visible_json_sha256(canonical_visible_json(normalize_visible_output(value)))
