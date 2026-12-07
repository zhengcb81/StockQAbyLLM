"""Narrow structural role ports for Quick Scan work and budget stores.

This module stays strictly pure stdlib + ``src.interfaces.*`` with zero runtime
imports from storage, provider, utils, runner, sqlite3, or HTTP packages.
Every individual role Protocol declares at most 10 direct methods (well below
the M10 ``max_port_methods <= 15`` ceiling); composite ports
(``WorkDispatchStorePort`` and ``QuestionPackStorePort``) inherit from two
disjoint narrow role Protocols without adding methods of their own.
"""

from __future__ import annotations

from pathlib import Path
from typing import Any, Callable, Optional, Protocol, Sequence, runtime_checkable

from src.interfaces.quick_scan_owner_refresh import QuickScanOwnerRefreshPort
from src.interfaces.quick_scan_work_values import Lease, SendPermit


@runtime_checkable
class BudgetPort(Protocol):
    """Budget policy, reservation, concurrency, and outcome settlement role."""

    @property
    def path(self) -> Path: ...

    def configure_quick_scan_budget(
        self, policy: dict, *, update_existing: bool = True
    ) -> dict: ...

    def reserve_budget_attempt(
        self,
        policy: dict,
        *,
        budget_attempt_id: str,
        route_id: str,
        provider: str,
        model_requested: str,
        quota_group: str,
        model_resolution: Optional[dict] = None,
        independent_task: Optional[dict] = None,
        company_request_scope: Any = None,
        owner_refresh: Optional[QuickScanOwnerRefreshPort] = None,
    ) -> dict: ...

    def record_budget_outcome(
        self,
        budget_attempt_id: str,
        *,
        outcome: str,
        http_status_code: Optional[int],
        actual_cost: Optional[object] = None,
        cost_source_ref: Optional[str] = None,
        execution_receipt: Optional[dict] = None,
    ) -> dict: ...

    def original_refusal_cost_pending(
        self, policy_id: str, receipt_sha256: str, budget_only_id: str | None
    ) -> bool: ...

    def count_route_in_flight_budget_attempts(self, policy_id: str, route_id: str) -> int: ...

    def consume_external_search(self, operation_id: str, *, budget_attempt_id: str) -> None: ...

    def consume_mcp_stage(self, stage_id: str, *, budget_attempt_id: str) -> None: ...

    def save_received_research(
        self,
        attempt_id: str,
        visible_output: dict,
        *,
        record_response: Callable[[], bool],
        stage_for_recovery: bool = False,
    ) -> None: ...


@runtime_checkable
class WorkAttemptStorePort(Protocol):
    """Single-question work attempt preparation, send intent, and outcome role."""

    @property
    def path(self) -> Path: ...

    def get_item(self, work_item_id: str) -> dict: ...

    def get_observation_context(self, work_item_id: str) -> Optional[dict]: ...

    def list_attempts(self, work_item_id: str) -> list[dict]: ...

    def prepare_attempt(
        self,
        work_item_id: str,
        lease: Lease,
        *,
        route_id: str,
        provider: str,
        model_requested: str,
        request_cache_key: str,
        prompt_sha256: str,
        allow_format_repair: bool = False,
        model_resolution: Optional[dict] = None,
        research_session_id: Optional[str] = None,
        research_intent_sha256: Optional[str] = None,
    ) -> dict: ...

    def mark_send_intent(
        self,
        work_item_id: str,
        lease: Lease,
        attempt_id: str,
        *,
        budget_policy: Optional[dict] = None,
        budget_route: Optional[dict] = None,
        company_request_scope: Any = None,
        owner_refresh: Optional[QuickScanOwnerRefreshPort] = None,
    ) -> SendPermit: ...

    def record_attempt_outcome(
        self,
        work_item_id: str,
        lease: Lease,
        attempt_id: str,
        *,
        outcome: str,
        http_status_code: Optional[int] = None,
        receipt_sha256: Optional[str] = None,
        failure_category: Optional[str] = None,
        provider_error_code: Optional[str] = None,
        request_id: Optional[str] = None,
        actual_cost: Optional[object] = None,
        cost_source_ref: Optional[str] = None,
        execution_receipt: Optional[dict] = None,
    ) -> None: ...

    def note_late_receipt(
        self,
        work_item_id: str,
        lease: Lease,
        attempt_id: str,
        *,
        receipt_sha256: str,
        budget_outcome: Optional[str] = None,
        http_status_code: Optional[int] = None,
        actual_cost: Optional[object] = None,
        cost_source_ref: Optional[str] = None,
        execution_receipt: Optional[dict] = None,
    ) -> None: ...

    def release_unsent_group(self, members: Sequence[tuple[str, Lease]]) -> None: ...

    def save_received_research(
        self,
        attempt_id: str,
        visible_output: dict,
        *,
        record_response: Callable[[], bool],
        stage_for_recovery: bool = False,
    ) -> None: ...


@runtime_checkable
class WorkDispatchEvidencePort(Protocol):
    """Subject receipt, external context proof, and attempt evidence reads."""

    def get_subject_dispatch_receipt(self, attempt_id: str) -> Optional[dict]: ...

    def persist_subject_dispatch_receipt(
        self,
        work_item_id: str,
        lease: Lease,
        attempt_id: str,
        receipt: dict,
        *,
        expected_request: dict,
    ) -> dict: ...

    def record_external_context_use_intent(
        self, work_item_id: str, lease: Lease, attempt_id: str, **context: Any
    ) -> dict: ...

    def get_external_context_use(self, attempt_id: str) -> Optional[dict]: ...

    def get_attempt_response(self, attempt_id: str) -> Optional[dict]: ...

    def get_external_search(self, operation_id: str) -> dict: ...

    def now(self) -> float: ...

    def read_external_checkpoint_search(
        self, attempt_id: str, original_receipt: dict, proof: dict
    ) -> Optional[dict]: ...


@runtime_checkable
class WorkDispatchStorePort(WorkAttemptStorePort, WorkDispatchEvidencePort, Protocol):
    """Combined transport-dispatch store contract for a bound single work item."""


@runtime_checkable
class QuestionPackReadPort(Protocol):
    """Read-only question-pack authority and member verification role."""

    @property
    def path(self) -> Path: ...

    def now(self) -> float: ...

    def get_item(self, work_item_id: str) -> dict: ...

    def assert_lease(self, row: Any, lease: Lease, now: float) -> None: ...

    def get_observation_context(self, work_item_id: str) -> Optional[dict]: ...

    def get_question_pack(self, pack_id: str) -> Optional[dict]: ...

    def get_subject_dispatch_receipt(self, attempt_id: str) -> Optional[dict]: ...


@runtime_checkable
class QuestionPackWritePort(Protocol):
    """Question-pack prepare, send-intent, post validation, and outcome role."""

    def list_attempts(self, work_item_id: str) -> list[dict]: ...

    def persist_subject_dispatch_receipt(
        self,
        work_item_id: str,
        lease: Lease,
        attempt_id: str,
        receipt: dict,
        *,
        expected_request: dict,
    ) -> dict: ...

    def prepare_question_pack(
        self,
        members: Sequence[dict],
        *,
        route_id: str,
        provider: str,
        model_requested: str,
        execution_attempt_id: str,
        prompt_sha256: str,
        provider_prompt_sha256: str,
        request_payload_sha256: str,
        model_resolution: Optional[dict] = None,
        search_mode: str = "native_search",
    ) -> dict: ...

    def mark_question_pack_send_intent(
        self,
        pack_id: str,
        *,
        budget_policy: dict,
        budget_route: dict,
        company_request_scope: Any = None,
        owner_refresh: Optional[QuickScanOwnerRefreshPort] = None,
    ) -> dict: ...

    def validate_question_pack_for_post(self, pack_id: str) -> dict: ...

    def record_question_pack_outcome(
        self,
        pack_id: str,
        *,
        outcome: str,
        execution_receipt: dict,
        http_status_code: Optional[int] = None,
        request_id: Optional[str] = None,
        failure_category: Optional[str] = None,
        provider_error_code: Optional[str] = None,
        actual_cost: Optional[object] = None,
        cost_source_ref: Optional[str] = None,
    ) -> dict: ...

    def release_unsent_group(self, members: Sequence[tuple[str, Lease]]) -> None: ...

    def save_received_research(
        self,
        attempt_id: str,
        visible_output: dict,
        *,
        record_response: Callable[[], bool],
        stage_for_recovery: bool = False,
    ) -> None: ...


@runtime_checkable
class QuestionPackStorePort(QuestionPackReadPort, QuestionPackWritePort, Protocol):
    """Combined question-pack transport store contract."""


@runtime_checkable
class ResearchIntentStorePort(Protocol):
    """Read/write native research intent anchoring on the owner store."""

    def research_intents(self) -> Any: ...

    def record_research_intent(self, link: Any) -> None: ...


@runtime_checkable
class WorkClaimStorePort(Protocol):
    """Work-item registration, leasing, recovery, and progress role."""

    def create_or_attach(
        self,
        *,
        entity_id: str,
        question_id: str,
        generation: int,
        scope: str,
        scope_id: str,
        identity_revision: int,
        source_binding_version: int,
        identity_state: str,
        source_binding_ref: str,
        source_binding_refs: Sequence[str],
        identity_snapshot_sha256: str,
        question_fingerprint: str,
        routing_fingerprint: str,
        run_id: str,
        scan_id: str,
        owner_refresh_binding: Optional[dict] = None,
    ) -> dict: ...

    def claim(self, work_item_id: str, *, lease_seconds: float) -> Optional[Lease]: ...

    def recover_expired(self, work_item_id: str) -> str: ...

    def release_unsent(self, work_item_id: str, lease: Lease) -> str: ...

    def cancel_pending(self, work_item_id: str) -> str: ...

    def get_item(self, work_item_id: str) -> dict: ...

    def list_run_items(
        self, run_id: str, scan_id: str, *, include_checkpoints: bool = True
    ) -> list[dict]: ...

    def company_scan_progress(self, work_item_ids: list[str] | tuple[str, ...]) -> dict: ...

    def get_owner_refresh_binding(self, work_item_id: str) -> Optional[dict]: ...


@runtime_checkable
class WorkCheckpointStorePort(Protocol):
    """Answer checkpoint and terminal state persistence role."""

    def get_answer_checkpoint(
        self,
        work_item_id: str,
        *,
        allow_research: bool = False,
        for_recovery: bool = False,
    ) -> Optional[dict]: ...

    def save_answer_checkpoint(
        self,
        work_item_id: str,
        lease: Lease,
        attempt_id: str,
        *,
        answer: dict,
        execution_receipt: dict,
        observation_context: Optional[dict] = None,
        standard_answer: Optional[dict] = None,
        external_context_use: Optional[dict] = None,
    ) -> dict: ...

    def freeze_observation_context_before_send(
        self, work_item_id: str, lease: Lease, context: dict
    ) -> dict: ...

    def get_observation_context(self, work_item_id: str) -> Optional[dict]: ...

    def fail_received_without_answer(
        self, work_item_id: str, lease: Lease, attempt_id: str, *, reason_code: str
    ) -> str: ...

    def assert_question_pack_terminal_persistence(
        self,
        handles: list[dict],
        failures: dict[str, str],
        *,
        entity_id: str,
        expected_bindings: dict[str, tuple[str, str, int]],
    ) -> list[str]: ...

    def inspect_question_skip_terminal(
        self,
        work_item_id: str,
        *,
        question_id: str,
        entity_id: str,
        scope: str,
        scope_id: str,
        generation: int,
        identity: dict,
        question_fingerprint: str,
        subject_binding: dict,
    ) -> dict: ...

    def list_attempts(self, work_item_id: str) -> list[dict]: ...


__all__ = [
    "BudgetPort",
    "QuestionPackReadPort",
    "QuestionPackStorePort",
    "QuestionPackWritePort",
    "ResearchIntentStorePort",
    "WorkAttemptStorePort",
    "WorkCheckpointStorePort",
    "WorkClaimStorePort",
    "WorkDispatchEvidencePort",
    "WorkDispatchStorePort",
]
