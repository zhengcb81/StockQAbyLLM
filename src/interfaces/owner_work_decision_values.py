"""Canonical identity and comparison values shared by work decisions."""

import copy
import re
from datetime import datetime, timezone


def format_decision_time(seconds):
    return datetime.fromtimestamp(seconds, timezone.utc).isoformat().replace("+00:00", "Z")


def validate_decision_identifier(value, label):
    if not isinstance(value, str) or not re.fullmatch(r"[A-Za-z0-9_.:-]{1,160}", value):
        raise ValueError("owner_work_" + label + "_invalid")
    return value


def validate_decision_sha256(value):
    if not isinstance(value, str) or re.fullmatch("[a-f0-9]{64}", value) is None:
        raise ValueError("owner_work_hash_invalid")
    return value


def validate_comparison_target(target, request):
    """A trusted port's explicit target; never a consumer permission flag."""
    if (
        not isinstance(target, dict)
        or set(target)
        != {
            "provider",
            "model",
            "route_id",
            "provider_config_ref",
            "policy_id",
            "owner_policy_sha256",
        }
        or request.get("kind") != "retry_decision"
        or request.get("purpose") != "comparison"
    ):
        raise ValueError("owner_work_comparison_target_invalid")
    for key in ("provider", "model", "route_id", "provider_config_ref", "policy_id"):
        validate_decision_identifier(target[key], "comparison_target_" + key)
    validate_decision_sha256(target["owner_policy_sha256"])
    if target["policy_id"] != request["physical"]["budget_policy_id"]:
        raise ValueError("owner_work_comparison_target_policy_mismatch")
    return copy.deepcopy(target)
