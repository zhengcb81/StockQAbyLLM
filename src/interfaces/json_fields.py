"""Shared object-pair semantics and strict JSON decoding for wire records and responses."""

from __future__ import annotations

import hashlib
import json
import math
from typing import Any, Callable, Dict


class DuplicateJSONKeyError(ValueError):
    """Raised when a response object contains an ambiguous repeated key."""


class NonFiniteJSONError(ValueError):
    """Raised when JSON contains NaN, Infinity, -Infinity, or overflowing floats."""


def reject_duplicate_json_keys(
    pairs: list[tuple[str, Any]], *, allow_nan: bool = False
) -> Dict[str, Any]:
    result: Dict[str, Any] = {}
    for key, value in pairs:
        if key in result:
            # Identical repeated wire fields add no competing claim. Compare
            # canonical JSON, not Python equality (True must not equal 1).
            if json.dumps(result[key], sort_keys=True, allow_nan=allow_nan) != json.dumps(
                value, sort_keys=True, allow_nan=allow_nan
            ):
                raise DuplicateJSONKeyError("冲突JSON字段")
        else:
            result[key] = value
    return result


def loads_strict_json(
    raw: str | bytes | bytearray,
    *,
    reject_nonfinite: bool = True,
    allow_identical_duplicates: bool = False,
    duplicate_error: str | None = None,
    nonfinite_error: str | None = None,
    object_hook: Callable[[dict[str, Any]], dict[str, Any]] | None = None,
    on_nonfinite: Callable[[str], None] | None = None,
) -> Any:
    """Decode JSON strictly: reject duplicate object keys and (by default) non-finite numbers.

    - Duplicate keys: by default any repeated key raises :class:`DuplicateJSONKeyError`
      (a ``ValueError`` subclass). Set ``allow_identical_duplicates=True`` to tolerate
      exact canonical duplicates while still rejecting conflicting values.
    - Non-finite numbers: when ``reject_nonfinite=True`` (default), rejects ``NaN``,
      ``Infinity``, ``-Infinity``, and overflowing numeric literals (e.g. ``1e400``)
      with :class:`NonFiniteJSONError` (a ``ValueError`` subclass).
    """

    def _pairs_hook(pairs: list[tuple[str, Any]]) -> dict[str, Any]:
        if allow_identical_duplicates:
            try:
                result = reject_duplicate_json_keys(pairs, allow_nan=not reject_nonfinite)
            except DuplicateJSONKeyError as error:
                if duplicate_error is not None:
                    raise DuplicateJSONKeyError(duplicate_error) from error
                raise
        else:
            result = {}
            for key, value in pairs:
                if key in result:
                    message = (
                        duplicate_error if duplicate_error is not None else "duplicate_json_key"
                    )
                    raise DuplicateJSONKeyError(message)
                result[key] = value
        return object_hook(result) if object_hook is not None else result

    def _raise_nonfinite(token: str) -> Any:
        if on_nonfinite is not None:
            on_nonfinite(token)
        message = (
            nonfinite_error
            if nonfinite_error is not None
            else f"non-finite JSON number is not allowed: {token}"
        )
        raise NonFiniteJSONError(message)

    def _finite_float(token: str) -> float:
        parsed = float(token)
        if not math.isfinite(parsed):
            _raise_nonfinite(token)
        return parsed

    if reject_nonfinite:
        return json.loads(
            raw,
            object_pairs_hook=_pairs_hook,
            parse_constant=_raise_nonfinite,
            parse_float=_finite_float,
        )
    return json.loads(raw, object_pairs_hook=_pairs_hook)


def strict_search_json(value: str) -> Any:
    """Reject ambiguous objects and all nonfinite numbers, including 1e400."""
    return loads_strict_json(
        value,
        reject_nonfinite=True,
        allow_identical_duplicates=False,
        duplicate_error="duplicate_json_key",
        nonfinite_error="nonfinite_json_number",
    )


def canonical_external_json(value: Any) -> str:
    return json.dumps(
        value, sort_keys=True, separators=(",", ":"), ensure_ascii=False, allow_nan=False
    )


def digest_external_json(value: Any) -> str:
    return hashlib.sha256(canonical_external_json(value).encode("utf-8")).hexdigest()
