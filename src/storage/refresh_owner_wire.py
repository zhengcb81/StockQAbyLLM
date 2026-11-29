"""Decode the original owner wire without constructing its command client."""

from __future__ import annotations

from src.utils.quick_scan_result_outbox import canonical_sha256, strict_json_loads


class OwnerRefreshRejected(ValueError):
    def __init__(self, reason: str):
        self.reason = reason
        super().__init__(reason)


def read_owner_response(raw: bytes) -> dict:
    if not isinstance(raw, bytes) or len(raw) > 16 * 1024 * 1024:
        raise OwnerRefreshRejected("owner_refresh_response_size")
    try:
        value = strict_json_loads(raw.decode("utf-8"))
        canonical_sha256(value)
    except (ValueError, UnicodeDecodeError, TypeError, RecursionError) as error:
        raise OwnerRefreshRejected("owner_refresh_invalid_json") from error
    if not isinstance(value, dict):
        raise OwnerRefreshRejected("owner_refresh_invalid_json")
    return value
