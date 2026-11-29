"""Shared visible JSON decoding without provider, logging, or storage dependencies."""

import json
import math
import re

from src.interfaces.json_fields import reject_duplicate_json_keys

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


def load_visible_answer_json(content: str):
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

    def pairs(values):
        result = reject_duplicate_json_keys(values)
        if any(key.casefold() in FINAL_PRIVATE_FIELDS for key in result):
            raise ValueError("private_channel_field_in_visible_answer")
        return result

    def constant(_):
        raise ValueError("nonfinite_visible_answer_number")

    def finite_float(value):
        parsed = float(value)
        if not math.isfinite(parsed):
            raise ValueError("nonfinite_visible_answer_number")
        return parsed

    parsed = json.loads(
        candidate, object_pairs_hook=pairs, parse_constant=constant, parse_float=finite_float
    )

    def guard_tags(value):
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
