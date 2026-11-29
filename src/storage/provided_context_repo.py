"""Read provided-source lineage from its original native intent and work."""

import json

from src.interfaces.provided_context_values import (
    PROVIDED_MEMBER_FIELDS,
    validate_provided_sources,
)
from src.interfaces.research_intent_codec import encode_intent as _encode
from src.interfaces.research_intent_codec import hash_intent as _hash


def read_provided_sources(connection, *, work_item_id, attempt_id, receipt, read_original_binding):
    """Rebuild only from the original immutable join anchored in its receipt."""
    anchor = receipt.get("research_intent_binding_sha256")
    if anchor is None:
        return []
    rows = connection.execute(
        "SELECT * FROM quick_scan_research_intent WHERE binding_sha256=?", (anchor,)
    ).fetchall()
    if len(rows) != 1:
        raise ValueError("provided_context_original_intent_missing")
    row = rows[0]
    encoded = row["provided_context_json"] if "provided_context_json" in row.keys() else None
    if encoded is None:
        return []  # Old research intents retain their original exact receipt.
    context = json.loads(encoded)
    members = json.loads(row["work_item_ids_json"])
    binding = {
        k: row[k]
        for k in ("task_sha256", "intent_sha256", "native_attempt_id", "request_payload_sha256")
    }
    binding.update(work_item_ids=members, provided_context_sha256=_hash(context))
    if (
        _encode(context) != encoded
        or _encode(members) != row["work_item_ids_json"]
        or _hash(binding) != anchor
    ):
        raise ValueError("provided_context_original_binding_corrupt")
    if (
        context.get("schema") != "stockqa.provided_context/1.0.0"
        or set(context["members"]) != set(members)
        or work_item_id not in members
    ):
        raise ValueError("provided_context_work_member_mismatch")
    if receipt.get("request_payload_sha256") != row["request_payload_sha256"]:
        raise ValueError("provided_context_original_request_mismatch")
    single = connection.execute(
        "SELECT work_item_id FROM attempt WHERE attempt_id=?", (row["native_attempt_id"],)
    ).fetchone()
    if single is not None:
        if attempt_id != row["native_attempt_id"]:
            raise ValueError("provided_context_original_attempt_mismatch")
        actual_members = [single[0]]
    else:
        packed = connection.execute(
            "SELECT m.work_item_id,m.attempt_id FROM quick_scan_question_pack_member m JOIN quick_scan_question_pack_send s USING(pack_id) WHERE s.budget_attempt_id=?",
            (row["native_attempt_id"],),
        ).fetchall()
        actual_members = sorted(r["work_item_id"] for r in packed)
        if not any(
            r["work_item_id"] == work_item_id
            and attempt_id in {r["attempt_id"], row["native_attempt_id"]}
            for r in packed
        ):
            raise ValueError("provided_context_original_attempt_mismatch")
    if members != actual_members:
        raise ValueError("provided_context_original_members_mismatch")
    item = connection.execute(
        "SELECT * FROM work_item WHERE work_item_id=?", (work_item_id,)
    ).fetchone()
    owner = read_original_binding(connection, work_item_id)
    expected = context["members"][work_item_id]
    if (
        item is None
        or owner is None
        or any(item[k] != expected[k] for k in PROVIDED_MEMBER_FIELDS)
        or owner["binding_sha256"] != expected["owner_binding_sha256"]
    ):
        raise ValueError("provided_context_original_subject_changed")
    subject = context["subject_ref"]
    if (
        owner["binding"]["information_cutoff"] != context["information_cutoff"]
        or owner["binding"]["perimeter_sha256"] != subject["perimeter_sha256"]
        or owner["binding"]["subject_key"]
        != subject["analysis_subject_id"] + "@" + str(subject["analysis_subject_revision"])
    ):
        raise ValueError("provided_context_original_cutoff_or_subject_changed")
    return validate_provided_sources(context["records"], context["information_cutoff"])
