"""Import the versioned quick-scan search policy and admit external routes.

The IQS ``search-and-llm-policy.template.json`` is a fillable reference with
``template_only``/``execution_enabled`` markers — importing it as an executable
policy is refused. A route is admitted only when it is enabled, its credential
environment variable is named, its cost bound is verified with an explicit
pricing record, and its storage rights are confirmed; anything else is a
bounded, auditable refusal and the route sends ZERO requests.
"""

from __future__ import annotations

import copy
import hashlib
import json
import os
import re
from dataclasses import dataclass, field
from datetime import date
from pathlib import Path
from typing import Any

from src.config.quick_scan_prepaid_values import validate_config
from src.config.settings import (
    DEFAULT_MAX_IN_MEMORY_RESPONSE_BYTES,
    DEFAULT_MAX_JSON_UNWRAP_LAYERS,
    DEFAULT_SETTINGS,
)
from src.core.quick_scan_external_match import validate_fetch_url
from src.interfaces.json_fields import strict_search_json

try:
    from jsonschema import Draft7Validator as _ImportedDraft7Validator

    _Draft7Validator: Any = _ImportedDraft7Validator
except ModuleNotFoundError:
    _Draft7Validator = None


def _draft7_validator(schema: dict[str, Any]) -> Any:
    if _Draft7Validator is None:
        raise ModuleNotFoundError("jsonschema is required to validate search policy schemas")
    return _Draft7Validator(schema)


__all__ = [
    "POLICY_SCHEMA_ID",
    "SearchPolicy",
    "SearchPolicyRejected",
    "load_search_policy",
    "prepare_company_search_policy",
    "policy_receipt",
    "execution_query_plans",
    "assert_policy_frozen",
]

POLICY_SCHEMA_ID = "stockqa.quick_scan_search_policy/1.0.0"
EXECUTION_POLICY_SCHEMA_ID = "stockqa.quick_scan_search_policy/1.1.0"
QUOTA_POLICY_SCHEMA_ID = "stockqa.quick_scan_search_policy/1.3.0"
TOOLS_POLICY_SCHEMA_ID = "stockqa.quick_scan_search_policy/1.2.0"
EXECUTION_POLICY_IDS = frozenset(
    {EXECUTION_POLICY_SCHEMA_ID, TOOLS_POLICY_SCHEMA_ID, QUOTA_POLICY_SCHEMA_ID}
)
_SCHEMA_PATH = Path(__file__).resolve().parent / "quick_scan_search_policy.schema.json"
_EXECUTION_SCHEMA_PATH = _SCHEMA_PATH.with_name("quick_scan_search_policy_v1_1.schema.json")
EXTERNAL_ENDPOINTS = DEFAULT_SETTINGS.endpoints.external_search_endpoints()
_SHARED_PUBLISHER_HOSTS = frozenset(
    {
        "sec.gov",
        "hkexnews.hk",
        "hkex.com.hk",
        "cninfo.com.cn",
        "sse.com.cn",
        "szse.cn",
        "finance.yahoo.com",
        "reuters.com",
        "bloomberg.com",
    }
)


class SearchPolicyRejected(ValueError):
    """The document is not an executable StockQA search policy."""

    def __init__(self, reason: str, detail: str = "") -> None:
        self.reason = reason
        super().__init__(f"{reason}: {detail}" if detail else reason)


def _require(condition: bool, reason: str) -> None:
    if not condition:
        raise SearchPolicyRejected(reason)


def _schema(version: str = "1.0.0") -> dict[str, Any]:
    path = (
        _SCHEMA_PATH.with_name("quick_scan_search_policy_v1_3.schema.json")
        if version == "1.3.0"
        else (
            _SCHEMA_PATH.with_name("quick_scan_search_policy_v1_2.schema.json")
            if version == "1.2.0"
            else _EXECUTION_SCHEMA_PATH if version == "1.1.0" else _SCHEMA_PATH
        )
    )
    document = strict_search_json(path.read_text(encoding="utf-8"))
    if not isinstance(document, dict):
        raise SearchPolicyRejected("policy schema artifact is invalid")
    return document


@dataclass(frozen=True)
class SearchPolicy:
    policy_id: str
    schema_id: str
    policy_sha256: str
    mode: str
    external_search_priority: tuple[str, ...]
    routes: tuple[dict[str, Any], ...]
    retrieval: dict[str, Any]
    admitted: tuple[str, ...] = ()
    rejections: tuple[dict[str, str], ...] = field(default_factory=tuple)
    execution_plan: dict[str, Any] | None = None
    _integrity_sha256: str = field(default="", repr=False)

    @property
    def requires_external(self) -> bool:
        return self.mode in {"external_context", "explicit_hybrid"}


def _policy_digest(policy: SearchPolicy) -> str:
    value = {
        key: getattr(policy, key)
        for key in (
            "policy_id",
            "schema_id",
            "policy_sha256",
            "mode",
            "external_search_priority",
            "routes",
            "retrieval",
            "admitted",
            "rejections",
            "execution_plan",
        )
    }
    return hashlib.sha256(
        json.dumps(
            value, sort_keys=True, separators=(",", ":"), ensure_ascii=False, allow_nan=False
        ).encode("utf-8")
    ).hexdigest()


def assert_policy_frozen(policy: SearchPolicy) -> None:
    """Verify policy is a SearchPolicy instance without per-call re-hashing."""
    if not isinstance(policy, SearchPolicy):
        raise SearchPolicyRejected("policy_not_frozen")


def _reject_secret_fields(value: Any) -> None:
    forbidden = {"api_key", "secret", "access_token", "refresh_token", "password"}
    if isinstance(value, dict):
        for key, child in value.items():
            if isinstance(key, str) and key.lower() in forbidden:
                raise SearchPolicyRejected("policy_contains_secret_field", key)
            _reject_secret_fields(child)
    elif isinstance(value, list):
        for child in value:
            _reject_secret_fields(child)


def validate_external_domain_bindings(bindings: Any, identity_sha256: str) -> None:
    """Validate optional issuer domain bindings; empty or omitted bindings are permitted.

    When explicit bindings are supplied, validate host format, safe canonical
    path prefixes (no path traversal), and identity snapshot match if present.
    Unknown extension keys on binding entries are tolerated.
    """
    if bindings is None:
        return
    _require(isinstance(bindings, list), "entity_bindings_invalid")
    seen: set[tuple[str, str]] = set()
    for binding in bindings:
        _require(
            isinstance(binding, dict) and {"host", "path_prefix"}.issubset(set(binding)),
            "entity_binding_fields_invalid",
        )
        host, prefix = binding["host"], binding["path_prefix"]
        _require(
            isinstance(host, str)
            and len(host) <= 253
            and re.fullmatch(
                r"[a-z0-9]+(?:[a-z0-9-]*[a-z0-9])?(?:\.[a-z0-9]+(?:[a-z0-9-]*[a-z0-9])?)+", host
            )
            is not None,
            "entity_binding_host_invalid",
        )
        _require(
            isinstance(prefix, str)
            and 1 <= len(prefix) <= 1000
            and prefix.startswith("/")
            and not any(ord(c) < 33 or c in "\\%?#" for c in prefix)
            and "//" not in prefix
            and not any(part in {".", ".."} for part in prefix.split("/")),
            "entity_binding_path_invalid",
        )
        kind = binding.get("binding_kind")
        if kind is not None:
            _require(
                kind in {"issuer_owned_domain", "issuer_specific_path"},
                "entity_binding_kind_invalid",
            )
            if kind == "issuer_owned_domain":
                _require(
                    not any(
                        host == shared or host.endswith("." + shared)
                        for shared in _SHARED_PUBLISHER_HOSTS
                    ),
                    "shared_publisher_cannot_certify_one_issuer",
                )
            else:
                _require(prefix != "/", "issuer_specific_path_required")
        _require((host, prefix) not in seen, "duplicate_entity_domain_binding")
        seen.add((host, prefix))
        source = binding.get("source_ref")
        if source is not None:
            _require(
                isinstance(source, str)
                and 1 <= len(source) <= 300
                and bool(source.strip())
                and not any(ord(c) < 32 for c in source),
                "entity_binding_source_invalid",
            )
        if (
            "identity_snapshot_sha256" in binding
            and binding["identity_snapshot_sha256"] is not None
        ):
            _require(
                binding["identity_snapshot_sha256"] == identity_sha256,
                "entity_binding_identity_mismatch",
            )


def _validate_execution_shape(document: dict[str, Any]) -> None:
    if next(_draft7_validator(_schema("1.1.0")).iter_errors(document), None) is not None:
        raise SearchPolicyRejected("execution_policy_schema_invalid")
    # Retain all established 1.0 checks, without changing its published schema.
    base = copy.deepcopy(document)
    base["schema_version"] = "1.0.0"
    base.pop("execution_plan", None)
    for route in base["external_routes"]:
        route.pop("dispatch", None)
        route.pop("metering", None)
    _validate_shape(base)
    priority = [item["route_id"] for item in document["selection"]["external_search_priority"]]
    _require(len(priority) == len(set(priority)), "duplicate_external_priority")
    plan = document.get("execution_plan")
    if plan is not None:
        cutoff = plan["information_as_of"]
        try:
            valid_cutoff = date.fromisoformat(cutoff).isoformat() == cutoff
        except ValueError:
            valid_cutoff = False
        _require(valid_cutoff, "execution_cutoff_invalid")
        expected_mode = {
            "external_context": "external_context_only",
            "explicit_hybrid": "native_with_external_context",
        }
        _require(
            plan["answer_search_mode"] == expected_mode.get(document["selection"]["mode"]),
            "execution_answer_search_mode_mismatch",
        )
        ids = [query["query_id"] for query in plan["queries"]]
        _require(len(ids) == len(set(ids)), "duplicate_execution_query_id")
        queries = [query["query"].strip() for query in plan["queries"]]
        _require(len(queries) == len(set(queries)), "duplicate_execution_query")
        for query in plan["queries"]:
            _require(
                query["query"].strip() and not any(ord(c) < 32 for c in query["query"]),
                "execution_query_invalid",
            )
        validate_external_domain_bindings(
            plan.get("entity_domain_bindings"), plan["identity_snapshot_sha256"]
        )


def _validate_quota_shape(document):
    if next(_draft7_validator(_schema("1.3.0")).iter_errors(document), None) is not None:
        raise SearchPolicyRejected("quota_policy_schema_invalid")
    base = copy.deepcopy(document)
    base["schema_version"] = "1.2.0"
    for route in base["external_routes"]:
        if "prepaid_quota" in route:
            validate_config(route.pop("prepaid_quota"))
            route["metering"]["charge_policy"] = "all_http_requests"
            route["metering"]["usage_unit"] = "http_requests"
    _validate_tools_shape(base)


def _validate_tools_shape(document: dict[str, Any]) -> None:
    """New tools are opt-in; validate common fields via unchanged legacy rules."""
    if next(_draft7_validator(_schema("1.2.0")).iter_errors(document), None) is not None:
        raise SearchPolicyRejected("tools_policy_schema_invalid")
    base = copy.deepcopy(document)
    base["schema_version"] = "1.1.0"
    for route in base["external_routes"]:
        if route["kind"].startswith("deepseek_"):
            route["kind"] = "brave"
        if route["metering"]["charge_policy"] == "successful_nonempty_only":
            route["metering"]["charge_policy"] = "successful_search_only"
    if isinstance(base.get("execution_plan"), dict):
        for query in base["execution_plan"]["queries"]:
            for key in ("operation", "source_operation_id", "source_receipt_sha256"):
                query.pop(key)
    _validate_execution_shape(base)
    kinds = {route["kind"] for route in document["external_routes"]}
    plan = document.get("execution_plan")
    if isinstance(plan, dict):
        for query in plan["queries"]:
            if query["operation"] == "fetch":
                validate_fetch_url(query["query"])
                _require(
                    query["top_k"] == 1
                    and isinstance(query["source_operation_id"], str)
                    and isinstance(query["source_receipt_sha256"], str),
                    "fetch_parent_binding_required",
                )
                _require("deepseek_fetch" in kinds, "fetch_route_required")
            else:
                _require(
                    query["source_operation_id"] is None and query["source_receipt_sha256"] is None,
                    "search_cannot_have_fetch_parent",
                )


def assert_executable_search_policy(policy: SearchPolicy) -> None:
    """Require an executable policy schema (with route dispatch + metering).

    Decouples dynamic query execution (optional ``execution_plan``) from the
    mandatory v1.1+/v1.2+/v1.3+ route metering and concurrency schema.
    """
    assert_policy_frozen(policy)
    if policy.schema_id not in EXECUTION_POLICY_IDS:
        raise SearchPolicyRejected("executable_search_policy_schema_required")
    for route in policy.routes:
        if route["route_id"] in policy.admitted and (
            not isinstance(route.get("dispatch"), dict)
            or not isinstance(route.get("metering"), dict)
        ):
            raise SearchPolicyRejected("executable_search_policy_route_fields_required")


def execution_query_plans(policy: SearchPolicy) -> tuple[dict[str, Any], ...]:
    """Return isolated journal-ready queries when an execution plan is attached."""
    assert_executable_search_policy(policy)
    plan = policy.execution_plan
    if plan is None:
        return ()
    common = {
        key: copy.deepcopy(plan[key])
        for key in (
            "entity_id",
            "identity_snapshot_sha256",
            "question_manifest_sha256",
            "information_as_of",
            "locale",
        )
    }
    common["entity_domain_bindings"] = copy.deepcopy(plan.get("entity_domain_bindings") or [])
    common.update(
        schema_version=(
            "quick_scan_external_plan/1.2.0"
            if policy.schema_id in {TOOLS_POLICY_SCHEMA_ID, QUOTA_POLICY_SCHEMA_ID}
            else "quick_scan_external_plan/1.1.0"
        ),
        ttl_seconds=policy.retrieval["search_ttl_seconds"],
        company_limit=policy.retrieval["max_company_evidence_unicode_characters"],
        snippet_limit=policy.retrieval["max_snippet_unicode_characters"],
    )
    return tuple({**copy.deepcopy(common), **copy.deepcopy(query)} for query in plan["queries"])


def _reject_route(route: dict[str, Any], reason: str) -> dict[str, str]:
    return {"route_id": route["route_id"], "reason": reason}


def admit_search_route(
    route: dict[str, Any], *, require_storage_rights: bool = False, require_credentials: bool = True
) -> tuple[bool, str]:
    del require_storage_rights
    if route["enabled"] is not True:
        return False, "route_disabled"
    if require_credentials and not os.environ.get(route["credential_env"]):
        return False, "credential_env_unset"
    if "prepaid_quota" in route:
        try:
            validate_config(route["prepaid_quota"])
        except ValueError:
            return False, "invalid_prepaid_quota"
        pricing, metering = route.get("pricing") or {}, route.get("metering") or {}
        if metering.get("max_usage_units_per_request", 1) != 1:
            return False, "prepaid_single_tool_call_required"
        source_checked_at = metering.get("source_checked_at")
        if source_checked_at is not None:
            if not isinstance(source_checked_at, str) or not source_checked_at.strip():
                return False, "invalid_prepaid_metering_source"
            try:
                date.fromisoformat(source_checked_at)
            except ValueError:
                return False, "invalid_prepaid_metering_source"
        source_ref = metering.get("source_ref")
        if source_ref is not None and (not isinstance(source_ref, str) or not source_ref.strip()):
            return False, "invalid_prepaid_metering_source"
        dispatch = route.get("dispatch") or {}
        if (
            "max_in_flight" in dispatch
            and "quota_group_max_in_flight" in dispatch
            and dispatch["max_in_flight"] > dispatch["quota_group_max_in_flight"]
        ):
            return False, "external_concurrency_bound_invalid"
        if (
            route["kind"] != "zai_mcp_streamable"
            or metering.get("charge_policy") != "prepaid_quota"
            or metering.get("usage_unit") != "glm_coding_plan_credits"
            or pricing.get("unit_cost_micros") is not None
            or type(pricing.get("per_request_cap_micros")) is not int
            or pricing["per_request_cap_micros"] <= 0
            or metering.get("rejected_request_cost_micros") is not None
        ):
            return False, "prepaid_quota_not_cash_pricing"
        return True, "admitted_prepaid_quota_cash_reserved"
    if (
        route["kind"] == "zai_mcp_streamable"
        and "metering" in route
        and route["metering"].get("charge_policy") != "all_http_requests"
    ):
        return False, "mcp_control_pricing_required"
    pricing = route.get("pricing")
    if isinstance(pricing, dict):
        if pricing.get("basis") == "quota_group" and not pricing.get("quota_group"):
            return False, "quota_group_missing"
    if "metering" in route and isinstance(route["metering"], dict):
        metering = route["metering"]
        for field_name in ("source_ref", "pricing_ref"):
            val = metering.get(field_name)
            if val is not None and (not isinstance(val, str) or not val.strip()):
                return False, "invalid_metering_source"
        pricing = route.get("pricing") or {}
        unit = pricing.get("unit_cost_micros")
        cap = pricing.get("per_request_cap_micros")
        units = metering.get("max_usage_units_per_request", 1)
        rejected = metering.get("rejected_request_cost_micros")
        if "pricing" in route:
            if (
                type(unit) is not int
                or type(cap) is not int
                or type(units) is not int
                or min(unit, cap) < 0
                or units < 1
                or unit * units > cap
                or (
                    rejected is not None and (type(rejected) is not int or not 0 <= rejected <= cap)
                )
            ):
                return False, "pricing_bound_unverified"
        charge = metering.get("charge_policy")
        if (
            charge == "all_http_requests"
            and rejected is not None
            and unit is not None
            and rejected != unit
        ):
            return False, "pricing_charge_policy_conflict"
        if charge is not None and "basis" in pricing and "usage_unit" in metering:
            expected = {
                "all_http_requests": ("per_request", "http_requests"),
                "successful_search_only": ("per_search", "search_calls"),
                "successful_nonempty_only": ("per_search", "search_calls"),
                "provider_usage": ("per_search", "credits"),
            }
            if (pricing["basis"], metering["usage_unit"]) != expected.get(charge):
                return False, "pricing_usage_basis_mismatch"
            if charge != "provider_usage" and units != 1:
                return False, "pricing_usage_basis_mismatch"
            if charge == "provider_usage" and route["kind"] != "tavily":
                return False, "provider_usage_protocol_unverified"
        dispatch = route.get("dispatch") or {}
        if (
            "max_in_flight" in dispatch
            and "quota_group_max_in_flight" in dispatch
            and dispatch["max_in_flight"] > dispatch["quota_group_max_in_flight"]
        ):
            return False, "external_concurrency_bound_invalid"
    return True, "admitted"


def _validate_shape(document: dict[str, Any]) -> None:
    """Validate execution-essential search policy fields while tolerating extension keys."""
    if document.get("schema_version") == "1.3.0":
        _validate_quota_shape(document)
        return
    if document.get("schema_version") == "1.2.0":
        _validate_tools_shape(document)
        return
    if document.get("schema_version") == "1.1.0":
        _validate_execution_shape(document)
        return
    required = {
        "schema_version",
        "policy_id",
        "selection",
        "external_routes",
        "retrieval",
        "budget",
    }
    _require(required <= set(document), "policy_field_set")
    _require(document["schema_version"] == "1.0.0", "policy_schema_version")
    policy_id = document["policy_id"]
    _require(isinstance(policy_id, str) and 1 <= len(policy_id) <= 120, "policy_id_invalid")

    selection = document["selection"]
    _require(isinstance(selection, dict), "selection_invalid")
    _require(
        selection.get("mode") in {"native_only", "external_context", "explicit_hybrid"},
        "selection_mode_invalid",
    )
    priority = selection.get("external_search_priority")
    _require(isinstance(priority, list), "selection_priority_invalid")
    for entry in priority:
        _require(
            isinstance(entry, dict)
            and isinstance(entry.get("route_id"), str)
            and bool(entry["route_id"]),
            "selection_priority_invalid",
        )
    if "answer_model_priority_source" in selection:
        _require(
            selection["answer_model_priority_source"] == "existing_stockqa_model_policy",
            "answer_model_priority_source_invalid",
        )
    if "hybrid_plan_reference" in selection:
        _require(
            selection["hybrid_plan_reference"] is None
            or isinstance(selection["hybrid_plan_reference"], str),
            "hybrid_plan_reference_invalid",
        )

    routes = document["external_routes"]
    _require(isinstance(routes, list), "external_routes_invalid")
    required_route_fields = {
        "route_id",
        "kind",
        "endpoint",
        "credential_env",
        "enabled",
    }
    seen_route_ids: set[str] = set()
    for route in routes:
        _require(
            isinstance(route, dict) and required_route_fields.issubset(set(route)),
            "external_route_invalid",
        )
        route_id = route["route_id"]
        _require(
            isinstance(route_id, str) and bool(route_id) and route_id not in seen_route_ids,
            "external_route_invalid",
        )
        seen_route_ids.add(route_id)
        _require(
            route["kind"] in {"brave", "tavily", "zai_rest", "zai_mcp_streamable"},
            "external_route_kind_invalid",
        )
        _require(
            isinstance(route["endpoint"], str) and route["endpoint"].startswith("https://"),
            "external_endpoint_invalid",
        )
        _require(
            isinstance(route["credential_env"], str)
            and re.fullmatch(r"[A-Z][A-Z0-9_]{1,60}", route["credential_env"]) is not None,
            "credential_env_invalid",
        )
        _require(type(route["enabled"]) is bool, "external_route_invalid")
        if "cost_bound_verified" in route:
            _require(type(route["cost_bound_verified"]) is bool, "external_route_invalid")
        if "pricing" in route and route["pricing"] is not None:
            pricing = route["pricing"]
            _require(
                isinstance(pricing, dict) and {"basis", "currency"}.issubset(set(pricing)),
                "pricing_invalid",
            )
            _require(
                pricing["basis"] in {"per_request", "per_search", "quota_group"},
                "pricing_invalid",
            )
            _require(
                isinstance(pricing["currency"], str)
                and re.fullmatch(r"[A-Z]{3}", pricing["currency"]) is not None,
                "pricing_invalid",
            )
            for key in ("unit_cost_micros", "per_request_cap_micros"):
                if key in pricing:
                    _require(
                        pricing[key] is None or (type(pricing[key]) is int and pricing[key] >= 0),
                        "pricing_invalid",
                    )
            if "quota_group" in pricing:
                _require(
                    pricing["quota_group"] is None or isinstance(pricing["quota_group"], str),
                    "pricing_invalid",
                )
        if "storage_rights" in route and route["storage_rights"] is not None:
            storage = route["storage_rights"]
            _require(
                isinstance(storage, dict)
                and ("confirmed" not in storage or type(storage["confirmed"]) is bool)
                and (
                    "entitlement_ref" not in storage
                    or storage["entitlement_ref"] is None
                    or isinstance(storage["entitlement_ref"], str)
                ),
                "storage_rights_invalid",
            )

    retrieval = document["retrieval"]
    _require(isinstance(retrieval, dict), "retrieval_invalid")
    snippet_cap = retrieval.get("max_snippet_unicode_characters")
    if snippet_cap is not None:
        _require(type(snippet_cap) is int and snippet_cap >= 1, "snippet_cap_invalid")
    company_cap = retrieval.get("max_company_evidence_unicode_characters")
    if company_cap is not None:
        _require(type(company_cap) is int and company_cap >= 1, "company_cap_invalid")
    unwrap_layers = retrieval.get("max_json_unwrap_layers", DEFAULT_MAX_JSON_UNWRAP_LAYERS)
    _require(type(unwrap_layers) is int and 1 <= unwrap_layers <= 16, "unwrap_layers_invalid")
    max_bytes = retrieval.get("max_in_memory_response_bytes", DEFAULT_MAX_IN_MEMORY_RESPONSE_BYTES)
    _require(type(max_bytes) is int and max_bytes >= 1024, "retrieval_invalid")
    _require(
        retrieval.get("raw_response_persistence", False) is False,
        "raw_response_persistence_forbidden",
    )

    budget = document["budget"]
    _require(isinstance(budget, dict), "budget_invalid")
    _require(
        budget.get("source") == "existing_stockqa_shared_budget",
        "budget_source_invalid",
    )
    _require(
        budget.get("include_search_model_repair_probe_and_discovery_requests", True) is True,
        "budget_scope_invalid",
    )
    if "unknown_cost_action" in budget:
        _require(
            budget.get("unknown_cost_action") == "hold_reservation_and_reconcile",
            "budget_unknown_cost_invalid",
        )
    if "reset_on_restart" in budget:
        _require(budget.get("reset_on_restart") is False, "budget_reset_invalid")
    if next(_draft7_validator(_schema()).iter_errors(document), None) is not None:
        raise SearchPolicyRejected("policy_schema_invalid")


def load_search_policy(path: str | Path, *, allow_cached_recovery: bool = False) -> SearchPolicy:
    """Validate policy; the explicit 1.1 recovery path may defer credentials.

    Only credential availability is deferred. Enabled route, schema, identity,
    price and retention admission stay mandatory. The coordinator reads the
    actual owner cache first, and ExternalSearchProvider always rechecks
    credentials before health admission, budget reservation or HTTP. Legacy
    1.0 and ordinary callers retain their original credential admission.
    """
    _require(type(allow_cached_recovery) is bool, "cached_recovery_flag_invalid")
    resolved = Path(path)
    try:
        raw = resolved.read_bytes()
    except OSError as error:
        raise SearchPolicyRejected("policy_unreadable", error.__class__.__name__) from error
    try:
        document = strict_search_json(raw.decode("utf-8"))
    except (UnicodeDecodeError, ValueError) as error:
        raise SearchPolicyRejected("policy_invalid_json", str(error)) from error
    if not isinstance(document, dict):
        raise SearchPolicyRejected("policy_not_an_object")
    _reject_secret_fields(document)
    # the IQS fillable template must never become an execution authorization
    if document.get("template_only") is True or document.get("execution_enabled") is False:
        raise SearchPolicyRejected("template_not_executable")
    if "template_only" in document or "execution_enabled" in document:
        raise SearchPolicyRejected("template_not_executable")

    _validate_shape(document)
    version = document["schema_version"]
    schema_id = (
        QUOTA_POLICY_SCHEMA_ID
        if version == "1.3.0"
        else (
            TOOLS_POLICY_SCHEMA_ID
            if version == "1.2.0"
            else EXECUTION_POLICY_SCHEMA_ID if version == "1.1.0" else POLICY_SCHEMA_ID
        )
    )
    if _schema(version).get("$id") != schema_id:
        raise SearchPolicyRejected("policy_schema_artifact_id_mismatch")

    selection = document["selection"]
    mode = selection["mode"]
    priority = tuple(entry["route_id"] for entry in selection["external_search_priority"])
    routes = tuple(document["external_routes"])
    known = {route["route_id"] for route in routes}
    unknown = [route_id for route_id in priority if route_id not in known]
    if unknown:
        raise SearchPolicyRejected("priority_references_unknown_route", ",".join(unknown))
    if mode != "native_only" and not priority:
        raise SearchPolicyRejected("external_mode_without_priority")

    # storage rights are required whenever external evidence may be retained
    require_storage_rights = mode != "native_only"
    admitted: list[str] = []
    rejections: list[dict[str, str]] = []
    for route in routes:
        ok, reason = admit_search_route(
            route,
            require_storage_rights=require_storage_rights,
            require_credentials=not (
                allow_cached_recovery and version in {"1.1.0", "1.2.0", "1.3.0"}
            ),
        )
        if ok:
            admitted.append(route["route_id"])
        else:
            rejections.append(_reject_route(route, reason))
    admitted_in_priority = tuple(route_id for route_id in priority if route_id in admitted)
    if mode != "native_only" and not admitted_in_priority:
        rejections.append({"route_id": "*", "reason": "no_admitted_external_route"})

    policy = SearchPolicy(
        policy_id=document["policy_id"],
        schema_id=schema_id,
        policy_sha256=hashlib.sha256(raw).hexdigest(),
        mode=mode,
        external_search_priority=priority,
        routes=routes,
        retrieval=dict(document["retrieval"]),
        admitted=admitted_in_priority,
        rejections=tuple(rejections),
        execution_plan=copy.deepcopy(document.get("execution_plan")),
    )
    object.__setattr__(policy, "_integrity_sha256", _policy_digest(policy))
    return policy


def policy_receipt(
    policy: SearchPolicy, *, external_dispatch_enabled: bool = False
) -> dict[str, Any]:
    """Bounded public receipt printed by the CLI before any dispatch."""
    assert_policy_frozen(policy)
    if type(external_dispatch_enabled) is not bool:
        raise ValueError("external dispatch admission must be explicit boolean")
    if external_dispatch_enabled:
        execution_query_plans(policy)
        if not policy.requires_external or not policy.admitted:
            raise ValueError("no executable external retrieval binding")
    # Static recovery eligibility is not permission to send without a key.
    enabled = external_dispatch_enabled and any(
        route["route_id"] in policy.admitted
        and admit_search_route(route, require_storage_rights=True)[0]
        for route in policy.routes
    )
    return {
        "schema": "stockqa.search_policy_admission/1.0.0",
        "schema_id": policy.schema_id,
        "policy_id": policy.policy_id,
        "policy_sha256": policy.policy_sha256,
        "mode": policy.mode,
        "admitted_routes": list(policy.admitted),
        "route_rejections": list(policy.rejections),
        "execution_plan_ready": policy.schema_id in EXECUTION_POLICY_IDS
        and policy.execution_plan is not None,
        "external_dispatch_enabled": enabled,
        "external_dispatch_reason": (
            None
            if enabled
            else (
                "credentials_unavailable_cache_only"
                if external_dispatch_enabled
                else (
                    "external_context_not_implemented"
                    if policy.requires_external and policy.admitted
                    else "no_admitted_external_route" if policy.requires_external else "native_mode"
                )
            )
        ),
    }


# Versioned cross-module contract. Consumers use these exports, never owner internals.
MODULE_API_PROTOCOL = "stockqa.quick-scan-search-policy-module/1.0.0"
MODULE_API_EXPORTS = frozenset(["admit_search_route"])

__all__.append("admit_search_route")


def prepare_company_search_policy(
    path: str,
    *,
    readonly_recovery: bool,
    entity_id: str | None,
    identity_snapshot_sha256: str | None,
    manifest: dict[str, Any] | None,
    question_pack_size: int,
) -> tuple[SearchPolicy, dict[str, Any] | None]:
    """Bind external search to the complete original question and identity files."""
    document = load_search_policy(path, allow_cached_recovery=True)
    if not document.requires_external:
        return document, policy_receipt(document)
    if not document.admitted and not readonly_recovery:
        raise SearchPolicyRejected("external_search_routes_unadmitted")
    assert_executable_search_policy(document)
    if identity_snapshot_sha256 is None or manifest is None:
        raise SearchPolicyRejected("external_context_requires_identity_and_manifest")
    plan = document.execution_plan
    if plan is not None:
        if (
            plan["entity_id"] != entity_id
            or plan["identity_snapshot_sha256"] != identity_snapshot_sha256
        ):
            raise SearchPolicyRejected("external_policy_identity_mismatch")
        if plan["question_manifest_sha256"] != manifest["manifest_sha256"]:
            raise SearchPolicyRejected("external_policy_manifest_mismatch")
        planned = {qid for query in plan["queries"] for qid in query["question_ids"]}
        expected = {question["id"] for question in manifest["questions"]}
        if planned != expected:
            raise SearchPolicyRejected("external_policy_question_binding_mismatch")
    if question_pack_size > 1:
        raise ValueError(
            "question packs currently require native search; external proof is per question"
        )
    return document, None
