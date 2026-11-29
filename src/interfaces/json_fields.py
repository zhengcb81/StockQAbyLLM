"""Shared object-pair semantics for local wire records and provider responses."""

import hashlib
import json
from typing import Any, Dict


class DuplicateJSONKeyError(ValueError):
    """Raised when a response object contains an ambiguous repeated key."""


def reject_duplicate_json_keys(pairs):
    result: Dict[str, Any] = {}
    for key, value in pairs:
        if key in result:
            # Identical repeated wire fields add no competing claim. Compare
            # canonical JSON, not Python equality (True must not equal 1).
            if json.dumps(result[key], sort_keys=True, allow_nan=False) != json.dumps(
                value, sort_keys=True, allow_nan=False
            ):
                raise DuplicateJSONKeyError("冲突JSON字段")
        else:
            result[key] = value
    return result


def _unique_object(pairs: list[tuple[str, Any]]) -> dict[str, Any]:
    result: dict[str, Any] = {}
    for key, value in pairs:
        if key in result:
            raise ValueError("duplicate_json_key")
        result[key] = value
    return result


def _reject_constant(value: str) -> Any:
    raise ValueError("nonfinite_json_number")


def strict_search_json(value: str) -> Any:
    """Reject ambiguous objects and all nonfinite numbers, including 1e400."""
    result = json.loads(value, object_pairs_hook=_unique_object, parse_constant=_reject_constant)
    json.dumps(result, allow_nan=False)
    return result


def canonical_external_json(value: Any) -> str:
    return json.dumps(
        value, sort_keys=True, separators=(",", ":"), ensure_ascii=False, allow_nan=False
    )


def digest_external_json(value: Any) -> str:
    return hashlib.sha256(canonical_external_json(value).encode("utf-8")).hexdigest()
