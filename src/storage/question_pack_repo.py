"""Native frozen question-pack, member and receipt queries."""

import hashlib
import json

from src.interfaces.model_resolution import model_resolution_sha256
from src.interfaces.quick_scan_work_values import (
    WorkConflictError,
    quick_scan_receipt_sha256,
)
from src.interfaces.quick_scan_work_values import validate_safe_identifier as _safe
from src.interfaces.quick_scan_work_values import validate_sha256 as _sha256
from src.storage.attempt_repo import response_record

_FINGERPRINT_FIELDS = (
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
COMMON_MEMBER_FIELDS = tuple(
    k
    for k in _FINGERPRINT_FIELDS
    if k not in {"question_id", "question_fingerprint", "routing_fingerprint", "generation"}
)


def canonical_pack(value):
    return json.dumps(
        value, ensure_ascii=False, sort_keys=True, separators=(",", ":"), allow_nan=False
    )


def pack_sha256(value):
    return hashlib.sha256(canonical_pack(value).encode("utf-8")).hexdigest()


def pack_member_fingerprint(item):
    return {key: item[key] for key in _FINGERPRINT_FIELDS}


def read_question_pack(connection, pack_id):
    header = connection.execute(
        "SELECT * FROM quick_scan_question_pack WHERE pack_id=?", (pack_id,)
    ).fetchone()
    if header is None:
        return None
    result = dict(header)
    members = [
        dict(row)
        for row in connection.execute(
            "SELECT * FROM quick_scan_question_pack_member WHERE pack_id=? ORDER BY ordinal",
            (pack_id,),
        )
    ]
    manifest = json.loads(result.pop("manifest_json"))
    expected = [
        {
            k: row[k]
            for k in (
                "ordinal",
                "work_item_id",
                "question_id",
                "attempt_id",
                "lease_epoch",
                "lease_token",
                "fingerprint_json",
            )
        }
        for row in members
    ]
    if (
        manifest != expected
        or pack_sha256(manifest) != result["manifest_sha256"]
        or len(members) != result["member_count"]
        or [row["ordinal"] for row in members] != list(range(len(members)))
    ):
        raise WorkConflictError("question pack immutable membership mismatch")
    result["members"] = members
    result["model_resolution"] = json.loads(result.pop("model_resolution_json"))
    _validate_frozen(connection, result)
    send = connection.execute(
        "SELECT * FROM quick_scan_question_pack_send WHERE pack_id=?", (pack_id,)
    ).fetchone()
    result.update(
        budget_attempt_id=None,
        intent_time=None,
        phase="prepared",
        physical_outcome=None,
        members_uncertain=False,
        execution_receipt=None,
        receipt_sha256=None,
    )
    if send is not None:
        result.update(
            budget_attempt_id=send["budget_attempt_id"],
            intent_time=send["intent_time"],
            phase="send_intent",
        )
    outcome = connection.execute(
        "SELECT * FROM quick_scan_question_pack_outcome WHERE pack_id=?", (pack_id,)
    ).fetchone()
    if outcome is not None:
        frozen_receipt = json.loads(outcome["receipt_json"])
        if quick_scan_receipt_sha256(frozen_receipt) != outcome["receipt_sha256"]:
            raise WorkConflictError("question pack physical receipt hash mismatch")
        result.update(
            physical_outcome=outcome["physical_outcome"],
            members_uncertain=bool(outcome["members_uncertain"]),
            phase=(
                "uncertain"
                if outcome["members_uncertain"] or outcome["physical_outcome"] == "unknown"
                else outcome["physical_outcome"]
            ),
            execution_receipt=json.loads(outcome["receipt_json"]),
            receipt_sha256=outcome["receipt_sha256"],
        )
        physical = connection.execute(
            "SELECT * FROM quick_scan_attempt_response WHERE attempt_id=?",
            (result["budget_attempt_id"],),
        ).fetchone()
        if physical is not None:
            physical_record = response_record(connection, physical)
            if "native_search_events" in physical_record:
                result["native_search_events"] = physical_record["native_search_events"]
                result["execution_receipt"]["web_search_calls"] = physical_record[
                    "native_search_events"
                ]
    return result


def _validate_frozen(connection, pack):
    for key in ("pack_id", "execution_attempt_id", "route_id", "provider", "model_requested"):
        _safe(pack[key], key)
    for key in (
        "prompt_sha256",
        "provider_prompt_sha256",
        "request_payload_sha256",
        "manifest_sha256",
    ):
        _sha256(pack[key], key)
    frozen_resolution_sha = model_resolution_sha256(pack["model_resolution"])
    common = None
    for member in pack["members"]:
        item = connection.execute(
            "SELECT * FROM work_item WHERE work_item_id=?", (member["work_item_id"],)
        ).fetchone()
        attempt = connection.execute(
            "SELECT * FROM attempt WHERE attempt_id=?", (member["attempt_id"],)
        ).fetchone()
        resolution = connection.execute(
            "SELECT policy_sha256 FROM quick_scan_attempt_resolution WHERE attempt_id=?",
            (member["attempt_id"],),
        ).fetchone()
        request_key = "REQ_" + pack_sha256(
            {
                "pack_id": pack["pack_id"],
                "work_item_id": member["work_item_id"],
                "ordinal": member["ordinal"],
                "payload_sha256": pack["request_payload_sha256"],
                "model_resolution": pack["model_resolution"],
            }
        )
        if (
            item is None
            or attempt is None
            or resolution is None
            or member["question_id"] != item["question_id"]
            or item["identity_state"] != "verified"
            or canonical_pack(pack_member_fingerprint(item)) != member["fingerprint_json"]
            or attempt["work_item_id"] != member["work_item_id"]
            or attempt["lease_epoch"] != member["lease_epoch"]
            or attempt["lease_token"] != member["lease_token"]
            or attempt["request_cache_key"] != request_key
            or any(
                attempt[k] != pack[k]
                for k in ("route_id", "provider", "model_requested", "prompt_sha256")
            )
            or resolution["policy_sha256"] != frozen_resolution_sha
        ):
            raise WorkConflictError("question pack frozen request/member identity mismatch")
        actual_common = {k: item[k] for k in COMMON_MEMBER_FIELDS}
        if common is not None and common != actual_common:
            raise WorkConflictError("question pack frozen company/scope mismatch")
        common = actual_common


def validate_pack_records(connection):
    for row in connection.execute("SELECT pack_id FROM quick_scan_question_pack"):
        pack = read_question_pack(connection, row["pack_id"])
        for member in pack["members"]:
            attempt = connection.execute(
                "SELECT * FROM attempt WHERE attempt_id=?", (member["attempt_id"],)
            ).fetchone()
            if attempt is None or attempt["work_item_id"] != member["work_item_id"]:
                raise ValueError("question pack logical attempt mismatch")
