"""Canonical values for a persisted research intent binding."""

import hashlib
import json
from dataclasses import dataclass
from typing import Literal


@dataclass(frozen=True)
class NativeIntentScope:
    store: object
    work_item_ids: tuple[str, ...]
    kind: Literal["work", "pack"]


def encode_intent(value):
    return json.dumps(
        value, sort_keys=True, ensure_ascii=True, separators=(",", ":"), allow_nan=False
    )


def hash_intent(value):
    return hashlib.sha256(encode_intent(value).encode("utf8")).hexdigest()


def binding_from_row(row) -> dict:
    """Validate/decode an already loaded immutable row, without additional I/O."""
    members = json.loads(row["work_item_ids_json"])
    binding = {
        key: row[key]
        for key in ("task_sha256", "intent_sha256", "native_attempt_id", "request_payload_sha256")
    }
    binding["work_item_ids"] = members
    provided_raw = row["provided_context_json"] if "provided_context_json" in row.keys() else None
    if provided_raw is not None:
        provided = json.loads(provided_raw)
        if encode_intent(provided) != provided_raw:
            raise ValueError("native_research_provided_context_corrupt")
        binding["provided_context_sha256"] = hash_intent(provided)
    if (
        encode_intent(members) != row["work_item_ids_json"]
        or hash_intent(binding) != row["binding_sha256"]
    ):
        raise ValueError("native_research_intent_binding_corrupt")
    return binding
