"""Explicit immutable dispatch context replacing ambient ContextVar state.

This module is pure stdlib + ``src.interfaces.*`` so upper-layer engines,
runners, providers, and transport code can pass a single explicit capability
bundle without ambient task-local state or storage/HTTP imports.
"""

from __future__ import annotations

import dataclasses
import re
from dataclasses import dataclass, field
from typing import Any, Callable, Mapping, Optional

from src.interfaces.model_resolution import normalize_model_resolution
from src.interfaces.quick_scan_owner_refresh import QuickScanOwnerRefreshPort
from src.interfaces.quick_scan_work_values import (
    Lease,
    QuickScanWorkPersistenceError,
    WorkBudgetAuthority,
    validate_sha256,
)
from src.interfaces.work_store_ports import (
    BudgetPort,
    QuestionPackStorePort,
    ResearchIntentStorePort,
    WorkDispatchStorePort,
)

_ENDPOINT_PROFILE_RE = re.compile(r"^stockqa\.endpoint-profile/1\.0\.0:[a-f0-9]{64}$")


@dataclass(frozen=True, slots=True)
class AnalysisSubjectScope:
    """Owner-bound legal issuer prompt boundary."""

    entity_id: str
    rule: str


def build_analysis_subject_scope(
    subject: Optional[Mapping[str, Any]],
) -> Optional[AnalysisSubjectScope]:
    """Build the issuer-only prompt boundary from an owner-verified subject dict.

    Validates ``ENT_`` and ``ASJ_`` identity formats identically to the legacy
    scope manager; non-``standalone_issuer`` kinds return ``None`` so prompt
    bytes remain unchanged.
    """
    if not isinstance(subject, Mapping) or subject.get("scope_kind") != "standalone_issuer":
        return None
    issuer = subject.get("primary_issuer_id")
    subject_id = subject.get("analysis_subject_id")
    if (
        not isinstance(issuer, str)
        or not re.fullmatch(r"ENT_[A-Za-z0-9_-]{1,100}", issuer)
        or not isinstance(subject_id, str)
        or not re.fullmatch(r"ASJ_[A-Za-z0-9_-]{1,100}", subject_id)
    ):
        raise ValueError("analysis_subject_scope_identity_invalid")
    rule = (
        f"Owner-bound analysis subject: {subject_id}; primary issuer: {issuer}.\n"
        "Research boundary: ISSUER_LEGAL_ONLY (standalone_issuer). This is a choice of the legal issuer as the research subject, "
        "NOT a claim that it has no subsidiaries, and NOT verification of a consolidated reporting perimeter.\n"
        "Do not attribute a consolidated group's, subsidiary's or another security's financial or operating numbers to this legal issuer. "
        "Keep the perimeter of each numerical measurement explicit; omit a measurement whose attribution is unverified. "
        "Clearly labeled group context may inform a provisional qualitative judgment about this issuer's business, "
        "without being asserted as a parent-company measurement. Do not require parent-only accounts "
        "or make the absence of a verified consolidated perimeter an automatic null-score condition. "
        "Keep the original question_id and state any judgment-critical scope uncertainty briefly. "
        "Do not silently switch the research subject or fill an unknown with a middle score.\n"
    )
    return AnalysisSubjectScope(entity_id=issuer, rule=rule)


@dataclass(frozen=True, slots=True)
class PromptPolicyContext:
    """Explicit prompt-generation policy replacing ambient prompt ContextVars."""

    complete_standard_transport: bool = False
    analysis_subject_scope: Optional[AnalysisSubjectScope] = None


@dataclass(frozen=True, slots=True)
class WorkBinding:
    """Bound single logical work item and lease for one dispatch."""

    store: WorkDispatchStorePort
    work_item_id: str
    lease: Lease
    budget_authority: WorkBudgetAuthority = WorkBudgetAuthority.TRANSPORT


@dataclass(frozen=True, slots=True)
class QuestionPackBinding:
    """Bound ordered unique leased question-pack members for one dispatch."""

    store: QuestionPackStorePort
    members: tuple[tuple[str, Lease], ...]

    def __post_init__(self) -> None:
        if (
            self.store is None
            or not callable(getattr(self.store, "get_question_pack", None))
            or not callable(getattr(self.store, "prepare_question_pack", None))
            or type(self.members) is not tuple
            or len(self.members) < 1
            or any(
                type(member) is not tuple
                or len(member) != 2
                or not isinstance(member[0], str)
                or not member[0]
                or not isinstance(member[1], Lease)
                for member in self.members
            )
            or len({member[0] for member in self.members}) != len(self.members)
        ):
            raise QuickScanWorkPersistenceError(
                "question pack requires exact unique leased members"
            )


@dataclass(frozen=True, slots=True)
class RouteBinding:
    """Frozen model route identity for one ordered-cascade or direct dispatch."""

    route_id: Any
    provider: Any
    model_requested: Any
    quota_group: Any = None
    model_resolution: Any = None

    def __post_init__(self) -> None:
        object.__setattr__(
            self, "model_resolution", normalize_model_resolution(self.model_resolution)
        )


@dataclass(frozen=True, slots=True)
class BudgetBinding:
    """Bound durable budget ledger and immutable policy for one dispatch run."""

    store: BudgetPort
    policy: dict[str, Any]
    cost_resolver: Optional[Callable[[dict], Optional[dict]]] = None
    independent_task: Optional[dict] = None
    company_request_scope: Optional[tuple] = None


@dataclass(frozen=True, slots=True)
class ExternalQuestionContext:
    """Frozen external search evidence payload bound to one leased work item."""

    store: WorkDispatchStorePort
    work_item_id: str
    lease: Lease
    policy: Any
    operation_ids: tuple[str, ...]
    question_manifest_sha256: str
    encoded: str
    context_sha256: str
    mode: str


@dataclass(frozen=True, slots=True)
class ResearchIntentBinding:
    """Explicit owner research intent binding for native send anchoring."""

    store: ResearchIntentStorePort
    task_sha256: str
    intent_sha256: str
    work_item_ids: tuple[str, ...]
    provided_context: Any = None
    endpoint_profile_id: Optional[str] = None

    def __post_init__(self) -> None:
        if (
            self.store is None
            or not callable(getattr(self.store, "research_intents", None))
            or not callable(getattr(self.store, "record_research_intent", None))
        ):
            raise ValueError("native_research_intent_binding_invalid")
        validate_sha256(self.task_sha256, "research task hash")
        validate_sha256(self.intent_sha256, "research intent hash")
        if self.endpoint_profile_id is not None and (
            not isinstance(self.endpoint_profile_id, str)
            or _ENDPOINT_PROFILE_RE.fullmatch(self.endpoint_profile_id) is None
        ):
            raise ValueError("native_endpoint_profile_binding_invalid")
        if (
            type(self.work_item_ids) is not tuple
            or len(self.work_item_ids) < 1
            or any(not isinstance(w, str) or not w for w in self.work_item_ids)
            or len(set(self.work_item_ids)) != len(self.work_item_ids)
        ):
            raise ValueError("native_research_intent_members_invalid")
        object.__setattr__(self, "work_item_ids", tuple(sorted(self.work_item_ids)))


@dataclass(frozen=True, slots=True)
class ResearchSessionBinding:
    """Explicit native multi-turn research session binding for one work item."""

    store: WorkDispatchStorePort
    work_item_id: str
    lease: Lease
    session_id: str
    intent_sha256: str

    def __post_init__(self) -> None:
        validate_sha256(self.intent_sha256, "research intent hash")


@dataclass(frozen=True, slots=True)
class DispatchContext:
    """Single explicit immutable capability bundle for one dispatch call chain."""

    prompt: PromptPolicyContext = field(default_factory=PromptPolicyContext)
    work: Optional[WorkBinding] = None
    question_pack: Optional[QuestionPackBinding] = None
    route: Optional[RouteBinding] = None
    budget: Optional[BudgetBinding] = None
    external_context: Optional[ExternalQuestionContext] = None
    owner_refresh: Optional[QuickScanOwnerRefreshPort] = None
    subject_dispatch_registrar: Optional[Callable[[dict], dict]] = None
    research_intent: Optional[ResearchIntentBinding] = None
    research_session: Optional[ResearchSessionBinding] = None
    format_repair: bool = False

    def __post_init__(self) -> None:
        if self.question_pack is not None:
            if (
                self.work is not None
                or self.external_context is not None
                or self.format_repair
                or self.research_session is not None
            ):
                raise QuickScanWorkPersistenceError(
                    "question pack has conflicting single or external authority"
                )
        if self.subject_dispatch_registrar is not None and not callable(
            self.subject_dispatch_registrar
        ):
            raise ValueError("subject_dispatch_registrar_invalid")
        if (
            self.budget is not None
            and self.budget.independent_task is not None
            and (self.work is not None or self.question_pack is not None)
        ):
            raise QuickScanWorkPersistenceError("research_continuation_cannot_bind_owner_work")

    def with_route(self, route: Optional[RouteBinding]) -> DispatchContext:
        """Return a derived DispatchContext with an updated route binding."""
        return dataclasses.replace(self, route=route)

    def for_format_repair(self) -> DispatchContext:
        """Return a derived DispatchContext authorized for one format-repair call."""
        if self.question_pack is not None:
            raise QuickScanWorkPersistenceError(
                "question packs do not permit automatic format repair"
            )
        return dataclasses.replace(self, format_repair=True)

    def merge_with(self, overlay: Optional[DispatchContext]) -> DispatchContext:
        """Layer a per-question/per-pack context onto this run-level context."""
        if overlay is None:
            return self
        merged_prompt = PromptPolicyContext(
            complete_standard_transport=(
                self.prompt.complete_standard_transport
                or overlay.prompt.complete_standard_transport
            ),
            analysis_subject_scope=(
                overlay.prompt.analysis_subject_scope
                if overlay.prompt.analysis_subject_scope is not None
                else self.prompt.analysis_subject_scope
            ),
        )
        return DispatchContext(
            prompt=merged_prompt,
            work=overlay.work if overlay.work is not None else self.work,
            question_pack=(
                overlay.question_pack if overlay.question_pack is not None else self.question_pack
            ),
            route=overlay.route if overlay.route is not None else self.route,
            budget=overlay.budget if overlay.budget is not None else self.budget,
            external_context=(
                overlay.external_context
                if overlay.external_context is not None
                else self.external_context
            ),
            owner_refresh=(
                overlay.owner_refresh if overlay.owner_refresh is not None else self.owner_refresh
            ),
            subject_dispatch_registrar=(
                overlay.subject_dispatch_registrar
                if overlay.subject_dispatch_registrar is not None
                else self.subject_dispatch_registrar
            ),
            research_intent=(
                overlay.research_intent
                if overlay.research_intent is not None
                else self.research_intent
            ),
            research_session=(
                overlay.research_session
                if overlay.research_session is not None
                else self.research_session
            ),
            format_repair=self.format_repair or overlay.format_repair,
        )

    @property
    def own_reservation_held(self) -> bool:
        return self.work is not None and self.work.budget_authority is WorkBudgetAuthority.LEASE

    @property
    def request_identity_required(self) -> bool:
        return any(b is not None for b in (self.work, self.question_pack, self.budget))

    @property
    def external_answer_search_mode(self) -> Optional[str]:
        return None if self.external_context is None else self.external_context.mode


def merge_dispatch_contexts(
    base: Optional[DispatchContext], overlay: Optional[DispatchContext]
) -> Optional[DispatchContext]:
    """Combine optional run-level and item-level DispatchContext instances."""
    if base is None:
        return overlay
    if overlay is None:
        return base
    return base.merge_with(overlay)


__all__ = [
    "AnalysisSubjectScope",
    "BudgetBinding",
    "DispatchContext",
    "ExternalQuestionContext",
    "PromptPolicyContext",
    "QuestionPackBinding",
    "ResearchIntentBinding",
    "ResearchSessionBinding",
    "RouteBinding",
    "WorkBinding",
    "build_analysis_subject_scope",
    "merge_dispatch_contexts",
]
