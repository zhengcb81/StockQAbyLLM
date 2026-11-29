"""Immutable source and member validation shared by send and historical reads."""

from datetime import date

from src.interfaces.quick_scan_work_values import (
    canonical_source_urls as _canonical_source_urls,
)
from src.interfaces.quick_scan_work_values import validate_sha256 as _sha256

PROVIDED_MEMBER_FIELDS = (
    "entity_id",
    "question_id",
    "generation",
    "scope",
    "scope_id",
    "identity_revision",
    "identity_snapshot_sha256",
)
_SOURCE_FIELDS = (
    "evidence_id",
    "source_url",
    "published_at",
    "period_start",
    "period_end",
    "excerpt_sha256",
)


def validate_provided_sources(records, cutoff):
    boundary = date.fromisoformat(cutoff)
    result = []
    ids = set()
    for record in records:
        if not isinstance(record, dict) or not set(_SOURCE_FIELDS) <= set(record):
            raise ValueError("provided_context_source_invalid")
        if (
            not isinstance(record["evidence_id"], str)
            or not record["evidence_id"]
            or record["evidence_id"] in ids
        ):
            raise ValueError("provided_context_evidence_id_invalid")
        ids.add(record["evidence_id"])
        _sha256(record["excerpt_sha256"], "provided excerpt hash")
        _canonical_source_urls([record["source_url"]])
        for field in ("published_at", "period_start", "period_end"):
            if record[field] is not None:
                parsed_date = date.fromisoformat(record[field])
                if field == "published_at" and parsed_date > boundary:
                    raise ValueError("provided_context_future_date")
        if (
            record["period_start"]
            and record["period_end"]
            and record["period_start"] > record["period_end"]
        ):
            raise ValueError("provided_context_period_invalid")
        result.append(
            dict(origin="provided_context", **{key: record[key] for key in _SOURCE_FIELDS})
        )
    return result
