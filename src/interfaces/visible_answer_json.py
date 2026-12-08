"""Shared visible JSON decoding without provider, logging, or storage dependencies."""

from __future__ import annotations

import re
from typing import Any

from src.interfaces.json_fields import loads_strict_json

FINAL_PRIVATE_FIELDS = frozenset(
    {
        "reasoning_content",
        "thinking",
        "thinking_content",
        "chain_of_thought",
        "reflection_content",
        "private_thoughts",
    }
)
FINAL_PRIVATE_TAG_PATTERN = re.compile(
    r"</?(?:think(?:ing)?|reflection)\b[^>]*>|</?antml:", re.IGNORECASE
)


def _reject_private_fields(result: dict[str, Any]) -> dict[str, Any]:
    if any(key.casefold() in FINAL_PRIVATE_FIELDS for key in result):
        raise ValueError("private_channel_field_in_visible_answer")
    return result


def load_visible_answer_json(content: str) -> Any:
    """Decode one visible model value; ledger/receipt readers remain strict.

    One complete JSON fence and exactly repeated fields are format redundancy.
    Conflicting fields, private protocol fields, trailing values and non-finite
    numbers are never repaired or selected by first/last-value guessing.
    """
    if not isinstance(content, str):
        raise ValueError("visible_answer_text_required")
    candidate = content.strip()
    fence = re.fullmatch(r"```(?:json)?[ \t]*\r?\n([\s\S]*?)\r?\n```", candidate, re.IGNORECASE)
    if fence is not None:
        candidate = fence.group(1)

    parsed = loads_strict_json(
        candidate,
        reject_nonfinite=True,
        allow_identical_duplicates=True,
        nonfinite_error="nonfinite_visible_answer_number",
        object_hook=_reject_private_fields,
    )

    def guard_tags(value: Any) -> None:
        if isinstance(value, str) and FINAL_PRIVATE_TAG_PATTERN.search(value):
            raise ValueError("private_thought_tag_in_visible_answer")
        if isinstance(value, dict):
            for item in value.values():
                guard_tags(item)
        elif isinstance(value, list):
            for item in value:
                guard_tags(item)

    guard_tags(parsed)
    return parsed
