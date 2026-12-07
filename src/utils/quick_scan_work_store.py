"""Durable quick-scan work, normalized answer checkpoints, and transport attempts.

This SQLite store is separate from StockWiki identity authority and stores no
company documents or raw search pages. Checkpoints contain only the validated
answer contract, immutable identity/question fingerprints, and minimal citation
metadata. A caller must still obtain authoritative identity facts from StockWiki.
"""

from __future__ import annotations

import hashlib
import threading
import time
from contextlib import contextmanager
from functools import partial
from pathlib import Path
from typing import TYPE_CHECKING, Any, Callable, Iterator, Optional, Sequence, cast

from src.config.quick_scan_search_policy import (
    QUOTA_POLICY_SCHEMA_ID,
    assert_policy_frozen,
)
from src.interfaces.owner_work_decision_authority import authorize_owner_work_decision
from src.interfaces.quick_scan_owner_refresh import QuickScanOwnerRefreshPort
from src.interfaces.quick_scan_work_values import ENTITY_ID as ENTITY_ID
from src.interfaces.quick_scan_work_values import (
    BudgetAdmissionError as BudgetAdmissionError,
)
from src.interfaces.quick_scan_work_values import (
    BudgetPolicyConflict as BudgetPolicyConflict,
)
from src.interfaces.quick_scan_work_values import Lease as Lease
from src.interfaces.quick_scan_work_values import LeaseFencedError as LeaseFencedError
from src.interfaces.quick_scan_work_values import (
    ResearchOutputProjectionError,
)
from src.interfaces.quick_scan_work_values import SendPermit as SendPermit
from src.interfaces.quick_scan_work_values import WorkConflictError as WorkConflictError
from src.interfaces.quick_scan_work_values import (
    budget_policy_projection as budget_policy_projection,
)
from src.interfaces.quick_scan_work_values import (
    canonical_native_events as canonical_native_events,
)
from src.interfaces.quick_scan_work_values import (
    canonical_source_urls as canonical_source_urls,
)
from src.interfaces.quick_scan_work_values import cost_to_micros as cost_to_micros
from src.interfaces.quick_scan_work_values import (
    quick_scan_receipt_sha256 as quick_scan_receipt_sha256,
)
from src.interfaces.quick_scan_work_values import (
    sanitize_transport_receipt as sanitize_transport_receipt,
)
from src.interfaces.quick_scan_work_values import (
    unmapped_run_scan_pairs as unmapped_run_scan_pairs,
)
from src.interfaces.quick_scan_work_values import (
    validate_positive_number,
)
from src.interfaces.quick_scan_work_values import (
    validate_safe_identifier as validate_safe_identifier,
)
from src.interfaces.quick_scan_work_values import (
    validate_timestamp as validate_timestamp,
)
from src.interfaces.quick_scan_work_values import (
    validate_transport_text as validate_transport_text,
)
from src.storage import refresh_admission_repo, research_output_repo
from src.storage.answer_checkpoint_writer import (
    AnswerCheckpointWriter,
    CheckpointRecovery,
    record_frozen_run_refs,
    store_checkpoint_inputs,
)
from src.storage.budget_journal import (
    ReservationChecks,
    ensure_policy,
)
from src.storage.budget_ledger_repo import BudgetLedgerRepository
from src.storage.checkpoint_repo import read_external_checkpoint_projection
from src.storage.delivery_outbox_repo import (
    DeliveryDispatchRepository,
    read_delivery_record,
    read_delivery_row,
)
from src.storage.delivery_preparation_repo import DeliveryPreparationRepository
from src.storage.mcp_stage_repo import McpStageRepository
from src.storage.native_send_admission_repo import bind_owner_refresh
from src.storage.native_work_decision_repo import NativeWorkDecisionRepository
from src.storage.owner_decision_history_repo import (
    read_original_binding,
    read_verified_provided_sources,
)
from src.storage.research_delivery_authority import require_checkpoint_publisher
from src.storage.research_intent_repo import ResearchIntentLink, insert_research_intent
from src.storage.sqlite_engine import ReadOnlySQLiteEngine as ReadOnlySQLiteEngine
from src.storage.subject_dispatch_repo import persist_subject_dispatch_receipt
from src.storage.terminal_evidence_queries import TerminalEvidenceQueries
from src.storage.uncertain_budget_repo import amend_research_budget, seal_uncertain
from src.storage.work_attempt_repo import WorkAttemptRepository
from src.storage.work_item_repo import (
    WorkItemRepository,
    append_work_event,
    assert_work_lease,
    is_work_released_unsent,
    unsent_release_blocked,
)
from src.storage.work_ledger_owner import WorkLedgerWriteOwner
from src.storage.work_ledger_queries import (
    WorkLedgerReadQueries as WorkLedgerReadQueries,
)
from src.storage.work_schema_base import (
    READ_ONLY_SCHEMA_VERSIONS as READ_ONLY_SCHEMA_VERSIONS,
)
from src.storage.work_schema_base import SCHEMA_VERSION as SCHEMA_VERSION
from src.utils.quick_scan_external_journal import (
    assert_scope_resolved,
    build_external_request_context,
)
from src.utils.quick_scan_owner_budget_continuation import (
    reserve_projection,
    risk_hold_total,
)

if TYPE_CHECKING:
    import sqlite3

WORK_STORE_API_PROTOCOL = "stockqa.quick_scan_work_store/1.4.0"


def _bind_checkpoint_context(context: dict, *, work_item: dict, question_id: str) -> None:
    from .quick_scan_observation_context import bind_context_to_work_item

    bind_context_to_work_item(context, work_item=work_item, question_id=question_id)


class QuickScanWorkStore(WorkLedgerWriteOwner):
    """SQLite ledger for per-question work, answer checkpoints, and attempts."""

    def __init__(
        self, path: Path, *, clock: Callable[[], float] = time.time, create: bool = True
    ) -> None:
        self._configure(path, clock=clock, create=create)
        self._open_and_initialize(create=create)

    def _configure(self, path: Path, *, clock: Callable[[], float], create: bool) -> None:
        self._configure_ledger(path, create=create)
        self.__terminal_evidence = TerminalEvidenceQueries(self._open_snapshot_connection)
        self.clock = clock
        self.__budget = BudgetLedgerRepository(
            self._open_transaction,
            self._open_connect,
            self._current_now,
            ReservationChecks(read_original_binding, reserve_projection, risk_hold_total),
        )
        self.__mcp = McpStageRepository(self.path, self._existing_transaction, self._current_now)
        self.__owner_decisions = NativeWorkDecisionRepository(
            self.path, self._open_transaction, self._current_now
        )
        self.__delivery_preparation = DeliveryPreparationRepository(
            self._open_transaction, self._current_now
        )
        self.__delivery = DeliveryDispatchRepository(
            self._open_transaction, self._current_now, self.__authorize_delivery
        )
        self.__work_items = WorkItemRepository(
            self._open_transaction, self._current_now, bind_owner_refresh
        )
        self.__attempts = WorkAttemptRepository(
            self._open_transaction,
            self._current_now,
            self.__budget,
            self._guard_individual_pack,
        )
        self._transaction_state = threading.local()
        self.__checkpoint_writer = AnswerCheckpointWriter(
            self._existing_transaction,
            self._current_now,
            prepare_standard_inputs=self.prepare_standard_inputs,
            bind_context=_bind_checkpoint_context,
            write_transaction=self._open_transaction,
        )

    def _current_now(self) -> float:
        return self.now()

    def _guard_individual_pack(self, connection: sqlite3.Connection, attempt_id: str) -> None:
        from src.utils.quick_scan_question_pack_journal import (
            api_question_pack_journal_guard_individual as guard_individual,
        )

        guard_individual(connection, self, attempt_id)

    def now(self) -> float:
        return validate_positive_number(self.clock(), "clock", maximum=10**12)

    def read_provided_answer_sources(
        self, work_item_id: str, attempt_id: str, original_receipt: dict
    ) -> list[dict]:
        """Read provided sources bound to the original, already recorded attempt."""
        return read_verified_provided_sources(
            self.path,
            work_item_id=work_item_id,
            attempt_id=attempt_id,
            original_receipt=original_receipt,
        )

    def save_received_research(
        self,
        attempt_id: str,
        visible_output: dict,
        *,
        record_response: Callable[[], bool],
        stage_for_recovery: bool = False,
    ) -> None:
        """Commit the original transport outcome with a replayable output in one transaction."""
        with self._transaction() as connection:
            if not record_response():
                return  # The receipt was retained but the logical attempt is uncertain.
            persist = (
                research_output_repo.stage_visible_output
                if stage_for_recovery
                else research_output_repo.persist_visible_output
            )
            try:
                persist(connection, attempt_id, visible_output, now=self.now())
            except Exception as error:
                raise ResearchOutputProjectionError(
                    "could not project received research"
                ) from error

    def record_research_intent(self, link: ResearchIntentLink) -> None:
        with self._transaction() as connection:
            insert_research_intent(connection, link)

    def configure_quick_scan_budget(self, policy: dict, *, update_existing: bool = True) -> dict:
        """Persist a secret-free budget/dispatch snapshot without resetting spend."""
        return self.__budget.configure_quick_scan_budget(policy, update_existing=update_existing)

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
        company_request_scope=None,
        owner_refresh: Optional[QuickScanOwnerRefreshPort] = None,
    ) -> dict:
        """Atomically reserve cost, request count, and global/group/route slots."""
        return self.__budget.reserve_budget_attempt(
            policy,
            budget_attempt_id=budget_attempt_id,
            route_id=route_id,
            provider=provider,
            model_requested=model_requested,
            quota_group=quota_group,
            model_resolution=model_resolution,
            independent_task=independent_task,
            company_request_scope=company_request_scope,
            owner_refresh=owner_refresh,
        )

    def configure_prepaid_search_quota(self, budget_policy, search_policy, *, update_existing=True):
        """Register prepaid quota for the admitted routes in the frozen search policy."""
        assert_policy_frozen(search_policy)
        routes = [
            route
            for route in search_policy.routes
            if "prepaid_quota" in route and route["route_id"] in search_policy.admitted
        ]
        if not routes:
            return
        if search_policy.schema_id != QUOTA_POLICY_SCHEMA_ID:
            raise ValueError("prepaid quota requires explicit policy 1.3")
        self.__budget.configure_prepaid_search_quota(
            budget_policy,
            routes=routes,
            search_policy_sha256=search_policy.policy_sha256,
            update_existing=update_existing,
        )

    def register_external_research_continuation(
        self, *, policy: dict, independent_task: dict, registration: dict
    ) -> dict:
        """Admit only the reviewed undispatched difference of a sealed research task."""
        from src.utils.quick_scan_external_continuation import register

        return cast(
            dict,
            register(
                self,
                policy=policy,
                independent_task=independent_task,
                registration=registration,
            ),
        )

    def begin_external_search(
        self,
        work_item_id: str,
        lease: Lease,
        *,
        policy: dict,
        plan: dict,
        route_id: str,
        provider: str,
        quota_group: str,
        adapter_version: str,
        search_policy_sha256: str,
        endpoint: str,
        independent_task: Optional[dict] = None,
    ) -> dict:
        """Reserve a linked external intent in the existing Q09 transaction."""
        from src.utils.quick_scan_external_journal import begin

        return begin(
            self,
            work_item_id,
            lease,
            budget=self.__budget,
            policy=policy,
            plan=plan,
            route_id=route_id,
            provider=provider,
            quota_group=quota_group,
            adapter_version=adapter_version,
            search_policy_sha256=search_policy_sha256,
            endpoint=endpoint,
            independent_task=independent_task,
        )

    def begin_mcp_stage(
        self, work_item_id: str, lease: Lease, *, stage: str, **request: Any
    ) -> dict:
        return self.__mcp.begin(
            work_item_id,
            lease,
            budget=self.__budget,
            build_context=partial(build_external_request_context, self),
            assert_scope_resolved=assert_scope_resolved,
            stage=stage,
            **request,
        )

    def get_mcp_stage(self, stage_id: str) -> dict:
        return self.__mcp.get(stage_id)

    def consume_mcp_stage(self, stage_id: str, *, budget_attempt_id: str) -> None:
        self.__mcp.consume(stage_id, budget_attempt_id=budget_attempt_id)

    def record_mcp_stage(
        self,
        stage_id: str,
        *,
        receipt: dict,
        control: object,
        actual_cost: Optional[object] = None,
        cost_source_ref: Optional[str] = None,
    ) -> dict:
        return self.__mcp.record_result(
            stage_id,
            receipt=receipt,
            control=control,
            actual_cost=actual_cost,
            cost_source_ref=cost_source_ref,
        )

    def get_mcp_binding(self, sequence_key: str) -> dict:
        return self.__mcp.get_binding(sequence_key)

    def lookup_external_search(
        self,
        work_item_id: str,
        lease: Lease,
        *,
        policy: dict,
        plan: dict,
        route_id: str,
        provider: str,
        quota_group: str,
        adapter_version: str,
        search_policy_sha256: str,
        endpoint: str,
        independent_task: Optional[dict] = None,
    ) -> Optional[dict]:
        """Read a matching intent/result without reserving another request."""
        from src.utils.quick_scan_external_journal import lookup

        return lookup(
            self,
            work_item_id,
            lease,
            policy=policy,
            plan=plan,
            route_id=route_id,
            provider=provider,
            quota_group=quota_group,
            adapter_version=adapter_version,
            search_policy_sha256=search_policy_sha256,
            endpoint=endpoint,
            independent_task=independent_task,
        )

    def consume_external_search(self, operation_id: str, *, budget_attempt_id: str) -> None:
        from src.utils.quick_scan_external_journal import consume

        consume(self, operation_id, budget_attempt_id=budget_attempt_id)

    def record_external_context_use_intent(
        self, work_item_id: str, lease: Lease, attempt_id: str, **context: Any
    ) -> dict:
        from src.utils.quick_scan_external_journal import record_use

        return record_use(self, work_item_id, lease, attempt_id, **context)

    def get_external_context_use(self, attempt_id: str) -> Optional[dict]:
        from src.utils.quick_scan_external_journal import get_use

        return get_use(self, attempt_id)

    def get_external_search(self, operation_id: str) -> dict:
        from src.utils.quick_scan_external_journal import get

        return get(self, operation_id)

    def record_external_search(
        self,
        operation_id: str,
        *,
        receipt: dict,
        actual_cost: Optional[object] = None,
        cost_source_ref: Optional[str] = None,
    ) -> dict:
        from src.utils.quick_scan_external_journal import record_result

        return record_result(
            self,
            operation_id,
            receipt=receipt,
            actual_cost=actual_cost,
            cost_source_ref=cost_source_ref,
        )

    def record_budget_outcome(
        self,
        budget_attempt_id: str,
        *,
        outcome: str,
        http_status_code: Optional[int],
        actual_cost: Optional[object] = None,
        cost_source_ref: Optional[str] = None,
        execution_receipt: Optional[dict] = None,
    ) -> dict:
        """Record transport completion; unknown charges remain reserved and pause admission."""
        return self.__budget.record_budget_outcome(
            budget_attempt_id,
            outcome=outcome,
            http_status_code=http_status_code,
            actual_cost=actual_cost,
            cost_source_ref=cost_source_ref,
            execution_receipt=execution_receipt,
        )

    def reconcile_budget_attempt(
        self,
        budget_attempt_id: str,
        *,
        resolved_outcome: str,
        actual_cost: object,
        cost_source_ref: str,
    ) -> dict:
        """Settle a retained reservation only after a verifiable provider cost/outcome."""
        return self.__budget.reconcile_budget_attempt(
            budget_attempt_id,
            resolved_outcome=resolved_outcome,
            actual_cost=actual_cost,
            cost_source_ref=cost_source_ref,
        )

    def amend_isolated_research_budget(
        self,
        *,
        old_policy: dict,
        new_policy: dict,
        expected_policy_snapshot_sha256: str,
        audit: dict,
    ) -> dict:
        """Explicit audited expansion under the existing research budget identity."""

        return amend_research_budget(
            self,
            configure_policy=ensure_policy,
            old_policy=old_policy,
            new_policy=new_policy,
            expected_policy_snapshot_sha256=expected_policy_snapshot_sha256,
            audit=audit,
        )

    def seal_uncertain_budget_attempt(
        self, budget_attempt_id: str, *, source_task: dict, audit: dict
    ) -> dict:
        """Record reviewed isolation, preserving unknown outcome and full reservation."""

        return seal_uncertain(self, budget_attempt_id, source_task=source_task, audit=audit)

    def original_refusal_cost_pending(
        self, policy_id: str, receipt_sha256: str, budget_only_id: str | None
    ) -> bool:
        """Read the disposition of one original refusal before another send."""
        return self.__budget.original_refusal_cost_pending(
            policy_id, receipt_sha256, budget_only_id
        )

    def count_route_in_flight_budget_attempts(self, policy_id: str, route_id: str) -> int:
        """Count active reservations for one route without exposing ledger SQL."""
        return self.__budget.count_route_in_flight_budget_attempts(policy_id, route_id)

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
    ) -> dict:
        return self.__work_items.create_or_attach(
            entity_id=entity_id,
            question_id=question_id,
            generation=generation,
            scope=scope,
            scope_id=scope_id,
            identity_revision=identity_revision,
            source_binding_version=source_binding_version,
            identity_state=identity_state,
            source_binding_ref=source_binding_ref,
            source_binding_refs=source_binding_refs,
            identity_snapshot_sha256=identity_snapshot_sha256,
            question_fingerprint=question_fingerprint,
            routing_fingerprint=routing_fingerprint,
            run_id=run_id,
            scan_id=scan_id,
            owner_refresh_binding=owner_refresh_binding,
        )

    def claim(self, work_item_id: str, *, lease_seconds: float) -> Optional[Lease]:
        return self.__work_items.claim(work_item_id, lease_seconds=lease_seconds)

    def claim_refresh_action_batch(
        self,
        *,
        confirmation_id=None,
        expected_input_sha256=None,
        native_bindings=None,
        work_item_ids,
        run_id,
        scan_id,
        lease_seconds,
        dispatch_deadline=None,
    ):
        """Claim exact existing admitted work atomically; no owner/network authority.

        The original approved session separately checks current native permission.
        This primitive never creates work or reserves a request. Only v1.6
        settled refusals can retain a live lease or use original expired-lease recovery.
        Original transport still authenticates current permission before every POST.
        """
        return refresh_admission_repo.claim_refresh_action_batch(
            self._open_transaction,
            self.now,
            self.recover_expired,
            confirmation_id=confirmation_id,
            expected_input_sha256=expected_input_sha256,
            native_bindings=native_bindings,
            work_item_ids=work_item_ids,
            run_id=run_id,
            scan_id=scan_id,
            lease_seconds=lease_seconds,
            dispatch_deadline=dispatch_deadline,
        )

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
    ) -> dict:
        """Freeze one native send; explicit research turns retain all guards."""
        return self.__attempts.prepare_attempt(
            work_item_id,
            lease,
            route_id=route_id,
            provider=provider,
            model_requested=model_requested,
            request_cache_key=request_cache_key,
            prompt_sha256=prompt_sha256,
            allow_format_repair=allow_format_repair,
            model_resolution=model_resolution,
            research_session_id=research_session_id,
            research_intent_sha256=research_intent_sha256,
        )

    def mark_send_intent(
        self,
        work_item_id: str,
        lease: Lease,
        attempt_id: str,
        *,
        budget_policy: Optional[dict] = None,
        budget_route: Optional[dict] = None,
        company_request_scope=None,
        owner_refresh: Optional[QuickScanOwnerRefreshPort] = None,
    ) -> SendPermit:
        """Commit intent with synchronous=FULL before returning permission to POST."""
        return self.__attempts.mark_send_intent(
            work_item_id,
            lease,
            attempt_id,
            budget_policy=budget_policy,
            budget_route=budget_route,
            company_request_scope=company_request_scope,
            owner_refresh=owner_refresh,
        )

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
    ) -> None:
        """Record a sanitized transport outcome; answer checkpoint is Q07."""
        self.__attempts.record_attempt_outcome(
            work_item_id,
            lease,
            attempt_id,
            outcome=outcome,
            http_status_code=http_status_code,
            receipt_sha256=receipt_sha256,
            failure_category=failure_category,
            provider_error_code=provider_error_code,
            request_id=request_id,
            actual_cost=actual_cost,
            cost_source_ref=cost_source_ref,
            execution_receipt=execution_receipt,
        )

    def fail_received_without_answer(
        self, work_item_id: str, lease: Lease, attempt_id: str, *, reason_code: str
    ) -> str:
        """Finish only a known received logical failure; never retry or reprice.

        The trusted runner calls this for explicit missing/invalid pack members.
        Crash recovery, expired leases and uncertain sends are not classified
        by absence of a checkpoint. Physical response/pack/budget rows stay
        immutable, and the owner must separately approve a new generation.
        """
        return self.__attempts.fail_received_without_answer(
            work_item_id, lease, attempt_id, reason_code=reason_code
        )

    _unsent_release_blocked = staticmethod(unsent_release_blocked)

    def is_released_unsent(self, work_item_id: str) -> bool:
        """Observe original never-sent pending work in one read-only snapshot.

        This is not dispatch authority: a later claimant still needs the normal
        atomic claim, current owner checks and native send permit. An old known
        refusal can permit releasing a fresh lease but cannot turn sent history
        into a never-sent task. No caller-provided status is trusted here.
        """
        return is_work_released_unsent(
            self.path, work_item_id, is_blocked=self._unsent_release_blocked
        )

    def release_unsent(self, work_item_id: str, lease: Lease) -> str:
        """Relinquish an exact live lease only when no request can be in flight.

        Configuration failures before native dispatch need not wait for expiry.
        Sent, received and unresolved attempts are never released. A settled
        refusal from an older epoch remains history, not a reason to hold a new
        unsent lease. The same transaction fences the old worker before it can
        obtain a send permit; neither the work identity nor its epoch is reset.
        """
        return self.__work_items.release_unsent(
            work_item_id, lease, is_blocked=self._unsent_release_blocked
        )

    def release_unsent_group(self, members: Sequence[tuple[str, Lease]]) -> None:
        """Release the entire original selection atomically or leave every lease alone."""
        with self._transaction():
            for work_item_id, lease in members:
                self.release_unsent(work_item_id, lease)

    def recover_expired(self, work_item_id: str) -> str:
        return self.__work_items.recover_expired(work_item_id)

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
    ) -> None:
        """Keep a late receipt and close its budget transport slot atomically."""
        self.__attempts.note_late_receipt(
            work_item_id,
            lease,
            attempt_id,
            receipt_sha256=receipt_sha256,
            budget_outcome=budget_outcome,
            http_status_code=http_status_code,
            actual_cost=actual_cost,
            cost_source_ref=cost_source_ref,
            execution_receipt=execution_receipt,
            append_event=append_work_event,
        )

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
        _recovery_session: object = None,
    ) -> dict:
        """Atomically persist one validated answer and mark its question complete.

        ``observation_context`` + ``standard_answer`` are the Q10 complete
        path: the frozen owner context and the model's full standard body are
        validated FIRST and then written to immutable side tables in the same
        transaction as the compact checkpoint, so a sealed package can never
        be built from a body that was not checked.
        """
        validate_safe_identifier(work_item_id, "work_item_id")
        validate_safe_identifier(attempt_id, "attempt_id")
        recovery = None
        if _recovery_session is not None:
            if observation_context is None or standard_answer is None:
                raise ValueError("received_checkpoint_full_standard_inputs_required")
            from .quick_scan_owner_refresh_api import adapt_owner_refresh

            try:
                owner_port = adapt_owner_refresh(_recovery_session)
            except ValueError as error:
                raise TypeError("received_checkpoint_approved_owner_required") from error
            snapshot = owner_port.snapshot()
            # Both approved modes can recover a settled failed response.
            # The recovery-only mode is checked separately for leased work.
            if snapshot.kind not in {"registered", "approved"} or not owner_port.is_bound_to(self):
                raise TypeError("received_checkpoint_recovery_owner_required")
            recovery = CheckpointRecovery(
                recovery_only=lambda: owner_port.snapshot().recovery_only,
                require_current=partial(
                    owner_port.assert_received_checkpoint_recovery,
                    work_item_id,
                    attempt_id,
                    store=self,
                ),
            )
            recovery.require_current()
        return self.__checkpoint_writer.save(
            work_item_id,
            lease,
            attempt_id,
            answer=answer,
            execution_receipt=execution_receipt,
            observation_context=observation_context,
            standard_answer=standard_answer,
            external_context_use=external_context_use,
            recovery=recovery,
        )

    def recover_paid_checkpoint_from_sqlite(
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
    ) -> dict:
        """Recover a paid checkpoint directly from persisted SQLite attempt/response rows.

        Requires an existing persisted SQLite attempt response and preserves lease_token,
        lease_epoch, receipt_sha256, and generation fencing without needing external
        `.final.json` capture files or governance files.
        """
        validate_safe_identifier(work_item_id, "work_item_id")
        validate_safe_identifier(attempt_id, "attempt_id")
        if self.get_attempt_response(attempt_id) is None:
            raise WorkConflictError("sqlite_persisted_attempt_response_required")
        recovery = CheckpointRecovery(
            recovery_only=lambda: True,
            require_current=lambda: None,
            allow_sqlite_direct=True,
        )
        return self.__checkpoint_writer.save(
            work_item_id,
            lease,
            attempt_id,
            answer=answer,
            execution_receipt=execution_receipt,
            observation_context=observation_context,
            standard_answer=standard_answer,
            external_context_use=external_context_use,
            recovery=recovery,
        )

    @staticmethod
    def store_side_tables(
        connection: sqlite3.Connection,
        *,
        work_item_id: str,
        item: dict,
        now: float,
        context_encoded: str,
        context_sha256: str,
        standard_encoded: Optional[str],
        standard_sha256: Optional[str],
    ) -> None:
        store_checkpoint_inputs(
            connection,
            work_item_id=work_item_id,
            item=item,
            now=now,
            context_encoded=context_encoded,
            context_sha256=context_sha256,
            standard_encoded=standard_encoded,
            standard_sha256=standard_sha256,
            bind_context=_bind_checkpoint_context,
        )

    record_frozen_run_refs = staticmethod(record_frozen_run_refs)

    @staticmethod
    def prepare_standard_inputs(
        *,
        question_id: str,
        normalized_answer: dict,
        source_urls: list,
        observation_context: Optional[dict],
        standard_answer: Optional[dict],
        research_only: bool = False,
    ) -> dict:
        """Validate the frozen context and (when present) the body BEFORE any write."""
        if observation_context is None:
            raise ValueError("a complete standard answer requires the frozen observation context")
        from .quick_scan_observation_context import (
            frozen_question_contract,
            validate_context_document,
            validate_standard_answer,
        )
        from .quick_scan_result_outbox import canonical_bytes, canonical_sha256

        context_document = validate_context_document(
            observation_context,
            expected_sha256=canonical_sha256(observation_context),
        )
        if question_id not in context_document["questions"]:
            raise ValueError("standard answer question is absent from the frozen context")
        standard_encoded: Optional[str] = None
        if standard_answer is not None:
            validate_standard_answer(
                standard_answer,
                metadata=context_document["questions"][question_id]["metadata"],
                normalized_answer=normalized_answer,
                source_urls=source_urls,
                question_contract=frozen_question_contract(
                    context_document["questions"][question_id]
                ),
                research_only=research_only,
            )
            standard_encoded = canonical_bytes(standard_answer).decode("utf-8")
        context_encoded = canonical_bytes(context_document).decode("utf-8")
        return {
            "context_encoded": context_encoded,
            "context_sha256": hashlib.sha256(context_encoded.encode("utf-8")).hexdigest(),
            "standard_encoded": standard_encoded,
            "standard_sha256": (
                hashlib.sha256(standard_encoded.encode("utf-8")).hexdigest()
                if standard_encoded is not None
                else None
            ),
        }

    def attach_standard_inputs(
        self,
        work_item_id: str,
        *,
        observation_context: dict,
        standard_answer: dict,
    ) -> dict:
        """Supplement an EXISTING checkpoint with its frozen context and body.

        The supplement path: a checkpoint that was saved before the complete inputs
        were available can gain them later WITHOUT any model call. Binding a
        different context (or a different body) to the same task is a conflict,
        and a checkpoint that does not match the supplied body is refused.
        """
        return self.__checkpoint_writer.attach_standard_inputs(
            work_item_id,
            observation_context=observation_context,
            standard_answer=standard_answer,
        )

    def freeze_observation_context_before_send(
        self, work_item_id: str, lease: Lease, context: dict
    ) -> dict:
        """Freeze context2 before the first transport attempt; no answer required."""
        from .quick_scan_observation_context import validate_context_document
        from .quick_scan_result_outbox import canonical_bytes, canonical_sha256
        from .quick_scan_subject_context import CONTEXT_SCHEMA

        document = validate_context_document(context, expected_sha256=canonical_sha256(context))
        if document["schema"] != CONTEXT_SCHEMA:
            raise ValueError("subject_dispatch_context2_required")
        return self.__checkpoint_writer.freeze_observation_context_before_send(
            work_item_id,
            lease,
            context_encoded=canonical_bytes(document).decode("utf-8"),
            context_sha256=canonical_sha256(document),
        )

    def persist_subject_dispatch_receipt(
        self,
        work_item_id: str,
        lease: Lease,
        attempt_id: str,
        receipt: dict,
        *,
        expected_request: dict,
    ) -> dict:
        """Re-derive the request from durable inputs before committing an owner ACK."""
        with self._transaction() as connection:
            return persist_subject_dispatch_receipt(
                connection,
                work_item_id,
                lease,
                attempt_id,
                receipt,
                expected_request=expected_request,
                now=self.now(),
            )

    def mark_result_delivery_blocked(self, work_item_id: str, reason_code: str) -> dict:
        """Persist a block for a result-ready answer through the delivery owner."""
        return self.__delivery_preparation.mark_result_delivery_blocked(work_item_id, reason_code)

    def prepare_result_delivery(
        self,
        work_item_id: str,
        package: dict,
        *,
        publisher_authority: object = None,
        preauthorized_grant: dict | None = None,
    ) -> dict:
        return self.__delivery_preparation.prepare_result_delivery(
            work_item_id,
            package,
            publisher_authority=publisher_authority,
            preauthorized_grant=preauthorized_grant,
        )

    def supersede_result_delivery(self, work_item_id: str, package: dict) -> dict:
        return self.__delivery_preparation.supersede_result_delivery(work_item_id, package)

    def bind_result_delivery_consumer(
        self,
        work_item_id: str,
        consumer: dict,
        *,
        source_ref: str,
    ) -> dict:
        return self.__delivery_preparation.bind_result_delivery_consumer(
            work_item_id,
            consumer,
            source_ref=source_ref,
        )

    def __authorize_delivery(
        self, connection: sqlite3.Connection, work_item_id: str, authority: object
    ) -> None:
        require_checkpoint_publisher(connection, work_item_id, authority, clock=self.now)

    def begin_result_delivery(
        self, work_item_id: str, *, publisher_authority: object = None
    ) -> dict:
        return self.__delivery.begin_result_delivery(
            work_item_id, publisher_authority=publisher_authority
        )

    def confirm_result_delivery_not_sent(self, work_item_id: str, reason_code: str) -> dict:
        return self.__delivery.confirm_result_delivery_not_sent(work_item_id, reason_code)

    def apply_result_delivery_ack(self, work_item_id: str, ack: dict) -> dict:
        return self.__delivery.apply_result_delivery_ack(work_item_id, ack)

    def cancel_pending(self, work_item_id: str) -> str:
        return self.__work_items.cancel_pending(work_item_id)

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
    ) -> dict:
        """Freeze native physical request membership; never dispatch or charge here."""
        from src.utils.quick_scan_question_pack_journal import (
            api_question_pack_journal_prepare as prepare,
        )

        return cast(
            dict,
            prepare(
                self,
                members,
                route_id=route_id,
                provider=provider,
                model_requested=model_requested,
                execution_attempt_id=execution_attempt_id,
                prompt_sha256=prompt_sha256,
                provider_prompt_sha256=provider_prompt_sha256,
                request_payload_sha256=request_payload_sha256,
                model_resolution=model_resolution,
                search_mode=search_mode,
            ),
        )

    def mark_question_pack_send_intent(
        self,
        pack_id: str,
        *,
        budget_policy: dict,
        budget_route: dict,
        company_request_scope=None,
        owner_refresh: Optional[QuickScanOwnerRefreshPort] = None,
    ) -> dict:
        """Atomically mark every member and reserve exactly one physical budget."""
        from src.utils.quick_scan_question_pack_journal import (
            api_question_pack_journal_mark as mark,
        )

        return cast(
            dict,
            mark(
                self,
                pack_id,
                budget_policy=budget_policy,
                budget_route=budget_route,
                company_request_scope=company_request_scope,
                owner_refresh=owner_refresh,
            ),
        )

    def validate_question_pack_for_post(self, pack_id: str) -> dict:
        """Re-read all current leases, owner refreshes and subject receipts at POST."""
        from src.utils.quick_scan_question_pack_journal import (
            api_question_pack_journal_validate_for_post as validate_for_post,
        )

        return cast(dict, validate_for_post(self, pack_id))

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
    ) -> dict:
        """Preserve the physical original once and update independent logical attempts."""
        from src.utils.quick_scan_question_pack_journal import (
            api_question_pack_journal_record as record,
        )

        return cast(
            dict,
            record(
                self,
                pack_id,
                outcome=outcome,
                execution_receipt=execution_receipt,
                http_status_code=http_status_code,
                request_id=request_id,
                failure_category=failure_category,
                provider_error_code=provider_error_code,
                actual_cost=actual_cost,
                cost_source_ref=cost_source_ref,
            ),
        )

    def get_question_pack(self, pack_id: str) -> Optional[dict]:
        """Read immutable membership plus the physical send/outcome projection."""
        from src.utils.quick_scan_question_pack_journal import (
            api_question_pack_journal_get as get,
        )

        return cast(Optional[dict], get(self, pack_id))

    def resolve_known_response(
        self,
        work_item_id: str,
        *,
        attempt_id: str,
        expected_lease: Lease,
        receipt_sha256: str,
        request_payload_sha256: str,
        reason: str,
        owner_authority: object = None,
        idempotency_key: str,
        diagnostic: Optional[dict] = None,
    ) -> dict:
        """Close one unusable known answer after settlement and original lease expiry."""
        return self.__owner_decisions.resolve(
            work_item_id,
            attempt_id=attempt_id,
            expected_lease=expected_lease,
            receipt_sha256=receipt_sha256,
            request_payload_sha256=request_payload_sha256,
            reason=reason,
            authorize=partial(authorize_owner_work_decision, owner_authority),
            idempotency_key=idempotency_key,
            diagnostic=diagnostic,
        )

    def record_owner_retry_decision(
        self,
        work_item_id: str,
        *,
        purpose: str,
        retry_after_seconds: float,
        owner_authority: object = None,
        idempotency_key: str,
        comparison_controls: Optional[dict] = None,
    ) -> dict:
        """Persist owner intent; original refresh admission must create any new generation."""
        return self.__owner_decisions.retry(
            work_item_id,
            purpose=purpose,
            retry_after_seconds=retry_after_seconds,
            authorize=partial(authorize_owner_work_decision, owner_authority),
            idempotency_key=idempotency_key,
            comparison_controls=comparison_controls,
        )

    def get_owner_retry_decision(
        self, work_item_id: str, *, decision_id: str | None = None
    ) -> Optional[dict]:
        return self.__owner_decisions.get(work_item_id, decision_id=decision_id)

    @classmethod
    def for_existing_ledger(
        cls, path: Path, *, clock: Callable[[], float] = time.time
    ) -> "QuickScanWorkStore":
        """Attach to an existing ledger without initializing or migrating it."""
        store = cls.__new__(cls)
        store._configure(path, clock=clock, create=False)
        return store

    @contextmanager
    def question_pack_operation(
        self, pack_id: str, *, capability: object = None
    ) -> Iterator[sqlite3.Connection]:
        """Run the journal-owned atomic pack operation within one owner transaction.

        The question-pack journal supplies its opaque module capability. This prevents
        callers from selecting an arbitrary pack scope and receiving a raw connection.
        """
        from src.utils.quick_scan_question_pack_journal import (
            api_question_pack_journal_validates_operation_capability,
        )

        if not api_question_pack_journal_validates_operation_capability(capability):
            raise WorkConflictError("question_pack_operation_capability_required")
        previous_id = getattr(self._transaction_state, "question_pack_id", None)
        previous_capability = getattr(self._transaction_state, "question_pack_capability", None)
        self._transaction_state.question_pack_capability = capability
        self._transaction_state.question_pack_id = pack_id
        try:
            with self._transaction() as connection:
                yield connection
        finally:
            self._transaction_state.question_pack_id = previous_id
            self._transaction_state.question_pack_capability = previous_capability

    @property
    def current_question_pack_id(self) -> Optional[str]:
        """Return the active pack only while its journal capability is present."""
        from src.utils.quick_scan_question_pack_journal import (
            api_question_pack_journal_validates_operation_capability,
        )

        capability = getattr(self._transaction_state, "question_pack_capability", None)
        if not api_question_pack_journal_validates_operation_capability(capability):
            return None
        return getattr(self._transaction_state, "question_pack_id", None)

    def assert_question_pack_terminal_persistence(
        self,
        handles: list[dict],
        failures: dict[str, str],
        *,
        entity_id: str,
        expected_bindings: dict[str, tuple[str, str, int]],
    ) -> list[str]:
        return self.__terminal_evidence.assert_question_pack_terminal_persistence(
            handles, failures, entity_id=entity_id, expected_bindings=expected_bindings
        )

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
    ) -> dict:
        return self.__terminal_evidence.inspect_question_skip_terminal(
            work_item_id,
            question_id=question_id,
            entity_id=entity_id,
            scope=scope,
            scope_id=scope_id,
            generation=generation,
            identity=identity,
            question_fingerprint=question_fingerprint,
            subject_binding=subject_binding,
        )

    # Stable v1.1 operations shared with journal and transport components.
    record_event = staticmethod(append_work_event)

    @staticmethod
    def assert_lease(row: sqlite3.Row | dict, lease: Lease, now: float) -> None:
        """Validate a lease for an existing ledger journal operation."""
        assert_work_lease(row, lease, now)

    external_checkpoint_projection = staticmethod(read_external_checkpoint_projection)
    delivery_row = staticmethod(read_delivery_row)
    result_delivery_record = staticmethod(read_delivery_record)


# Versioned cross-module contract. Consumers use these exports, never owner internals.
MODULE_API_PROTOCOL = "stockqa.quick-scan-work-store-module/1.10.0"
WORK_STORE_API_METHODS = frozenset(
    {
        "amend_isolated_research_budget",
        "apply_result_delivery_ack",
        "assert_lease",
        "attach_standard_inputs",
        "begin_external_search",
        "begin_mcp_stage",
        "begin_result_delivery",
        "bind_result_delivery_consumer",
        "cancel_pending",
        "claim_refresh_action_batch",
        "confirm_result_delivery_not_sent",
        "checkpoint_record",
        "claim",
        "company_scan_progress",
        "count_route_in_flight_budget_attempts",
        "original_refusal_cost_pending",
        "configure_prepaid_search_quota",
        "configure_quick_scan_budget",
        "connect",
        "consume_external_search",
        "consume_mcp_stage",
        "create_or_attach",
        "current_question_pack_id",
        "delivery_row",
        "external_checkpoint_projection",
        "fail_received_without_answer",
        "find_work_items",
        "for_existing_ledger",
        "freeze_observation_context_before_send",
        "get_answer_checkpoint",
        "get_attempt_response",
        "get_attempt_transmission",
        "get_external_context_use",
        "get_external_search",
        "get_item",
        "get_mcp_binding",
        "get_mcp_stage",
        "get_observation_context",
        "get_owner_refresh_binding",
        "get_question_pack",
        "get_research_visible_output",
        "get_result_delivery",
        "get_standard_answer",
        "get_subject_dispatch_receipt",
        "get_owner_retry_decision",
        "get_quick_scan_budget_status",
        "item_in_transaction",
        "is_released_unsent",
        "list_attempts",
        "list_delivery_revisions",
        "list_events",
        "list_result_deliveries",
        "list_result_delivery_events",
        "list_result_ready_without_delivery",
        "list_result_seal_candidates",
        "list_run_items",
        "list_run_refs",
        "lookup_external_search",
        "mark_question_pack_send_intent",
        "mark_result_delivery_blocked",
        "mark_send_intent",
        "now",
        "note_late_receipt",
        "owner_refresh_projection",
        "persist_subject_dispatch_receipt",
        "prepare_attempt",
        "prepare_question_pack",
        "prepare_result_delivery",
        "prepare_standard_inputs",
        "read_external_checkpoint_search",
        "read_provided_answer_sources",
        "reconcile_budget_attempt",
        "register_external_research_continuation",
        "release_unsent",
        "release_unsent_group",
        "assert_question_pack_terminal_persistence",
        "inspect_question_skip_terminal",
        "question_pack_operation",
        "record_attempt_outcome",
        "record_budget_outcome",
        "record_event",
        "record_external_context_use_intent",
        "record_external_search",
        "record_frozen_run_refs",
        "record_mcp_stage",
        "record_owner_retry_decision",
        "read_committed_question_pack",
        "record_research_intent",
        "research_intents",
        "record_question_pack_outcome",
        "recover_expired",
        "recover_paid_checkpoint_from_sqlite",
        "reserve_budget_attempt",
        "resolve_known_response",
        "seal_uncertain_budget_attempt",
        "response_for_checkpoint",
        "response_record",
        "result_delivery_record",
        "save_answer_checkpoint",
        "save_received_research",
        "store_side_tables",
        "supersede_result_delivery",
        "transaction",
        "validate_question_pack_for_post",
        "validate_schema",
    }
)
MODULE_API_EXPORTS = frozenset(
    {
        "BudgetAdmissionError",
        "BudgetPolicyConflict",
        "ENTITY_ID",
        "Lease",
        "LeaseFencedError",
        "QuickScanWorkStore",
        "READ_ONLY_SCHEMA_VERSIONS",
        "ReadOnlySQLiteEngine",
        "SendPermit",
        "WorkLedgerReadQueries",
        "WORK_STORE_API_METHODS",
        "WorkConflictError",
        "SCHEMA_VERSION",
        "budget_policy_projection",
        "canonical_native_events",
        "canonical_source_urls",
        "cost_to_micros",
        "quick_scan_receipt_sha256",
        "sanitize_transport_receipt",
        "unmapped_run_scan_pairs",
        "validate_safe_identifier",
        "validate_timestamp",
        "validate_transport_text",
    }
)
