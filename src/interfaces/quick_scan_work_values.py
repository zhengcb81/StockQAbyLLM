"""Canonical quick-scan work values, independent of the ledger and providers.

These values are used both before acquiring work and while saving or reading
durable records. Keep their canonical representation stable for prior records.
"""

from __future__ import annotations

import hashlib
import json
import math
import re
from dataclasses import dataclass
from datetime import datetime, timezone
from decimal import Decimal, InvalidOperation
from enum import Enum
from typing import Any, Optional, Sequence
from urllib.parse import parse_qsl, quote_plus, urlencode, urlsplit, urlunsplit


def send_intent_iso(epoch: Any, *, preserve_precision: bool = False) -> str | None:
    """The original dispatch instant as UTC ISO-8601, never a clock read now."""
    if epoch is None:
        return None
    try:
        instant = datetime.fromtimestamp(float(epoch), tz=timezone.utc)
    except (TypeError, ValueError, OverflowError, OSError):
        return None
    return instant.isoformat(timespec="auto" if preserve_precision else "seconds").replace(
        "+00:00", "Z"
    )


def unmapped_run_scan_pairs(context: dict, refs) -> set:
    """Return frozen run/scan labels not found in the original work references."""
    pairs = {
        (question["metadata"]["run_id"], question["metadata"]["scan_id"])
        for question in context["questions"].values()
    }
    return pairs - set(refs)


class AdmissionRejected(ValueError):
    """Owner-issued rejection with a diagnostic reason in the public vocabulary."""

    def __init__(self, reason: str) -> None:
        self.reason = reason
        super().__init__(reason)


class BudgetAdmissionError(RuntimeError):
    """A quick-scan dispatch cannot be admitted under its durable policy."""

    def __init__(self, reason: str):
        self.reason = reason
        self.public_code: str | None = None
        super().__init__(reason)

    @classmethod
    def for_rule(cls, code: str):
        """Local policy selected a named rule; external exceptions keep their text private."""
        error = cls(code)
        error.public_code = code
        return error


class BudgetPolicyConflict(ValueError):
    """An immutable budget identity was rebound to an incompatible currency."""


@dataclass(frozen=True)
class SendPermit:
    """Durable intent receipt, not an HTTP one-shot token by itself.

    The future transport hook must consume this for one POST only; merely
    returning a permit cannot prevent a caller from posting twice.
    """

    attempt_id: str
    committed_at: float
    lease_epoch: int


class QuickScanWorkPersistenceError(RuntimeError):
    """Original native work evidence or state could not be verified or recorded."""

    def __init__(self, message: str, attempt_receipt: Any = None, *, diagnostic=None):
        self.attempt_receipt = sanitize_transport_receipt(attempt_receipt)
        self.diagnostic = dict(diagnostic or {})
        super().__init__(message)


class WorkConflictError(ValueError):
    """An existing logical item or attempt disagrees with immutable inputs."""


class NativeCheckpointReadError(ValueError):
    """A stored checkpoint exists but its immutable evidence could not be read."""

    def __init__(self, work_item_id: str, attempt_id: str):
        self.work_item_id = work_item_id
        self.attempt_id = attempt_id
        super().__init__("answer checkpoint unavailable")


class LeaseFencedError(RuntimeError):
    """The supplied worker lease is absent, expired, or superseded."""


class ResearchOutputProjectionError(RuntimeError):
    """The receiving owner rolled back a failed visible-output projection."""


class WorkBudgetAuthority(Enum):
    """Which owner is responsible for admitting a dispatch's expense."""

    TRANSPORT = "transport"
    LEASE = "lease"


@dataclass(frozen=True)
class Lease:
    lease_token: str
    lease_epoch: int


_SAFE_ID = re.compile(r"^[A-Za-z0-9_.-]{1,160}$")


# Hyphens accepted per owner sign-off (2026-10-05 round-51): the W04
# identity-export package issues ENT_<uuid> entity ids (e.g. the frozen
# golden ENT_1b2a4d3e-0000-4a1b-8c2d-000000000001).
ENTITY_ID = re.compile(r"^ENT_[A-Za-z0-9_-]+$")


# Original StockWiki G2b source bindings use both UUIDv4 and compact lowercase
# 32-hex opaque IDs (including source-master hashes). Preserve those exact IDs
# and legacy BND spelling; matching this lexical form never grants authority.
BINDING_ID = re.compile(
    r"^(?:BND_[A-Za-z0-9_]+|BIND_(?:[0-9a-f]{32}|[0-9a-f]{8}-[0-9a-f]{4}-4[0-9a-f]{3}-"
    r"[89ab][0-9a-f]{3}-[0-9a-f]{12}))$"
)
_HEX_SHA256 = re.compile(r"^[a-f0-9]{64}$")


_RESEARCH_VALIDATION_CODES = frozenset(
    {
        "research_actual_model_mismatch",
        "research_choices_invalid",
        "research_role_invalid",
        "research_incomplete_output",
        "research_final_content_invalid",
        "research_tool_calls_invalid",
        "research_tool_identity_invalid",
        "research_reasoning_protocol_invalid",
        "research_tool_arguments_object_required",
        "research_tool_arguments_schema_invalid",
        "research_tool_arguments_json_invalid",
        "research_response_validation_failed",
    }
)


_RECEIPT_FIELDS = (
    "request_payload_sha256",
    "research_visible_output_sha256",
    "research_intent_binding_sha256",
    "endpoint_profile_id",
    "provider",
    "request_id",
    "response_id",
    "actual_model",
    "requested_model",
    "search_protocol",
    "response_sha256",
    "response_json_basis",
    "model_resolution_sha256",
    "search_status",
    "response_status",
    "http_status_code",
    "attempt_id",
    "prompt_sha256",
    "search_receipt_id",
    "failure_type",
    "research_validation_code",
    "provider_error_code",
    "retry_after_seconds",
    "completed_at",
    "source_urls",
    "usage",
    "usage_reported_unparseable",
)


def _sanitized_receipt(receipt: object) -> dict:
    """Canonical allowlist shared by HTTP persistence and answer checkpointing."""
    if not isinstance(receipt, dict):
        return {}
    result: dict[str, object] = {}
    for key in _RECEIPT_FIELDS:
        if key not in receipt:
            continue
        value = receipt[key]
        if key == "source_urls":
            try:
                result[key] = canonical_source_urls(value)
            except ValueError:
                continue
        elif key in {
            "request_payload_sha256",
            "research_visible_output_sha256",
            "research_intent_binding_sha256",
        }:
            if isinstance(value, str) and _HEX_SHA256.fullmatch(value):
                result[key] = value
        elif key == "research_validation_code":
            if isinstance(value, str) and value in _RESEARCH_VALIDATION_CODES:
                result[key] = value
        elif key == "endpoint_profile_id":
            if isinstance(value, str) and re.fullmatch(
                r"stockqa\.endpoint-profile/1\.0\.0:[a-f0-9]{64}", value
            ):
                result[key] = value
        elif key == "usage":
            usage = _canonical_usage(value)
            if usage is not None:
                result[key] = usage
        elif value is None or isinstance(value, (str, int, bool)):
            result[key] = value
        elif isinstance(value, float) and math.isfinite(value):
            result[key] = value
    return result


def _canonical_native_events(value: object) -> list[dict]:
    """Bounded event metadata only; no query, prompt, reasoning or raw body."""
    if not isinstance(value, list) or len(value) > 20:
        raise ValueError("invalid native search events")
    events = []
    for original in value:
        if not isinstance(original, dict) or set(original) - {
            "id",
            "status",
            "action_type",
            "source_urls",
            "sources",
            "evidence_basis",
        }:
            raise ValueError("invalid native search event fields")
        event: dict[str, Any] = {}
        for key in ("id", "status", "action_type", "evidence_basis"):
            if key in original:
                event[key] = (
                    None if original[key] is None else _safe_text(original[key], key, maximum=300)
                )
        if "source_urls" in original:
            event["source_urls"] = (
                canonical_source_urls(original["source_urls"]) if original["source_urls"] else []
            )
        if "sources" in original:
            if not isinstance(original["sources"], list) or len(original["sources"]) > 20:
                raise ValueError("invalid native source metadata")
            sources = []
            for source in original["sources"]:
                if not isinstance(source, dict) or set(source) - {
                    "url",
                    "title",
                    "published_date",
                }:
                    raise ValueError("invalid native source fields")
                entry: dict[str, Any] = {"url": canonical_source_urls([source["url"]])[0]}
                for key, maximum in (("title", 500), ("published_date", 80)):
                    if key in source:
                        entry[key] = (
                            None
                            if source[key] is None
                            else _safe_text(source[key], key, maximum=maximum)
                        )
                sources.append(entry)
            event["sources"] = sources
        events.append(event)
    encoded = json.dumps(events, ensure_ascii=True, sort_keys=True, separators=(",", ":"))
    if len(encoded) > 60000:
        raise ValueError("native event metadata exceeds retention bound")
    return events


def _canonical_usage(value: object) -> Optional[dict]:
    """Validate the tiny normalized usage payload; never persist raw provider usage."""
    fields = (
        "input_tokens",
        "cached_input_tokens",
        "cache_creation_input_tokens",
        "output_tokens",
        "reasoning_output_tokens",
        "search_tool_calls",
    )
    if not isinstance(value, dict) or value.get("schema") != "quick-scan-usage-v1":
        return None
    if set(value) != {"schema", *fields}:
        return None
    if any(type(value[field]) is not int or value[field] < 0 for field in fields):
        return None
    if value["reasoning_output_tokens"] > value["output_tokens"]:
        return None
    return {"schema": value["schema"], **{field: value[field] for field in fields}}


def quick_scan_receipt_sha256(receipt: object) -> str:
    encoded = json.dumps(
        _sanitized_receipt(receipt),
        sort_keys=True,
        separators=(",", ":"),
        ensure_ascii=True,
    ).encode("utf-8")
    return hashlib.sha256(encoded).hexdigest()


def _safe_text(value: object, label: str, *, maximum: int) -> str:
    if (
        not isinstance(value, str)
        or not value.strip()
        or len(value) > maximum
        or any(ord(character) < 32 and character not in "\n\r\t" for character in value)
    ):
        raise ValueError(f"invalid {label}")
    return value.strip()


def _cost_to_micros(value: object, label: str, *, allow_zero: bool = False) -> int:
    if type(value) not in (int, float, Decimal):
        raise ValueError(f"invalid {label}")
    try:
        amount = Decimal(str(value))
        if not amount.is_finite() or amount < 0 or (amount == 0 and not allow_zero):
            raise ValueError
        parts = amount.as_tuple()
        exponent = parts.exponent
        if not isinstance(exponent, int) or len(parts.digits) > 100 or abs(exponent) > 100:
            raise ValueError
        coefficient = int("".join(str(digit) for digit in parts.digits))
        scaled_exponent = int(parts.exponent) + 6
        if coefficient == 0:
            micros = 0
        elif scaled_exponent >= 0:
            if len(str(coefficient)) + scaled_exponent > 19:
                raise ValueError
            micros = coefficient * (10**scaled_exponent)
        else:
            divisor_exponent = -scaled_exponent
            if divisor_exponent > len(parts.digits):
                micros = 1
            else:
                divisor = 10**divisor_exponent
                quotient, remainder = divmod(coefficient, divisor)
                micros = quotient + (1 if remainder else 0)
    except (InvalidOperation, OverflowError, ValueError) as source_error:
        raise ValueError(f"invalid {label}") from source_error
    if micros > 9_223_372_036_854_775_807:
        raise ValueError(f"{label} exceeds the durable ledger range")
    return micros


def sanitize_transport_receipt(receipt: object) -> dict:
    """Public sanitized receipt projection for sibling transport components."""
    return _sanitized_receipt(receipt)


def canonical_native_events(value: object) -> list[dict]:
    """Public bounded native-event projection for transport and result adapters."""
    return _canonical_native_events(value)


def validate_transport_text(value: object, label: str, *, maximum: int) -> str:
    """Public bounded-text codec used by transport metadata validation."""
    return _safe_text(value, label, maximum=maximum)


def cost_to_micros(value: object, label: str, *, allow_zero: bool = False) -> int:
    """Public decimal-to-ledger codec shared with the send-boundary module."""
    return _cost_to_micros(value, label, allow_zero=allow_zero)


def budget_policy_projection(policy: object) -> dict:
    """Validate and canonicalize StockQA's secret-free Q09 policy projection."""
    if not isinstance(policy, dict) or policy.get("configured") is not True:
        raise ValueError("a configured quick-scan budget policy is required")
    policy_id = _safe_text(policy.get("policy_id"), "policy_id", maximum=200)
    policy_version = _safe_text(policy.get("policy_version"), "policy_version", maximum=300)
    budget = policy.get("budget")
    dispatch = policy.get("dispatch")
    cost_policy = policy.get("cost_policy")
    routes = policy.get("routes")
    groups = policy.get("quota_groups")
    if (
        not isinstance(budget, dict)
        or not isinstance(dispatch, dict)
        or not isinstance(cost_policy, dict)
    ):
        raise ValueError("budget policy projection is incomplete")
    if not isinstance(routes, list) or not routes or not isinstance(groups, list) or not groups:
        raise ValueError("budget policy routes and quota groups must be nonempty")
    currency = budget.get("currency")
    if not isinstance(currency, str) or re.fullmatch(r"[A-Z]{3}", currency) is None:
        raise ValueError("budget currency must be an uppercase ISO-style code")
    max_requests = budget.get("max_requests")
    max_in_flight_total = dispatch.get("max_in_flight_total")
    if type(max_requests) is not int or max_requests < 1:
        raise ValueError("max_requests must be a positive integer")
    if type(max_in_flight_total) is not int or not 1 <= max_in_flight_total <= 32:
        raise ValueError("max_in_flight_total must be between 1 and 32")
    pricing_basis = cost_policy.get("pricing_basis")
    pricing_ref = cost_policy.get("pricing_ref")
    if pricing_basis not in {"verified_rate_card", "user_cap"}:
        raise ValueError("unsupported pricing basis")
    if pricing_ref is not None:
        pricing_ref = _safe_text(pricing_ref, "pricing_ref", maximum=300)
    if cost_policy.get("reserve_before_dispatch", True) is not True:
        raise ValueError("budget policy must reserve before dispatch")
    unknown_action = cost_policy.get("unknown_actual_cost_action", "retain_reservation_and_pause")
    if not isinstance(unknown_action, str) or not unknown_action.strip():
        raise ValueError("unknown actual cost action must be a non-empty string")

    group_limits = {}
    for group in groups:
        if not isinstance(group, dict):
            raise ValueError("invalid quota group projection")
        group_id = _safe_text(group.get("id"), "quota_group", maximum=200)
        limit = group.get("max_in_flight")
        if type(limit) is not int or not 1 <= limit <= 32 or group_id in group_limits:
            raise ValueError("invalid or duplicate quota-group concurrency limit")
        group_limits[group_id] = limit
    route_limits = {}
    route_identity = {}
    external_metering = {}
    route_contracts = {}
    for route in routes:
        if not isinstance(route, dict):
            raise ValueError("invalid route projection")
        route_id = _safe_text(route.get("id"), "route_id", maximum=200)
        group_id = _safe_text(route.get("quota_group"), "quota_group", maximum=200)
        route_limit = route.get("max_in_flight")
        if (
            type(route_limit) is not int
            or not 1 <= route_limit <= 32
            or route_id in route_limits
            or group_id not in group_limits
        ):
            raise ValueError("invalid route concurrency limit or quota group")
        route_limits[route_id] = route_limit
        if "external_metering" in route:
            terms = route["external_metering"]
            if not isinstance(terms, dict) or set(terms) != {"pricing_ref", "max_usage_units"}:
                raise ValueError("invalid external route metering")
            maximum = terms["max_usage_units"]
            if maximum is not None and (type(maximum) is not int or maximum < 0):
                raise ValueError("invalid external usage bound")
            external_metering[route_id] = {
                "pricing_ref": _safe_text(terms["pricing_ref"], "pricing_ref", maximum=300),
                "max_usage_units": maximum,
            }
        route_identity[route_id] = {
            "quota_group": group_id,
            "provider_config_ref": _safe_text(
                route.get("provider_config_ref"), "provider_config_ref", maximum=200
            ),
            "model": _safe_text(route.get("model"), "model", maximum=200),
        }
        contract: dict[str, Any] = {"identity": route_identity[route_id]}
        if route_id in external_metering:
            contract["metering"] = external_metering[route_id]
        if "external_request_cap_micros" in route:
            per_request_cap = route["external_request_cap_micros"]
            if type(per_request_cap) is not int or per_request_cap < 0:
                raise ValueError("invalid external request cost bound")
            contract["external_request_cap_micros"] = per_request_cap
        tariff = route.get("external_tariff_sha256")
        if tariff is not None:
            if not isinstance(tariff, str) or re.fullmatch(r"[0-9a-f]{64}", tariff) is None:
                raise ValueError("invalid external tariff fingerprint")
            contract["external_tariff_sha256"] = tariff
        route_contracts[route_id] = contract
    raw_daily_cap = budget.get("max_daily_utc_cost")
    max_daily_utc_cost_micros = (
        None if raw_daily_cap is None else _cost_to_micros(raw_daily_cap, "max_daily_utc_cost")
    )
    snapshot_budget: dict[str, Any] = {
        "currency": currency,
        "max_cost_micros": _cost_to_micros(budget.get("max_cost"), "max_cost"),
        "max_requests": max_requests,
        "max_cost_per_attempt_micros": _cost_to_micros(
            budget.get("max_cost_per_attempt"), "max_cost_per_attempt"
        ),
    }
    if max_daily_utc_cost_micros is not None:
        snapshot_budget["max_daily_utc_cost_micros"] = max_daily_utc_cost_micros
    snapshot: dict[str, Any] = {
        "policy_id": policy_id,
        "policy_version": policy_version,
        "budget": snapshot_budget,
        "pricing_basis": pricing_basis,
        "pricing_ref": pricing_ref,
        "max_in_flight_total": max_in_flight_total,
        "quota_groups": [
            {"id": group_id, "max_in_flight": group_limits[group_id]} for group_id in group_limits
        ],
        "routes": [
            {
                "id": route_id,
                **route_identity[route_id],
                "max_in_flight": route_limits[route_id],
            }
            for route_id in route_limits
        ],
    }

    def snapshot_sha256() -> str:
        canonical = json.dumps(snapshot, sort_keys=True, ensure_ascii=True, separators=(",", ":"))
        return hashlib.sha256(canonical.encode("utf-8")).hexdigest()

    legacy_metering_snapshot = snapshot_sha256() if external_metering else None
    for route_snapshot in snapshot["routes"]:
        if route_snapshot["id"] in external_metering:
            route_snapshot["external_metering"] = external_metering[route_snapshot["id"]]
    return {
        "policy_id": policy_id,
        "policy_version": policy_version,
        "currency": currency,
        "pricing_basis": pricing_basis,
        "pricing_ref": pricing_ref,
        "max_cost_micros": _cost_to_micros(budget.get("max_cost"), "max_cost"),
        "max_requests": max_requests,
        "max_cost_per_attempt_micros": _cost_to_micros(
            budget.get("max_cost_per_attempt"), "max_cost_per_attempt"
        ),
        "max_daily_utc_cost_micros": max_daily_utc_cost_micros,
        "max_in_flight_total": max_in_flight_total,
        "group_limits_json": json.dumps(group_limits, sort_keys=True, separators=(",", ":")),
        "route_limits_json": json.dumps(route_limits, sort_keys=True, separators=(",", ":")),
        "route_identity": route_identity,
        "external_metering": external_metering,
        "route_contracts": route_contracts,
        "policy_snapshot_sha256": snapshot_sha256(),
        "legacy_metering_snapshot_sha256": legacy_metering_snapshot,
    }


def _canonical_safe_query(query: str) -> str:
    """Strip sensitive parameters while preserving valueless query flags without stray '='."""
    if not query:
        return ""
    safe_parts: list[str] = []
    for segment in query.split("&"):
        if not segment:
            continue
        parsed = parse_qsl(segment, keep_blank_values=True)
        if "=" in segment:
            for key, val in parsed:
                if not sensitive_query_parameter(key):
                    safe_parts.append(urlencode([(key, val)]))
        else:
            for key, _ in parsed:
                if not sensitive_query_parameter(key):
                    safe_parts.append(quote_plus(key))
    return "&".join(safe_parts)


def canonical_source_urls(value: object) -> list[str]:
    if not isinstance(value, (list, tuple)) or not value or len(value) > 20:
        raise ValueError("verified search receipt requires source URLs")
    result = []
    for raw_url in value:
        url = _safe_text(raw_url, "source URL", maximum=2048)
        try:
            parts = urlsplit(url)
            if (
                parts.scheme.lower() not in {"http", "https"}
                or not parts.hostname
                or parts.username is not None
                or parts.password is not None
            ):
                raise ValueError
            host = parts.netloc
            canonical = urlunsplit(
                (
                    parts.scheme.lower(),
                    host,
                    parts.path or "/",
                    _canonical_safe_query(parts.query),
                    "",
                )
            )
        except ValueError as source_error:
            raise ValueError("invalid source URL") from source_error
        if canonical not in result:
            result.append(canonical)
    if not result:
        raise ValueError("verified search receipt requires source URLs")
    return result


def sensitive_query_parameter(name: str) -> bool:
    normalized = re.sub(r"[^a-z0-9]", "", name.lower())
    exact_names = {
        "key",
        "apikey",
        "accesskey",
        "accesskeyid",
        "authorization",
        "auth",
        "clientsecret",
        "credential",
        "credentials",
        "password",
        "passwd",
        "secret",
        "sig",
        "signature",
        "token",
    }
    return (
        normalized in exact_names
        or normalized.startswith("auth")
        or normalized.endswith(("token", "signature", "secret", "credential", "password", "apikey"))
    )


def validate_timestamp(value: object, label: str) -> str:
    timestamp = _safe_text(value, label, maximum=80)
    parsed_value = timestamp[:-1] + "+00:00" if timestamp.endswith("Z") else timestamp
    try:
        parsed = datetime.fromisoformat(parsed_value)
    except ValueError as source_error:
        raise ValueError(f"invalid {label}") from source_error
    if parsed.tzinfo is None or parsed.utcoffset() is None:
        raise ValueError(f"invalid {label}")
    return timestamp


def validate_safe_identifier(value: object, label: str) -> str:
    if not isinstance(value, str) or not _SAFE_ID.fullmatch(value):
        raise ValueError(f"invalid {label}")
    return value


def validate_sha256(value: object, label: str) -> str:
    if not isinstance(value, str) or not _HEX_SHA256.fullmatch(value):
        raise ValueError(f"invalid {label}")
    return value


def canonical_bindings(source_binding_ref: str, source_binding_refs: Sequence[str]) -> str:
    """Freeze every entity binding; the singular ref is only the prompt anchor."""
    if (
        isinstance(source_binding_refs, (str, bytes))
        or not isinstance(source_binding_refs, (tuple, list))
        or not source_binding_refs
    ):
        raise ValueError("source_binding_refs must be a nonempty sequence")
    refs = []
    for ref in source_binding_refs:
        if not isinstance(ref, str) or not BINDING_ID.fullmatch(ref):
            raise ValueError("invalid source_binding_refs")
        refs.append(ref)
    if len(set(refs)) != len(refs) or source_binding_ref not in refs:
        raise ValueError("source_binding_refs must be unique and contain prompt anchor")
    return json.dumps(sorted(refs), ensure_ascii=True, separators=(",", ":"))


def validate_positive_number(value: object, label: str, *, maximum: float) -> float:
    if type(value) is not int and type(value) is not float:
        raise ValueError(f"invalid {label}")
    if not math.isfinite(value):
        raise ValueError(f"invalid {label}")
    number = float(value)
    if number <= 0 or number > maximum:
        raise ValueError(f"invalid {label}")
    return number
