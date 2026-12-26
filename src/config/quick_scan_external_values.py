"""Original typed external request and receipt shapes shared across journals."""

from __future__ import annotations

import re
from datetime import date
from typing import Any
from urllib.parse import urlsplit

from src.config.quick_scan_search_policy import validate_external_domain_bindings
from src.core.quick_scan_external_match import (
    external_identity_basis,
    validate_fetch_url,
)
from src.core.quick_scan_locale_values import parse_external_locale
from src.interfaces.json_fields import (
    canonical_external_json,
    digest_external_json,
    strict_search_json,
)
from src.interfaces.quick_scan_work_values import Lease

_PLAN_KEYS = frozenset(
    {
        "schema_version",
        "entity_id",
        "identity_snapshot_sha256",
        "question_manifest_sha256",
        "question_ids",
        "query_id",
        "query",
        "information_as_of",
        "locale",
        "ttl_seconds",
        "top_k",
        "company_limit",
        "snippet_limit",
        "entity_domain_bindings",
    }
)

WORK_FINGERPRINT_KEYS = (
    "entity_id",
    "question_id",
    "generation",
    "scope",
    "scope_id",
    "identity_revision",
    "source_binding_version",
    "identity_state",
    "source_binding_ref",
    "source_binding_refs_json",
    "identity_snapshot_sha256",
    "question_fingerprint",
    "routing_fingerprint",
)


def external_operation_cache_key(context: dict) -> str:
    # Same-generation questions share one query. An explicitly new scan must
    # be able to refresh stale evidence, retaining all earlier fees/history.
    # This schema is still private/unpublished; no production v9 history exists.
    return digest_external_json(
        {
            "cache_schema": "external_query_cache/1.1.0",
            "identity": external_identity_basis(context),
            "generation": context["work_fingerprint"]["generation"],
            "plan": context["plan"],
            "route": context["route"],
            "search_policy_sha256": context["search_policy_sha256"],
            "budget_policy_id": context["budget"]["policy_id"],
            **({"research_task": context["research_task"]} if "research_task" in context else {}),
        }
    )


def _corpus_key(context: dict) -> str:
    return digest_external_json(
        {
            "identity": external_identity_basis(context),
            "generation": context["work_fingerprint"]["generation"],
            "plan": {
                key: context["plan"][key]
                for key in (
                    "question_manifest_sha256",
                    "information_as_of",
                    "company_limit",
                    "snippet_limit",
                    "entity_domain_bindings",
                )
            },
            "search_policy_sha256": context["search_policy_sha256"],
        }
    )


def validate_external_text(value: Any, maximum: int | None = None) -> str:
    if (
        not isinstance(value, str)
        or not value.strip()
        or (maximum is not None and len(value) > maximum)
        or any(ord(c) < 32 for c in value)
    ):
        raise ValueError("invalid external journal text")
    return value


def validate_external_hash(value: Any) -> str:
    if not isinstance(value, str) or re.fullmatch(r"[a-f0-9]{64}", value) is None:
        raise ValueError("invalid external journal hash")
    return value


def validate_external_plan(value: Any) -> dict:
    required_keys = (
        (_PLAN_KEYS - {"entity_domain_bindings"})
        | {"operation", "source_operation_id", "source_receipt_sha256"}
        if isinstance(value, dict)
        and value.get("schema_version") == "quick_scan_external_plan/1.2.0"
        else (_PLAN_KEYS - {"entity_domain_bindings"})
    )
    if (
        not isinstance(value, dict)
        or not required_keys.issubset(set(value))
        or value["schema_version"]
        not in {
            "quick_scan_external_plan/1.0.0",
            "quick_scan_external_plan/1.1.0",
            "quick_scan_external_plan/1.2.0",
        }
    ):
        raise ValueError("invalid frozen external plan")
    result: dict = strict_search_json(canonical_external_json(value))
    result.setdefault("entity_domain_bindings", [])
    if (
        re.fullmatch(r"ENT_[A-Za-z0-9_-]+", validate_external_text(result["entity_id"], 160))
        is None
    ):
        raise ValueError("invalid external plan entity")
    validate_external_hash(result["identity_snapshot_sha256"])
    validate_external_hash(result["question_manifest_sha256"])
    validate_external_text(result["query_id"], 160)
    validate_external_text(result["query"])
    cutoff = result["information_as_of"]
    if (
        not isinstance(cutoff, str)
        or len(cutoff) != 10
        or date.fromisoformat(cutoff).isoformat() != cutoff
    ):
        raise ValueError("invalid external plan cutoff")
    if parse_external_locale(result["locale"]) is None:
        raise ValueError("invalid external plan locale")
    ttl = result["ttl_seconds"]
    if type(ttl) is not int or not 1 <= ttl <= 86400 * 365:
        raise ValueError("invalid external plan limit")
    top_k = result["top_k"]
    if type(top_k) is not int or top_k < 1:
        raise ValueError("invalid external plan limit")
    for name in ("company_limit", "snippet_limit"):
        limit_val = result.get(name)
        if limit_val is not None and (type(limit_val) is not int or limit_val < 1):
            raise ValueError("invalid external plan limit")
    questions = result["question_ids"]
    if (
        not isinstance(questions, list)
        or not 1 <= len(questions) <= 200
        or len(questions) != len(set(validate_external_text(q, 160) for q in questions))
    ):
        raise ValueError("invalid external plan questions")
    bindings = result["entity_domain_bindings"]
    if result["schema_version"] == "quick_scan_external_plan/1.2.0":
        if result["operation"] == "fetch":
            validate_fetch_url(result["query"])
            validate_external_hash(result["source_receipt_sha256"])
            if (
                not isinstance(result["source_operation_id"], str)
                or re.fullmatch(r"SEARCH_[a-f0-9]{64}", result["source_operation_id"]) is None
                or result["top_k"] != 1
            ):
                raise ValueError("invalid fetch parent binding")
        elif (
            result["operation"] != "search"
            or result["source_operation_id"] is not None
            or result["source_receipt_sha256"] is not None
        ):
            raise ValueError("invalid search operation")
    if result["schema_version"] in {
        "quick_scan_external_plan/1.1.0",
        "quick_scan_external_plan/1.2.0",
    }:
        # Runtime import preserves standalone store/migration processes.
        validate_external_domain_bindings(bindings, result["identity_snapshot_sha256"])
        return result
    if not isinstance(bindings, list):
        raise ValueError("explicit identity-domain binding required")
    hosts = set()
    for binding in bindings:
        if not isinstance(binding, dict) or not {"host", "identity_snapshot_sha256"}.issubset(
            set(binding)
        ):
            raise ValueError("invalid identity-domain binding")
        host = validate_external_text(binding["host"], 253)
        if (
            re.fullmatch(
                r"[a-z0-9]+(?:[a-z0-9-]*[a-z0-9])?(?:\.[a-z0-9]+(?:[a-z0-9-]*[a-z0-9])?)+", host
            )
            is None
            or host in hosts
        ):
            raise ValueError("invalid or duplicate identity-domain host")
        hosts.add(host)
        validate_external_text(binding["source_ref"], 300)
        if binding["identity_snapshot_sha256"] != result["identity_snapshot_sha256"]:
            raise ValueError("identity-domain snapshot mismatch")
    return result


_RECEIPT_KEYS = frozenset(
    {
        "origin",
        "adapter_version",
        "route_id",
        "route_kind",
        "attempt_id",
        "http_request_count",
        "http_status_code",
        "request_id",
        "provider_request_id",
        "usage",
        "usage_status",
        "retry_after_seconds",
        "outcome",
        "response_body_sha256",
        "parse_status",
        "provider_result_count",
        "entries",
        "provider_error_code",
        "failure_type",
    }
)
_ENTRY_KEYS = frozenset(
    {
        "url",
        "title",
        "snippet",
        "publisher",
        "published_at",
        "query",
        "snippet_kind",
        "content_sha256",
    }
)


def validate_external_receipt(value: Any, context: dict, budget_attempt_id: str) -> dict:
    if not isinstance(value, dict) or not set(value) <= _RECEIPT_KEYS:
        raise ValueError("invalid external receipt fields")
    result: dict = strict_search_json(canonical_external_json(value))
    route = context["route"]
    if (
        result.get("origin") != "external"
        or result.get("adapter_version") != route["adapter_version"]
        or result.get("route_id") != route["route_id"]
        or result.get("route_kind") != route["provider"]
        or result.get("attempt_id") != budget_attempt_id
        or type(result.get("http_request_count")) is not int
        or result["http_request_count"] != 1
    ):
        raise ValueError("external receipt transport binding mismatch")
    status = result.get("http_status_code")
    outcome = result.get("outcome")
    if outcome not in {"response_available", "confirmed_failure", "unknown"}:
        raise ValueError("invalid external receipt outcome")
    if status is not None and (type(status) is not int or not 100 <= status <= 599):
        raise ValueError("invalid external receipt HTTP status")
    if outcome == "response_available" and (status is None or not 200 <= status < 300):
        raise ValueError("external success requires a 2xx response")
    if outcome == "confirmed_failure" and status not in (
        {400, 401, 402, 403, 404, 408, 413, 429, 500, 504}
        if route["provider"].startswith("deepseek_")
        else {401, 403, 404, 429}
    ):
        raise ValueError("external failure is not a confirmed rejection")
    if result.get("request_id") is not None:
        validate_external_text(result["request_id"], 300)
    if result.get("provider_request_id") is not None:
        validate_external_text(result["provider_request_id"], 300)
    if "retry_after_seconds" in result and (
        type(result["retry_after_seconds"]) is not int
        or not 0 < result["retry_after_seconds"] <= 100 * 365 * 86400
    ):
        raise ValueError("invalid observed external retry-after")
    if "usage_status" in result or "usage" in result:
        state = result.get("usage_status")
        if route["provider"] != "tavily" or state not in {
            "missing",
            "invalid",
            "reported",
            "exceeds_verified_bound",
        }:
            raise ValueError("invalid external usage status")
        usage = result.get("usage")
        if state in {"reported", "exceeds_verified_bound"}:
            if (
                not isinstance(usage, dict)
                or set(usage) != {"schema", "unit", "count"}
                or usage["schema"] != "stockqa.external_search_usage/1.0.0"
                or usage["unit"] != "credits"
                or type(usage["count"]) is not int
                or not 0 <= usage["count"] <= 9_223_372_036_854_775_807
            ):
                raise ValueError("invalid external observed usage")
        elif "usage" in result:
            raise ValueError("unavailable usage cannot carry observed units")
    if result.get("response_body_sha256") is not None:
        validate_external_hash(result["response_body_sha256"])
    if outcome == "response_available":
        validate_external_hash(result.get("response_body_sha256"))
        if result.get("parse_status") not in {"ok", "empty", "parse_failure", "business_error"}:
            raise ValueError("invalid external parse status")
        entries = result.get("entries")
        if not isinstance(entries, list) or len(entries) > context["plan"]["top_k"]:
            raise ValueError("invalid external result entry bound")
        if type(result.get("provider_result_count")) is not int or result[
            "provider_result_count"
        ] < len(entries):
            raise ValueError("invalid provider result count")
        for entry in entries:
            if not isinstance(entry, dict) or not set(entry) <= _ENTRY_KEYS:
                raise ValueError("invalid short external entry fields")
            url = urlsplit(validate_external_text(entry.get("url"), 8192))
            if url.scheme != "https" or not url.hostname or url.username or url.password:
                raise ValueError("unsafe external result URL")
            if "snippet_kind" in entry and entry["snippet_kind"] not in {
                "provider_summary",
                "search_snippet",
                "fetched_excerpt",
            }:
                raise ValueError("invalid snippet provenance")
            if "content_sha256" in entry:
                validate_external_hash(entry["content_sha256"])
            for name in ("title", "snippet", "publisher"):
                text = entry.get(name)
                if text is not None and not isinstance(text, str):
                    raise ValueError("external result text field must be a string")
            if entry.get("query") is not None:
                validate_external_text(entry["query"])
            if entry.get("published_at") is not None:
                validate_external_text(entry["published_at"], 100)
    elif "entries" in result:
        raise ValueError("failed external transport cannot carry evidence entries")
    for name in ("provider_error_code", "failure_type"):
        if result.get(name) is not None:
            validate_external_text(result[name], 160)
    return result


def can_resume_unsent_external_operation(record: dict, work_item_id: str, lease: "Lease") -> bool:
    # A dispatch row is written before HTTP. Its absence proves this intent
    # never entered the adapter's transport. Reuse only its original live
    # owner; an expired/fenced lease cannot acquire another owner's permit.
    return (
        record["budget"]["status"] == "in_flight"
        and record["dispatch"] is None
        and record["result"] is None
        and record["work_item_id"] == work_item_id
        and record["lease_token"] == lease.lease_token
        and record["lease_epoch"] == lease.lease_epoch
    )
