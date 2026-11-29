"""Validate the originally registered owner refresh binding on its ledger."""

import copy
import hashlib
import json
import re
import sqlite3
from datetime import date, datetime
from typing import Any, Callable

from src.interfaces.quick_scan_work_values import WorkConflictError
from src.interfaces.sqlite_reader import SQLiteReadConnection
from src.storage.work_item_repo import read_work_item
from src.utils.quick_scan_work_control import project_owner_control

OriginalDecisionRead = Callable[[SQLiteReadConnection, sqlite3.Row], dict]


_KEYS = {
    "protocol",
    "subject_key",
    "perimeter_sha256",
    "decision_id",
    "anchor_version",
    "manifest_raw_sha256",
    "provider",
    "model",
    "information_cutoff",
    "request_identity_key",
    "target_generation",
    "question_id",
    "scope",
    "scope_id",
    "entity_id",
    "identity_revision",
}


def canonical(value: Any) -> str:
    return json.dumps(
        value,
        ensure_ascii=False,
        sort_keys=True,
        separators=(",", ":"),
        allow_nan=False,
    )


def sha(text: str) -> str:
    return hashlib.sha256(text.encode("utf-8")).hexdigest()


def ordered_targets(value, *, provider=None, model=None):
    """Validate immutable 1.6 wire data, never authenticate or grant permission."""
    fields = {"provider", "model", "route_id", "provider_config_ref", "quota_group"}
    if (
        not isinstance(value, list)
        or not 1 <= len(value) <= 16
        or any(
            not isinstance(row, dict)
            or set(row) != fields
            or any(
                not isinstance(item, str) or not 1 <= len(item) <= 160 or item != item.strip()
                for item in row.values()
            )
            for row in value
        )
    ):
        raise ValueError("owner_refresh_ordered_targets_invalid")
    if (
        len({row["route_id"] for row in value}) != len(value)
        or len({(row["provider_config_ref"], row["model"]) for row in value}) != len(value)
        or (provider is not None and value[0]["provider"] != provider)
        or (model is not None and value[0]["model"] != model)
    ):
        raise ValueError("owner_refresh_ordered_targets_invalid")
    return copy.deepcopy(value)


def normalize(binding: dict, item: dict) -> tuple[str, str]:
    subject_required = isinstance(binding, dict) and binding.get("protocol") in {
        "stockqa.owner_refresh_binding/2.0.0",
        "stockqa.owner_refresh_binding/3.0.0",
        "stockqa.owner_refresh_binding/4.0.0",
        "stockqa.owner_refresh_binding/5.0.0",
    }
    keys = _KEYS | {"subject_context_schema"} if subject_required else _KEYS
    ordered = (
        isinstance(binding, dict)
        and binding.get("protocol") == "stockqa.owner_refresh_binding/5.0.0"
    )
    if ordered:
        keys |= {"ordered_route_targets"}
    controlled = isinstance(binding, dict) and binding.get("protocol") in {
        "stockqa.owner_refresh_binding/3.0.0",
        "stockqa.owner_refresh_binding/4.0.0",
    }
    if controlled:
        keys = keys | {"owner_control"}
    if not isinstance(binding, dict) or set(binding) != keys:
        raise ValueError("owner_refresh_binding_invalid")
    if binding["protocol"] not in {
        "stockqa.owner_refresh_binding/1.0.0",
        "stockqa.owner_refresh_binding/2.0.0",
        "stockqa.owner_refresh_binding/3.0.0",
        "stockqa.owner_refresh_binding/4.0.0",
        "stockqa.owner_refresh_binding/5.0.0",
    }:
        raise ValueError("owner_refresh_binding_invalid")
    if (
        subject_required
        and binding["subject_context_schema"] != "stockqa.quick_scan_observation_context/2.0.0"
    ):
        raise ValueError("owner_refresh_subject_context_version_invalid")
    if any(
        not isinstance(binding[k], str) or not binding[k] or len(binding[k]) > 256
        for k in keys
        - {
            "anchor_version",
            "target_generation",
            "identity_revision",
            "owner_control",
            "ordered_route_targets",
        }
    ):
        raise ValueError("owner_refresh_binding_invalid")
    for key in ("anchor_version", "target_generation", "identity_revision"):
        if type(binding[key]) is not int or binding[key] < 1:
            raise ValueError("owner_refresh_binding_invalid")
    for key in ("perimeter_sha256", "manifest_raw_sha256"):
        if not re.fullmatch(r"[a-f0-9]{64}", binding[key]):
            raise ValueError("owner_refresh_binding_invalid")
    if not re.fullmatch(r"route_[a-f0-9]{64}", binding["decision_id"]):
        raise ValueError("owner_refresh_binding_invalid")
    date.fromisoformat(binding["information_cutoff"])
    for key in ("entity_id", "question_id", "scope", "scope_id", "identity_revision"):
        if binding[key] != item[key]:
            raise ValueError("owner_refresh_binding_item_mismatch")
    if binding["target_generation"] != item["generation"]:
        raise ValueError("owner_refresh_binding_item_mismatch")
    if ordered:
        ordered_targets(
            binding["ordered_route_targets"], provider=binding["provider"], model=binding["model"]
        )
    if controlled and (
        not isinstance(binding["owner_control"], dict)
        or ("comparison_target" in binding["owner_control"])
        != (binding["protocol"] == "stockqa.owner_refresh_binding/4.0.0")
    ):
        raise ValueError("owner_refresh_binding_invalid")
    text = canonical(binding)
    return text, sha(text)


def read_owner_binding(
    connection: SQLiteReadConnection,
    work_item_id: str,
    *,
    read_original_decision: OriginalDecisionRead,
) -> dict | None:
    row = connection.execute(
        "SELECT * FROM quick_scan_owner_refresh_binding WHERE work_item_id=?",
        (work_item_id,),
    ).fetchone()
    if row is None:
        return None
    try:
        binding = json.loads(row["binding_json"])
        item = dict(
            connection.execute(
                "SELECT * FROM work_item WHERE work_item_id=?", (work_item_id,)
            ).fetchone()
        )
        text, digest = normalize(binding, item)
    except (ValueError, TypeError, KeyError) as error:
        raise ValueError("owner_refresh_binding_corrupted") from error
    if (
        text != row["binding_json"]
        or digest != row["binding_sha256"]
        or row["binding_key"] != "ORF_" + digest
    ):
        raise ValueError("owner_refresh_binding_corrupted")
    if binding["protocol"] in {
        "stockqa.owner_refresh_binding/3.0.0",
        "stockqa.owner_refresh_binding/4.0.0",
    }:
        verify_native_control(
            connection, item, binding, read_original_decision=read_original_decision
        )
    return {
        "binding_key": row["binding_key"],
        "binding": binding,
        "binding_sha256": digest,
    }


def verify_native_control(
    connection,
    item,
    binding,
    *,
    read_original_decision: OriginalDecisionRead,
    now=None,
    require_ready=False,
):
    """Integrity/readiness from the original immutable decision, not JSON authority.

    The trusted admission/runner separately rechecks current owner permissions.
    This function runs in their existing ledger transaction and never migrates,
    allocates work, rewrites an old result or grants permission by itself.
    """
    control = binding["owner_control"]
    try:
        row = connection.execute(
            "SELECT * FROM quick_scan_owner_work_decision WHERE decision_id=?",
            (control["decision_id"],),
        ).fetchone()
        if row is None:
            raise ValueError("native_decision_missing")
        source = dict(read_work_item(connection, row["work_item_id"]))
        if source["generation"] + 1 != item["generation"] or any(
            item[k] != source[k] for k in ("entity_id", "question_id", "scope", "scope_id")
        ):
            raise ValueError("native_scope_mismatch")
        # Only an earlier generation can be a source. Check this before the
        # source's native evidence can follow any of its own recorded bindings.
        document = read_original_decision(connection, row)
        target_version = binding["protocol"] == "stockqa.owner_refresh_binding/4.0.0"
        checkpoint_recovery = document["request"].get("purpose") == "retry_unusable_checkpoint"
        if (
            document["protocol"]
            != "stockqa.owner_work_decision/"
            + ("1.1.0" if target_version else "1.2.0" if checkpoint_recovery else "1.0.0")
            or target_version
            and checkpoint_recovery
        ):
            raise ValueError("native_control_dialect_mismatch")
        subject = document["request"]["physical"]["subject_binding"]["subject_ref"]
        if (
            binding["subject_key"]
            != subject["analysis_subject_id"] + "@" + str(subject["analysis_subject_revision"])
            or binding["perimeter_sha256"] != subject["perimeter_sha256"]
            or binding["identity_revision"]
            != document["request"]["physical"]["subject_binding"]["identity_revision"]
        ):
            raise ValueError("native_scope_mismatch")
        read_clock = datetime.fromisoformat(
            document["decided_at"].replace("Z", "+00:00")
        ).timestamp()
        projection = project_owner_control(
            document,
            source_work=source,
            subject_ref=subject,
            provider=binding["provider"],
            model=binding["model"],
            now=now if require_ready else read_clock,
            cohort_id=control["cohort_id"],
            historical_binding=True,
        )
        if (
            canonical(projection["owner_control"]) != canonical(control)
            or item["generation"] != control["target_generation"]
        ):
            raise ValueError("native_projection_mismatch")
    except (ValueError, TypeError, KeyError) as error:
        raise WorkConflictError("owner_refresh_native_control_mismatch") from error
    if require_ready and projection["decision"] == "historical_source_delivered":
        raise WorkConflictError("owner_refresh_original_source_already_delivered")
    if require_ready and (
        projection["decision"] != "dispatch_new_generation"
        or projection["generation"] != item["generation"]
    ):
        raise WorkConflictError("owner_refresh_control_not_ready")
    return source
