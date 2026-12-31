"""Link external retrieval to existing Q09 accounting without model rerouting.

The returned composite is a budget projection ONLY. Answer-model dispatch must
retain its original model policy and priority. No scheduler or ledger lives here.
"""

from __future__ import annotations

import copy
import hashlib
import json
import time
from typing import Any

from src.config.quick_scan_search_policy import SearchPolicy, execution_query_plans
from src.core.quick_scan_external_match import (
    MODEL_BUDGET_LABEL,
    assert_external_operation_reusable,
    bind_external_candidate,
    external_outcome_pending,
)
from src.core.quick_scan_mcp_protocol import STAGES, is_mcp_stage_ready
from src.providers.external_search_provider import (
    ADAPTER_VERSION,
    ExternalSearchProvider,
    ExternalSearchTransportError,
)
from src.utils.quick_scan_cost_resolver import ExternalSearchCostResolver
from src.utils.quick_scan_external_journal import (
    can_resume_unsent_external_operation,
)
from src.utils.quick_scan_external_read import (
    build_external_question_context as build_external_question_context,
    synthesize_dynamic_query_plans,
)
from src.utils.quick_scan_provider_health import QuickScanProviderHealth
from src.utils.quick_scan_work_store import (
    BudgetAdmissionError,
    Lease,
    QuickScanWorkStore,
    SendPermit,
    budget_policy_projection,
)
from src.utils.quick_scan_work_transport import (
    QuickScanBudgetBinding,
    QuickScanSendAttempt,
    build_owner_refresh_scope,
)


def build_shared_external_budget_policy(
    model_policy: dict[str, Any], search_policy: SearchPolicy
) -> dict[str, Any]:
    """Add admitted retrieval route identities to one unchanged spending owner."""
    original = budget_policy_projection(model_policy)
    execution_query_plans(search_policy)  # Requires the loader's unchanged 1.1 plan.
    if not search_policy.admitted or not search_policy.requires_external:
        raise ValueError("no executable admitted external route")
    shared = copy.deepcopy(model_policy)
    route_ids = {route["id"] for route in shared["routes"]}
    groups = {group["id"]: group for group in shared["quota_groups"]}
    for route_id in search_policy.admitted:
        route = next(item for item in search_policy.routes if item["route_id"] == route_id)
        pricing, dispatch = route["pricing"], route["dispatch"]
        if route_id in route_ids:
            raise ValueError("external and answer-model route identities overlap")
        if pricing["currency"] != original["currency"]:
            raise ValueError("search and answer-model budget currencies differ")
        if pricing["per_request_cap_micros"] > min(
            original["max_cost_per_attempt_micros"], original["max_cost_micros"]
        ):
            raise ValueError("external request bound exceeds the existing budget cap")
        group_id = dispatch["quota_group"]
        group_limit = dispatch["quota_group_max_in_flight"]
        if group_id in groups:
            if groups[group_id]["max_in_flight"] != group_limit:
                raise ValueError("external quota-group concurrency conflicts with the model policy")
        else:
            group = {"id": group_id, "max_in_flight": group_limit}
            groups[group_id] = group
            shared["quota_groups"].append(group)
        shared["routes"].append(
            {
                "id": route_id,
                "provider_config_ref": route["kind"],
                "external_request_cap_micros": pricing["per_request_cap_micros"],
                "external_tariff_sha256": hashlib.sha256(
                    _canonical(
                        {
                            "pricing": route["pricing"],
                            "charge_policy": route["metering"]["charge_policy"],
                            "usage_unit": route["metering"]["usage_unit"],
                            "rejected_request_cost_micros": route["metering"].get(
                                "rejected_request_cost_micros"
                            ),
                            "prepaid_quota": route.get("prepaid_quota"),
                        }
                    ).encode("utf-8")
                ).hexdigest(),
                "external_metering": {
                    "pricing_ref": route["metering"]["pricing_ref"],
                    "max_usage_units": route["metering"]["max_usage_units_per_request"],
                },
                "model": MODEL_BUDGET_LABEL,
                "quota_group": group_id,
                "max_in_flight": dispatch["max_in_flight"],
                "eligible": True,
                "unavailable_reason": None,
            }
        )
        route_ids.add(route_id)
    # A policy-version change never creates a new policy_id or resets counters.
    # Company/query/manifest/TTL belong to each retrieval operation, not the
    # shared spending owner. Hashing the entire search-policy file here would
    # fence every other company while a paid request is in flight.
    basis = {
        "model_budget_sha256": original["policy_snapshot_sha256"],
        "external_routes": [
            {
                key: copy.deepcopy(route[key])
                for key in ("route_id", "kind", "dispatch", "pricing", "metering")
            }
            for route_id in search_policy.admitted
            for route in search_policy.routes
            if route["route_id"] == route_id
        ],
    }
    shared["policy_version"] = (
        "external_budget/1.0.0:" + hashlib.sha256(_canonical(basis).encode("utf-8")).hexdigest()
    )
    budget_policy_projection(shared)  # Validate through the original Q09 owner.
    return shared


_CAPACITY_FULL_REASONS = frozenset(
    {
        "dispatch_global_capacity_full",
        "dispatch_quota_group_capacity_full",
        "dispatch_route_capacity_full",
    }
)
_EXTERNAL_CAPACITY_WAIT_SECONDS = 15.0
_EXTERNAL_CAPACITY_POLL_SECONDS = 0.25


def _begin_external_search_with_capacity_wait(
    store: QuickScanWorkStore,
    work_item_id: str,
    lease: Lease,
    request: dict[str, Any],
    *,
    max_wait_seconds: float = _EXTERNAL_CAPACITY_WAIT_SECONDS,
    poll_seconds: float = _EXTERNAL_CAPACITY_POLL_SECONDS,
) -> dict[str, Any]:
    """Wait briefly when external search concurrency slots are momentarily full."""
    deadline = time.monotonic() + max(0.0, float(max_wait_seconds))
    while True:
        try:
            return store.begin_external_search(work_item_id, lease, **request)
        except BudgetAdmissionError as error:
            if error.reason not in _CAPACITY_FULL_REASONS:
                raise
            remaining = deadline - time.monotonic()
            if remaining <= 0:
                raise
            time.sleep(min(poll_seconds, remaining))


def _canonical(value: Any) -> str:
    return json.dumps(
        value, sort_keys=True, ensure_ascii=False, separators=(",", ":"), allow_nan=False
    )


class ExternalRetrievalBlocked(RuntimeError):
    """Safe, specific stop reason; never raw provider error text or a key."""

    def __init__(self, reason: str) -> None:
        self.reason = reason
        super().__init__(reason)


def _eligible_external_record(record: dict[str, Any], policy: SearchPolicy, now: float) -> bool:
    result = record["result"]
    if external_outcome_pending(record):
        raise ExternalRetrievalBlocked("external_search_unresolved")
    if result is None:
        return False
    receipt = result["receipt"]
    ExternalSearchCostResolver(policy).verify_recorded_charge(record)
    if result["recorded_at"] > now:
        raise ValueError("external retrieval time is in the future")
    try:
        assert_external_operation_reusable(record, now)
    except BudgetAdmissionError as error:
        if error.reason in {"external_search_failed", "external_evidence_insufficient"}:
            return False  # A paid, terminal failure is never replayed as a new request.
        raise ExternalRetrievalBlocked(error.reason) from error
    return any(
        bind_external_candidate(entry, record["plan"]) is not None for entry in receipt["entries"]
    )


def _settle_mcp_controls(
    store: QuickScanWorkStore,
    work_item_id: str,
    lease: Lease,
    request: dict,
    provider: Any,
    resolver: Any,
    health_store: Any,
    decision: Any,
    *,
    group_id: str,
    unknown_reset_cooldown_seconds: int,
    rate_limit_cooldown_seconds: int,
    owner_refresh: Any = None,
) -> bool:
    """Journal every control HTTP using Q09; return False only for paid known failure."""
    owner_scope = build_owner_refresh_scope(
        owner_refresh, stores=(store,), work_item_ids=(work_item_id,)
    )
    for name in STAGES:
        stage = store.begin_mcp_stage(work_item_id, lease, stage=name, **request)
        if stage["send_required"]:
            attempt_id = stage["budget_attempt_id"]
            permit = QuickScanSendAttempt(
                None,
                attempt_id,
                SendPermit(attempt_id, stage["created_at"], 0),
                budget_binding=QuickScanBudgetBinding(store, request["policy"]),
                budget_attempt_id=attempt_id,
                mcp_stage_id=stage["stage_id"],
                owner_refresh_scope=owner_scope,
            )
            try:
                result = provider.fetch_mcp_control(permit)
                receipt, control = result["receipt"], result["control"]
            except ExternalSearchTransportError as error:
                receipt, control = error.receipt, None
            price = resolver(receipt)
            stage = store.record_mcp_stage(
                stage["stage_id"],
                receipt=receipt,
                control=control,
                actual_cost=None if price is None else price["actual_cost"],
                cost_source_ref=None if price is None else price["source_ref"],
            )
            _observe_search_health(
                receipt,
                stage.get("quota_accounting") or price,
                health_store,
                decision,
                group_id=group_id,
                route_id=request["route_id"],
                unknown_reset_cooldown_seconds=unknown_reset_cooldown_seconds,
                rate_limit_cooldown_seconds=rate_limit_cooldown_seconds,
            )
        if external_outcome_pending(stage):
            raise ExternalRetrievalBlocked("mcp_control_unresolved")
        resolver.verify_recorded_charge(stage)
        if not is_mcp_stage_ready(stage, store.now()):
            return False
    return True


def _observe_search_health(
    receipt: dict,
    price: Any,
    health_store: Any,
    decision: Any,
    *,
    group_id: str,
    route_id: str,
    unknown_reset_cooldown_seconds: int,
    rate_limit_cooldown_seconds: int,
) -> None:
    code, retry_after = receipt.get("provider_error_code"), receipt.get("retry_after_seconds")
    if receipt.get("route_kind", "").startswith("deepseek_") and receipt["http_status_code"] == 402:
        code = "insufficient_funds"
    if code in {
        "insufficient_quota",
        "quota_exceeded",
        "billing_hard_limit_reached",
        "account_quota_exceeded",
        "insufficient_funds",
    }:
        health_store.quota_exhausted(
            group_id,
            unknown_reset_cooldown_seconds=unknown_reset_cooldown_seconds,
            retry_after_seconds=retry_after,
        )
    elif receipt["http_status_code"] in {429, 408, 500, 504}:
        health_store.rate_limited(
            route_id,
            cooldown_seconds=retry_after or rate_limit_cooldown_seconds,
            source="retry_after" if retry_after is not None else "unknown",
        )
    if receipt["outcome"] == "response_available" and price is not None:
        health_store.probe_succeeded(group_id, decision.probe_token)


def retrieve_external_question_context(
    store: QuickScanWorkStore,
    work_item_id: str,
    lease: Lease,
    policy: SearchPolicy,
    model_policy: dict[str, Any],
    *,
    question_manifest_sha256: str,
    health_store: Any,
    unknown_reset_cooldown_seconds: int,
    rate_limit_cooldown_seconds: int,
    probe_lease_seconds: int = 180,
    owner_refresh: Any = None,
    observation_context: dict[str, Any] | None = None,
    identity: dict[str, Any] | None = None,
) -> dict[str, Any]:
    """Execute frozen or dynamically synthesized queries in search priority, reusing Q08/Q09 and the journal.

    Each candidate route sends at most once. A received, priced, known failure
    can move to the next route; an uncertain send/charge or failed persistence
    stops the whole question. No model dispatch or native receipt is made here.
    Only a matching, live-owner intent without a durable dispatch is resumable.
    """
    owner_scope = build_owner_refresh_scope(
        owner_refresh, stores=(store,), work_item_ids=(work_item_id,)
    )

    plans = execution_query_plans(policy)
    if not isinstance(store, QuickScanWorkStore) or not isinstance(lease, Lease):
        raise ValueError("external context requires a durable work store and lease")
    if not isinstance(health_store, QuickScanProviderHealth):
        raise ValueError("external retrieval requires the existing durable provider health owner")
    for name, value in (
        ("unknown_reset_cooldown_seconds", unknown_reset_cooldown_seconds),
        ("rate_limit_cooldown_seconds", rate_limit_cooldown_seconds),
        ("probe_lease_seconds", probe_lease_seconds),
    ):
        QuickScanProviderHealth._positive_seconds(value, name)
    item = store.get_item(work_item_id)
    store.assert_lease(item, lease, store.now())
    expected = policy.execution_plan
    if expected is None:
        required, _, _ = synthesize_dynamic_query_plans(
            store,
            item,
            policy,
            question_manifest_sha256=question_manifest_sha256,
            observation_context=observation_context,
            identity=identity,
        )
    else:
        if (
            expected["entity_id"] != item["entity_id"]
            or expected["identity_snapshot_sha256"] != item["identity_snapshot_sha256"]
            or expected["question_manifest_sha256"] != question_manifest_sha256
        ):
            raise ValueError("external policy does not match the independently frozen work authority")
        required = [plan for plan in plans if item["question_id"] in plan["question_ids"]]
        if not required:
            raise ValueError("external policy has no frozen queries for this question")
    shared = build_shared_external_budget_policy(model_policy, policy)
    store.configure_prepaid_search_quota(shared, policy, update_existing=False)
    resolver = ExternalSearchCostResolver(policy)
    operation_ids = []
    for plan in required:
        last_reason = "external_evidence_insufficient"
        for route_id in policy.admitted:  # Loader preserves the user's search priority.
            route = next(route for route in policy.routes if route["route_id"] == route_id)
            if (plan.get("operation") == "fetch") != (route["kind"] == "deepseek_fetch"):
                continue
            group_id = route["dispatch"]["quota_group"]
            request = dict(
                policy=shared,
                plan=plan,
                route_id=route_id,
                provider=route["kind"],
                quota_group=group_id,
                adapter_version=ADAPTER_VERSION,
                search_policy_sha256=policy.policy_sha256,
                endpoint=route["endpoint"],
            )
            try:
                previous = store.lookup_external_search(work_item_id, lease, **request)
            except BudgetAdmissionError as error:
                if error.reason == "external_pricing_bound_exceeded":
                    last_reason = error.reason
                    continue
                raise ExternalRetrievalBlocked(error.reason) from error
            if previous is not None and not can_resume_unsent_external_operation(
                previous, work_item_id, lease
            ):
                if _eligible_external_record(previous, policy, store.now()):
                    operation_ids.append(previous["operation_id"])
                    break
                continue
            try:
                provider = ExternalSearchProvider(policy, route_id)
            except ValueError as error:
                if str(error) == "credential_env_unset":
                    last_reason = "credential_env_unset"
                    continue
                raise
            decision = health_store.admit(
                route_id=route_id,
                group_id=group_id,
                unknown_reset_cooldown_seconds=unknown_reset_cooldown_seconds,
                probe_lease_seconds=probe_lease_seconds,
            )
            if not decision.allowed:
                if decision.reason is None:
                    raise ValueError("external provider health refused without a reason")
                last_reason = decision.reason
                continue
            try:
                if route["kind"] == "zai_mcp_streamable" and not _settle_mcp_controls(
                    store,
                    work_item_id,
                    lease,
                    request,
                    provider,
                    resolver,
                    health_store,
                    decision,
                    group_id=group_id,
                    unknown_reset_cooldown_seconds=unknown_reset_cooldown_seconds,
                    rate_limit_cooldown_seconds=rate_limit_cooldown_seconds,
                    owner_refresh=owner_refresh,
                ):
                    last_reason = "mcp_control_unusable"
                    continue
                operation = _begin_external_search_with_capacity_wait(
                    store, work_item_id, lease, request
                )
                if operation["send_required"]:
                    attempt_id = operation["budget_attempt_id"]
                    permit = QuickScanSendAttempt(
                        None,
                        attempt_id,
                        SendPermit(attempt_id, operation["created_at"], 0),
                        budget_binding=QuickScanBudgetBinding(store, shared),
                        budget_attempt_id=attempt_id,
                        external_operation_id=operation["operation_id"],
                        owner_refresh_scope=owner_scope,
                    )
                    try:
                        receipt = provider.fetch(
                            permit, query=plan["query"], top_k=plan["top_k"], locale=plan["locale"]
                        )
                    except ExternalSearchTransportError as error:
                        receipt = error.receipt
                    price = resolver(receipt)
                    operation = store.record_external_search(
                        operation["operation_id"],
                        receipt=receipt,
                        actual_cost=None if price is None else price["actual_cost"],
                        cost_source_ref=None if price is None else price["source_ref"],
                    )
                    _observe_search_health(
                        receipt,
                        operation.get("quota_accounting") or price,
                        health_store,
                        decision,
                        group_id=group_id,
                        route_id=route_id,
                        unknown_reset_cooldown_seconds=unknown_reset_cooldown_seconds,
                        rate_limit_cooldown_seconds=rate_limit_cooldown_seconds,
                    )
                if _eligible_external_record(operation, policy, store.now()):
                    operation_ids.append(operation["operation_id"])
                    break
            except BudgetAdmissionError as error:
                if error.reason == "external_pricing_bound_exceeded":
                    last_reason = error.reason
                    continue
                raise ExternalRetrievalBlocked(error.reason) from error
            finally:
                # Does nothing for a normal route or a probe already settled;
                # on a persistence failure it prevents a free immediate probe.
                health_store.probe_failed(
                    group_id,
                    decision.probe_token,
                    unknown_reset_cooldown_seconds=unknown_reset_cooldown_seconds,
                )
        else:
            raise ExternalRetrievalBlocked(last_reason)
    return build_external_question_context(
        store,
        work_item_id,
        lease,
        policy,
        operation_ids,
        question_manifest_sha256=question_manifest_sha256,
        observation_context=observation_context,
    )


# Versioned cross-module contract. Consumers use these exports, never owner internals.
MODULE_API_PROTOCOL = "stockqa.external-context-module/1.0.0"
MODULE_API_EXPORTS = frozenset(["bind_external_candidate"])
