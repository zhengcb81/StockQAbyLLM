"""Optional per-question settlement observation beside the read-only inspect.

The public inspect result is the consumer contract. This module projects the
native facts behind one question (work item, attempt, durable response,
checkpoint, budget terminal and result outbox), compares them with what the
public result actually says, and writes ``feedback-observation/1`` JSONL to a
caller-owned sidecar.

Boundaries kept here on purpose:

* the owner ledger is opened through :class:`ReadOnlyWorkView` only;
* no provider is contacted and no paid attempt is created;
* a missing, unwritable or corrupt sidecar never changes the native result.

The public result and this projection are two read snapshots of the same
ledger. The adapter reads its facts after the result, so a concurrent writer
can only make the projection newer; ``evidence_ref`` always points at the
native work item so a reviewer can re-read the same question.
"""

import logging
import os
from pathlib import Path
from typing import Protocol, Sequence

from src.utils import execution_feedback
from src.utils.execution_feedback import (
    emit_execution_observation as emit_execution_observation,
)
from src.utils.execution_feedback import (
    warn_feedback_unavailable,
)
from src.utils.execution_feedback import write_observations as write_observations
from src.utils.logger import get_package_logger, log_caught_failure
from src.utils.quick_scan_feedback_registry import (
    bind_feedback_ledger,
    separate_feedback_state,
)

_logger = get_package_logger(__name__)


class FeedbackLedgerQueries(Protocol):
    """Narrow storage port over one read-only owner ledger snapshot."""

    def ledger_user_version(self, connection) -> int: ...

    def fetch_work_item_row(self, connection, work_item_id: str): ...

    def fetch_attempts_ordered(self, connection, work_item_id: str): ...

    def fetch_highest_generation(
        self, connection, entity_id: str, question_id: str, scope: str, scope_id: str
    ): ...

    def exists_newer_unresolved_generation(
        self,
        connection,
        entity_id: str,
        question_id: str,
        scope: str,
        scope_id: str,
        generation: int,
    ) -> bool: ...

    def fetch_attempt_response_row(self, connection, attempt_id: str): ...

    def fetch_settled_event_row(self, connection, work_item_id: str, attempt_id: str): ...

    def fetch_budget_state_row(self, connection, attempt_id: str): ...

    def fetch_checkpoint_join_row(self, connection, work_item_id: str): ...


class FeedbackObservationRepo(FeedbackLedgerQueries, Protocol):
    """Narrow storage port for the emit path: projection plus inbox binding."""

    def is_storage_error(self, error: BaseException) -> bool: ...

    def bind_ledger_rows(
        self,
        state: Path,
        bindings: Sequence[tuple[str, str, str]],
        observed: Sequence[tuple[str, str, str, str, str]],
    ) -> None: ...


SCHEMA_VERSION = "feedback-observation/1"
OWNER = "stockqa"

ENV_OUT = "RESEARCH_FEEDBACK_OUT"
ENV_RUN_ID = "RESEARCH_FEEDBACK_RUN_ID"
ENV_ATTEMPT_ID = "RESEARCH_FEEDBACK_ATTEMPT_ID"
ENV_STATE = "STOCKQA_FEEDBACK_STATE"

#: Provider labels that the verified-search checkpoint contract accepts.
KNOWN_RESPONSE_STATUS = frozenset({"completed"})
KNOWN_SEARCH_STATUS = frozenset({"executed"})

#: Expected settlement words derived from native rows.
SETTLED_NO_ANSWER = "settled_no_answer"
ANSWER_READABLE = "answer_readable"
ANSWER_UNUSABLE = "answer_unusable"
ANSWER_UNSETTLED = "answer_unsettled"
SEND_UNKNOWN = "send_unknown"
NOT_ATTEMPTED = "not_attempted"
CANCELLED = "cancelled"
REFUSED_SETTLED = "refused_settled"
MISSING_RECEIPT = "missing_receipt"
UNREADABLE_RECEIPT = "unreadable_receipt"
UNRECOGNIZED_LABEL = "unrecognized_label"
LATE_RECEIPT_OBSERVED = "late_receipt_observed"
LATE_RECEIPT_UNRESOLVED = "late_receipt_unresolved"
UNCLASSIFIED = "unclassified"

#: Actual words derived from the public projection.
RETRY_SCHEDULED = "retry_scheduled"
SEND_UNCERTAIN = "send_uncertain"
ANSWER_READY = "answer_ready"
ANSWER_DELIVERED = "answer_delivered"
FAILED_SETTLED = "failed_settled"
NOT_PROJECTED = "not_projected"
ACTUAL_CANCELLED = "cancelled"
ACTUAL_UNCLASSIFIED = "unclassified"

_STATUS_WORDS = {
    "pending": RETRY_SCHEDULED,
    "leased": RETRY_SCHEDULED,
    "uncertain": SEND_UNCERTAIN,
    "result_ready": ANSWER_READY,
    "delivered": ANSWER_DELIVERED,
    "failed": FAILED_SETTLED,
    "cancelled": ACTUAL_CANCELLED,
}

#: An expected settlement is legitimate only for these public words.
_ALLOWED_ACTUALS = {
    NOT_ATTEMPTED: frozenset({RETRY_SCHEDULED, NOT_PROJECTED}),
    SEND_UNKNOWN: frozenset({SEND_UNCERTAIN}),
    SETTLED_NO_ANSWER: frozenset({FAILED_SETTLED}),
    ANSWER_READABLE: frozenset({ANSWER_READY, ANSWER_DELIVERED}),
    ANSWER_UNUSABLE: frozenset({FAILED_SETTLED}),
    ANSWER_UNSETTLED: frozenset({RETRY_SCHEDULED, ANSWER_READY}),
    REFUSED_SETTLED: frozenset({RETRY_SCHEDULED, FAILED_SETTLED}),
    CANCELLED: frozenset({ACTUAL_CANCELLED}),
}

_ISSUE_KEYS = {
    (SETTLED_NO_ANSWER, RETRY_SCHEDULED): "settled-answer-replayed",
    (SETTLED_NO_ANSWER, SEND_UNCERTAIN): "settled-answer-replayed",
    (ANSWER_READABLE, RETRY_SCHEDULED): "readable-answer-replayed",
    (ANSWER_READABLE, FAILED_SETTLED): "readable-answer-marked-settled",
    (ANSWER_UNUSABLE, RETRY_SCHEDULED): "unusable-answer-replayed",
    (ANSWER_UNUSABLE, ANSWER_READY): "unusable-answer-presented-ready",
    (ANSWER_UNUSABLE, ANSWER_DELIVERED): "unusable-answer-presented-ready",
    (SEND_UNKNOWN, FAILED_SETTLED): "unknown-send-classified-settled",
}

_STALE_GENERATION = "stale-generation-projection"


def project_question_receipts(view, result, request, *, repo: FeedbackLedgerQueries):
    """Project native per-question facts inside one read-only transaction.

    The public result was read in an earlier snapshot. The same public
    projection is recomputed here so the comparison can tell a stale read
    (the ledger moved) from a projection that really contradicts the native
    settlement.
    """
    facts = {}
    projected_items = result.get("work_items") or {}
    with view.inspection_transaction() as connection:
        schema_version = repo.ledger_user_version(connection)
        reprojection = view.owner_refresh_projection(
            entity_id=request["entity_id"],
            question_ids=request["question_ids"],
            scope_bindings=request["scope_bindings"],
        )
        for question_id in request["question_ids"]:
            projected = projected_items.get(question_id)
            reprojected = reprojection.get(question_id)
            if not isinstance(projected, dict) or not projected.get("work_item_id"):
                fact = _fb_absent_fact(request["entity_id"], question_id)
                fact["reprojected"] = reprojected
                facts[question_id] = fact
                continue
            facts[question_id] = _fb_fact(
                connection,
                view,
                repo,
                entity_id=request["entity_id"],
                question_id=question_id,
                projected=projected,
                reprojected=reprojected,
                scope_binding=request["scope_bindings"][question_id],
                visible_journal=schema_version >= 23,
            )
    return facts


def _fb_absent_fact(entity_id, question_id):
    return {
        "entity_id": entity_id,
        "question_id": question_id,
        "projected": False,
        "reprojected": None,
        "work_item_id": None,
        "generation": 0,
        "status": None,
        "projected_status": None,
        "highest_generation": 0,
        "newer_unresolved_generation": False,
        "attempts": 0,
        "attempt_id": None,
        "attempt_ordinal": 0,
        "phase": None,
        "has_response": False,
        "receipt_readable": False,
        "receipt_sha256": None,
        "late_receipt": False,
        "unrecognized_label": False,
        "checkpoint": "absent",
        "settled_reason": None,
        "visible_output": "absent",
        "budget_status": None,
        "terminal_outcome": None,
        "actual_cost_micros": None,
        "cost_source_ref": None,
        "delivery_state": None,
    }


def _fb_fact(
    connection,
    view,
    repo,
    *,
    entity_id,
    question_id,
    projected,
    reprojected,
    scope_binding,
    visible_journal,
    attempt_id=None,
):
    work_item_id = projected["work_item_id"]
    item = repo.fetch_work_item_row(connection, work_item_id)
    if item is None:
        fact = _fb_absent_fact(entity_id, question_id)
        fact.update(projected=True, reprojected=reprojected, work_item_id=work_item_id)
        return fact
    attempts = repo.fetch_attempts_ordered(connection, work_item_id)
    latest = attempts[-1] if attempts else None
    selected = (
        latest
        if attempt_id is None
        else next((row for row in attempts if row["attempt_id"] == attempt_id), None)
    )
    highest = repo.fetch_highest_generation(
        connection,
        entity_id,
        question_id,
        scope_binding["scope"],
        scope_binding["scope_id"],
    )
    newer_unresolved = repo.exists_newer_unresolved_generation(
        connection,
        entity_id,
        question_id,
        scope_binding["scope"],
        scope_binding["scope_id"],
        item["generation"],
    )
    receipt, has_response, receipt_readable = _fb_response(connection, view, repo, selected)
    settled_reason = (
        _fb_settled_reason(connection, repo, work_item_id, selected["attempt_id"])
        if selected is not None
        else None
    )
    budget = _fb_budget(connection, repo, selected)
    fact = {
        "entity_id": entity_id,
        "question_id": question_id,
        "projected": True,
        "reprojected": reprojected,
        "work_item_id": work_item_id,
        "generation": item["generation"],
        "status": item["status"],
        "projected_status": projected.get("status"),
        "highest_generation": highest or item["generation"],
        "newer_unresolved_generation": newer_unresolved,
        "attempts": len(attempts),
        "attempt_id": None if selected is None else selected["attempt_id"],
        "attempt_is_latest": selected is not None and selected == latest,
        "attempt_ordinal": 0 if selected is None else selected["ordinal"],
        "phase": None if selected is None else selected["phase"],
        "has_response": has_response,
        "receipt_readable": receipt_readable,
        "receipt_sha256": selected["receipt_sha256"] if selected is not None else None,
        "late_receipt": bool(selected is not None and selected["late_receipt_sha256"]),
        "unrecognized_label": _fb_unrecognized(receipt),
        "checkpoint": _fb_checkpoint(connection, view, repo, work_item_id),
        "settled_reason": settled_reason,
        "visible_output": _fb_visible_output(view, selected, available=visible_journal),
        "budget_status": None if budget is None else budget["status"],
        "terminal_outcome": None if budget is None else budget["terminal_outcome"],
        "actual_cost_micros": None if budget is None else budget["actual_cost_micros"],
        "cost_source_ref": None if budget is None else budget["cost_source_ref"],
        "delivery_state": _fb_delivery_state(view, work_item_id),
    }
    return fact


def _fb_response(connection, view, repo, latest):
    """Return (receipt, row-present, row-readable) for the latest attempt."""
    if latest is None:
        return None, False, False
    row = repo.fetch_attempt_response_row(connection, latest["attempt_id"])
    if row is None:
        return None, False, False
    try:
        return view.response_record(connection, row)["receipt"], True, True
    except Exception as error:  # a corrupt receipt is an unknown outcome, not a no-answer
        log_caught_failure(
            _logger, error, logging.WARNING, "响应回执不可读（%s）", type(error).__name__
        )
        return None, True, False


def _fb_settled_reason(connection, repo, work_item_id, attempt_id):
    row = repo.fetch_settled_event_row(connection, work_item_id, attempt_id)
    return None if row is None else row[0].split(":", 1)[1]


def _fb_budget(connection, repo, latest):
    if latest is None:
        return None
    return repo.fetch_budget_state_row(connection, latest["attempt_id"])


def _fb_checkpoint(connection, view, repo, work_item_id):
    row = repo.fetch_checkpoint_join_row(connection, work_item_id)
    if row is None:
        return "absent"
    if row["checkpoint_schema_version"] == 3:
        # Research-only checkpoints do not satisfy a verified search answer.
        return "not_usable"
    try:
        view.checkpoint_record(connection, row)
    except Exception as error:  # corruption stays visible as a non-usable checkpoint
        log_caught_failure(
            _logger, error, logging.WARNING, "检查点记录损坏（%s）", type(error).__name__
        )
        return "invalid"
    return "valid"


def _fb_delivery_state(view, work_item_id):
    try:
        row = view.get_result_delivery(work_item_id)
    except Exception as error:  # the outbox projection is evidence, never a hard stop
        log_caught_failure(
            _logger, error, logging.WARNING, "交付外发投影不可读（%s）", type(error).__name__
        )
        return "unreadable"
    return None if row is None else row["state"]


def _fb_unrecognized(receipt):
    if not isinstance(receipt, dict):
        return False
    response_status = receipt.get("response_status")
    search_status = receipt.get("search_status")
    return bool(
        (isinstance(response_status, str) and response_status not in KNOWN_RESPONSE_STATUS)
        or (isinstance(search_status, str) and search_status not in KNOWN_SEARCH_STATUS)
    )


def _fb_expected(fact):
    """Classify the native settlement; a forced disposition wins over compare."""
    if fact["status"] == "cancelled":
        return CANCELLED, None
    if fact["checkpoint"] == "valid":
        return ANSWER_READABLE, None
    if fact["late_receipt"]:
        # A late receipt may carry the answer a settled attempt was missing.
        return (
            LATE_RECEIPT_OBSERVED if fact["has_response"] else LATE_RECEIPT_UNRESOLVED
        ), "unknown"
    if fact["unrecognized_label"]:
        return UNRECOGNIZED_LABEL, "unknown"
    if fact["settled_reason"] and fact["has_response"]:
        return SETTLED_NO_ANSWER, None
    if fact["checkpoint"] in {"not_usable", "invalid"}:
        return ANSWER_UNUSABLE, None
    if fact["phase"] == "response_available":
        if not fact["has_response"]:
            return MISSING_RECEIPT, "unknown"
        if not fact["receipt_readable"]:
            return UNREADABLE_RECEIPT, "unknown"
        return ANSWER_UNSETTLED, None
    if fact["phase"] == "confirmed_failure":
        return REFUSED_SETTLED, None
    if fact["phase"] in {"send_intent", "uncertain"} or fact["status"] == "uncertain":
        return SEND_UNKNOWN, None
    if fact["terminal_outcome"] in {"unknown", "legacy_unverified"}:
        return SEND_UNKNOWN, None
    if not fact["attempts"] or fact["phase"] in {"prepared", "abandoned_unsent"}:
        return NOT_ATTEMPTED, None
    return UNCLASSIFIED, "unknown"


def _fb_actual(fact):
    if not fact["projected"]:
        return NOT_PROJECTED
    word = _STATUS_WORDS.get(fact["projected_status"])
    return ACTUAL_UNCLASSIFIED if word is None else word


def _fb_attempt_identity(fact):
    """Keep the native attempt identity; only unattempted work gets a label."""
    if fact["attempt_id"]:
        return fact["attempt_id"]
    return "inspect-g{}a0".format(fact["generation"] or 0)


def _fb_row(
    fact,
    *,
    check_id,
    expected,
    actual,
    disposition,
    run_id,
    attempt_id,
    version,
    issue_key=None,
):
    row = {
        "schema_version": SCHEMA_VERSION,
        "owner": OWNER,
        "run_id": run_id,
        "attempt_id": attempt_id,
        "step_id": "{}/question-{}-inspect".format(fact["entity_id"], fact["question_id"]),
        "check_id": check_id,
        "expected": expected,
        "actual": actual,
        "disposition": disposition,
    }
    issue_key = _ISSUE_KEYS.get((expected, actual), issue_key)
    if issue_key is not None:
        row["issue_key"] = issue_key
    row["evidence_ref"] = "qa:{}/g{}".format(
        fact["work_item_id"] or "absent", fact["generation"] or 0
    )
    if fact["attempt_id"]:
        row["details_ref"] = "qa-attempt/1/" + fact["attempt_id"]
    row["version"] = version
    return row


def observe(result, facts, *, run_id=None, attempt_id=None):
    """Compare native settlement facts with the public projection."""
    version = str(result.get("protocol") or "stockqa.refresh_inspection/unknown")
    base_run = run_id or "inspect-" + str(result.get("request_sha256") or "unknown")[:16]
    rows = []
    for question_id in sorted(facts):
        fact = facts[question_id]
        identity = attempt_id or _fb_attempt_identity(fact)
        if _fb_snapshot_changed(fact):
            # The ledger moved between the public read and this projection.
            # Comparing across snapshots would manufacture a deviation, so
            # report the drift and leave the question for a fresh read.
            rows.append(
                _fb_row(
                    fact,
                    check_id="snapshot-consistency",
                    expected="single_snapshot",
                    actual="ledger_changed_between_reads",
                    disposition="unknown",
                    run_id=base_run,
                    attempt_id=identity,
                    version=version,
                )
            )
        else:
            expected, forced = _fb_expected(fact)
            actual = _fb_actual(fact)
            if forced is not None:
                disposition = forced
            else:
                allowed = _ALLOWED_ACTUALS.get(expected)
                disposition = (
                    "unknown"
                    if allowed is None
                    else "expected" if actual in allowed else "deviation"
                )
            rows.append(
                _fb_row(
                    fact,
                    check_id="settled-disposition",
                    expected=expected,
                    actual=actual,
                    disposition=disposition,
                    run_id=base_run,
                    attempt_id=identity,
                    version=version,
                )
            )
            if fact["newer_unresolved_generation"]:
                rows.append(
                    _fb_row(
                        fact,
                        check_id="generation-binding",
                        expected="latest_unresolved_generation",
                        actual="stale_generation",
                        disposition="deviation",
                        run_id=base_run,
                        attempt_id=identity,
                        version=version,
                        issue_key=_STALE_GENERATION,
                    )
                )
            retained = _fb_retained_body(fact, expected)
            if retained is not None:
                # Settled without an accepted answer, yet the paid visible
                # journal still holds a body: a recovery candidate, not a
                # reason to send the question again.
                rows.append(
                    _fb_row(
                        fact,
                        check_id="retained-body",
                        expected="no_retained_body",
                        actual=retained,
                        disposition="unknown",
                        run_id=base_run,
                        attempt_id=identity,
                        version=version,
                    )
                )
            if fact["unrecognized_label"] and expected != UNRECOGNIZED_LABEL:
                # A late receipt dominates the settlement row; the unknown
                # provider label must still be reported on its own.
                rows.append(
                    _fb_row(
                        fact,
                        check_id="provider-label",
                        expected="recognized_label",
                        actual="unrecognized_label",
                        disposition="unknown",
                        run_id=base_run,
                        attempt_id=identity,
                        version=version,
                    )
                )
        delivery = _fb_delivery_word(fact)
        if delivery is not None:
            # The answer may be readable and still never reach the consumer.
            # That is an outbox fact, not a settlement verdict.
            rows.append(
                _fb_row(
                    fact,
                    check_id="delivery-state",
                    expected="delivery_available",
                    actual=delivery,
                    disposition="unknown",
                    run_id=base_run,
                    attempt_id=identity,
                    version=version,
                )
            )
        cost = _fb_cost(fact)
        if cost is not None:
            rows.append(
                _fb_row(
                    fact,
                    check_id="cost-state",
                    expected="cost_unknown",
                    actual=cost,
                    disposition="unknown",
                    run_id=base_run,
                    attempt_id=identity,
                    version=version,
                )
            )
    return rows


def _fb_snapshot_changed(fact):
    """True when the public result and the native reprojection disagree."""
    reprojected = fact.get("reprojected")
    if not isinstance(reprojected, dict):
        return False
    return (
        reprojected.get("work_item_id") != fact["work_item_id"]
        or reprojected.get("generation") != fact["generation"]
        or reprojected.get("status") != fact["projected_status"]
    )


def _fb_retained_body(fact, expected):
    """Name a retained paid body only for a settled-without-answer question."""
    if expected != SETTLED_NO_ANSWER:
        return None
    if fact["visible_output"] == "present":
        return "visible_body_present"
    if fact["visible_output"] == "unreadable":
        return "visible_body_unreadable"
    return None


def _fb_visible_output(view, latest, *, available):
    """Presence of the paid visible journal body; content is never copied."""
    if latest is None:
        return "absent"
    if not available:
        return "not_applicable"
    try:
        row = view.get_research_visible_output(latest["attempt_id"])
    except Exception as error:  # a corrupt or ambiguous projection stays unreadable
        log_caught_failure(
            _logger, error, logging.WARNING, "研究可见输出投影不可读（%s）", type(error).__name__
        )
        return "unreadable"
    return "absent" if row is None else "present"


def _fb_delivery_word(fact):
    """Return an outbox word for a delivery that cannot reach the consumer.

    ``ready``, ``delivered`` and the in-progress ``send_uncertain`` are normal
    outbox states; only a terminal refusal is worth a separate observation.
    """
    state = fact["delivery_state"]
    if state in {"blocked", "conflict", "rejected", "unreadable"}:
        return "delivery_" + state
    return None


def _fb_cost(fact):
    """Return an unknown-cost word, or None when the native cost is settled.

    ``in_flight`` is a normal state, not an unknown outcome: the attempt is
    still running and the caller has no reconciliation to do yet.
    """
    status = fact["budget_status"]
    if status is None or status == "in_flight":
        return None
    if status != "settled":
        return "cost_" + status
    if not fact["cost_source_ref"]:
        # A settled amount without a source reference is not a verified cost.
        return "cost_zero_unverified" if fact["actual_cost_micros"] == 0 else "cost_unverified"
    return None


def read_feedback_attempt(
    view, work_item_id, generation, attempt_id, *, repo: FeedbackLedgerQueries
) -> dict | None:
    """Recheck the original attempt using the same owner read facts as F2."""
    with view.inspection_transaction() as connection:
        item = view.item_in_transaction(connection, work_item_id)
        if item["generation"] != generation:
            return None
        scope_binding = {key: item[key] for key in ("scope", "scope_id")}
        projected = {key: item[key] for key in ("work_item_id", "generation", "status")}
        schema_version = repo.ledger_user_version(connection)
        fact = _fb_fact(
            connection,
            view,
            repo,
            entity_id=item["entity_id"],
            question_id=item["question_id"],
            projected=projected,
            reprojected=projected,
            scope_binding=scope_binding,
            visible_journal=schema_version >= 23,
            attempt_id=attempt_id,
        )
    if fact["attempt_id"] != attempt_id:
        return None
    expected, _ = _fb_expected(fact)
    job_status = {
        "failed": "failed",
        "result_ready": "succeeded",
        "delivered": "succeeded",
        "cancelled": "cancelled",
    }.get(item["status"], "unconfirmed")
    if not fact["attempt_is_latest"]:
        # A newer attempt's work status cannot describe this original attempt.
        job_status = "failed" if fact["settled_reason"] else "unconfirmed"
    proof = {
        "job_status": job_status,
        "cost_state": (
            "known"
            if (
                job_status != "unconfirmed"
                and fact["budget_status"] == "settled"
                and fact["terminal_outcome"]
                in {"completed", "confirmed_failure", "confirmed_not_sent"}
                and fact["actual_cost_micros"] is not None
                and fact["cost_source_ref"]
            )
            else "unknown"
        ),
        "status": None,
    }
    if (
        job_status == "failed"
        and expected == SETTLED_NO_ANSWER
        and fact["receipt_readable"]
        and fact["receipt_sha256"]
    ):
        proof.update(
            status=FAILED_SETTLED,
            receipt_sha256=fact["receipt_sha256"],
            settled_reason=fact["settled_reason"],
        )
    return proof


def _tracking_incomplete():
    warn_feedback_unavailable("feedback tracking incomplete")


def emit_refresh_observation(
    result, request, ledger_path, *, environ=None, repo: FeedbackObservationRepo
):
    """Export one invocation's observations; never raises into the business path."""
    environment = os.environ if environ is None else environ
    out = environment.get(ENV_OUT)
    try:
        open_view = getattr(repo, "open_read_only_work_view", None)
        if not callable(open_view):
            raise ValueError("feedback_read_only_work_view_opener_required")
        view = open_view(ledger_path)
        facts = project_question_receipts(view, result, request, repo=repo)
        rows = observe(
            result,
            facts,
            run_id=environment.get(ENV_RUN_ID),
            attempt_id=environment.get(ENV_ATTEMPT_ID),
        )
        directory = execution_feedback.inbox(environment)
        native = [
            row
            for row in rows
            if row["disposition"] != "expected"
            or row["actual"] in {"failed_settled", "send_uncertain"}
        ]
        if native or out:
            published = rows if out else native
            state = environment.get(ENV_STATE)

            def bind_registry(registry: Path) -> bool:
                """Return False only for storage/validation failures."""
                try:
                    bind_feedback_ledger(registry, Path(ledger_path), published, repo=repo)
                except (OSError, ValueError):
                    return False
                except Exception as error:
                    if repo.is_storage_error(error):
                        return False
                    raise
                return True

            for registry in dict.fromkeys(
                [directory / "bindings.sqlite", *([Path(state)] if state else [])]
            ):
                if bind_registry(registry):
                    continue
                _tracking_incomplete()
                if (
                    registry == directory / "bindings.sqlite"
                    and directory != execution_feedback.DEFAULT_INBOX
                ):
                    if not bind_registry(execution_feedback.DEFAULT_INBOX / "bindings.sqlite"):
                        _tracking_incomplete()
            try:
                for row in native:
                    execution_feedback.publish_native(directory, row)
            except OSError:
                _tracking_incomplete()
        if out:
            separate_feedback_state(Path(out), Path(ledger_path))
            write_observations(out, rows)
        else:
            return native
        return rows
    except Exception:  # diagnostics are optional; the native contract is not
        warn_feedback_unavailable("feedback tracking incomplete")
        return []
