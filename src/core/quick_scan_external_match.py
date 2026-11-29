"""Bind original retrieved evidence to the issuer's declared scope and cutoff."""

from __future__ import annotations

from datetime import date, datetime, timezone
from email.utils import parsedate_to_datetime
from typing import Any
from urllib.parse import urlsplit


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


def bind_external_candidate(
    entry: dict[str, Any], plan: dict[str, Any]
) -> tuple[dict[str, Any], dict[str, Any]] | None:
    binding = _origin_binding(entry["url"], plan["entity_domain_bindings"])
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
