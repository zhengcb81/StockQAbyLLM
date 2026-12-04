"""Read and fence the actual native work for an external request context."""

from __future__ import annotations

from typing import Any, Callable

from src.config.quick_scan_external_values import (
    WORK_FINGERPRINT_KEYS,
    validate_external_hash,
    validate_external_plan,
    validate_external_text,
)
from src.config.quick_scan_search_policy import EXTERNAL_ENDPOINTS as ENDPOINTS
from src.interfaces.quick_scan_work_values import Lease
from src.interfaces.sqlite_reader import SQLiteReadConnection
from src.storage.work_item_repo import assert_work_lease, read_work_item


def build_external_request_context(
    connection: SQLiteReadConnection,
    work_item_id: str,
    lease: "Lease",
    *,
    normalized: dict,
    plan: dict,
    route_id: str,
    provider: str,
    quota_group: str,
    adapter_version: str,
    search_policy_sha256: str,
    endpoint: str,
    now: Callable[[], float],
) -> dict:
    frozen = validate_external_plan(plan)
    operation = frozen.get("operation", "search")
    if operation not in {"search", "fetch"} or (
        (operation == "fetch") != (provider == "deepseek_fetch")
    ):
        raise ValueError("external operation does not match route kind")
    validate_external_hash(search_policy_sha256)
    if endpoint != ENDPOINTS.get(provider):
        raise ValueError("external endpoint protocol mismatch")
    route = {
        "route_id": validate_external_text(route_id, 200),
        "provider": provider,
        "quota_group": validate_external_text(quota_group, 200),
        "adapter_version": validate_external_text(adapter_version, 160),
        "endpoint": endpoint,
    }
    item = read_work_item(connection, work_item_id)
    assert_work_lease(item, lease, now())
    if (
        frozen["entity_id"] != item["entity_id"]
        or frozen["identity_snapshot_sha256"] != item["identity_snapshot_sha256"]
        or item["question_id"] not in frozen["question_ids"]
    ):
        raise ValueError("external plan work binding mismatch")
    context: dict[str, Any] = {
        "work_item_id": work_item_id,
        "work_fingerprint": {name: item[name] for name in WORK_FINGERPRINT_KEYS},
        "plan": frozen,
        "route": route,
        "search_policy_sha256": search_policy_sha256,
        "budget": {
            name: normalized[name]
            for name in ("policy_id", "policy_version", "policy_snapshot_sha256")
        },
    }
    terms = normalized.get("external_metering", {}).get(route_id)
    if terms is not None:
        context["budget"]["external_metering"] = terms
    return context
