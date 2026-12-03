"""Read-only owner inspection through the existing Q09/Q13 ledger algorithms.

Trusted deployment configuration supplies the policy, not a consumer request.
The quote is a conservative shared-budget ceiling, not a model price forecast.
Approval/paid dispatch must separately recheck and reserve via original Q09.
"""

import copy
import hashlib
import json
import time
from contextlib import closing
from pathlib import Path

from src.interfaces.quick_scan_work_values import budget_policy_projection
from src.storage.refresh_inspection_repo import (
    read_control_decision,
    read_refresh_policy,
    refresh_capacity,
)
from src.storage.work_ledger_queries import (
    READ_ONLY_VIEW_API_METHODS as READ_ONLY_VIEW_API_METHODS,
)
from src.storage.work_ledger_queries import ReadOnlyWorkView as ReadOnlyWorkView
from src.storage.work_schema_base import (
    READ_ONLY_SCHEMA_VERSIONS as READ_ONLY_SCHEMA_VERSIONS,
)
from src.storage.work_schema_base import SCHEMA_VERSION as SCHEMA_VERSION
from src.utils.quick_scan_result_outbox import canonical_sha256
from src.utils.quick_scan_work_control import project_owner_control


def delivery_scope_projection(path: Path, request: dict) -> dict:
    """Project original work and sealed packages for the requested delivery scope."""
    store = ReadOnlyWorkView(path)
    items = []
    work_items = []
    consumers = []
    qids = request["question_ids"]
    if not isinstance(qids, list) or not qids or len(set(qids)) != len(qids):
        raise ValueError("original_work_scope_invalid")
    bindings = request.get("scope_bindings") or {
        qid: {"scope": "entity", "scope_id": request["entity_id"]} for qid in qids
    }
    if set(bindings) != set(qids) or any(
        not isinstance(value, dict)
        or set(value) != {"scope", "scope_id"}
        or value["scope"] not in {"entity", "security", "segment"}
        or not isinstance(value["scope_id"], str)
        or not value["scope_id"]
        or value["scope"] == "entity"
        and value["scope_id"] != request["entity_id"]
        for value in bindings.values()
    ):
        raise ValueError("original_work_scope_invalid")
    work_ids = request.get("work_ids")
    pinned = work_ids is not None
    registered = {}
    confirmation = request.get("confirmation_id") or request.get("historical_registration")
    record = (
        store.get_registered_refresh_action(confirmation)
        if confirmation and work_ids is None
        else None
    )
    if request.get("confirmation_id") and record is None:
        raise ValueError("original_refresh_action_missing")
    if record is not None:
        if record["receipt"]["confirmation_id"] != confirmation:
            raise ValueError("original_refresh_action_missing")
        registered = {
            row["work_item_id"]: row
            for row in record["receipt"]["items"]
            if row["entity_id"] == request["entity_id"]
            and row["question_id"] in qids
            and all(row[key] == bindings[row["question_id"]][key] for key in ("scope", "scope_id"))
        }
        references = {
            row["question_id"]
            for row in record["inputs"].get("references", [])
            if row["subject_ref"]["entity_id"] == request["entity_id"]
            and row["question_id"] in qids
            and all(
                row["subject_ref"][key] == bindings[row["question_id"]][key]
                for key in ("scope", "scope_id")
            )
        }
        covered = {row["question_id"] for row in registered.values()}
        if covered | references == set(qids):
            work_ids = list(registered)
            for qid in references - covered:
                items.append(
                    {
                        "question_id": qid,
                        "work_item_id": None,
                        "status": "referenced",
                        "reason": "original_observation_reference",
                    }
                )
        elif request.get("confirmation_id"):
            raise ValueError("original_registered_scope_mismatch")
        else:
            registered = {}
    if work_ids is None:
        projection = store.owner_refresh_projection(
            entity_id=request["entity_id"], question_ids=qids, scope_bindings=bindings
        )
        work_ids = [projection[qid]["work_item_id"] for qid in qids if qid in projection]
        for qid in qids:
            if qid not in projection:
                work_items.append({"question_id": qid, "work_item_id": None, "status": "missing"})
                items.append(
                    {
                        "question_id": qid,
                        "work_item_id": None,
                        "status": "not_exportable",
                        "reason": "missing",
                    }
                )
    for work_id in work_ids:
        work = store.get_item(work_id)
        qid = work["question_id"]
        if (
            work["entity_id"] != request["entity_id"]
            or qid not in qids
            or any(work[key] != bindings[qid][key] for key in ("scope", "scope_id"))
        ):
            raise ValueError("original_work_scope_mismatch")
        if work_id in registered and any(
            work[key] != registered[work_id][key]
            for key in (
                "work_item_id",
                "entity_id",
                "question_id",
                "generation",
                "scope",
                "scope_id",
            )
        ):
            raise ValueError("original_registered_work_mismatch")
        work_items.append(
            {key: work[key] for key in ("question_id", "work_item_id", "status", "generation")}
        )
        if request.get("read_only_scope"):
            continue
        row = store.get_result_delivery(work_id)
        if request.get("receiver_only"):
            binding = None if row is None else row.get("consumer_binding")
            consumers.append(
                {
                    "work_item_id": work_id,
                    "consumer": None if binding is None else binding["consumer"],
                    "work_store": str(path.resolve()),
                    "package_id": None if row is None else row.get("package_id"),
                    "observation_id": None if row is None else row.get("observation_id"),
                }
            )
            continue
        if (
            row is None
            or row["state"] not in {"ready", "delivered", "send_uncertain"}
            or row["package_bytes"] is None
        ):
            items.append(
                {
                    "work_item_id": work_id,
                    "status": "not_exportable",
                    "reason": None if row is None else row.get("block_code") or row["state"],
                }
            )
            continue
        raw = row["package_bytes"]
        items.append(
            {
                "work_item_id": work_id,
                "status": "exportable",
                "observation_id": row["observation_id"],
                "package_id": row["package_id"],
                "package_json": raw.decode("utf8"),
                "package_bytes_sha256": hashlib.sha256(raw).hexdigest(),
                "delivery_state": row["state"],
            }
        )
    if pinned and {row["question_id"] for row in work_items} != set(qids):
        raise ValueError("original_work_scope_mismatch")
    return {
        "items": items,
        "work_items": work_items,
        "consumers": consumers,
        "API_requests": 0,
        "network_calls": 0,
    }


def continuation_bank_bindings(path: Path, request: dict) -> dict:
    """Resolve the exact original continuation bank for a subject and scope."""
    view = ReadOnlyWorkView(path)
    result = []
    controls = request.get("controlled_work_refs", [])
    controlled_refs = {(ref["work_item_id"], ref["decision_id"]) for ref in controls}
    snapshot = view.continuation_binding_snapshot(
        entity_id=request["entity_id"],
        question_ids=list(request["scope_bindings"]),
        scope_bindings=request["scope_bindings"],
        comparison_refs=controlled_refs,
    )
    for qid, entry in snapshot.items():
        row, record = entry["work"], entry["binding_record"]
        if record is None:
            raise ValueError("existing_work_binding_unavailable")
        binding = record["binding"]
        if any(
            binding.get(k) != request[k]
            for k in (
                "entity_id",
                "subject_key",
                "perimeter_sha256",
                "identity_revision",
                "information_cutoff",
            )
        ):
            raise ValueError("existing_work_subject_binding_changed")
        if any(binding.get(k) != v for k, v in request["scope_bindings"][qid].items()):
            raise ValueError("existing_work_scope_changed")
        result.append(
            {
                "question_id": qid,
                "work_item_id": row["work_item_id"],
                "generation": row["generation"],
                "manifest_raw_sha256": binding["manifest_raw_sha256"],
                "binding_sha256": canonical_sha256(binding),
            }
        )
    return {
        "protocol": "iqs.original_work_bank_bindings/1.0.0",
        "rows": result,
        "API_requests": 0,
        "database_writes": 0,
    }


def inspect_refresh(
    path,
    request,
    *,
    policy,
    schema_version="1.0.0",
    admission_config=None,
    budget_policy_file=None,
    _snapshot_view=None,
):
    if schema_version == "1.6.0":
        return _inspect_ordered_refresh(path, request, policy=policy)
    if schema_version not in {"1.0.0", "1.1.0", "1.2.0", "1.3.0", "1.4.0", "1.5.0"}:
        raise ValueError("refresh_inspection_schema_unsupported")
    required = {
        "entity_id",
        "question_ids",
        "scope_bindings",
        "policy_id",
        "route_id",
        "provider_config_ref",
        "model",
    }
    if schema_version in {"1.2.0", "1.3.0"}:
        required |= {"cohort_id", "work_decision_refs"}
    if schema_version in {"1.4.0", "1.5.0"}:
        required |= {"cohort_id", "continuation_decision_ref", "refresh_request"}
    if not isinstance(request, dict) or set(request) != required:
        raise ValueError("refresh_inspection_request_invalid")
    normalized = budget_policy_projection(policy)
    if request["policy_id"] != normalized["policy_id"]:
        raise ValueError("refresh_executor_policy_route_mismatch")
    bindings = request["scope_bindings"]
    if (
        not isinstance(bindings, dict)
        or set(bindings) != set(request["question_ids"])
        or any(
            not isinstance(b, dict)
            or set(b) != {"scope", "scope_id"}
            or b["scope"] not in {"entity", "security", "segment"}
            or (b["scope"] == "entity" and b["scope_id"] != request["entity_id"])
            for b in bindings.values()
        )
    ):
        raise ValueError("refresh_inspection_scope_invalid")
    continuation_ref = request.get("continuation_decision_ref")
    if continuation_ref is not None and (
        request["refresh_request"].get("continuation_decision_ref") != continuation_ref
        or request["refresh_request"].get("cohort_id") != request["cohort_id"]
    ):
        raise ValueError("refresh_exposure_native_action_mismatch")
    view = _snapshot_view if _snapshot_view is not None else ReadOnlyWorkView(path)
    connection_scope = (
        view.inspection_transaction() if _snapshot_view is None else closing(view.connect())
    )
    with connection_scope as connection:
        stored = read_refresh_policy(connection, request["policy_id"], normalized)
        route_id = request["route_id"]
        route = stored.route_identity.get(route_id)
        if route is None or any(
            route[key] != request[key] for key in ("provider_config_ref", "model")
        ):
            raise ValueError("refresh_executor_policy_route_mismatch")
        group = route["quota_group"]
        capacity, risk_hold = refresh_capacity(connection, request["policy_id"], group, route_id)
        room = (
            capacity[0] < stored.max_in_flight_total
            and capacity[1] < json.loads(stored.quota_group_limits_json).get(group, 0)
            and capacity[2] < json.loads(stored.route_limits_json).get(route_id, 0)
        )
        status = view.get_quick_scan_budget_status(request["policy_id"])
        work = view.owner_refresh_projection(
            entity_id=request["entity_id"],
            question_ids=request["question_ids"],
            scope_bindings=bindings,
        )
        if schema_version in {"1.2.0", "1.3.0"}:
            refs = request["work_decision_refs"]
            if not isinstance(refs, list) or not 1 <= len(refs) <= 500:
                raise ValueError("refresh_control_refs_invalid")
            seen = set()
            all_refs = set()
            for ref in refs:
                if not isinstance(ref, dict) or set(ref) != {
                    "work_item_id",
                    "decision_id",
                }:
                    raise ValueError("refresh_control_ref_invalid")
                key = (ref["work_item_id"], ref["decision_id"])
                if key in all_refs:
                    raise ValueError("refresh_control_duplicate_ref")
                all_refs.add(key)
                item = view.item_in_transaction(connection, ref["work_item_id"])
                qid = item["question_id"]
                document = read_control_decision(
                    connection, work_item_id=ref["work_item_id"], decision_id=ref["decision_id"]
                )
                targeted = schema_version == "1.3.0"
                checkpoint_recovery = (
                    document["request"].get("purpose") == "retry_unusable_checkpoint"
                )
                if (
                    document["protocol"]
                    != "stockqa.owner_work_decision/"
                    + ("1.1.0" if targeted else "1.2.0" if checkpoint_recovery else "1.0.0")
                    or targeted
                    and checkpoint_recovery
                ):
                    raise ValueError("refresh_control_explicit_target_dialect_required")
                physical = document["request"]["physical"]
                target = document["grant"].get("comparison_target")
                if targeted:
                    if any(
                        target[k] != request[k]
                        for k in (
                            "route_id",
                            "provider_config_ref",
                            "model",
                            "policy_id",
                        )
                    ):
                        raise ValueError("refresh_control_target_changed")
                elif (
                    physical["route_id"] != request["route_id"]
                    or physical["route_provider"] != request["provider_config_ref"]
                ):
                    raise ValueError("refresh_control_route_changed")
                scope = bindings.get(qid)
                local = (
                    item["entity_id"] == request["entity_id"]
                    and scope is not None
                    and item["scope"] == scope["scope"]
                    and item["scope_id"] == scope["scope_id"]
                )
                # Each subject reads the same global refs. Validate all native
                # proofs first, then select this exact local scope; IQS checks
                # the aggregated controls cover every requested ref once.
                if targeted and not local:
                    continue
                if not local or qid in seen or qid not in work:
                    raise ValueError("refresh_control_source_work_changed")
                projected = project_owner_control(
                    document,
                    source_work=dict(item),
                    subject_ref=physical["subject_binding"]["subject_ref"],
                    provider=(target["provider"] if targeted else physical["provider"]),
                    model=request["model"],
                    now=time.time(),
                    cohort_id=request["cohort_id"],
                )
                if work[qid]["work_item_id"] != item["work_item_id"]:
                    # A recorded controlled action may already have its
                    # exact successor. Its binding, rather than the obsolete
                    # source-is-latest condition, identifies that successor.
                    registered_retry = document["request"].get("purpose") in {
                        "retry_unusable_checkpoint",
                        "retry_unusable_answer",
                        "comparison",
                    }
                    target_binding = (
                        view.get_owner_refresh_binding(work[qid]["work_item_id"])
                        if registered_retry
                        else None
                    )
                    if (
                        not registered_retry
                        or target_binding is None
                        or work[qid]["generation"] != projected["generation"]
                        or canonical_sha256(target_binding["binding"].get("owner_control"))
                        != canonical_sha256(projected["owner_control"])
                    ):
                        raise ValueError("refresh_control_source_work_changed")
                work[qid].update(
                    owner_control=projected["owner_control"],
                    control_dispatch=projected["decision"],
                    controlled_generation=projected["generation"],
                )
                seen.add(qid)
            if seen != set(request["question_ids"]):
                raise ValueError("refresh_control_scope_incomplete")
        allowed_currencies = (
            {"USD", "CNY"}
            if schema_version in {"1.1.0", "1.2.0", "1.3.0", "1.4.0", "1.5.0"}
            else {"USD"}
        )
        if status["currency"] not in allowed_currencies:
            raise ValueError("refresh_executor_currency_unsupported")
        remaining = max(
            0,
            status["max_cost_micros"]
            - status["spent_micros"]
            - status["reserved_micros"]
            - risk_hold,
        )
        requests = max(0, status["max_requests"] - status["requests"])
        quote = dict(
            currency=status["currency"],
            max_cost_micros=remaining,
            max_http_requests=requests,
            budget_state_sha256=canonical_sha256(
                dict(
                    policy_sha256=stored.policy_snapshot_sha256,
                    status=status,
                    work_items=work,
                    risk_hold_micros=risk_hold,
                    slots_available=room,
                    ledger_ref=canonical_sha256(str(view.path)),
                )
            ),
            budget_available=requests > 0
            and remaining >= stored.max_cost_per_attempt_micros
            and room,
        )
        if continuation_ref is not None:
            from src.storage.owner_exposure_repo import registered_cells_for_acceptance

            cells = registered_cells_for_acceptance(
                connection, request["policy_id"], continuation_ref
            )
            # Before a physical plan is registered, this preview describes the requested
            # works. Once registered, use the recorded physical cells for this route.
            planned = (
                len({row["cell_key"] for row in cells}) if cells else len(request["question_ids"])
            )
            quote.update(
                planned_physical_requests=planned,
                retained_unreconciled_attempts=status["unreconciled_attempts"],
                cash_actual_complete=status["cash_actual_complete"],
            )
        return dict(
            protocol="stockqa.refresh_inspection/" + schema_version,
            request_sha256=canonical_sha256(request),
            quote=quote,
            work_items=work,
            ledger_budget_sha256=canonical_sha256(
                dict(
                    policy_sha256=stored.policy_snapshot_sha256,
                    status=status,
                    risk_hold_micros=risk_hold,
                    ledger_ref=canonical_sha256(str(view.path)),
                )
            ),
            max_cost_per_attempt_micros=stored.max_cost_per_attempt_micros,
            pricing_basis="remaining_shared_Q09_budget_cap",
            reservation_created=False,
            API_requests=0,
        )


def _inspect_ordered_refresh(path, request, *, policy):
    """Compose native 1.1 reads inside one original ledger read snapshot."""
    from .quick_scan_owner_refresh_journal import (
        api_owner_refresh_journal_ordered_targets as ordered_targets,
    )

    if not isinstance(request, dict) or "ordered_route_targets" not in request:
        raise ValueError("refresh_inspection_request_invalid")
    selected = ordered_targets(request["ordered_route_targets"], model=request.get("model"))
    if any(selected[0][key] != request.get(key) for key in ("route_id", "provider_config_ref")):
        raise ValueError("refresh_executor_policy_route_mismatch")
    frozen_policy = copy.deepcopy(policy)
    normalized = budget_policy_projection(frozen_policy)
    view = ReadOnlyWorkView(path)
    inspections = []
    with view.inspection_transaction() as connection:
        stored = read_refresh_policy(connection, request["policy_id"], normalized)
        if any(
            stored.route_identity.get(target["route_id"])
            != {key: target[key] for key in ("provider_config_ref", "model", "quota_group")}
            for target in selected
        ):
            raise ValueError("refresh_executor_policy_route_mismatch")
        for target in selected:
            current = {
                key: copy.deepcopy(value)
                for key, value in request.items()
                if key != "ordered_route_targets"
            }
            current.update(
                {key: target[key] for key in ("route_id", "provider_config_ref", "model")}
            )
            inspections.append(
                inspect_refresh(
                    path,
                    current,
                    policy=frozen_policy,
                    schema_version="1.1.0",
                    _snapshot_view=view,
                )
            )
    original = inspections[0]
    if any(
        value["ledger_budget_sha256"] != original["ledger_budget_sha256"] for value in inspections
    ):
        raise ValueError("refresh_executor_budget_snapshot_changed")
    result = copy.deepcopy(original)
    result.update(
        protocol="stockqa.refresh_inspection/1.6.0", request_sha256=canonical_sha256(request)
    )
    # These are alternative routes under ONE cap, never independent budgets.
    result["quote"].update(
        max_cost_micros=min(value["quote"]["max_cost_micros"] for value in inspections),
        max_http_requests=min(value["quote"]["max_http_requests"] for value in inspections),
        budget_available=any(value["quote"]["budget_available"] for value in inspections),
        budget_state_sha256=canonical_sha256(
            dict(
                ordered_route_targets=selected,
                quotes=[value["quote"]["budget_state_sha256"] for value in inspections],
            )
        ),
    )
    return result


READ_ONLY_VIEW_API_PROTOCOL = "stockqa.read-only-work-view/1.3.0"
MODULE_API_PROTOCOL = READ_ONLY_VIEW_API_PROTOCOL
MODULE_API_EXPORTS = frozenset(
    {
        "ReadOnlyWorkView",
        "READ_ONLY_SCHEMA_VERSIONS",
        "READ_ONLY_VIEW_API_METHODS",
        "READ_ONLY_VIEW_API_PROTOCOL",
    }
)
READ_ONLY_VIEW_API_EXPORTS = MODULE_API_EXPORTS
