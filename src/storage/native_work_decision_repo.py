"""Persist native logical decisions without holding SQLite through owner I/O."""

import math
import sqlite3
from contextlib import AbstractContextManager, closing
from dataclasses import dataclass
from functools import partial
from pathlib import Path
from typing import Callable

from src.interfaces.owner_work_decision_values import (
    format_decision_time,
    validate_decision_identifier,
)
from src.interfaces.quick_scan_work_values import (
    Lease,
    LeaseFencedError,
    WorkConflictError,
)
from src.interfaces.sqlite_reader import SQLiteReadConnection
from src.storage.owner_decision_history_repo import (
    read_existing_owner_resolution,
    read_owner_retry_projection,
)
from src.storage.sqlite_engine import open_owned_read_snapshot
from src.storage.work_checkpoint_query import read_answer_checkpoint
from src.storage.work_decision_request_repo import (
    derive_retry_request,
    read_resolution_request,
    terminal_received_failure,
)
from src.storage.work_item_repo import append_work_event
from src.utils.quick_scan_result_outbox import canonical_bytes, canonical_sha256


@dataclass(frozen=True)
class _PreparedDecision:
    request: dict
    item: sqlite3.Row
    existing: dict | None


AuthorizeDecision = Callable[[dict, float], dict]
ReadDecision = Callable[[SQLiteReadConnection, float], _PreparedDecision]
CommitDecision = Callable[[sqlite3.Connection, _PreparedDecision, dict, float], dict]


def _persist(connection, request, grant, now, *, next_retry_at=None):
    document = dict(
        protocol=(
            "stockqa.owner_work_decision/1.2.0"
            if request.get("purpose") == "retry_unusable_checkpoint"
            else (
                "stockqa.owner_work_decision/1.1.0"
                if "comparison_target" in grant
                else "stockqa.owner_work_decision/1.0.0"
            )
        ),
        request=request,
        grant=grant,
        decided_at=format_decision_time(now),
        next_retry_at=next_retry_at,
    )
    document["decision_id"] = "owd1_" + canonical_sha256(document)
    encoded = canonical_bytes(document).decode()
    connection.execute(
        "INSERT INTO quick_scan_owner_work_decision "
        "(decision_id,work_item_id,attempt_id,kind,idempotency_key,document_json,document_sha256,decided_at) "
        "VALUES (?,?,?,?,?,?,?,?)",
        (
            document["decision_id"],
            request["work_item_id"],
            request["attempt_id"],
            request["kind"],
            request["idempotency_key"],
            encoded,
            canonical_sha256(document),
            now,
        ),
    )
    return document


class NativeWorkDecisionRepository:
    """Prepare a fixed request, verify the current owner, then commit against the current state."""

    def __init__(
        self,
        path: Path,
        transaction: Callable[[], AbstractContextManager[sqlite3.Connection]],
        clock: Callable[[], float],
    ) -> None:
        self.__path = path
        self.__transaction = transaction
        self.__clock = clock

    def __apply(
        self, read: ReadDecision, authorize: AuthorizeDecision, commit: CommitDecision
    ) -> dict:
        with closing(open_owned_read_snapshot(self.__path)) as connection:
            checked_at = self.__clock()
            quote = read(connection, checked_at)
        grant = authorize(quote.request, checked_at)
        with self.__transaction() as connection:
            commit_at = self.__clock()
            if not math.isfinite(commit_at) or commit_at < checked_at:
                raise ValueError("owner_work_commit_clock_invalid")
            current = read(connection, commit_at)
            if current.request != quote.request:
                raise LeaseFencedError("owner_work_commit_fence_changed")
            if current.existing is not None:
                return current.existing
            return commit(connection, current, grant, commit_at)

    def resolve(
        self,
        work_item_id: str,
        *,
        attempt_id: str,
        expected_lease: Lease,
        receipt_sha256: str,
        request_payload_sha256: str,
        reason: str,
        authorize: AuthorizeDecision,
        idempotency_key: str,
        diagnostic: dict | None = None,
    ) -> dict:
        def check(connection: SQLiteReadConnection, now: float) -> _PreparedDecision:
            request, item = read_resolution_request(
                connection,
                work_item_id,
                attempt_id=attempt_id,
                expected_lease=expected_lease,
                receipt_sha256=receipt_sha256,
                request_payload_sha256=request_payload_sha256,
                reason=reason,
                idempotency_key=idempotency_key,
                diagnostic=diagnostic,
                now=now,
            )
            existing = read_existing_owner_resolution(
                connection, work_item_id, idempotency_key, request
            )
            return _PreparedDecision(request, item, existing)

        def write(connection, decision, grant, now):
            item = decision.item
            terminal = terminal_received_failure(
                connection,
                item,
                connection.execute(
                    "SELECT * FROM attempt WHERE attempt_id=? AND work_item_id=?",
                    (attempt_id, work_item_id),
                ).fetchone(),
                reason,
            )
            if item["status"] not in {"leased", "uncertain"} and not terminal:
                raise WorkConflictError("owner_work_resolution_state_invalid")
            result = _persist(connection, decision.request, grant, now)
            if not terminal:
                updated = connection.execute(
                    "UPDATE work_item SET status='failed',lease_token=NULL,lease_expires_at=NULL,"
                    "uncertain_attempt_id=NULL,updated_at=? WHERE work_item_id=? AND status=? AND lease_epoch=?",
                    (now, work_item_id, item["status"], expected_lease.lease_epoch),
                ).rowcount
                if updated != 1:
                    raise LeaseFencedError("owner_work_commit_fence_changed")
            append_work_event(
                connection,
                work_item_id,
                "known_response_resolved",
                expected_lease.lease_epoch,
                now,
                attempt_id=attempt_id,
                old=item["status"],
                new="failed",
            )
            return result

        return self.__apply(check, authorize, write)

    def retry(
        self,
        work_item_id: str,
        *,
        purpose: str,
        retry_after_seconds: float,
        authorize: AuthorizeDecision,
        idempotency_key: str,
        comparison_controls: dict | None = None,
    ) -> dict:
        def check(connection: SQLiteReadConnection, now: float) -> _PreparedDecision:
            request, item, existing = derive_retry_request(
                connection,
                partial(read_answer_checkpoint, connection),
                work_item_id,
                purpose=purpose,
                retry_after_seconds=retry_after_seconds,
                idempotency_key=idempotency_key,
                comparison_controls=comparison_controls,
                now=now,
            )
            return _PreparedDecision(request, item, existing)

        def write(connection, decision, grant, now):
            return _persist(
                connection,
                decision.request,
                grant,
                now,
                next_retry_at=format_decision_time(now + retry_after_seconds),
            )

        return self.__apply(check, authorize, write)

    def get(self, work_item_id: str, *, decision_id: str | None = None) -> dict | None:
        validate_decision_identifier(work_item_id, "work_id")
        if decision_id is not None:
            validate_decision_identifier(decision_id, "decision_id")
        with closing(open_owned_read_snapshot(self.__path)) as connection:
            return read_owner_retry_projection(connection, work_item_id, decision_id=decision_id)
