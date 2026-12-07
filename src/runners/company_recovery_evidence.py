"""Read the original execution evidence for one StockQA company run.

Three public capabilities, each reading only original records through their
established interfaces:

* ``read_original_execution_evidence`` — the approved runtime ports and the
  readonly-recovery decision. The shared document is read by the entry itself,
  between the lease admission and the controls admission, exactly like the
  original inline order.
* ``select_original_questions`` — the registered scope's question selection.
* ``recover_original_shared_company_answers`` — the saved-result branch: it
  constructs its results through the original ledger's saved records and the
  existing ordered-route and hydration interfaces, protecting the original
  run number, the original spend and every unconfirmed send state.
"""

from __future__ import annotations

import json
import logging
from collections.abc import Mapping
from dataclasses import dataclass
from pathlib import Path
from typing import TYPE_CHECKING, Any, Callable, Dict, List, Optional, Protocol, cast

from src.core.models import QABatchResult, Question
from src.core.qa_engine import QAEngine
from src.runners.company_run_request import CompanyRunRequest
from src.storage.atomic_output import atomic_write_text
from src.utils.logger import current_execution_references, record_execution_failure
from src.utils.quick_scan_owner_refresh_api import runtime_projection

if TYPE_CHECKING:
    from src.interfaces.quick_scan_owner_refresh import QuickScanOwnerRefreshPort
    from src.interfaces.quick_scan_result_proof import (
        QuickScanRecoveryLedger,
        QuickScanResultProofPort,
    )
    from src.utils.quick_scan_work_store import QuickScanWorkStore


class RecoveryClientFactory(Protocol):
    """Construct a credential-free route client for original paid recovery."""

    def __call__(self, *, model: str, provider_name: str) -> Any: ...


@dataclass(frozen=True, slots=True)
class OriginalExecutionEvidence:
    """The original evidence a run may consume before any model execution."""

    shared_document: Optional[Dict[str, Any]]
    recovery_store: Optional["QuickScanWorkStore"]
    approved_session: Optional["QuickScanOwnerRefreshPort"]
    approved_snapshot: Optional[Any]
    approved_runtime: Optional[Any]
    readonly_recovery: bool


def _recovery_references(
    *,
    references: Mapping[str, Any] | None = None,
    run_id: str | None = None,
    attempt_id: str | None = None,
    provider: str | None = None,
) -> dict[str, Any]:
    merged: dict[str, Any] = dict(current_execution_references())
    if references:
        merged.update(references)
    if run_id:
        merged["run_id"] = run_id
    if attempt_id:
        merged["attempt_id"] = attempt_id
    if provider:
        merged.setdefault("provider", provider)
    return merged


def read_original_execution_evidence(
    request: CompanyRunRequest,
    *,
    shared_document: Optional[Dict[str, Any]],
    runtime_authority: Optional[Dict[str, Any]],
    prepare_runtime_execution: Callable[..., Any],
    logger: logging.Logger | None = None,
    references: Mapping[str, Any] | None = None,
    run_id: str | None = None,
    attempt_id: str | None = None,
) -> OriginalExecutionEvidence:
    """Read the original approved runtime for one request.

    The shared document is passed in already read by the entry, in its
    original order between the lease admission and the controls admission.
    """
    approved_runtime = None
    approved_session = None
    approved_snapshot = None
    recovery_store = None
    refs = _recovery_references(
        references=references,
        run_id=run_id,
        attempt_id=attempt_id,
        provider=request.provider,
    )
    if request.native_source is not None:
        try:
            if runtime_authority is None or runtime_authority.get("schema_version") != "3.0.0":
                raise ValueError("approved refresh requires complete authority3/context2")
            approved_runtime = prepare_runtime_execution(
                request.refresh_admission_config,
                request.refresh_confirmation_id,
                located=request.native_source,
                provider=request.provider,
                recovery_only=request.shared_company_recovery_only,
                allow_unknown_only=request.shared_company_recovery_only,
                input_paths={
                    "manifest.json": request.question_manifest,
                    "identity.json": request.identity_snapshot_path,
                    "authority.json": request.c06_authority_path,
                    "owner-config.json": request.owner_refresh_config,
                    "questions.json": request.config_path,
                },
            )
            recovery_store = approved_runtime.ledger
            approved_session = approved_runtime.owner
            approved_snapshot = approved_session.snapshot()
            if approved_snapshot.needs_new_dispatch and not request.shared_company_recovery_only:
                approved_session.assert_execution_controls(
                    pack_size=request.question_pack_size,
                    thinking_enabled=request.generation.get("thinking_enabled"),
                    max_output_tokens=request.generation.get("max_output_tokens"),
                )
        except Exception as error:
            record_execution_failure(
                logger,
                error,
                stage="company.recovery_evidence",
                references=refs,
            )
            raise
    readonly_recovery = approved_snapshot is not None and not approved_snapshot.needs_new_dispatch
    return OriginalExecutionEvidence(
        shared_document=shared_document,
        recovery_store=recovery_store,
        approved_session=approved_session,
        approved_snapshot=approved_snapshot,
        approved_runtime=approved_runtime,
        readonly_recovery=readonly_recovery,
    )


def select_original_questions(evidence: OriginalExecutionEvidence, questions: List[Any]) -> None:
    """Keep only the question IDs of the original registered work when replaying it."""
    if evidence.approved_snapshot is None:
        return
    selected = set(evidence.approved_snapshot.requested_question_ids)
    if not all(isinstance(question, Question) for question in questions):
        raise ValueError("owner_refresh_requires_stable_question_items")
    question_items = cast(List[Question], questions)
    questions[:] = [question for question in question_items if question.question_id in selected]


def shared_recovery_report_state(
    unknown_question_ids, recovery_work_item_ids, never_sent_question_ids, remaining_question_ids
):
    """Project recovery-only work into a stable, non-dispatching report state."""
    has_unknown = bool(unknown_question_ids)
    never_sent_only = (
        not recovery_work_item_ids
        and bool(never_sent_question_ids)
        and len(never_sent_question_ids) == len(remaining_question_ids)
    )
    return {
        "recovery_mode": (
            "received_plus_unknown"
            if has_unknown and recovery_work_item_ids
            else (
                "outcome_unknown_only"
                if has_unknown
                else "never_sent_only" if never_sent_only else "received_original_response"
            )
        ),
        "status": (
            "paused_unknown"
            if has_unknown
            else "partial" if remaining_question_ids else "completed"
        ),
        "pause_reason": (
            "original_send_outcome_unknown"
            if has_unknown
            else "original_scope_never_sent" if never_sent_only else None
        ),
    }


def recover_original_shared_company_answers(
    session,
    shared_config,
    questions,
    *,
    ledger: "QuickScanRecoveryLedger",
    result_proof: "QuickScanResultProofPort",
    lifecycle_factory,
    identity,
    company,
    entity_id,
    output,
    recovery_client_factory: Optional[RecoveryClientFactory] = None,
    run_ordered_company_scan: Optional[Callable[..., Any]] = None,
    refresh_result_builder: Optional[Callable[..., Dict[str, Any]]] = None,
    project_runtime: Optional[Callable[[Any], Any]] = None,
    logger: logging.Logger | None = None,
    references: Mapping[str, Any] | None = None,
    run_id: str | None = None,
    attempt_id: str | None = None,
) -> int:
    """Preserve paid answers without loading today's sending configuration."""
    refs = _recovery_references(
        references=references,
        run_id=run_id,
        attempt_id=attempt_id,
    )
    try:
        return _recover_original_shared_company_answers_impl(
            session,
            shared_config,
            questions,
            ledger=ledger,
            result_proof=result_proof,
            lifecycle_factory=lifecycle_factory,
            identity=identity,
            company=company,
            entity_id=entity_id,
            output=output,
            recovery_client_factory=recovery_client_factory,
            run_ordered_company_scan=run_ordered_company_scan,
            refresh_result_builder=refresh_result_builder,
            project_runtime=project_runtime,
            logger=logger,
            refs=refs,
        )
    except Exception as error:
        record_execution_failure(
            logger,
            error,
            stage="company.recovery_answers",
            references=refs,
        )
        raise


def _recover_original_shared_company_answers_impl(
    session,
    shared_config,
    questions,
    *,
    ledger: "QuickScanRecoveryLedger",
    result_proof: "QuickScanResultProofPort",
    lifecycle_factory,
    identity,
    company,
    entity_id,
    output,
    recovery_client_factory: Optional[RecoveryClientFactory],
    run_ordered_company_scan: Optional[Callable[..., Any]],
    refresh_result_builder: Optional[Callable[..., Dict[str, Any]]],
    project_runtime: Optional[Callable[[Any], Any]],
    logger: logging.Logger | None,
    refs: dict[str, Any],
) -> int:
    if logger is not None:
        logger.info(
            "恢复原始公司共享答案 run_id=%s attempt_id=%s",
            refs.get("run_id", ""),
            refs.get("attempt_id", ""),
        )
    projector = runtime_projection if project_runtime is None else project_runtime
    snapshot = projector(session)
    pairs = []
    recovery_route_work_ids = set(snapshot.recovery_work_item_ids)
    unknown_route_work_ids = set()
    route_attempts: list[tuple[str, dict[str, Any]]] = []
    for question_id, entry in snapshot.entries.items():
        work_id = entry.get("work_item_id")
        if entry.get("kind") != "work" or not isinstance(work_id, str):
            continue
        attempts = ledger.list_attempts(work_id)
        if work_id in snapshot.recovery_work_item_ids:
            route_attempts.extend(
                (work_id, attempt)
                for attempt in attempts
                if attempt.get("phase") == "response_available"
            )
        if work_id not in snapshot.remaining_work_item_ids:
            continue
        if attempts and attempts[-1].get("phase") in {"send_intent", "uncertain"}:
            unknown_route_work_ids.add(work_id)
            route_attempts.append((work_id, attempts[-1]))
    recovery_route_work_ids.update(unknown_route_work_ids)
    if recovery_route_work_ids:
        ordered_targets = snapshot.ordered_route_targets
        if ordered_targets is None:
            legacy_route = snapshot.legacy_route_target or {}
            approved_routes = [
                dict(
                    id=legacy_route.get("route_id"),
                    provider_config_ref=legacy_route.get("provider_config_ref"),
                    model=legacy_route.get("model"),
                    provider=legacy_route.get("provider"),
                )
            ]
        else:
            approved_routes = [
                {**dict(target), "id": target.get("route_id")} for target in ordered_targets
            ]
        routes_by_binding = {
            (route.get("id"), route.get("provider_config_ref"), route.get("model")): route
            for route in approved_routes
        }
        used_bindings = set()
        for work_id, attempt in route_attempts:
            if work_id not in recovery_route_work_ids:
                continue
            binding = (attempt["route_id"], attempt["provider"], attempt["model_requested"])
            if binding not in routes_by_binding:
                raise ValueError("shared_recovery_original_route_unavailable")
            used_bindings.add(binding)
        for route in approved_routes:
            binding = (
                route.get("id"),
                route.get("provider_config_ref"),
                route.get("model"),
            )
            if binding not in used_bindings:
                continue
            response_vendors = set()
            has_unknown_route = False
            for work_id, attempt in route_attempts:
                if (
                    work_id not in recovery_route_work_ids
                    or (attempt["route_id"], attempt["provider"], attempt["model_requested"])
                    != binding
                ):
                    continue
                response = ledger.get_attempt_response(attempt["attempt_id"])
                if response is not None:
                    response_vendors.add(response["receipt"]["provider"])
                elif work_id in unknown_route_work_ids:
                    has_unknown_route = True
            vendors = response_vendors or ({route.get("provider")} if has_unknown_route else set())
            vendors.discard(None)
            if len(vendors) != 1:
                if not vendors:
                    continue
                raise ValueError("paid_recovery_original_response_vendor_required")
            if route.get("provider") not in (None, next(iter(vendors))):
                raise ValueError("shared_recovery_original_route_unavailable")
            if recovery_client_factory is None:
                raise RuntimeError("recovery_client_factory is not bound")
            pairs.append(
                (
                    route,
                    recovery_client_factory(
                        model=cast(str, route["model"]),
                        provider_name=next(iter(vendors)),
                    ),
                ),
            )
    registration = session.snapshot()
    if pairs:
        route = pairs[0][0]
        lifecycle = lifecycle_factory(
            entity_id=entity_id,
            run_id=registration.record["inputs"]["run_id"],
            scan_id=registration.record["inputs"]["scan_id"],
            identity=identity,
            transport_managed=True,
            owner_refresh_session=session,
            c06_authority=registration.bundle["authority"],
            route_id=cast(str, route["id"]),
            provider_name=cast(str, route["provider_config_ref"]),
            model_requested=cast(str, route["model"]),
            observation_context=registration.observation_context,
            scope_by_question=dict(registration.scope_bindings),
            generation_by_question={
                qid: session.existing_work(qid)["generation"]
                for qid, entry in snapshot.entries.items()
                if entry["kind"] == "work"
            },
        )
        if run_ordered_company_scan is None:
            raise RuntimeError("ordered company scan dispatcher is not bound")
        try:
            run_ordered_company_scan(
                lifecycle, pairs, config=shared_config, questions=questions, recovery_only=True
            )
        except ValueError as error:
            # The shared engine has already inspected the original pending
            # intent through the public Runtime port. With no native safe
            # receipt there is intentionally nothing to hydrate; preserve
            # that outcome for the report below.
            if (
                str(error) != "shared_company_original_saved_response_required"
                or not unknown_route_work_ids
            ):
                raise
        batch = QAEngine.hydrate_saved_questions(questions, lifecycle, allow_partial=True)
    else:
        batch = QABatchResult(total_questions=len(questions))
    publish_original_recovery_state(
        session,
        batch,
        snapshot,
        registration,
        ledger,
        result_proof,
        questions,
        entity_id=entity_id,
        company=company,
        output=output,
        refresh_result_builder=refresh_result_builder,
    )
    return 0


def publish_original_recovery_state(
    session,
    batch,
    snapshot,
    registration,
    ledger,
    result_proof,
    questions,
    *,
    entity_id,
    company,
    output,
    refresh_result_builder: Optional[Callable[..., Dict[str, Any]]] = None,
) -> None:
    """Build and publish the original recovery report from saved records only."""
    unavailable = [
        result.question.question_id for result in batch.results if result.answer.status == "error"
    ]
    saved = [
        result.question.question_id for result in batch.results if result.answer.status != "error"
    ]
    remaining = [q.question_id for q in questions if q.question_id not in saved]
    QAEngine.output_results(
        batch,
        output,
        quick_scan_context=dict(
            entity_id=entity_id,
            company_name=company,
            provider_name=(snapshot.legacy_route_target or {}).get("provider_config_ref")
            or registration.plan.get("provider"),
            requested_model=registration.plan["model"],
            result_proof_port=result_proof,
        ),
        owner_refresh_session=session,
        refresh_result_builder=refresh_result_builder,
    )
    unknown_question_ids = []
    unknown_intent_question_ids = []
    unknown_dispatch_receipt_question_ids = []
    never_sent_question_ids = []
    recovery_ids = set(snapshot.recovery_work_item_ids)
    remaining_ids = set(snapshot.remaining_work_item_ids)
    for question_id, entry in snapshot.entries.items():
        work_id = entry.get("work_item_id")
        if entry.get("kind") != "work" or work_id not in remaining_ids:
            continue
        attempts = ledger.list_attempts(work_id)
        if attempts and attempts[-1].get("phase") in {"send_intent", "uncertain"}:
            unknown_question_ids.append(question_id)
            attempt_id = attempts[-1]["attempt_id"]
            transmission = ledger.get_attempt_transmission(attempt_id)
            if transmission.get("send_intent_at") is None:
                raise ValueError("shared_recovery_unknown_send_intent_unavailable")
            unknown_intent_question_ids.append(question_id)
            receipt_record = ledger.get_subject_dispatch_receipt(attempt_id)
            if receipt_record is not None:
                dispatch_request = receipt_record["receipt"]["dispatch_request"]
                if (
                    dispatch_request.get("work_item_id") != work_id
                    or dispatch_request.get("work_attempt_id") != attempt_id
                    or dispatch_request.get("question_id") != question_id
                ):
                    raise ValueError("shared_recovery_unknown_dispatch_receipt_mismatch")
                unknown_dispatch_receipt_question_ids.append(question_id)
        elif not attempts or all(
            attempt.get("phase") in {"prepared", "abandoned_unsent"}
            and ledger.get_attempt_transmission(attempt["attempt_id"]).get("send_intent_at") is None
            for attempt in attempts
        ):
            never_sent_question_ids.append(question_id)
    recovery_state = shared_recovery_report_state(
        unknown_question_ids,
        recovery_ids,
        never_sent_question_ids,
        remaining,
    )
    report = {
        **session.dispatch_scope_report(batch),
        **recovery_state,
        "unknown_question_ids": unknown_question_ids,
        "unknown_intent_question_ids": unknown_intent_question_ids,
        "unknown_dispatch_receipt_question_ids": unknown_dispatch_receipt_question_ids,
        "never_sent_question_ids": never_sent_question_ids,
        "saved_question_ids": saved,
        "checkpoint_unavailable_question_ids": unavailable,
        "remaining_question_ids": remaining,
        "original_question_count": len(questions),
        "restored_question_count": len(saved),
        "API_requests": 0,
        "dispatch_started": False,
    }
    destination = Path(output)
    destination.parent.mkdir(parents=True, exist_ok=True)
    atomic_write_text(
        destination.with_suffix(destination.suffix + ".scope.json"),
        json.dumps(report, ensure_ascii=False, allow_nan=False, indent=2) + "\n",
    )
    print(json.dumps(report, ensure_ascii=False, allow_nan=False))
