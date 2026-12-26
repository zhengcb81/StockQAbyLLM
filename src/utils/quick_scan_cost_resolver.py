"""Resolve provider-reported quick-scan usage against an explicit local rate card.

Rate cards are user-maintained, versioned inputs. This module deliberately does
not fetch prices, infer account billing modes, or fall back to generic estimates.
"""

from __future__ import annotations

import json
from datetime import date
from decimal import Decimal, InvalidOperation
from pathlib import Path
from typing import Any, Dict, Optional

from src.config.quick_scan_search_policy import (
    assert_policy_frozen,
    execution_query_plans,
)
from src.interfaces.quick_scan_work_values import cost_to_micros

_RATE_FIELDS = (
    "input_per_million_tokens",
    "cached_input_per_million_tokens",
    "cache_creation_input_per_million_tokens",
    "output_per_million_tokens",
    "search_tool_call",
)
_USAGE_FIELDS = (
    "input_tokens",
    "cached_input_tokens",
    "cache_creation_input_tokens",
    "output_tokens",
    "reasoning_output_tokens",
    "search_tool_calls",
)


def _text(value: Any, field: str, maximum: int = 300) -> str:
    if (
        not isinstance(value, str)
        or not value.strip()
        or len(value) > maximum
        or any(ord(char) < 32 for char in value)
    ):
        raise ValueError(f"invalid rate-card {field}")
    return value.strip()


def _decimal(value: Any, field: str) -> Decimal:
    if type(value) not in (int, str, Decimal):
        raise ValueError(f"invalid rate-card {field}")
    try:
        result = value if isinstance(value, Decimal) else Decimal(str(value))
    except (InvalidOperation, ValueError) as source_error:
        raise ValueError(f"invalid rate-card {field}") from source_error
    if not result.is_finite() or result < 0:
        raise ValueError(f"invalid rate-card {field}")
    parts = result.as_tuple()
    exponent = parts.exponent
    if not isinstance(exponent, int):
        raise ValueError(f"invalid rate-card {field}")
    if len(parts.digits) > 100 or abs(exponent) > 100:
        raise ValueError(f"rate-card {field} exceeds the exact decimal precision limit")
    return result


def _exact_decimal_sum(terms: list[tuple[int, int]]) -> Decimal:
    """Sum integer-coefficient decimal terms without using the active context."""
    nonzero = [(coefficient, exponent) for coefficient, exponent in terms if coefficient]
    if not nonzero:
        return Decimal(0)
    exponent = min(term_exponent for _, term_exponent in nonzero)
    coefficient = sum(
        term_coefficient * (10 ** (term_exponent - exponent))
        for term_coefficient, term_exponent in nonzero
    )
    digits = tuple(int(character) for character in str(coefficient))
    return Decimal((0, digits, exponent))


def _coefficient(value: Decimal) -> tuple[int, int]:
    parts = value.as_tuple()
    return int("".join(str(digit) for digit in parts.digits)), int(parts.exponent)


_CONFIRMED_REFUSAL_429_CODES = frozenset(
    {
        "insufficient_quota",
        "quota_exceeded",
        "billing_hard_limit_reached",
        "account_quota_exceeded",
        "insufficient_funds",
        "rate_limit_exceeded",
        "too_many_requests",
        "rate_limited",
    }
)


def _is_confirmed_pre_inference_refusal(receipt: Dict[str, Any]) -> bool:
    status = receipt.get("http_status_code")
    if status in (401, 402, 403, 404):
        return True
    if status == 429 and receipt.get("provider_error_code") in _CONFIRMED_REFUSAL_429_CODES:
        return True
    return False


class QuickScanCostResolver:
    """Callable cost resolver used by the durable Q09 transport gate."""

    def __init__(self, rate_cards_path: Path | str, policy: dict):
        self.path = Path(rate_cards_path)
        cost_policy = policy.get("cost_policy") if isinstance(policy, dict) else None
        budget = policy.get("budget") if isinstance(policy, dict) else None
        self.pricing_ref = cost_policy.get("pricing_ref") if isinstance(cost_policy, dict) else None
        self.currency = budget.get("currency") if isinstance(budget, dict) else None
        self.pricing_basis = (
            cost_policy.get("pricing_basis") if isinstance(cost_policy, dict) else None
        )
        self._cards = self._load_cards()

    @property
    def has_pricing_reference(self) -> bool:
        return any(card["pricing_ref"] == self.pricing_ref for card in self._cards)

    def _load_cards(self) -> tuple[dict, ...]:
        if not self.path.exists():
            return ()
        try:
            payload = json.loads(self.path.read_text(encoding="utf-8"), parse_float=Decimal)
        except (OSError, UnicodeError, json.JSONDecodeError) as error:
            raise ValueError("quick-scan rate-card file cannot be read") from error
        if (
            not isinstance(payload, dict)
            or set(payload) != {"schema_version", "rate_cards"}
            or payload.get("schema_version") != "1.0.0"
            or not isinstance(payload.get("rate_cards"), list)
        ):
            raise ValueError("quick-scan rate-card file has an unsupported shape")

        cards = []
        seen = set()
        expected_card_fields = {
            "pricing_ref",
            "provider",
            "model",
            "currency",
            "source_ref",
            "source_checked_at",
            "rates",
        }
        for index, raw in enumerate(payload["rate_cards"]):
            if not isinstance(raw, dict) or set(raw) != expected_card_fields:
                raise ValueError(f"rate_cards[{index}] has an unsupported shape")
            card: dict[str, Any] = {
                key: _text(raw[key], f"rate_cards[{index}].{key}")
                for key in (
                    "pricing_ref",
                    "provider",
                    "model",
                    "currency",
                    "source_ref",
                    "source_checked_at",
                )
            }
            if (
                len(card["currency"]) != 3
                or not card["currency"].isalpha()
                or not card["currency"].isupper()
            ):
                raise ValueError(f"rate_cards[{index}].currency must be three uppercase letters")
            try:
                date.fromisoformat(card["source_checked_at"])
            except ValueError as source_error:
                raise ValueError(
                    f"rate_cards[{index}].source_checked_at must be an ISO date"
                ) from source_error
            rates = raw["rates"]
            if not isinstance(rates, dict) or set(rates) != set(_RATE_FIELDS):
                raise ValueError(f"rate_cards[{index}].rates has an unsupported shape")
            card["rates"] = {
                field: _decimal(rates[field], f"rate_cards[{index}].rates.{field}")
                for field in _RATE_FIELDS
            }
            key = (card["pricing_ref"], card["provider"], card["model"])
            if key in seen:
                raise ValueError("duplicate quick-scan rate-card identity")
            seen.add(key)
            cards.append(card)
        return tuple(cards)

    def __call__(self, receipt: Dict[str, Any]) -> Optional[dict]:
        if (
            self.pricing_basis != "verified_rate_card"
            or not isinstance(self.pricing_ref, str)
            or not isinstance(self.currency, str)
            or not isinstance(receipt, dict)
        ):
            return None
        provider = receipt.get("provider")
        usage = receipt.get("usage")
        is_confirmed_refusal = (
            _is_confirmed_pre_inference_refusal(receipt)
            and usage is None
            and not receipt.get("usage_reported_unparseable")
        )
        model = receipt.get("actual_model")
        if not isinstance(model, str) and is_confirmed_refusal:
            model = receipt.get("requested_model")
        if not isinstance(provider, str) or not isinstance(model, str):
            return None
        card = next(
            (
                item
                for item in self._cards
                if item["pricing_ref"] == self.pricing_ref
                and item["provider"] == provider
                and item["model"] == model
                and item["currency"] == self.currency
            ),
            None,
        )
        if card is None:
            return None
        if is_confirmed_refusal:
            return {
                "actual_cost": Decimal("0"),
                "pricing_ref": self.pricing_ref,
                "source_ref": card["source_ref"],
            }
        if not isinstance(usage, dict):
            return None
        if usage.get("schema") != "quick-scan-usage-v1" or set(usage) != {
            "schema",
            *_USAGE_FIELDS,
        }:
            return None
        if any(type(usage[field]) is not int or usage[field] < 0 for field in _USAGE_FIELDS):
            return None
        if usage["reasoning_output_tokens"] > usage["output_tokens"]:
            return None

        rates = card["rates"]
        terms = []
        for usage_field, rate_field in (
            ("input_tokens", "input_per_million_tokens"),
            ("cached_input_tokens", "cached_input_per_million_tokens"),
            ("cache_creation_input_tokens", "cache_creation_input_per_million_tokens"),
            ("output_tokens", "output_per_million_tokens"),
        ):
            coefficient, exponent = _coefficient(rates[rate_field])
            if usage[usage_field] and coefficient:
                # Per-million token prices become currency units by shifting six places.
                terms.append((usage[usage_field] * coefficient, exponent - 6))
        search_coefficient, search_exponent = _coefficient(rates["search_tool_call"])
        if usage["search_tool_calls"] and search_coefficient:
            terms.append((usage["search_tool_calls"] * search_coefficient, search_exponent))
        total = _exact_decimal_sum(terms)
        return {
            "actual_cost": total,
            "pricing_ref": self.pricing_ref,
            "source_ref": card["source_ref"],
        }


class ExternalSearchCostResolver:
    """Price observed external HTTP/usage, never inferred retries or free errors.

    The coordinator calls this directly for its linked retrieval operation; it
    must not masquerade as a native model receipt or reuse native pricing_ref.
    Verified upper bounds are admission limits, not measured usage. Observed
    over-bound usage is still priced honestly for the existing budget to pause.
    """

    def __init__(self, policy: Any) -> None:
        execution_query_plans(policy)
        self.policy = policy

    def verify_recorded_charge(self, record: dict) -> None:
        """Verify any price or prepaid proof present; the original receipt can precede an invoice."""
        result = record["result"]
        receipt = result["receipt"]
        if record.get("quota_accounting") is not None:
            route = next(r for r in self.policy.routes if r["route_id"] == receipt["route_id"])
            if (
                "prepaid_quota" not in route
                or record["context"]["search_policy_sha256"] != self.policy.policy_sha256
            ):
                raise ValueError("quota proof does not match frozen policy")
            return
        charge = result["charge"]
        if charge == {"actual_cost_micros": None, "cost_source_ref": None}:
            return
        price = self(receipt)
        if price is None or charge != {
            "actual_cost_micros": cost_to_micros(
                price["actual_cost"], "actual_cost", allow_zero=True
            ),
            "cost_source_ref": price["source_ref"],
        }:
            raise ValueError("external pricing proof does not match the frozen policy")

    def __call__(self, receipt: Dict[str, Any]) -> Optional[dict]:
        assert_policy_frozen(self.policy)
        if not isinstance(receipt, dict) or receipt.get("origin") != "external":
            return None
        route = next(
            (
                item
                for item in self.policy.routes
                if item["route_id"] == receipt.get("route_id")
                and item["route_id"] in self.policy.admitted
            ),
            None,
        )
        if (
            route is None
            or route["kind"] != receipt.get("route_kind")
            or type(receipt.get("http_request_count")) is not int
            or receipt["http_request_count"] != 1
        ):
            return None
        status, outcome = receipt.get("http_status_code"), receipt.get("outcome")
        if (
            type(status) is not int
            or not 100 <= status <= 599
            or outcome not in {"response_available", "confirmed_failure", "unknown"}
        ):
            return None
        if (outcome == "response_available" and not 200 <= status < 300) or (
            outcome == "confirmed_failure"
            and status
            not in (
                {400, 401, 402, 403, 404, 408, 413, 429, 500, 504}
                if route["kind"].startswith("deepseek_")
                else {401, 403, 404, 429}
            )
        ):
            return None
        metering, pricing = route["metering"], route["pricing"]
        charge_policy = metering["charge_policy"]
        if charge_policy == "prepaid_quota":
            return None  # Credits are accounted by the native journal, never cash.
        micros = None
        if charge_policy == "all_http_requests":
            micros = pricing["unit_cost_micros"]
        elif charge_policy == "successful_search_only":
            if outcome == "response_available" and receipt.get("parse_status") in {"ok", "empty"}:
                micros = pricing["unit_cost_micros"]
            elif outcome == "confirmed_failure":
                micros = metering["rejected_request_cost_micros"]
        elif charge_policy == "successful_nonempty_only":
            if outcome == "response_available" and receipt.get("parse_status") in {"ok", "empty"}:
                count = receipt.get("provider_result_count")
                if type(count) is int and count >= 0:
                    micros = pricing["unit_cost_micros"] if count else 0
            elif outcome == "confirmed_failure":
                micros = metering["rejected_request_cost_micros"]
        elif charge_policy == "provider_usage":
            usage = receipt.get("usage")
            if (
                isinstance(usage, dict)
                and set(usage) == {"schema", "unit", "count"}
                and usage["schema"] == "stockqa.external_search_usage/1.0.0"
                and usage["unit"] == metering["usage_unit"]
                and type(usage["count"]) is int
                and 0 <= usage["count"] <= 9_223_372_036_854_775_807
            ):
                micros = usage["count"] * pricing["unit_cost_micros"]
        if micros is None or micros > 9_223_372_036_854_775_807:
            return None
        return {
            "actual_cost": _exact_decimal_sum([(micros, -6)]),
            "pricing_ref": metering["pricing_ref"],
            "source_ref": metering["source_ref"],
        }
