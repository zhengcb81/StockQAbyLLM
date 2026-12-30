"""Bind original retrieved evidence to the issuer's declared scope and cutoff."""

from __future__ import annotations

import ipaddress
from datetime import date, datetime, timezone
from email.utils import parsedate_to_datetime
from typing import Any
from unicodedata import normalize
from urllib.parse import unquote, urlsplit

from src.interfaces.quick_scan_work_values import BudgetAdmissionError

MODEL_BUDGET_LABEL = "external_retrieval_v1"  # Internal budget label, never an answer model.


def _publication_date(value: Any) -> str | None:
    """Accept actual ISO/RFC dates, never a guessed first-ten-character prefix."""
    if not isinstance(value, str) or not 1 <= len(value) <= 100 or value != value.strip():
        return None
    try:
        if len(value) == 10:
            parsed = date.fromisoformat(value)
            return parsed.isoformat() if parsed.isoformat() == value else None
        try:
            instant = datetime.fromisoformat(value.replace("Z", "+00:00"))
        except ValueError:
            instant = parsedate_to_datetime(value)
        if instant.tzinfo is None:
            return None
        return instant.astimezone(timezone.utc).date().isoformat()
    except (TypeError, ValueError, OverflowError):
        return None


def _origin_binding(url: str, bindings: list[dict[str, Any]]) -> dict[str, Any] | None:
    """Use exact host and canonical path segments, not query target or suffix."""
    try:
        parts = urlsplit(url)
        if (
            parts.scheme != "https"
            or not parts.hostname
            or parts.username is not None
            or parts.password is not None
            or parts.port not in {None, 443}
        ):
            return None
        path = parts.path or "/"
        if (
            any(ord(c) < 33 or c in "\\%" for c in path)
            or "//" in path
            or any(part in {".", ".."} for part in path.split("/"))
        ):
            return None
    except ValueError:
        return None
    host = parts.hostname[4:] if parts.hostname.startswith("www.") else parts.hostname
    for binding in bindings:
        prefix = binding["path_prefix"]
        bound_host = binding["host"][4:] if binding["host"].startswith("www.") else binding["host"]
        if host == bound_host and (
            prefix == "/"
            or path == prefix
            or path.startswith(prefix if prefix.endswith("/") else prefix + "/")
        ):
            return binding
    return None


def _open_https_binding(url: str) -> dict[str, Any] | None:
    """Validate a safe HTTPS URL when no explicit entity domain bindings are declared."""
    try:
        parts = urlsplit(url)
        if (
            parts.scheme != "https"
            or not parts.hostname
            or parts.username is not None
            or parts.password is not None
            or parts.port not in {None, 443}
        ):
            return None
        path = parts.path or "/"
        if (
            any(ord(c) < 33 or c in "\\%" for c in path)
            or "//" in path
            or any(part in {".", ".."} for part in path.split("/"))
        ):
            return None
    except ValueError:
        return None
    host = parts.hostname[4:] if parts.hostname.startswith("www.") else parts.hostname
    return {
        "host": host,
        "path_prefix": "/",
        "binding_kind": "open_https",
        "source_ref": "unrestricted",
    }


def bind_external_candidate(
    entry: dict[str, Any], plan: dict[str, Any]
) -> tuple[dict[str, Any], dict[str, Any]] | None:
    bindings = plan.get("entity_domain_bindings") or []
    binding = (
        _origin_binding(entry["url"], bindings) if bindings else _open_https_binding(entry["url"])
    )
    published = _publication_date(entry.get("published_at"))
    if (
        binding is None
        or published is None
        or published > plan["information_as_of"]
        or not isinstance(entry.get("snippet"), str)
        or not entry["snippet"].strip()
    ):
        return None
    return dict(entry, entity_id=plan["entity_id"], published_at=published), binding


def external_identity_basis(context: dict) -> dict:
    # A query can serve several questions. The manifest binds all question
    # definitions; an individual question id/fingerprint is not a cache key.
    return {
        key: value
        for key, value in context["work_fingerprint"].items()
        if key not in {"question_id", "question_fingerprint", "routing_fingerprint", "generation"}
    }


def same_external_request(original: dict, requested: dict) -> bool:
    """Match the actual retrieval within its original work, including a fetch parent."""

    def query(plan: dict) -> str:
        term: str = plan["query"]
        if plan.get("operation") == "fetch":
            # The path and query string of the selected URL are case-sensitive.
            return term
        return " ".join(normalize("NFKC", term).split()).casefold()

    if original.get("operation", "search") != requested.get("operation", "search"):
        return False
    return query(original) == query(requested) and all(
        original.get(key) == requested.get(key)
        for key in ("locale", "information_as_of", "source_operation_id", "source_receipt_sha256")
    )


def external_outcome_pending(record: dict) -> bool:
    budget = record.get("budget")
    if (
        isinstance(budget, dict)
        and budget.get("status") == "settled"
        and budget.get("http_status_code") is None
    ):
        return False
    result = record["result"]
    return result is None or result["receipt"]["outcome"] == "unknown"


def assert_external_operation_reusable(record: dict, now: float) -> None:
    if external_outcome_pending(record):
        raise BudgetAdmissionError.for_rule("external_search_unresolved")
    result = record["result"]
    if result is None:
        raise BudgetAdmissionError.for_rule("external_search_failed")
    receipt = result["receipt"]
    if receipt["outcome"] != "response_available":
        raise BudgetAdmissionError.for_rule("external_search_failed")
    if receipt["parse_status"] != "ok" or not receipt["entries"]:
        raise BudgetAdmissionError.for_rule("external_evidence_insufficient")
    if now >= result["recorded_at"] + record["plan"]["ttl_seconds"]:
        raise BudgetAdmissionError.for_rule("external_search_stale_generation_required")


def validate_fetch_url(url: Any, *, allow_document_links: bool = False) -> str:
    """Only exact public HTTPS page URLs, never local/binary/document targets."""
    if (
        not isinstance(url, str)
        or not 1 <= len(url) <= 2000
        or any(ord(c) < 33 or c == "\\" for c in url)
    ):
        raise ValueError("unsafe_fetch_url")
    try:
        parts = urlsplit(url)
        host = parts.hostname
        if (
            parts.scheme != "https"
            or not host
            or parts.username is not None
            or parts.password is not None
            or parts.port not in {None, 443}
            or parts.fragment
            or "%" in parts.netloc
            or "." not in host
            or host.endswith(".")
            or host.endswith((".local", ".localhost", ".internal"))
        ):
            raise ValueError("unsafe_fetch_url")
        try:
            address = ipaddress.ip_address(host)
        except ValueError:
            address = None
        if address is not None:  # refuse all IP literals, including public ones
            raise ValueError("unsafe_fetch_url")
        path = unquote(parts.path).lower()
        if not allow_document_links and any(
            ext in unquote(url).lower()
            for ext in (
                ".pdf",
                ".doc",
                ".xls",
                ".ppt",
                ".zip",
                ".exe",
                ".png",
                ".jpg",
                ".jpeg",
                ".gif",
                ".mp4",
                ".bin",
            )
        ):
            raise ValueError("fetch_document_or_binary_forbidden")
        if any(part in {".", ".."} for part in path.split("/")):
            raise ValueError("unsafe_fetch_url")
    except (ValueError, UnicodeError) as source_error:
        raise ValueError("unsafe_fetch_url") from source_error
    return url
