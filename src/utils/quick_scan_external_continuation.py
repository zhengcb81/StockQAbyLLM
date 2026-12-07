"""Research-only finite continuation admission in the existing Q09 owner.

Never grants a production authority or reconciles cash. Original dispatched
slots (settled OR unknown) remain excluded. Only a reviewed, sealed source task
permits a distinct task to send the exact previously undispatched difference.
MCP stages are deliberately outside this research continuation contract.
"""

from __future__ import annotations

import json
import re
import unicodedata
from typing import Any, cast

from src.interfaces.json_fields import canonical_external_json, digest_external_json
from src.interfaces.quick_scan_work_values import (
    Lease,
    budget_policy_projection,
)
from src.storage.external_continuation_repo import (
    ExternalContinuationPort,
    external_continuation_repository,
)
from src.storage.external_request_repo import build_external_request_context
from src.storage.uncertain_budget_repo import (
    normalize_independent_task,
    register_task,
)
from src.storage.work_schema_external import DDL_V22_ADDITIONS as DDL_V22_ADDITIONS


def _resolution(repo: ExternalContinuationPort | None) -> ExternalContinuationPort:
    return external_continuation_repository() if repo is None else repo


def _sha(value):
    return digest_external_json(value)


def _canonical(value):
    return canonical_external_json(value)


def _task(value):

    task = normalize_independent_task(value)
    if task is None:
        raise ValueError("explicit external research task required")
    return task


def slot_key(context):
    """Research semantic search identity, independent of relabellable provenance.

    A new policy hash, work UUID, route ID, query ID, question/routing fingerprint,
    generation, requested count or manifest label cannot make a spent query new.
    This guard is scoped to this same native allocation, not all future research.
    """
    work = context["work_fingerprint"]
    plan = context["plan"]
    query = " ".join(unicodedata.normalize("NFKC", plan["query"]).split()).casefold()
    return _sha(
        {
            "entity_id": work["entity_id"],
            "scope": work["scope"],
            "scope_id": work["scope_id"],
            "query": query,
            "provider": context["route"]["provider"],
            "locale": plan["locale"],
            "policy_id": context["budget"]["policy_id"],
        }
    )


def _row(connection, policy_id, task, repo):
    task = _task(task)
    row = repo.admission_row(connection, policy_id, task["task_id"])
    if row is None:
        raise ValueError("external research continuation is not registered")
    registration = json.loads(row["registration_json"])
    if (
        row["task_sha256"] != task["task_sha256"]
        or row["registration_sha256"] != _sha(registration)
        or row["registration_json"] != _canonical(registration)
        or task["task_sha256"] != _sha(registration)
    ):
        raise ValueError("external research registration hash mismatch")
    registered = repo.registered_task_row(connection, policy_id, task["task_id"])
    if registered is None or registered[0] != task["task_sha256"]:
        raise ValueError("external research task binding mismatch")
    return registration


def _sealed_source_ids(connection, policy_id, source_task, repo):
    source_task = _task(source_task)
    rows = repo.sealed_rows(
        connection, policy_id, source_task["task_id"], source_task["task_sha256"]
    )
    ids = set()
    for row in rows:
        audit = json.loads(row["audit_json"])
        if (
            row["work_attempt_id"] is None
            and row["status"] == "outcome_uncertain"
            and row["actual_cost_micros"] is None
            and row["http_status_code"] is None
            and row["reserved_cost_micros"] == audit["reserved_cost_micros"]
            and audit["no_retry"] is True
            and audit["original_process_stopped"] is True
        ):
            operation = repo.operation_id_for_attempt(connection, row["budget_attempt_id"])
            if operation is not None:
                ids.add(row["budget_attempt_id"])
    return ids


def register(
    store, *, policy, independent_task, registration, repo: ExternalContinuationPort | None = None
):
    task = _task(independent_task)
    if not isinstance(registration, dict) or set(registration) != {
        "schema",
        "operator_ref",
        "production_owner_verified",
        "source_task",
        "planned_slots",
        "expected_allowed_slot_keys",
        "original_matrix_proof",
    }:
        raise ValueError("external research registration fields invalid")
    if (
        registration["schema"] != "stockqa.external_research_continuation/1.0.0"
        or registration["production_owner_verified"] is not False
    ):
        raise ValueError("external continuation is research only")
    if (
        not isinstance(registration["operator_ref"], str)
        or not 1 <= len(registration["operator_ref"]) <= 300
    ):
        raise ValueError("explicit operator review required")
    source = _task(registration["source_task"])
    proof = registration["original_matrix_proof"]
    if not isinstance(proof, dict) or set(proof) != {
        "classification",
        "source_config_raw_sha256",
        "source_sdk_lock_raw_sha256",
        "research_binding_raw_sha256",
        "source_task_input_sha256",
    }:
        raise ValueError("original research matrix proof required")
    if proof["classification"] != "operator_reviewed_research_not_preexisting_native_matrix":
        raise ValueError("research matrix must not claim historical native registration")
    if any(
        not isinstance(proof[key], str) or re.fullmatch(r"[a-f0-9]{64}", proof[key]) is None
        for key in proof
        if key != "classification"
    ):
        raise ValueError("invalid original matrix proof hash")
    if proof["source_task_input_sha256"] != source["task_sha256"]:
        raise ValueError("original task input proof mismatch")
    if source["task_id"] == task["task_id"] or task["task_sha256"] != _sha(registration):
        raise ValueError("continuation must be a distinct immutable task")
    if (
        not isinstance(registration["planned_slots"], list)
        or not 1 <= len(registration["planned_slots"]) <= 200
    ):
        raise ValueError("bounded original planned slots required")
    normalized = budget_policy_projection(policy)
    repo = _resolution(repo)
    with repo.owner_transaction(store) as connection:
        prior = repo.registration_sha(connection, normalized["policy_id"], task["task_id"])
        if prior is not None:
            old = _row(connection, normalized["policy_id"], task, repo)
            if old != registration:
                raise ValueError("continuation registration conflicts")
            return {
                "task": task,
                "allowed_slot_keys": old["expected_allowed_slot_keys"],
                "production_owner_verified": False,
                "existing": True,
            }
        current = repo.policy_snapshot_sha(connection, normalized["policy_id"])
        if current is None or current[0] != normalized["policy_snapshot_sha256"]:
            raise ValueError("continuation cannot change the native policy")
        sealed = _sealed_source_ids(connection, normalized["policy_id"], source, repo)
        if not sealed:
            raise ValueError("source task has no eligible sealed external uncertainty")
        for unresolved in repo.iter_unsettled_attempts(connection, normalized["policy_id"]):
            if unresolved[0] not in sealed:
                raise ValueError("unsealed, unpriced or native uncertainty blocks registration")
        known = {}
        for row in repo.iter_known_operations(connection, normalized["policy_id"]):
            context = json.loads(row["context_json"])
            key = slot_key(context)
            if key in known:
                raise ValueError("duplicate physical intent in existing research history")
            known[key] = dict(row)
        planned = {}
        allowed = []
        for slot in registration["planned_slots"]:
            if (
                set(slot) != {"work_item_id", "dispatch_enabled", "request"}
                or type(slot["dispatch_enabled"]) is not bool
            ):
                raise ValueError("planned slot fields invalid")
            item = store.item_in_transaction(connection, slot["work_item_id"])
            context = build_external_request_context(
                connection,
                slot["work_item_id"],
                Lease(item["lease_token"], item["lease_epoch"]),
                normalized=normalized,
                now=store.now,
                **slot["request"],
            )
            key = slot_key(context)
            if key in planned:
                raise ValueError("duplicate planned physical slot")
            planned[key] = context
            if key not in known and slot["dispatch_enabled"]:
                if context["route"]["provider"] in {"zai_mcp_streamable", "deepseek_fetch"}:
                    raise ValueError("research continuation only admits direct search slots")
                route = normalized["route_identity"].get(context["route"]["route_id"])
                if route is None or route["provider_config_ref"] != context["route"]["provider"]:
                    raise ValueError("continuation route is not in native policy")
                allowed.append(key)
        if not set(known) <= set(planned):
            raise ValueError("original matrix omits existing operations")
        if sorted(allowed) != sorted(registration["expected_allowed_slot_keys"]) or not allowed:
            raise ValueError("expected continuation difference is not exact")
        for existing in known.values():
            # ``iter_known_operations`` inner-joins the budget attempt, so this
            # status row is always present; index it exactly as before.
            budget = cast(Any, repo.budget_status_row(connection, existing["budget_attempt_id"]))
            if budget[0] != "settled" and existing["budget_attempt_id"] not in sealed:
                raise ValueError("unsealed or unpriced original operation blocks continuation")
        register_task(connection, normalized["policy_id"], task)
        previous = repo.registration_sha(connection, normalized["policy_id"], task["task_id"])
        if previous is not None and previous[0] != task["task_sha256"]:
            raise ValueError("continuation registration conflicts")
        repo.insert_admission(
            connection,
            policy_id=normalized["policy_id"],
            task_id=task["task_id"],
            task_sha256=task["task_sha256"],
            registration_json=_canonical(registration),
            registration_sha256=_sha(registration),
            created_at=store.now(),
        )
    return {
        "task": task,
        "allowed_slot_keys": sorted(allowed),
        "excluded_existing_slots": len(known),
        "production_owner_verified": False,
    }


def validate_context(
    connection,
    context,
    task,
    *,
    existing_operation_id=None,
    repo: ExternalContinuationPort | None = None,
):
    repo = _resolution(repo)
    task = _task(task)
    registration = _row(connection, context["budget"]["policy_id"], task, repo)
    key = slot_key(context)
    if key not in registration["expected_allowed_slot_keys"]:
        raise ValueError("slot is outside exact undispatched difference")
    matched = False
    for planned in registration["planned_slots"]:
        request = planned["request"]
        expected_route = {
            name: request[name]
            for name in ("route_id", "provider", "quota_group", "adapter_version", "endpoint")
        }
        if (
            planned["work_item_id"] == context["work_item_id"]
            and request["plan"] == context["plan"]
            and expected_route == context["route"]
            and request["search_policy_sha256"] == context["search_policy_sha256"]
        ):
            matched = True
            break
    if not matched:
        raise ValueError("continuation request differs from frozen original slot")
    if context["route"]["provider"] in {"zai_mcp_streamable", "deepseek_fetch"}:
        raise ValueError("continuation cannot bypass MCP or Fetch guards")
    for row in repo.iter_operation_contexts(connection):
        if (
            row["operation_id"] != existing_operation_id
            and slot_key(json.loads(row["context_json"])) == key
        ):
            raise ValueError("physical search slot already has an operation; no replay")
    return task


def may_exclude(
    connection, context, budget_attempt_id, *, repo: ExternalContinuationPort | None = None
):
    repo = _resolution(repo)
    task = context.get("research_task")
    if task is None:
        return False
    registration = _row(connection, context["budget"]["policy_id"], task, repo)
    return budget_attempt_id in _sealed_source_ids(
        connection, context["budget"]["policy_id"], registration["source_task"], repo
    )


def validate_tables(connection, *, repo: ExternalContinuationPort | None = None):
    repo = _resolution(repo)
    for row in repo.iter_admissions(connection):
        _row(
            connection,
            row["policy_id"],
            {"task_id": row["task_id"], "task_sha256": row["task_sha256"]},
            repo,
        )
