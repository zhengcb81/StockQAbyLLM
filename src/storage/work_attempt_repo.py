"""SQLite repository owning paid-attempt lifecycle and outcome state transitions."""

from __future__ import annotations

import re
import sqlite3
import uuid
from contextlib import AbstractContextManager
from typing import Callable, Optional

from src.interfaces.model_resolution import (
    model_resolution_sha256,
    normalize_model_resolution,
)
from src.interfaces.quick_scan_owner_refresh import QuickScanOwnerRefreshPort
from src.interfaces.quick_scan_work_values import (
    BudgetAdmissionError,
    Lease,
    SendPermit,
    WorkConflictError,
    budget_policy_projection,
    cost_to_micros,
    validate_safe_identifier,
    validate_sha256,
    validate_transport_text,
)
from src.storage.attempt_repo import (
    freeze_resolution,
    persist_response,
    read_final_checkpoint_response,
)
from src.storage.budget_journal import attempt_failure_is_settled, record_outcome
from src.storage.budget_ledger_repo import BudgetLedgerRepository
from src.storage.native_send_admission_repo import (
    guard_owner_refresh_send,
    guard_subject_send,
)
from src.storage.owner_decision_history_repo import read_original_binding
from src.storage.question_pack_repo import read_question_pack
from src.storage.research_session_repo import guard_native_turn, record_native_turn
from src.storage.subject_dispatch_repo import guard_response
from src.storage.work_item_repo import (
    append_work_event,
    assert_work_lease,
    read_work_item,
)

_REQUEST_KEY = re.compile(r"^REQ_[a-f0-9]{64}$")


class WorkAttemptRepository:
    """Own attempt preparation, send-intent sealing, outcomes, and late receipts."""

    def __init__(
        self,
        transaction: Callable[[], AbstractContextManager[sqlite3.Connection]],
        now: Callable[[], float],
        budget: BudgetLedgerRepository,
        guard_individual_pack: Callable[[sqlite3.Connection, str], None],
    ) -> None:
        self.__transaction = transaction
        self.__now = now
        self.__budget = budget
        self.__guard_individual_pack = guard_individual_pack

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
        if type(allow_format_repair) is not bool:
            raise ValueError("allow_format_repair must be a boolean")
        for label, value in (
            ("route_id", route_id),
            ("provider", provider),
            ("model_requested", model_requested),
        ):
            validate_safe_identifier(value, label)
        if not isinstance(request_cache_key, str) or not _REQUEST_KEY.fullmatch(request_cache_key):
            raise ValueError("invalid request_cache_key")
        validate_sha256(prompt_sha256, "prompt_sha256")
        with self.__transaction() as connection:
            now = self.__now()
            item = read_work_item(connection, work_item_id)
            assert_work_lease(item, lease, now)
            previous = connection.execute(
                "SELECT * FROM attempt WHERE work_item_id=? ORDER BY ordinal DESC LIMIT 1",
                (work_item_id,),
            ).fetchone()
            prior_send = previous
            if previous is not None and previous["phase"] == "abandoned_unsent":
                prior_send = connection.execute(
                    "SELECT attempt_id,phase FROM attempt WHERE work_item_id=? "
                    "AND send_intent_at IS NOT NULL ORDER BY ordinal DESC LIMIT 1",
                    (work_item_id,),
                ).fetchone()
            if (
                prior_send is not None
                and prior_send["phase"] == "confirmed_failure"
                and not attempt_failure_is_settled(
                    connection, prior_send["attempt_id"], allow_unmetered=True
                )
            ):
                raise BudgetAdmissionError.for_rule("original_request_cost_pending")
            bound = read_original_binding(connection, work_item_id)
            if (
                bound is not None
                and bound["binding"]["protocol"] == "stockqa.owner_refresh_binding/5.0.0"
            ):
                targets = bound["binding"]["ordered_route_targets"]

                def rank(route: str, ref: str, model: str) -> int:
                    found = [
                        i
                        for i, t in enumerate(targets)
                        if (t["route_id"], t["provider_config_ref"], t["model"])
                        == (route, ref, model)
                    ]
                    if len(found) != 1:
                        raise WorkConflictError("ordered_route_not_approved")
                    return found[0]

                current_rank = rank(route_id, provider, model_requested)
                if previous is not None:
                    previous_rank = rank(
                        previous["route_id"], previous["provider"], previous["model_requested"]
                    )
                    if previous["phase"] == "confirmed_failure":
                        if not attempt_failure_is_settled(connection, previous["attempt_id"]):
                            raise WorkConflictError(
                                "ordered_route_must_advance_after_settled_refusal"
                            )
                        # Within the same lease, advance strictly forward past a settled
                        # refusal. On a brand-new lease (e.g. a later tick after a settled
                        # timeout/rate-limit or route-priority update), retrying from the
                        # preferred approved route is permitted.
                        if (
                            previous["lease_epoch"] == lease.lease_epoch
                            and current_rank <= previous_rank
                        ):
                            raise WorkConflictError(
                                "ordered_route_must_advance_after_settled_refusal"
                            )
                    if (
                        previous["phase"] == "abandoned_unsent"
                        and previous["lease_epoch"] == lease.lease_epoch
                        and current_rank < previous_rank
                    ):
                        raise WorkConflictError("ordered_route_cannot_move_backwards")
            research_turn_index = None
            if research_session_id is None and research_intent_sha256 is not None:
                raise WorkConflictError("research intent requires original registration")
            if research_session_id is not None:
                if allow_format_repair:
                    raise WorkConflictError("research session cannot masquerade as format repair")
                research_turn_index = guard_native_turn(
                    connection,
                    item,
                    lease,
                    previous,
                    session_id=research_session_id,
                    route_id=route_id,
                    provider=provider,
                    model_requested=model_requested,
                    request_cache_key=request_cache_key,
                    model_resolution=model_resolution,
                    intent_sha256=research_intent_sha256,
                )
            if (
                research_turn_index is None
                and previous is not None
                and previous["phase"]
                not in {
                    "confirmed_failure",
                    "abandoned_unsent",
                }
            ):
                if connection.execute(
                    "SELECT 1 FROM quick_scan_question_pack_member WHERE attempt_id=?",
                    (previous["attempt_id"],),
                ).fetchone():
                    raise WorkConflictError(
                        "previous question pack attempt is unresolved; "
                        "cannot be automatically reasked as a single format repair"
                    )
                is_explicit_format_repair = (
                    allow_format_repair
                    and previous["phase"] == "response_available"
                    and previous["lease_epoch"] == lease.lease_epoch
                    and previous["lease_token"] == lease.lease_token
                    and previous["route_id"] == route_id
                    and previous["provider"] == provider
                    and previous["model_requested"] == model_requested
                    and previous["prompt_sha256"] != prompt_sha256
                    and previous["request_cache_key"] != request_cache_key
                    and connection.execute(
                        "SELECT COUNT(*) FROM attempt WHERE work_item_id=? "
                        "AND lease_epoch=? AND lease_token=? AND phase='response_available'",
                        (work_item_id, lease.lease_epoch, lease.lease_token),
                    ).fetchone()[0]
                    == 1
                )
                if not is_explicit_format_repair:
                    raise WorkConflictError("previous attempt is unresolved")

                frozen = connection.execute(
                    "SELECT * FROM quick_scan_attempt_resolution WHERE attempt_id=?",
                    (previous["attempt_id"],),
                ).fetchone()
                if frozen is None or frozen["policy_sha256"] != model_resolution_sha256(
                    model_resolution
                ):
                    raise WorkConflictError("format repair conflicts with frozen model resolution")
            same_key = connection.execute(
                "SELECT attempt_id,work_item_id,provider,model_requested,route_id,prompt_sha256 "
                "FROM attempt WHERE request_cache_key=? LIMIT 1",
                (request_cache_key,),
            ).fetchone()
            exact_request = {
                "provider": provider,
                "model_requested": model_requested,
                "route_id": route_id,
                "prompt_sha256": prompt_sha256,
            }
            if same_key is not None and (
                same_key["work_item_id"] != work_item_id
                or any(same_key[name] != value for name, value in exact_request.items())
            ):
                raise WorkConflictError("request key conflicts with frozen attempt inputs")
            if same_key is not None:
                frozen = connection.execute(
                    "SELECT * FROM quick_scan_attempt_resolution WHERE attempt_id=?",
                    (same_key["attempt_id"],),
                ).fetchone()
                requested_policy = normalize_model_resolution(model_resolution)
                if (frozen is None and requested_policy["aliases"]) or (
                    frozen is not None
                    and frozen["policy_sha256"] != model_resolution_sha256(requested_policy)
                ):
                    raise WorkConflictError("request key conflicts with frozen model resolution")
            attempt_id = "ATTEMPT_" + uuid.uuid4().hex
            ordinal = 1 if previous is None else previous["ordinal"] + 1
            connection.execute(
                "INSERT INTO attempt (attempt_id,work_item_id,lease_epoch,lease_token,ordinal,"
                "route_id,provider,model_requested,request_cache_key,prompt_sha256,phase,prepared_at) "
                "VALUES (?,?,?,?,?,?,?,?,?,?,'prepared',?)",
                (
                    attempt_id,
                    work_item_id,
                    lease.lease_epoch,
                    lease.lease_token,
                    ordinal,
                    route_id,
                    provider,
                    model_requested,
                    request_cache_key,
                    prompt_sha256,
                    now,
                ),
            )
            freeze_resolution(
                connection,
                attempt_id,
                model_requested,
                model_resolution,
                budget_only=False,
                now=now,
            )
            if research_turn_index is not None:
                record_native_turn(
                    connection,
                    research_session_id,
                    research_turn_index,
                    attempt_id,
                    request_cache_key,
                    research_intent_sha256,
                )
            append_work_event(
                connection,
                work_item_id,
                "attempt_prepared",
                lease.lease_epoch,
                now,
                attempt_id=attempt_id,
            )
            return dict(
                connection.execute(
                    "SELECT * FROM attempt WHERE attempt_id=?", (attempt_id,)
                ).fetchone()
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
        validate_safe_identifier(attempt_id, "attempt_id")
        if (budget_policy is None) != (budget_route is None):
            raise ValueError("budget policy and route must be supplied together")
        normalized_policy = (
            None if budget_policy is None else budget_policy_projection(budget_policy)
        )
        with self.__transaction() as connection:
            now = self.__now()
            self.__guard_individual_pack(connection, attempt_id)
            item = read_work_item(connection, work_item_id)
            assert_work_lease(item, lease, now)
            guard_owner_refresh_send(connection, dict(item), now=self.__now())
            guard_subject_send(connection, dict(item), attempt_id)
            if normalized_policy is not None:
                if budget_route is None:
                    raise RuntimeError("mark_send_intent: budget_route is None")
                route_id = budget_route.get("route_id")
                provider = budget_route.get("provider")
                model_requested = budget_route.get("model_requested")
                quota_group = budget_route.get("quota_group")
                if (
                    route_id is None
                    or provider is None
                    or model_requested is None
                    or quota_group is None
                ):
                    raise RuntimeError("mark_send_intent: budget_route fields are missing")
                self.__budget.reserve_in_transaction(
                    connection,
                    normalized_policy=normalized_policy,
                    budget_attempt_id=attempt_id,
                    work_attempt_id=attempt_id,
                    route_id=route_id,
                    provider=provider,
                    model_requested=model_requested,
                    quota_group=quota_group,
                    now=now,
                    company_request_scope=company_request_scope,
                    owner_refresh=owner_refresh,
                )
            changed = connection.execute(
                "UPDATE attempt SET phase='send_intent',send_intent_at=? "
                "WHERE attempt_id=? AND work_item_id=? AND lease_epoch=? "
                "AND lease_token=? AND phase='prepared'",
                (now, attempt_id, work_item_id, lease.lease_epoch, lease.lease_token),
            ).rowcount
            if changed != 1:
                raise WorkConflictError("attempt is not prepared under this lease")
            append_work_event(
                connection,
                work_item_id,
                "send_intent",
                lease.lease_epoch,
                now,
                attempt_id=attempt_id,
            )
        return SendPermit(attempt_id, now, lease.lease_epoch)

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
        if outcome not in {"confirmed_failure", "response_available", "unknown"}:
            raise ValueError("invalid attempt outcome")
        if http_status_code is not None and (
            type(http_status_code) is not int or not 100 <= http_status_code <= 599
        ):
            raise ValueError("invalid http_status_code")
        if receipt_sha256 is not None:
            validate_sha256(receipt_sha256, "receipt_sha256")
        if failure_category is not None:
            validate_safe_identifier(failure_category, "failure_category")
        if provider_error_code is not None:
            validate_safe_identifier(provider_error_code, "provider_error_code")
        if request_id is not None:
            validate_safe_identifier(request_id, "request_id")
        actual_cost_micros = (
            None
            if actual_cost is None
            else cost_to_micros(actual_cost, "actual_cost", allow_zero=True)
        )
        if actual_cost_micros is not None and cost_source_ref is None:
            raise ValueError("exact actual cost requires a source reference")
        if cost_source_ref is not None:
            cost_source_ref = validate_transport_text(
                cost_source_ref, "cost_source_ref", maximum=300
            )
        confirmed_auth_refusal = (
            http_status_code in {401, 403}
            and receipt_sha256 is not None
            and failure_category == "authentication_rejected"
        )
        confirmed_model_refusal = (
            http_status_code == 404
            and receipt_sha256 is not None
            and failure_category == "model_or_endpoint_unavailable"
        )
        confirmed_quota_refusal = receipt_sha256 is not None and (
            (http_status_code == 402 and failure_category == "quota_exhausted")
            or (
                http_status_code == 429
                and (
                    (
                        failure_category == "rate_limited"
                        and provider_error_code
                        in {"rate_limit_exceeded", "too_many_requests", "rate_limited"}
                    )
                    or (
                        failure_category == "quota_exhausted"
                        and provider_error_code
                        in {
                            "insufficient_quota",
                            "quota_exceeded",
                            "billing_hard_limit_reached",
                            "account_quota_exceeded",
                            "insufficient_funds",
                        }
                    )
                )
            )
        )
        confirmed_refusal = (
            confirmed_auth_refusal or confirmed_model_refusal or confirmed_quota_refusal
        )
        if outcome == "confirmed_failure" and not confirmed_refusal:
            raise ValueError("confirmed refusal requires a recognized provider rejection")
        if outcome == "response_available" and (
            http_status_code is None or not 200 <= http_status_code < 300 or receipt_sha256 is None
        ):
            raise ValueError("response requires successful HTTP status and receipt hash")
        with self.__transaction() as connection:
            now = self.__now()
            self.__guard_individual_pack(connection, attempt_id)
            item = read_work_item(connection, work_item_id)
            assert_work_lease(item, lease, now)
            if execution_receipt is not None:
                guard_response(connection, attempt_id, execution_receipt)
                persist_response(
                    connection,
                    attempt_id,
                    execution_receipt,
                    receipt_sha256=receipt_sha256,
                    now=now,
                )
            changed = connection.execute(
                "UPDATE attempt SET phase=?,completed_at=?,http_status_code=?,request_id=?,"
                "receipt_sha256=?,failure_category=?,provider_error_code=? "
                "WHERE attempt_id=? AND work_item_id=? "
                "AND lease_epoch=? AND lease_token=? AND phase='send_intent'",
                (
                    "uncertain" if outcome == "unknown" else outcome,
                    now,
                    http_status_code,
                    request_id,
                    receipt_sha256,
                    failure_category,
                    provider_error_code,
                    attempt_id,
                    work_item_id,
                    lease.lease_epoch,
                    lease.lease_token,
                ),
            ).rowcount
            if changed != 1:
                raise WorkConflictError("attempt is not in send_intent")
            if outcome == "unknown":
                connection.execute(
                    "UPDATE work_item SET status='uncertain',uncertain_attempt_id=?,"
                    "lease_token=NULL,lease_expires_at=NULL,updated_at=? WHERE work_item_id=?",
                    (attempt_id, now, work_item_id),
                )
            budget_attempt = connection.execute(
                "SELECT budget_attempt_id FROM quick_scan_budget_attempt "
                "WHERE work_attempt_id=?",
                (attempt_id,),
            ).fetchone()
            if budget_attempt is not None:
                record_outcome(
                    connection,
                    budget_attempt["budget_attempt_id"],
                    outcome=outcome,
                    http_status_code=http_status_code,
                    now=now,
                    actual_cost_micros=actual_cost_micros,
                    cost_source_ref=cost_source_ref,
                )
            append_work_event(
                connection,
                work_item_id,
                outcome,
                lease.lease_epoch,
                now,
                attempt_id=attempt_id,
                old="leased",
                new="uncertain" if outcome == "unknown" else "leased",
            )

    def fail_received_without_answer(
        self, work_item_id: str, lease: Lease, attempt_id: str, *, reason_code: str
    ) -> str:
        """Finish only a known received logical failure; never retry or reprice."""
        if reason_code not in {
            "missing_question",
            "invalid_question",
            "answer_generator_rejected_member",
        }:
            raise ValueError("received_without_answer_reason_invalid")
        event_type = "received_without_answer:" + reason_code
        with self.__transaction() as connection:
            item = read_work_item(connection, work_item_id)
            attempt = connection.execute(
                "SELECT * FROM attempt WHERE work_item_id=? ORDER BY ordinal DESC LIMIT 1",
                (work_item_id,),
            ).fetchone()
            if (
                attempt is None
                or attempt["attempt_id"] != attempt_id
                or attempt["phase"] != "response_available"
                or attempt["lease_epoch"] != lease.lease_epoch
                or attempt["lease_token"] != lease.lease_token
            ):
                raise WorkConflictError("received_without_answer_final_attempt_mismatch")
            response = read_final_checkpoint_response(
                connection, attempt, attempt["receipt_sha256"]
            )
            if (
                response["receipt"].get("http_status_code") != attempt["http_status_code"]
                or attempt["http_status_code"] is None
                or not 200 <= attempt["http_status_code"] < 300
            ):
                raise WorkConflictError("received_without_answer_response_unavailable")
            if (
                connection.execute(
                    "SELECT 1 FROM answer_checkpoint WHERE work_item_id=?",
                    (work_item_id,),
                ).fetchone()
                or connection.execute(
                    "SELECT 1 FROM quick_scan_result_delivery WHERE work_item_id=?",
                    (work_item_id,),
                ).fetchone()
            ):
                raise WorkConflictError("received_without_answer_checkpoint_exists")
            pack_member = connection.execute(
                "SELECT pack_id FROM quick_scan_question_pack_member WHERE attempt_id=?",
                (attempt_id,),
            ).fetchone()
            if pack_member is not None:
                pack = read_question_pack(connection, pack_member["pack_id"])
                if (
                    pack is None
                    or pack["physical_outcome"] != "response_available"
                    or pack["members_uncertain"]
                    or pack["receipt_sha256"] != response["receipt_sha256"]
                ):
                    raise WorkConflictError("received_without_answer_pack_unresolved")
                budget = connection.execute(
                    "SELECT b.status,t.terminal_outcome FROM quick_scan_budget_attempt b "
                    "JOIN quick_scan_budget_terminal t USING(budget_attempt_id) "
                    "WHERE b.budget_attempt_id=?",
                    (pack["budget_attempt_id"],),
                ).fetchone()
                if budget is None or tuple(budget) != ("settled", "completed"):
                    raise WorkConflictError("received_without_answer_budget_unresolved")
            if item["status"] == "failed":
                prior = connection.execute(
                    "SELECT event_type,attempt_id,lease_epoch FROM work_event "
                    "WHERE work_item_id=? AND to_status='failed' ORDER BY event_id DESC LIMIT 1",
                    (work_item_id,),
                ).fetchone()
                if prior is None or tuple(prior) != (
                    event_type,
                    attempt_id,
                    lease.lease_epoch,
                ):
                    raise WorkConflictError("received_without_answer_terminal_conflict")
                return "failed"
            # Capture time after acquiring the SQLite write lock; waiting
            # for another writer cannot extend an expired lease.
            now = self.__now()
            assert_work_lease(item, lease, now)
            connection.execute(
                "UPDATE work_item SET status='failed',lease_token=NULL,lease_expires_at=NULL,"
                "uncertain_attempt_id=NULL,updated_at=? WHERE work_item_id=?",
                (now, work_item_id),
            )
            append_work_event(
                connection,
                work_item_id,
                event_type,
                lease.lease_epoch,
                now,
                attempt_id=attempt_id,
                old="leased",
                new="failed",
            )
            return "failed"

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
        append_event: Callable[..., None] = append_work_event,
    ) -> None:
        """Keep a late receipt and close its budget transport slot atomically."""
        validate_sha256(receipt_sha256, "receipt_sha256")
        if budget_outcome is None and any(
            value is not None for value in (http_status_code, actual_cost, cost_source_ref)
        ):
            raise ValueError("late budget details require a budget outcome")
        actual_cost_micros = (
            None
            if actual_cost is None
            else cost_to_micros(actual_cost, "actual_cost", allow_zero=True)
        )
        if actual_cost_micros is not None and not cost_source_ref:
            raise ValueError("exact actual cost requires a source reference")
        with self.__transaction() as connection:
            now = self.__now()
            item = read_work_item(connection, work_item_id)
            attempt = connection.execute(
                "SELECT * FROM attempt WHERE attempt_id=? AND work_item_id=? "
                "AND lease_epoch=? AND lease_token=?",
                (attempt_id, work_item_id, lease.lease_epoch, lease.lease_token),
            ).fetchone()
            if attempt is None or attempt["phase"] not in {
                "send_intent",
                "response_available",
                "uncertain",
            }:
                raise WorkConflictError("late receipt does not match a sent attempt")
            if (
                item["status"] == "leased"
                and item["lease_epoch"] == lease.lease_epoch
                and item["lease_token"] == lease.lease_token
                and now < item["lease_expires_at"]
            ):
                raise WorkConflictError("attempt still has a current lease")
            previous = attempt["late_receipt_sha256"]
            if (
                attempt["receipt_sha256"] is not None
                and attempt["receipt_sha256"] != receipt_sha256
            ):
                raise WorkConflictError("late receipt hash conflicts with attempt receipt")
            if previous is not None:
                if previous != receipt_sha256:
                    raise WorkConflictError("late receipt hash conflicts with stored receipt")
            else:
                connection.execute(
                    "UPDATE attempt SET late_receipt_sha256=? WHERE attempt_id=?",
                    (receipt_sha256, attempt_id),
                )
                append_event(
                    connection,
                    work_item_id,
                    "late_receipt",
                    lease.lease_epoch,
                    now,
                    attempt_id=attempt_id,
                )
            if execution_receipt is not None:
                persist_response(
                    connection,
                    attempt_id,
                    execution_receipt,
                    receipt_sha256=receipt_sha256,
                    now=now,
                )
            if budget_outcome is not None:
                budget_attempt = connection.execute(
                    "SELECT budget_attempt_id,status FROM quick_scan_budget_attempt "
                    "WHERE work_attempt_id=?",
                    (attempt_id,),
                ).fetchone()
                if budget_attempt is None:
                    raise WorkConflictError("late budget outcome has no linked reservation")
                if budget_attempt["status"] != "in_flight" and previous is None:
                    raise WorkConflictError("late budget reservation is no longer in flight")
                record_outcome(
                    connection,
                    budget_attempt["budget_attempt_id"],
                    outcome=budget_outcome,
                    http_status_code=http_status_code,
                    now=now,
                    actual_cost_micros=actual_cost_micros,
                    cost_source_ref=cost_source_ref,
                )
