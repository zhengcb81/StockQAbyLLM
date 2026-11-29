"""Validate the original prepaid quota facts without opening its native ledger."""

import json

from src.interfaces.quick_scan_work_values import (
    validate_safe_identifier,
    validate_transport_text,
)

UNIT = "glm_coding_plan_credits"
SEARCH_MICROS = 1_200_000


def validate_config(config: object) -> str:
    if not isinstance(config, dict) or set(config) != {
        "schema",
        "enabled",
        "unit",
        "account_group",
        "max_quota_micros",
        "search_quota_micros",
        "source_ref",
        "entitlement_ref",
        "control_accounting",
        "unknown_usage_action",
    }:
        raise ValueError("invalid prepaid quota config fields")
    if (
        config["schema"] != "stockqa.prepaid_search_quota/1.0.0"
        or config["enabled"] is not True
        or config["unit"] != UNIT
        or type(config["max_quota_micros"]) is not int
        or not SEARCH_MICROS <= config["max_quota_micros"] <= 9_000_000_000_000
        or type(config["search_quota_micros"]) is not int
        or config["search_quota_micros"] != SEARCH_MICROS
        or config["control_accounting"] != "protocol_category_no_tool_invocation"
        or config["unknown_usage_action"] != "retain_reservation_and_pause"
    ):
        raise ValueError("invalid prepaid quota semantics")
    validate_safe_identifier(config["account_group"], "account_group")
    for key in ("source_ref", "entitlement_ref"):
        validate_transport_text(config[key], key, maximum=300)
    return json.dumps(config, sort_keys=True, separators=(",", ":"), ensure_ascii=True)
