"""Explicit owner acceptance of retained budget-only exposure, never settlement.

The original budget table remains the sole cost/request ledger. Hashes provide
integrity, not authority. Current fixed native owner policy is read before quote; its final original
confirmation and current checks still authorize every POST. No standalone
installation grant or second ledger is created.
"""

from __future__ import annotations

import copy
import json
import re
from datetime import datetime, timezone
from pathlib import Path
from typing import cast

from src.interfaces.owner_continuation_values import ATTEMPT_FIELDS as ATTEMPT_FIELDS
from src.interfaces.owner_continuation_values import (
    NO_EXTERNAL_SEARCH_POLICY as NO_EXTERNAL_SEARCH_POLICY,
)
from src.interfaces.owner_continuation_values import canonical as canonical
from src.interfaces.owner_continuation_values import digest as digest
from src.interfaces.owner_continuation_values import parse_exposure_utc
from src.interfaces.owner_continuation_values import parse_exposure_utc as _utc
from src.interfaces.owner_continuation_values import validate_exposure_integer
from src.interfaces.owner_continuation_values import (
    validate_exposure_integer as _integer,
)
from src.interfaces.owner_continuation_values import validate_exposure_sha
from src.interfaces.owner_continuation_values import validate_exposure_sha as _sha
from src.interfaces.owner_continuation_values import validate_exposure_text
from src.interfaces.owner_continuation_values import validate_exposure_text as _text
from src.interfaces.quick_scan_owner_refresh import QuickScanOwnerRefreshPort
from src.interfaces.quick_scan_work_values import budget_policy_projection
from src.storage.budget_ledger_repo import read_budget_policy
from src.storage.owner_exposure_repo import (
    available_owner_linkage,
    has_original_intent_link,
    historical_exposure_snapshot,
    owner_ledger_path,
    read_dispatch_only_totals,
    read_exposure_attempt,
    read_native_send_members,
    read_original_pack_send,
    read_physical_send_ids,
    read_retained_money,
    register_allocation,
    registered_cells_for_acceptance,
    registered_cells_for_confirmation,
    registered_cells_in_policy,
)
from src.storage.sqlite_engine import ReadOnlySQLiteEngine
from src.storage.work_schema_external import DDL_V24_ADDITIONS as DDL_V24_ADDITIONS
from src.storage.work_schema_program import validate_read_only_layout
from src.utils.quick_scan_refresh_authority_scope import current_refresh_owner


def future_request_core(request):
    if (
        not isinstance(request, dict)
        or request.get("protocol") not in {"iqs.refresh_request/1.4.0", "iqs.refresh_request/1.5.0"}
        or "continuation_review_ref" in request
    ):
        raise ValueError("owner_exposure_request_dialect_invalid")
    result = copy.deepcopy(request)
    result.pop("continuation_decision_ref", None)
    return result


def _fresh_exposure_snapshot(path, policy, *, owner_ack_ref):
    """Owner-explicit fresh budget: zero retained attempts, no prior cash state."""
    if not isinstance(owner_ack_ref, str) or not owner_ack_ref.strip():
        raise ValueError("owner_exposure_fresh_ack_required")
    normalized = budget_policy_projection(policy)
    with historical_exposure_snapshot(path) as db:
        stored = read_budget_policy(db, normalized["policy_id"])
        if (
            stored is None
            or stored["policy_snapshot_sha256"] != normalized["policy_snapshot_sha256"]
        ):
            raise ValueError("owner_exposure_policy_changed")
        totals, spend = read_dispatch_only_totals(db, normalized["policy_id"])
        if totals[0] != 0 or totals[1] != 0:
            raise ValueError("owner_exposure_fresh_budget_not_empty")
        if spend[0] + spend[1] > normalized["max_cost_micros"]:
            raise ValueError("owner_exposure_fresh_budget_not_empty")
        return {
            "protocol": "stockqa.owner_exposure_snapshot/1.2.0",
            "policy_id": normalized["policy_id"],
            "policy_snapshot_sha256": normalized["policy_snapshot_sha256"],
            "attempts": [],
            "requests": 0,
            "reserved_micros": spend[0],
            "spent_micros": spend[1],
            "cash_actual_complete": False,
            "fresh_budget": True,
            "owner_ack_ref": owner_ack_ref,
        }


def exposure_snapshot(
    path, policy, attempt_ids=None, *, dialect="1.4.0", fresh=False, owner_ack_ref=None
):
    """Read-only before quote; no original row, schema or cost is changed."""
    if fresh:
        if dialect != "1.4.0":
            raise ValueError("owner_exposure_fresh_dialect_unsupported")
        if attempt_ids not in (None, []):
            raise ValueError("owner_exposure_fresh_refs_forbidden")
        return _fresh_exposure_snapshot(path, policy, owner_ack_ref=owner_ack_ref)
    if dialect == "1.5.0":
        from .quick_scan_owner_budget_continuation_v15 import (
            exposure_snapshot as project,
        )

        return project(path, policy, attempt_ids)
    if dialect != "1.4.0":
        raise ValueError("owner_exposure_snapshot_dialect_unsupported")
    if (
        not isinstance(attempt_ids, list)
        or len(attempt_ids) != 2
        or len(set(attempt_ids)) != 2
        or any(not isinstance(v, str) or not v.startswith("DISPATCH_") for v in attempt_ids)
    ):
        raise ValueError("owner_exposure_exact_two_budget_refs_required")
    normalized = budget_policy_projection(policy)
    with historical_exposure_snapshot(path) as db:
        stored = read_budget_policy(db, normalized["policy_id"])
        if (
            stored is None
            or stored["policy_snapshot_sha256"] != normalized["policy_snapshot_sha256"]
        ):
            raise ValueError("owner_exposure_policy_changed")
        tables = available_owner_linkage(db)
        attempts = []
        for ref in sorted(attempt_ids):
            row = read_exposure_attempt(db, normalized["policy_id"], ref)
            if (
                row is None
                or row["work_attempt_id"] is not None
                or row["actual_cost_micros"] is not None
                or row["reconciled_at"] is not None
            ):
                raise ValueError("owner_exposure_source_not_budget_only_unknown_cash")
            if row["status"] not in {"outcome_uncertain", "response_unpriced"}:
                raise ValueError("owner_exposure_source_status_invalid")
            if row["status"] == "outcome_uncertain" and row["http_status_code"] is not None:
                raise ValueError("owner_exposure_unknown_http_mismatch")
            if row["status"] == "response_unpriced" and row["http_status_code"] != 200:
                raise ValueError("owner_exposure_response_http_mismatch")
            if (
                "quick_scan_question_pack_send" in tables
                and read_original_pack_send(db, ref) is not None
            ):
                raise ValueError("owner_exposure_original_pack_cannot_be_bypassed")
            if "quick_scan_research_intent" in tables and has_original_intent_link(db, ref):
                raise ValueError("owner_exposure_original_intent_cannot_be_bypassed")
            attempts.append({k: row[k] for k in ATTEMPT_FIELDS})
        if {r["status"] for r in attempts} != {"outcome_uncertain", "response_unpriced"}:
            raise ValueError("owner_exposure_exact_unknown_and_http200_required")
        totals = read_retained_money(db, normalized["policy_id"])
        return {
            "protocol": "stockqa.owner_exposure_snapshot/1.0.0",
            "policy_id": normalized["policy_id"],
            "policy_snapshot_sha256": normalized["policy_snapshot_sha256"],
            "attempts": attempts,
            "requests": totals[0],
            "reserved_micros": totals[1],
            "spent_micros": totals[2],
            "cash_actual_complete": False,
        }


def cell_key(cell):
    if "execution_profile" in cell:
        from .quick_scan_owner_budget_continuation_v15 import semantic_cell

        return digest(semantic_cell(cell))
    # Task/work/generation/label cannot make the same approved comparison new.
    semantic = {
        k: v for k, v in cell.items() if k not in {"cell_id", "generation", "manifest_raw_sha256"}
    }
    semantic["question_ids"] = sorted(cell["question_ids"])
    return digest(semantic)


def validate_control(value):
    if (
        isinstance(value, dict)
        and value.get("protocol") == "stockqa.owner_budget_continuation/1.1.0"
    ):
        from .quick_scan_owner_budget_continuation_v15 import (
            validate_control as validate,
        )

        return validate(value)
    fields = {
        "protocol",
        "mode",
        "reference_scope",
        "purpose",
        "consumer_id",
        "cohort_id",
        "ledger_path",
        "snapshot",
        "future_request_core",
        "cells",
        "max_new_http_requests",
        "valid_from",
        "expires_at",
        "no_retry_original_intents",
        "unknown_cash_remains_unknown",
        "retained_original_requests",
        "original_process_stopped",
        "stop_evidence_ref",
        "additional_risk_hold_micros",
    }
    if not isinstance(value, dict) or set(value) != fields:
        raise ValueError("owner_exposure_control_fields_invalid")
    fixed = {
        "protocol": "stockqa.owner_budget_continuation/1.0.0",
        "mode": "explicit_repeat_exposure",
        "reference_scope": "unknown_reference_scope",
        "purpose": "independent_comparison",
    }
    if any(value[k] != v for k, v in fixed.items()):
        raise ValueError("owner_exposure_control_dialect_invalid")
    for k in ("consumer_id", "cohort_id", "stop_evidence_ref"):
        _text(value[k])
    if not isinstance(value["ledger_path"], str) or not Path(value["ledger_path"]).is_absolute():
        raise ValueError("owner_exposure_ledger_invalid")
    for k in (
        "no_retry_original_intents",
        "unknown_cash_remains_unknown",
        "retained_original_requests",
        "original_process_stopped",
    ):
        if value[k] is not True:
            raise ValueError("owner_exposure_acceptance_required")
    _integer(value["max_new_http_requests"], minimum=1, maximum=350)
    _integer(value["additional_risk_hold_micros"], maximum=100000000000)
    if _utc(value["valid_from"]) >= _utc(value["expires_at"]):
        raise ValueError("owner_exposure_validity_invalid")
    core = value["future_request_core"]
    if (
        core.get("protocol") != "iqs.refresh_request/1.4.0"
        or future_request_core(core) != core
        or core.get("cohort_id") != value["cohort_id"]
        or core.get("consumer_id") != value["consumer_id"]
    ):
        raise ValueError("owner_exposure_future_action_mismatch")
    cells = value["cells"]
    if not isinstance(cells, list) or len(cells) != 1:
        raise ValueError("owner_exposure_cells_required")
    cell_fields = {
        "cell_id",
        "question_ids",
        "question_body_sha256",
        "subject_ref",
        "provider",
        "model",
        "route_id",
        "quota_group",
        "generation",
        "controls",
        "manifest_raw_sha256",
    }
    for cell in cells:
        if not isinstance(cell, dict) or set(cell) != cell_fields:
            raise ValueError("owner_exposure_cell_fields_invalid")
        for k in ("cell_id", "provider", "model", "route_id", "quota_group"):
            _text(cell[k])
        _integer(cell["generation"], minimum=1)
        _sha(cell["manifest_raw_sha256"])
        qids = cell["question_ids"]
        if not isinstance(qids, list) or not 1 <= len(qids) <= 30 or len(set(qids)) != len(qids):
            raise ValueError("owner_exposure_cell_questions_invalid")
        if not isinstance(cell["question_body_sha256"], dict) or set(
            cell["question_body_sha256"]
        ) != set(qids):
            raise ValueError("owner_exposure_question_bodies_required")
        for q in qids:
            _text(q)
            _sha(cell["question_body_sha256"][q])
        if not isinstance(cell["subject_ref"], dict) or not cell["subject_ref"]:
            raise ValueError("owner_exposure_subject_required")
        controls = cell["controls"]
        if not isinstance(controls, dict) or set(controls) != {
            "thinking_enabled",
            "max_output_tokens",
            "strategy_id",
            "search_policy_sha256",
            "replicate_ordinal",
        }:
            raise ValueError("owner_exposure_controls_required")
        if controls["thinking_enabled"] is not True:
            raise ValueError("owner_exposure_thinking_required")
        _integer(controls["max_output_tokens"], minimum=1, maximum=32768)
        _integer(controls["replicate_ordinal"], minimum=1, maximum=350)
        _text(controls["strategy_id"])
        _sha(controls["search_policy_sha256"])
    if len({c["cell_id"] for c in cells}) != len(cells) or len({cell_key(c) for c in cells}) != len(
        cells
    ):
        raise ValueError("owner_exposure_duplicate_semantic_cell")
    if set(core.get("question_ids", [])) != {q for c in cells for q in c["question_ids"]}:
        raise ValueError("owner_exposure_cell_question_scope_mismatch")
    snap = value["snapshot"]
    if isinstance(snap, dict) and snap.get("protocol") == "stockqa.owner_exposure_snapshot/1.2.0":
        if (
            snap.get("fresh_budget") is not True
            or not isinstance(snap.get("owner_ack_ref"), str)
            or not snap["owner_ack_ref"].strip()
            or snap.get("attempts") != []
            or snap.get("requests") != 0
            or snap.get("reserved_micros") != 0
            or snap.get("spent_micros") != 0
            or snap.get("cash_actual_complete") is not False
        ):
            raise ValueError("owner_exposure_fresh_snapshot_invalid")
    elif (
        not isinstance(snap, dict)
        or snap.get("protocol") != "stockqa.owner_exposure_snapshot/1.0.0"
        or snap.get("cash_actual_complete") is not False
    ):
        raise ValueError("owner_exposure_source_snapshot_required")
    return copy.deepcopy(value)


def accepted_control(owner_policy, request, ledger_path, *, now):
    """Pure binding checks only. Its caller must read a native current policy."""
    if owner_policy.get("protocol") not in {
        "stockwiki.refresh_owner_policy/1.4.0",
        "stockwiki.refresh_owner_policy/1.5.0",
    }:
        raise ValueError("owner_exposure_explicit_policy_required")
    accepted = owner_policy.get("budget_exposure_acceptance")
    if not isinstance(accepted, dict) or set(accepted) != {"continuation_decision_ref", "control"}:
        raise ValueError("owner_exposure_exact_acceptance_required")
    _text(accepted["continuation_decision_ref"])
    if request.get("continuation_decision_ref") != accepted["continuation_decision_ref"]:
        raise ValueError("owner_exposure_reference_not_in_native_policy")
    control = validate_control(accepted["control"])
    dialect = owner_policy["protocol"].split("/")[-1]
    if request.get("protocol") != "iqs.refresh_request/" + dialect or control[
        "protocol"
    ] != "stockqa.owner_budget_continuation/" + ("1.1.0" if dialect == "1.5.0" else "1.0.0"):
        raise ValueError("owner_exposure_policy_control_dialect_mismatch")
    if owner_policy.get("provider") != "mimo" or any(
        c["provider"] != "mimo"
        or c["controls"]["strategy_id"] not in {"free_agent", "module_packs"}
        for c in control["cells"]
    ):
        raise ValueError("owner_exposure_supported_carrier_required")
    if (
        future_request_core(request) != control["future_request_core"]
        or Path(control["ledger_path"]).resolve() != Path(ledger_path).resolve()
        or not _utc(control["valid_from"]).timestamp()
        <= now
        < _utc(control["expires_at"]).timestamp()
    ):
        raise ValueError("owner_exposure_action_or_clock_mismatch")
    if request["consumer_id"] not in owner_policy["allowed_consumer_ids"]:
        raise ValueError("owner_exposure_consumer_denied")
    if any(cell["model"] != owner_policy["model"] for cell in control["cells"]):
        raise ValueError("owner_exposure_model_scope_mismatch")
    return accepted["continuation_decision_ref"], control


def validate_retained_rows(connection, control, policy_id):
    """Never erase old cash/request/reservation facts or accept a future unknown."""
    if control.get("protocol") == "stockqa.owner_budget_continuation/1.1.0":
        from .quick_scan_owner_budget_continuation_v15 import (
            validate_retained_rows as validate,
        )

        return validate(connection, control, policy_id)
    source = control["snapshot"]
    if source["policy_id"] != policy_id:
        raise ValueError("owner_exposure_policy_mismatch")
    policy = read_budget_policy(connection, policy_id)
    if policy is None:
        raise ValueError("owner_exposure_budget_policy_changed")
    if (
        not (
            source.get("protocol") == "stockqa.owner_exposure_snapshot/1.2.0"
            and source.get("fresh_budget") is True
        )
        and policy["policy_snapshot_sha256"] != source["policy_snapshot_sha256"]
    ):
        raise ValueError("owner_exposure_budget_policy_changed")
    if (
        source.get("protocol") == "stockqa.owner_exposure_snapshot/1.2.0"
        and source.get("fresh_budget") is True
    ):
        if source.get("attempts") != []:
            raise ValueError("owner_exposure_fresh_snapshot_invalid")
        totals, spend = read_dispatch_only_totals(connection, policy_id)
        if totals[0] != 0 or totals[1] != 0:
            raise ValueError("owner_exposure_fresh_budget_not_empty")
        spend = connection.execute(
            "SELECT COALESCE(SUM(reserved_cost_micros),0), COALESCE(SUM(actual_cost_micros),0) "
            "FROM quick_scan_budget_attempt WHERE policy_id=?",
            (policy_id,),
        ).fetchone()
        if spend[0] + spend[1] > policy["max_cost_micros"]:
            raise ValueError("owner_exposure_fresh_budget_not_empty")
        return []
    attempts = source.get("attempts")
    if not isinstance(attempts, list) or len(attempts) != 2:
        raise ValueError("owner_exposure_exact_sources_required")
    refs = []
    for expected in attempts:
        if not isinstance(expected, dict) or set(expected) != set(ATTEMPT_FIELDS):
            raise ValueError("owner_exposure_source_projection_invalid")
        ref = expected["budget_attempt_id"]
        if (
            not isinstance(ref, str)
            or not ref.startswith("DISPATCH_")
            or expected["work_attempt_id"] is not None
        ):
            raise ValueError("owner_exposure_budget_only_sources_required")
        actual = read_exposure_attempt(connection, policy_id, ref)
        if actual is None or {k: actual[k] for k in ATTEMPT_FIELDS} != expected:
            raise ValueError("owner_exposure_source_row_changed")
        if actual["actual_cost_micros"] is not None or actual["reconciled_at"] is not None:
            raise ValueError("owner_exposure_cash_is_no_longer_unknown")
        if read_original_pack_send(connection, ref) is not None or has_original_intent_link(
            connection, ref
        ):
            raise ValueError("owner_exposure_original_owner_intent_excluded")
        refs.append(ref)
    if len(set(refs)) != 2 or {a["status"] for a in attempts} != {
        "outcome_uncertain",
        "response_unpriced",
    }:
        raise ValueError("owner_exposure_source_pair_invalid")
    for row in attempts:
        if (row["status"] == "outcome_uncertain" and row["http_status_code"] is not None) or (
            row["status"] == "response_unpriced" and row["http_status_code"] != 200
        ):
            raise ValueError("owner_exposure_source_http_mismatch")
    return sorted(refs)


def register_cells(connection, proof, items, specifications, bundles, *, ledger_path, now):
    """Internal original-admission transaction primitive, not an auth endpoint.

    The real service has already verified native confirmation and current
    policy. This primitive still cannot authorize sends without that original
    ApprovedRefreshSession and a current native permission read at each POST.
    """
    request = proof["request"]
    if request.get("protocol") not in {"iqs.refresh_request/1.4.0", "iqs.refresh_request/1.5.0"}:
        return
    ref, control = accepted_control(proof["owner_policy"], request, ledger_path, now=now)
    validate_retained_rows(connection, control, control["snapshot"]["policy_id"])
    if request["protocol"] == "iqs.refresh_request/1.5.0":
        from .quick_scan_owner_budget_continuation_v15 import assert_independent

        assert_independent(
            connection, control, confirmation_id=proof["confirmation"]["confirmation_id"]
        )
    qmap = {q["id"]: q for bundle in bundles.values() for q in bundle["manifest"]["questions"]}
    itemmap = {i["question_id"]: i for i in items}
    specmap = {i["question_id"]: i for i in specifications}
    if len(itemmap) != len(items) or len(specmap) != len(specifications):
        raise ValueError("owner_exposure_single_subject_action_required")
    if request["protocol"] == "iqs.refresh_request/1.5.0":
        from .quick_scan_owner_budget_continuation_v15 import validate_original_bindings

        validate_original_bindings(control["cells"][0], qmap, bundles)
    covered = set()
    for cell in control["cells"]:
        members = []
        for qid in cell["question_ids"]:
            item, spec = itemmap.get(qid), specmap.get(qid)
            if (
                item is None
                or spec is None
                or qid not in qmap
                or digest(qmap[qid]) != cell["question_body_sha256"][qid]
            ):
                raise ValueError("owner_exposure_original_question_mismatch")
            preview_item = next(i for i in proof["preview"]["items"] if i["question_id"] == qid)
            if (
                preview_item["subject_ref"] != cell["subject_ref"]
                or item["generation"] != cell["generation"]
                or spec["owner_refresh_binding"]["provider"] != cell["provider"]
                or spec["owner_refresh_binding"]["model"] != cell["model"]
                or spec["owner_refresh_binding"]["manifest_raw_sha256"]
                != cell["manifest_raw_sha256"]
            ):
                raise ValueError("owner_exposure_original_work_scope_mismatch")
            members.append(item["work_item_id"])
            covered.add(qid)
        fields = (
            control["snapshot"]["policy_id"],
            ref,
            cell_key(cell),
            proof["confirmation"]["confirmation_id"],
            digest(proof["owner_policy"]),
            canonical(sorted(members)),
            canonical(cell),
            canonical(control),
        )
        register_allocation(connection, fields)
    if covered != set(itemmap):
        raise ValueError("owner_exposure_approved_cell_scope_incomplete")


def _current_session():
    from .quick_scan_owner_refresh_api import is_owner_refresh_port

    owner = current_refresh_owner()
    if not is_owner_refresh_port(owner):
        return None
    owner = cast(QuickScanOwnerRefreshPort, owner)
    snapshot = owner.snapshot()
    return owner if snapshot.kind == "approved" else None


def reserve_projection(
    connection,
    *,
    budget_attempt_id,
    work_attempt_id,
    policy_id,
    route_id,
    provider,
    model_requested,
    quota_group,
    now,
    work_item_id=None,
):
    """Native original send transaction: only its original bound owner may opt in."""
    if budget_attempt_id.startswith("DISPATCH_"):
        # External search dispatch is bounded by its own policy/exposure and the
        # shared budget row; the answer-model exposure cell does not own its route.
        # Only the journal's explicit work-item-bound search path may take this
        # exemption: a model send minted with a DISPATCH_ id must never bypass the
        # owner exposure projection.
        if work_item_id is None and _current_session() is not None:
            raise ValueError("owner_exposure_search_dispatch_work_item_required")
        return None
    session = _current_session()
    snapshot = None if session is None else session.snapshot()
    if snapshot is None or snapshot.proof["request"].get("protocol") not in {
        "iqs.refresh_request/1.4.0",
        "iqs.refresh_request/1.5.0",
    }:
        return None
    session.check()
    # Never accept a caller-selected namespace/policy or JSON authority.
    actual_path = owner_ledger_path(connection)
    if not session.is_bound_to_path(actual_path):
        raise ValueError("owner_exposure_original_ledger_mismatch")
    ref, control = accepted_control(
        snapshot.proof["owner_policy"], snapshot.proof["request"], Path(actual_path), now=now
    )
    refs = validate_retained_rows(connection, control, policy_id)
    members = read_native_send_members(connection, budget_attempt_id, work_attempt_id)
    if not members or not set(members) <= {
        e["work_item_id"] for e in snapshot.entries.values() if e["kind"] != "reference"
    }:
        raise ValueError("owner_exposure_original_session_members_mismatch")
    rows = registered_cells_for_acceptance(connection, policy_id, ref)
    found, physical = [], set()
    for row in rows:
        cell, stored_control, stored_members = (
            json.loads(row[k]) for k in ("cell_json", "control_json", "work_item_ids_json")
        )
        if (
            stored_control != control
            or row["owner_policy_sha256"] != digest(snapshot.proof["owner_policy"])
            or row["confirmation_id"] != snapshot.proof["confirmation"]["confirmation_id"]
            or row["cell_key"] != cell_key(cell)
        ):
            raise ValueError("owner_exposure_registered_action_changed")
        physical.update(read_physical_send_ids(connection, stored_members))
        if set(members) == set(stored_members):
            found.append(cell)
    if len(found) != 1:
        raise ValueError("owner_exposure_send_not_one_exact_approved_cell")
    cell = found[0]
    if (
        provider != snapshot.proof["owner_policy"]["qa"]["provider_config_ref"]
        or cell["provider"] != snapshot.proof["owner_policy"]["provider"]
        or any(
            cell[k] != v
            for k, v in {
                "route_id": route_id,
                "model": model_requested,
                "quota_group": quota_group,
            }.items()
        )
    ):
        raise ValueError("owner_exposure_original_route_mismatch")
    if len(physical) >= control["max_new_http_requests"]:
        raise ValueError("owner_exposure_new_http_limit")
    # Initial carrier: one physical single/pack for each approved cell. A new
    # turn or replay cannot masquerade as a fresh cell under another task ID.
    if read_physical_send_ids(connection, members):
        raise ValueError("owner_exposure_cell_already_sent")
    return {
        "excluded_refs": refs,
        "additional_risk_hold_micros": control["additional_risk_hold_micros"],
    }


def assert_payload(store, work_ids, payload, *, provider, protocol):
    """The first public carrier is the already supported MiMo one-shot cell."""
    session = _current_session()
    snapshot = None if session is None else session.snapshot()
    if snapshot is None or snapshot.proof["request"].get("protocol") not in {
        "iqs.refresh_request/1.4.0",
        "iqs.refresh_request/1.5.0",
    }:
        return
    session.check()
    ref, control = accepted_control(
        snapshot.proof["owner_policy"], snapshot.proof["request"], store.path, now=store.now()
    )
    with ReadOnlySQLiteEngine(store.path, validate_read_only_layout).snapshot() as db:
        rows = registered_cells_for_confirmation(
            db, ref, snapshot.proof["confirmation"]["confirmation_id"]
        )
    cells = [
        json.loads(row["cell_json"])
        for row in rows
        if set(json.loads(row["work_item_ids_json"])) == set(work_ids)
    ]
    if len(cells) != 1 or cells[0] not in control["cells"]:
        raise ValueError("owner_exposure_actual_payload_cell_mismatch")
    cell, owner_policy = cells[0], snapshot.proof["owner_policy"]
    if (
        protocol != "mimo_chat_completions"
        or provider != "mimo"
        or owner_policy["provider"] != "mimo"
        or payload.get("model") != cell["model"]
        or payload.get("thinking") != {"type": "enabled"}
        or type(payload.get("max_completion_tokens")) is not int
        or payload["max_completion_tokens"] != cell["controls"]["max_output_tokens"]
    ):
        raise ValueError("owner_exposure_actual_payload_controls_mismatch")


def assert_research_task(owner, task, *, store, search_service):
    snapshot = owner.snapshot()
    if snapshot.kind != "approved" or snapshot.proof["request"].get("protocol") not in {
        "iqs.refresh_request/1.4.0",
        "iqs.refresh_request/1.5.0",
    }:
        return
    if not owner.is_bound_to(store):
        raise ValueError("owner_exposure_original_ledger_mismatch")
    _, control = accepted_control(
        snapshot.proof["owner_policy"],
        snapshot.proof["request"],
        store.path,
        now=store.now(),
    )
    if snapshot.proof["request"]["protocol"] == "iqs.refresh_request/1.5.0":
        from .quick_scan_owner_budget_continuation_v15 import assert_profile_task

        assert_profile_task(control["cells"][0], task)
    cells = control["cells"]
    no_search = digest(NO_EXTERNAL_SEARCH_POLICY)
    hashes = {c["controls"]["search_policy_sha256"] for c in cells}
    search_hashes = hashes - {no_search}
    profile = task.raw.get("execution_profile")
    exposure = profile.get("search_exposure") if isinstance(profile, dict) else None
    if search_hashes and no_search in hashes:
        raise ValueError("owner_exposure_registered_task_controls_mismatch")
    if search_hashes:
        if (
            len(search_hashes) != 1
            or not isinstance(exposure, dict)
            or digest(exposure) not in search_hashes
            or search_service is None
            or type(exposure.get("max_search_queries_per_session")) is not int
            or exposure["max_search_queries_per_session"] < 1
            or task.limits.get("max_search_queries_per_session")
            != exposure["max_search_queries_per_session"]
        ):
            raise ValueError("owner_exposure_registered_search_exposure_required")
    elif search_service is not None or task.limits.get("max_search_queries_per_session") != 0:
        raise ValueError("owner_exposure_registered_task_controls_mismatch")
    if (
        task.raw.get("information_cutoff")
        != snapshot.proof["request"]["source_query"]["payload"]["information_cutoff"]
        or {q["question_id"] for q in task.questions}
        != {q for c in cells for q in c["question_ids"]}
        or any(
            c["controls"]["strategy_id"]
            != (
                "module_packs"
                if task.raw.get("protocol") == "iqs.company-scan-task/1.0.0"
                else "free_agent"
            )
            for c in cells
        )
    ):
        raise ValueError("owner_exposure_registered_task_controls_mismatch")


def risk_hold_total(connection, policy_id, *, prospective_ref=None, prospective_control=None):
    """One conservative hold per immutable accepted exposure, never actual cash."""
    holds: dict[str, int] = {}
    for row in registered_cells_in_policy(connection, policy_id):
        amount = json.loads(row["control_json"])["additional_risk_hold_micros"]
        if type(amount) is not int or amount < 0:
            raise ValueError("owner_exposure_risk_hold_invalid")
        holds[row["acceptance_ref"]] = max(holds.get(row["acceptance_ref"], 0), amount)
    if prospective_ref is not None:
        amount = prospective_control["additional_risk_hold_micros"]
        if type(amount) is not int or amount < 0:
            raise ValueError("owner_exposure_risk_hold_invalid")
        holds[prospective_ref] = max(holds.get(prospective_ref, 0), amount)
    return sum(holds.values())


# Versioned cross-module contract. Consumers use only names listed here.
MODULE_API_PROTOCOL = "stockqa.utils-quick_scan_owner_budget_continuation-module/1.1.0"
api_owner_budget_continuation_integer = validate_exposure_integer
api_owner_budget_continuation_sha = validate_exposure_sha
api_owner_budget_continuation_text = validate_exposure_text
api_owner_budget_continuation_utc = parse_exposure_utc
MODULE_API_EXPORTS = frozenset(
    {
        "ATTEMPT_FIELDS",
        "DDL_V24_ADDITIONS",
        "NO_EXTERNAL_SEARCH_POLICY",
        "accepted_control",
        "api_owner_budget_continuation_integer",
        "api_owner_budget_continuation_sha",
        "api_owner_budget_continuation_text",
        "api_owner_budget_continuation_utc",
        "assert_payload",
        "assert_research_task",
        "canonical",
        "cell_key",
        "digest",
        "exposure_snapshot",
        "future_request_core",
        "register_cells",
        "reserve_projection",
        "risk_hold_total",
        "validate_control",
        "validate_retained_rows",
    }
)
