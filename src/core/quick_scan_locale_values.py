"""Structural RFC 5646 tags used by frozen external plans."""

from __future__ import annotations

import re
from typing import Any

# RFC 5646 section 2.1 ABNF. Preserve the submitted tag. Case reflects
# convention, not validity, and section 4.4 sets no language-tag length cap.
_ALPHA = "[A-Za-z]"
_ALNUM = "[A-Za-z0-9]"
_LANGUAGE = rf"(?:{_ALPHA}{{2,3}}(?:-{_ALPHA}{{3}}){{0,3}}|{_ALPHA}{{4,8}})"
_SCRIPT = rf"{_ALPHA}{{4}}"
_REGION = rf"(?:{_ALPHA}{{2}}|[0-9]{{3}})"
_VARIANT = rf"(?:[0-9]{_ALNUM}{{3}}|{_ALNUM}{{5,8}})"
_EXTENSION = rf"[0-9A-WY-Za-wy-z](?:-{_ALNUM}{{2,8}})+"
_PRIVATE = rf"[xX](?:-{_ALNUM}{{1,8}})+"
_STANDARD = (
    rf"{_LANGUAGE}(?:-{_SCRIPT})?(?:-{_REGION})?"
    rf"(?:-{_VARIANT})*(?:-{_EXTENSION})*(?:-{_PRIVATE})?"
)
_LEGACY = (
    "en-gb-oed i-ami i-bnn i-default i-enochian i-hak i-klingon i-lux "
    "i-mingo i-navajo i-pwn i-tao i-tay i-tsu sgn-be-fr sgn-be-nl sgn-ch-de "
    "art-lojban cel-gaulish no-bok no-nyn zh-guoyu zh-hakka zh-min zh-min-nan zh-xiang"
).split()


def _ascii_folded_literal(value: str) -> str:
    return "".join(f"[{c.upper()}{c}]" if c.isalpha() else c for c in value)


_LEGACY_PATTERN = "|".join(map(_ascii_folded_literal, _LEGACY))
# JSON Schema pattern matches anywhere by default and a terminal '$' can
# match before a final newline. Anchor to true end across regex engines.
EXTERNAL_LOCALE_SCHEMA_PATTERN = rf"^(?:{_STANDARD}|{_PRIVATE}|{_LEGACY_PATTERN})(?![\s\S])"
_LANGUAGE_TAG = re.compile(EXTERNAL_LOCALE_SCHEMA_PATTERN)
_PARSED_STANDARD = re.compile(
    rf"(?P<language>{_LANGUAGE})(?:-(?P<script>{_SCRIPT}))?"
    rf"(?:-(?P<region>{_REGION}))?(?P<variants>(?:-{_VARIANT})*)"
    rf"(?:-{_EXTENSION})*(?:-{_PRIVATE})?"
)


def parse_external_locale(value: Any) -> dict[str, Any] | None:
    """Classify a structural tag without normalizing its frozen representation."""
    if not isinstance(value, str) or _LANGUAGE_TAG.fullmatch(value) is None:
        return None
    # Grandfathered/opaque private-use labels with no standard decomposition
    # stay valid in the plan. Don't invent language or geography for providers.
    match = _PARSED_STANDARD.fullmatch(value)
    if match is None:
        return {"language": None, "script": None, "region": None, "variants": ()}
    language = match["language"].split("-", 1)[0]
    script, region = match["script"], match["region"]
    return {
        "language": language.lower(),
        "script": script.title() if script else None,
        "region": region.upper() if region else None,
        "variants": tuple(match["variants"].lower().split("-")[1:]),
    }
