"""Canonical original budget-exposure values shared by continuation dialects."""

import hashlib
import json
import re
from datetime import datetime, timezone

ATTEMPT_FIELDS = (
    "budget_attempt_id",
    "work_attempt_id",
    "policy_id",
    "policy_version",
    "route_id",
    "provider",
    "model_requested",
    "quota_group",
    "currency",
    "pricing_basis",
    "pricing_ref",
    "reserved_cost_micros",
    "actual_cost_micros",
    "request_counted",
    "in_flight",
    "status",
    "http_status_code",
    "cost_source_ref",
    "created_at",
    "send_intent_at",
    "completed_at",
    "reconciled_at",
)

NO_EXTERNAL_SEARCH_POLICY = {
    "protocol": "stockqa.native_only_no_external_search/1.0.0",
    "max_external_queries": 0,
}


def canonical(value):
    return json.dumps(
        value, ensure_ascii=False, sort_keys=True, separators=(",", ":"), allow_nan=False
    )


def digest(value):
    return hashlib.sha256(canonical(value).encode("utf8")).hexdigest()


def validate_exposure_sha(value):
    if not isinstance(value, str) or re.fullmatch(r"[a-f0-9]{64}", value) is None:
        raise ValueError("owner_exposure_sha_invalid")


def validate_exposure_text(value, maximum=200):
    if (
        not isinstance(value, str)
        or not 1 <= len(value) <= maximum
        or any(ord(c) < 32 for c in value)
    ):
        raise ValueError("owner_exposure_text_invalid")


def validate_exposure_integer(value, *, minimum=0, maximum=1000000000):
    if type(value) is not int or not minimum <= value <= maximum:
        raise ValueError("owner_exposure_integer_invalid")


def parse_exposure_utc(value):
    if not isinstance(value, str) or not value.endswith("Z"):
        raise ValueError("owner_exposure_utc_invalid")
    parsed = datetime.fromisoformat(value[:-1] + "+00:00")
    if parsed.utcoffset() != timezone.utc.utcoffset(None):
        raise ValueError("owner_exposure_utc_invalid")
    return parsed
