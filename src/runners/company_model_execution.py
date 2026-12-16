"""Bind and execute one StockQA company model dispatch.

The public entry hands over the explicit request, the original evidence and
the provider plan. The two capabilities here are the ones the old single
coordinator performed inline: binding the original work lifecycle from the
resolved run coordinates, and executing the model dispatch exactly once
under its original budget and transport bindings. Every value is passed in
explicitly, so a plain non-inheriting stub can drive either capability.
"""

from __future__ import annotations

import json
import time
from dataclasses import dataclass
from datetime import datetime, timezone
from pathlib import Path
from typing import TYPE_CHECKING, Any, Callable, Dict, List, Optional, cast

from src.config.quick_scan_search_policy import policy_receipt
from src.config.settings import DEFAULT_MAX_OUTPUT_TOKENS, DEFAULT_QUICK_SCAN_WORK_DB_FILENAME
from src.core.models import Question
from src.interfaces.dispatch_context import (
    BudgetBinding,
    DispatchContext,
    PromptPolicyContext,
)
from src.interfaces.search_controls import resolve_search_endpoint
from src.runners.company_run_request import CompanyRunCoordinates, CompanyRunRequest
from src.utils import quick_scan_question_manifest
from src.utils.quick_scan_owner_refresh_api import owner_routing_policy

if TYPE_CHECKING:
    from src.core.models import QABatchResult
    from src.core.qa_engine import QAEngine
    from src.interfaces.quick_scan_owner_refresh import QuickScanOwnerRefreshPort
    from src.interfaces.quick_scan_result_proof import QuickScanResultProofPort
    from src.runners.company_recovery_evidence import OriginalExecutionEvidence
    from src.utils.quick_scan_work_store import QuickScanWorkStore


@dataclass(frozen=True, slots=True)
class CompanyModelExecution:
    """One bound dispatch: its engine, scope, budget and transport bindings."""

    engine: "QAEngine"
    questions: List[Any]
    processing_options: Dict[str, Any]
    execution_routes: List[Dict[str, Any]]
    route_providers: List[Any]
    cost_resolver: Any
    thinking_enabled: Optional[bool]
    max_output_tokens: Optional[int]
    recovery_only: bool
    approved_session: Optional["QuickScanOwnerRefreshPort"]
    work_lifecycle: Optional[Any]
    quick_scan_policy: Optional[Dict[str, Any]]
    shared_document: Optional[Dict[str, Any]]
    budget_store: Optional["QuickScanWorkStore"]
    shared_budget_policy: Optional[Dict[str, Any]]
    complete_transport: bool


def resolve_company_run_coordinates(
    request: CompanyRunRequest,
    *,
    quick_scan_policy: Optional[Dict[str, Any]],
    execution_routes: List[Dict[str, Any]],
    approved_session: Optional["QuickScanOwnerRefreshPort"],
) -> CompanyRunCoordinates:
    """Resolve the explicit run coordinates for one legitimate new dispatch.

    Q09: the pair reserves against the FIRST ELIGIBLE route (the cascade may
    fall back afterwards; total-ledger conservation is unaffected, route
    attribution is the intended route — disclosed on the Q09 card).
    """
    budget_pair_policy = None
    budget_pair_route = None
    primary_route = None
    if quick_scan_policy is not None and quick_scan_policy.get("configured"):
        primary_route = next(
            (
                r
                for r in (
                    execution_routes
                    if request.shared_company_recovery_only
                    else (
                        approved_session.execution_routes(quick_scan_policy)
                        if approved_session is not None
                        else quick_scan_policy.get("routes", [])
                    )
                )
                if r.get("eligible") or request.shared_company_recovery_only
            ),
            None,
        )
        if primary_route is not None:
            budget_pair_policy = quick_scan_policy
            budget_pair_route = {
                "route_id": primary_route["id"],
                "provider": primary_route["provider_config_ref"],
                "model_requested": primary_route["model"],
                "quota_group": primary_route["quota_group"],
            }
    # Q10/Q07 glue: the attempt's ``model_requested`` must name the model that
    # actually answers, otherwise the checkpoint contract
    # (attempt.model_requested == receipt.actual_model) can never hold and NO
    # checkpoint — hence no C06 package — would ever land on the production
    # activation path.
    if primary_route is not None:
        lifecycle_model = primary_route["model"]
    elif quick_scan_policy is not None and quick_scan_policy.get("routes"):
        lifecycle_model = quick_scan_policy["routes"][0]["model"]
    else:
        lifecycle_model = None
    fallback = (quick_scan_policy or {}).get("routes", [{}])[0]
    return CompanyRunCoordinates(
        entity_id=request.entity_id,
        lease_seconds=request.work_lease_seconds,
        route_id=(primary_route or fallback).get("id", "cli"),
        provider_name=(primary_route or fallback).get("provider_config_ref", "quick-scan-cli"),
        model_requested=lifecycle_model or "quick-scan",
        model_resolution=(primary_route or fallback).get("model_resolution"),
        budget_policy=budget_pair_policy,
        budget_route=budget_pair_route,
    )


def resolve_original_run_identity(
    approved_session: Optional["QuickScanOwnerRefreshPort"],
) -> tuple[str, str]:
    """The original registration's run/scan identity, or a fresh local one."""
    if approved_session is None:
        return "run-" + time.strftime("%Y%m%dT%H%M%SZ", time.gmtime()), "scan-l02"
    approved_record = approved_session.snapshot().record
    if approved_record is None:
        raise ValueError("approved_refresh_original_registration_unavailable")
    return (
        approved_record["inputs"]["run_id"],
        approved_record["inputs"]["scan_id"],
    )


def bind_company_run_lifecycle(
    request: CompanyRunRequest,
    evidence: OriginalExecutionEvidence,
    plan,
    *,
    manifest: Optional[Dict[str, Any]],
    c06_authority: Optional[Dict[str, Any]],
    search_document: Optional[Any],
    questions: List[Any],
    routing_fingerprint_for: Callable[[List[Any]], str],
    validate_owner_refresh_session: Callable[[Any], None],
    adapt_owner_refresh: Callable[[Any], Any],
    result_proof_port_for_store: Callable[[Any], "QuickScanResultProofPort"],
    open_work_store: Callable[[Path], "QuickScanWorkStore"],
    make_lifecycle: Callable[..., Any],
    prepare_owner_refresh: Optional[Callable[..., Any]] = None,
) -> tuple[
    Optional[Any], Optional["QuickScanOwnerRefreshPort"], Optional["QuickScanResultProofPort"]
]:
    """Bind the original work lifecycle from the frozen explicit coordinates."""
    owner_session: Optional["QuickScanOwnerRefreshPort"] = None
    result_proof: Optional["QuickScanResultProofPort"] = None
    if request.identity_payload is None:
        return None, owner_session, result_proof
    if not request.entity_id:
        raise ValueError("--identity-snapshot 需要 --entity-id")
    llm_config = plan.config
    if llm_config is None:
        # --identity-snapshot requires --require-search, which is the only
        # branch that binds the quick-scan config; keep the dependency
        # explicit instead of relying on branch order.
        raise RuntimeError("quick-scan lifecycle binding: llm config is not bound")
    work_store = plan.ledger or open_work_store(
        llm_config.config_file.parent / DEFAULT_QUICK_SCAN_WORK_DB_FILENAME
    )
    result_proof = (
        evidence.approved_runtime.result_proof
        if evidence.approved_runtime is not None
        else result_proof_port_for_store(work_store)
    )
    # Q13: the incremental plan over the frozen manifest is a read-only
    # receipt printed BEFORE dispatch; its per-question scope/generation
    # bindings are the only authority the lifecycle uses to attach work items.
    scope_bindings: Dict[str, Dict[str, str]] = {}
    generation_overrides: Dict[str, int] = {}
    routing_overrides: Dict[str, str] = {}
    if manifest is not None and request.owner_refresh_config is None:
        frozen_entity = request.entity_id
        scope_bindings = quick_scan_question_manifest.manifest_scope_bindings(
            manifest,
            entity_id=frozen_entity,
            security_scope_id=request.security_scope_id,
        )
        dispatch_plan = quick_scan_question_manifest.plan_manifest_dispatch(
            manifest,
            work_store,
            entity_id=frozen_entity,
            identity_snapshot_sha256=request.identity_payload["identity_snapshot_sha256"],
            bindings=scope_bindings,
        )
        generation_overrides = dispatch_plan["generation_by_question"]
        routing_overrides = dispatch_plan["routing_fingerprint_by_question"]
        print(json.dumps(dispatch_plan, ensure_ascii=False, sort_keys=True))
    coordinates = resolve_company_run_coordinates(
        request,
        quick_scan_policy=plan.policy,
        execution_routes=plan.routes,
        approved_session=evidence.approved_session,
    )
    if request.owner_refresh_config is not None:
        if coordinates.budget_route is None or manifest is None:
            raise ValueError("owner_refresh_requires_admitted_model_and_manifest")
        if c06_authority is not None and (
            not isinstance(c06_authority, dict)
            or c06_authority.get("schema_version") not in {"1.0.0", "2.0.0", "3.0.0"}
        ):
            raise ValueError("owner_refresh_c06_authority_invalid")
        # The route configuration reference is durable work identity;
        # current-answer reuse compares the actual allowlisted adapter.
        provider_config = llm_config.get_provider_config(coordinates.budget_route["provider"])
        if provider_config is None:
            raise ValueError("owner_refresh_provider_config_missing")
        _, refresh_provider, _ = resolve_search_endpoint(
            provider_config["base_url"],
            coordinates.budget_route["model_requested"],
            coordinates.budget_route["provider"],
            external_context_only=search_document is not None and search_document.requires_external,
            protocol=provider_config.get("protocol"),
            capabilities=provider_config.get("capabilities"),
        )
        if evidence.approved_session is not None:
            evidence.approved_session.assert_provider_model(
                refresh_provider, coordinates.budget_route["model_requested"]
            )
            # Loading selects the frozen approved route. Each paid dispatch
            # performs its own current permission check.
            validate_owner_refresh_session(evidence.approved_session)
            owner_session = evidence.approved_session
        else:
            if prepare_owner_refresh is None:
                raise RuntimeError("owner refresh client factory is not bound")
            owner_session = adapt_owner_refresh(
                prepare_owner_refresh(
                    Path(request.owner_refresh_config),
                    manifest,
                    work_store,
                    identity=request.identity_payload,
                    provider=refresh_provider,
                    model=coordinates.budget_route["model_requested"],
                    now=datetime.now(timezone.utc).isoformat().replace("+00:00", "Z"),
                    observation_context=(
                        c06_authority.get("observation_context")
                        if isinstance(c06_authority, dict)
                        else None
                    ),
                )
            )
        owner_snapshot = owner_session.snapshot()
        scope_bindings = dict(owner_snapshot.scope_bindings)
        generation_overrides = {
            qid: row["generation"]
            for qid, row in owner_snapshot.fields.items()
            if type(row.get("generation")) is int
        }
        routing_overrides = owner_routing_policy(owner_session).routing_fingerprints()
        print(json.dumps(owner_snapshot.plan, ensure_ascii=False, sort_keys=True))
    run_id, scan_id = resolve_original_run_identity(evidence.approved_session)
    work_lifecycle = make_lifecycle(
        work_store,
        entity_id=request.entity_id,
        run_id=run_id,
        scan_id=scan_id,
        identity=request.identity_payload,
        lease_seconds=request.work_lease_seconds,
        routing_fingerprint=routing_fingerprint_for(questions),
        budget_policy=coordinates.budget_policy,
        budget_route=coordinates.budget_route,
        model_requested=coordinates.model_requested,
        model_resolution=coordinates.model_resolution,
        route_id=coordinates.route_id,
        provider_name=coordinates.provider_name,
        c06_authority=c06_authority,
        observation_context=(
            c06_authority.get("observation_context") if isinstance(c06_authority, dict) else None
        ),
        scope_by_question=scope_bindings,
        generation_by_question=generation_overrides,
        routing_fingerprint_by_question=routing_overrides,
        transport_managed=True,
        owner_refresh_session=owner_session,
        external_retrieval=(
            {
                "policy": search_document,
                "model_policy": plan.policy,
                "question_manifest_sha256": cast(Dict[str, Any], manifest)["manifest_sha256"],
                "health_store": plan.health,
                "unknown_reset_cooldown_seconds": 60,
                "rate_limit_cooldown_seconds": 60,
            }
            if search_document is not None and search_document.requires_external
            else None
        ),
    )
    return work_lifecycle, owner_session, result_proof


def prepare_company_model_execution(
    request: CompanyRunRequest,
    *,
    engine: "QAEngine",
    questions: List[Any],
    plan,
    approved_session: Optional["QuickScanOwnerRefreshPort"],
    work_lifecycle: Optional[Any],
    shared_document: Optional[Dict[str, Any]],
    c06_authority: Optional[Dict[str, Any]],
    search_document: Optional[Any],
) -> CompanyModelExecution:
    """Bind the engine, its scope and the original transport for one dispatch."""
    processing_options: Dict[str, Any] = (
        {"question_pack_size": request.question_pack_size, **request.generation}
        if request.question_pack_size > 1
        else {}
    )
    # Q10 complete path: EXPLICITLY turn the standard-answer transport on for
    # this run only when the loaded authority carries the frozen observation
    # context; every other run keeps the compact prompt.
    complete_transport = isinstance(c06_authority, dict) and c06_authority.get(
        "schema_version"
    ) in {"2.0.0", "3.0.0"}
    if search_document is not None and search_document.requires_external:
        print(
            json.dumps(
                policy_receipt(search_document, external_dispatch_enabled=True),
                ensure_ascii=False,
                sort_keys=True,
            )
        )
    return CompanyModelExecution(
        engine=engine,
        questions=questions,
        processing_options=processing_options,
        execution_routes=plan.routes,
        route_providers=plan.route_providers,
        cost_resolver=plan.cost_resolver,
        thinking_enabled=request.generation.get("thinking_enabled"),
        max_output_tokens=request.generation.get("max_output_tokens"),
        recovery_only=request.shared_company_recovery_only,
        approved_session=approved_session,
        work_lifecycle=work_lifecycle,
        quick_scan_policy=plan.policy,
        shared_document=shared_document,
        budget_store=plan.ledger,
        shared_budget_policy=plan.shared_budget_policy,
        complete_transport=complete_transport,
    )


def execute_company_model_dispatch(
    execution: CompanyModelExecution,
    *,
    configure_budget_binding: Optional[Callable[..., BudgetBinding]] = None,
    run_ordered_company_scan: Optional[Callable[..., Any]] = None,
) -> "QABatchResult":
    """Run the bound dispatch exactly once and return its batch result."""
    prompt = PromptPolicyContext(complete_standard_transport=bool(execution.complete_transport))
    budget: Optional[BudgetBinding] = None
    if execution.quick_scan_policy is not None and execution.quick_scan_policy["configured"]:
        if execution.budget_store is None:
            raise RuntimeError("quick-scan budget binding: budget store is not bound")
        if configure_budget_binding is None:
            raise RuntimeError("quick-scan budget binding: configurator is not bound")
        budget = configure_budget_binding(
            execution.budget_store,
            execution.shared_budget_policy or execution.quick_scan_policy,
            cost_resolver=execution.cost_resolver,
        )
    base_dispatch = DispatchContext(prompt=prompt, budget=budget)

    if execution.shared_document is None:
        return execution.engine.process_questions(
            execution.questions,
            **execution.processing_options,
            dispatch_context=base_dispatch,
        )
    if (
        execution.approved_session is None
        or execution.work_lifecycle is None
        or execution.quick_scan_policy is None
        or not execution.quick_scan_policy["configured"]
    ):
        raise ValueError("shared_company_original_configured_owner_required")
    if run_ordered_company_scan is None:
        raise RuntimeError("ordered company scan dispatcher is not bound")
    run_ordered_company_scan(
        execution.work_lifecycle,
        [
            (route, provider.client if provider is not None else None)
            for route, provider in zip(execution.execution_routes, execution.route_providers)
        ],
        config=execution.shared_document,
        questions=execution.questions,
        cost_resolver=execution.cost_resolver,
        question_pack_size=execution.processing_options.get("question_pack_size", 1),
        thinking_enabled=execution.thinking_enabled is not False,
        max_output_tokens=(
            execution.max_output_tokens
            if execution.max_output_tokens is not None
            else DEFAULT_MAX_OUTPUT_TOKENS
        ),
        recovery_only=execution.recovery_only,
    )
    return execution.engine.hydrate_questions(cast(List[Question], execution.questions))
