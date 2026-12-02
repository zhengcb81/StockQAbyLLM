"""Pure RFC 5646 language-tag values shared by plan admission and adapters.

Plan validation and the vendor adapters consume the same parser, so a saved
plan and the wire request cannot disagree about label semantics. No I/O.
"""

from __future__ import annotations

import re
from typing import Any

# Well-formed langtag subset for frozen external plans (RFC 5646 section 2.1):
# language ["-" script] ["-" region] *("-" variant). Canonical casing only:
# lower-case language (2-8 alpha per RFC ABNF), title-case script (4 alpha),
# ISO 3166 alpha-2 or UN M49 three-digit region, and lower-case variants.
# Extensions and private-use subtags stay outside the frozen plan grammar.
# The 35-character ceiling follows the RFC 5646 section 4.4 recommendation.
_EXTERNAL_LANGTAG = re.compile(
    r"[a-z]{2,8}"
    r"(?:-[A-Z][a-z]{3})?"
    r"(?:-(?:[A-Z]{2}|[0-9]{3}))?"
    r"(?:-(?:[0-9][a-z0-9]{3}|[a-z0-9]{5,8}))*"
)
_EXTERNAL_LANGTAG_MAX_LENGTH = 35

_SCRIPT = re.compile(r"[A-Z][a-z]{3}")
_REGION = re.compile(r"[A-Z]{2}|[0-9]{3}")


def parse_external_locale(value: Any) -> dict[str, Any] | None:
    """Return subtag roles for a well-formed tag, else None. Never rewrites.

    The caller's original label is kept verbatim wherever it is stored; this
    parser only classifies the subtags so adapters can express them per their
    own vendor fields.
    """
    if (
        not isinstance(value, str)
        or len(value) > _EXTERNAL_LANGTAG_MAX_LENGTH
        or _EXTERNAL_LANGTAG.fullmatch(value) is None
    ):
        return None
    parts = value.split("-")
    tag: dict[str, Any] = {
        "language": parts[0],
        "script": None,
        "region": None,
        "variants": (),
    }
    index = 1
    if index < len(parts) and _SCRIPT.fullmatch(parts[index]) is not None:
        tag["script"] = parts[index]
        index += 1
    if index < len(parts) and _REGION.fullmatch(parts[index]) is not None:
        tag["region"] = parts[index]
        index += 1
    tag["variants"] = tuple(parts[index:])
    return tag
