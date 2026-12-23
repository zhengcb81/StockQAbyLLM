"""Read the original execution evidence for one StockQA company run."""

from __future__ import annotations

import logging
from collections.abc import Mapping
from dataclasses import dataclass
from typing import TYPE_CHECKING, Any, Callable, List, Optional, cast

from src.core.models import Question
from src.runners.company_run_request import CompanyRunRequest
from src.utils.logger import current_execution_references, record_execution_failure

if TYPE_CHECKING:
    from src.interfaces.quick_scan_owner_refresh import QuickScanOwnerRefreshPort
    from src.utils.quick_scan_work_store import QuickScanWorkStore


@dataclass(frozen=True, slots=True)
class OriginalExecutionEvidence:
    """The original evidence a run may consume before any model execution."""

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
    runtime_authority: Optional[dict[str, Any]],
    prepare_runtime_execution: Callable[..., Any],
    logger: logging.Logger | None = None,
    references: Mapping[str, Any] | None = None,
    run_id: str | None = None,
    attempt_id: str | None = None,
) -> OriginalExecutionEvidence:
    """Read the original approved runtime for one request."""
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
                recovery_only=False,
                allow_unknown_only=False,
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
            if approved_snapshot.needs_new_dispatch:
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
