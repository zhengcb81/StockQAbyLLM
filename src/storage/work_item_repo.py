"""Own logical work item lifecycle and lease decisions in the durable ledger."""

from __future__ import annotations

import re
import sqlite3
import uuid
from contextlib import closing
from pathlib import Path
from typing import Callable, ContextManager, Optional, Protocol, Sequence

from src.config.settings import MAX_WORK_LEASE_SECONDS, SQLITE_WRITE_TIMEOUT_SECONDS
from src.interfaces.quick_scan_work_values import (
    BINDING_ID,
    ENTITY_ID,
    Lease,
    LeaseFencedError,
    WorkConflictError,
    canonical_bindings,
    validate_positive_number,
    validate_safe_identifier,
    validate_sha256,
)
from src.interfaces.sqlite_reader import SQLiteReadConnection


def find_work_item(connection: SQLiteReadConnection, work_item_id: str) -> sqlite3.Row | None:
    row: sqlite3.Row | None = connection.execute(
        "SELECT * FROM work_item WHERE work_item_id=?", (work_item_id,)
    ).fetchone()
    return row


def read_work_item(connection: SQLiteReadConnection, work_item_id: str) -> sqlite3.Row:
    row = find_work_item(connection, work_item_id)
    if row is None:
        raise KeyError("unknown work item")
    return row


def append_work_event(
    connection: sqlite3.Connection,
    work_item_id: str,
    kind: str,
    epoch: int,
    now: float,
    *,
    attempt_id: Optional[str] = None,
    old: Optional[str] = None,
    new: Optional[str] = None,
) -> None:
    connection.execute(
        "INSERT INTO work_event "
        "(work_item_id,attempt_id,event_type,from_status,to_status,lease_epoch,occurred_at) "
        "VALUES (?,?,?,?,?,?,?)",
        (work_item_id, attempt_id, kind, old, new, epoch, now),
    )


def mark_work_delivered(connection: sqlite3.Connection, work_item_id: str, now: float) -> None:
    """Retire the work as part of its durable delivery ACK transaction."""
    item = read_work_item(connection, work_item_id)
    if item["status"] != "result_ready":
        raise WorkConflictError("ACK work item is not result-ready")
    changed = connection.execute(
        "UPDATE work_item SET status='delivered',updated_at=? "
        "WHERE work_item_id=? AND status='result_ready'",
        (now, work_item_id),
    ).rowcount
    if changed != 1:
        raise WorkConflictError("ACK work item changed before delivery commit")
    append_work_event(
        connection,
        work_item_id,
        "result_delivered",
        item["lease_epoch"],
        now,
        old="result_ready",
        new="delivered",
    )


def assert_work_lease(row: sqlite3.Row | dict, lease: Lease, now: float) -> None:
    if (
        row["status"] != "leased"
        or row["lease_token"] != lease.lease_token
        or row["lease_epoch"] != lease.lease_epoch
        or row["lease_expires_at"] is None
        or now >= row["lease_expires_at"]
    ):
        raise LeaseFencedError("quick-scan work lease is stale")


def claim_pending(
    connection: sqlite3.Connection, work_item_id: str, seconds: float, now: float
) -> Optional[Lease]:
    """Claim work in the caller's original transaction, including its event."""
    if not connection.in_transaction:
        raise RuntimeError("work claim requires the owner transaction")
    row = read_work_item(connection, work_item_id)
    if row["status"] != "pending":
        return None
    token = uuid.uuid4().hex
    epoch = row["lease_epoch"] + 1
    changed = connection.execute(
        "UPDATE work_item SET status='leased', lease_token=?, lease_epoch=?, "
        "lease_expires_at=?, updated_at=? WHERE work_item_id=? AND status='pending' "
        "AND lease_epoch=?",
        (token, epoch, now + seconds, now, work_item_id, row["lease_epoch"]),
    ).rowcount
    if changed != 1:
        raise LeaseFencedError("quick-scan work claim lost race")
    append_work_event(
        connection,
        work_item_id,
        "claimed",
        epoch,
        now,
        old="pending",
        new="leased",
    )
    return Lease(token, epoch)


def unsent_release_blocked(
    connection: SQLiteReadConnection,
    item: sqlite3.Row | dict,
    *,
    pure_history: bool = False,
) -> bool:
    work_item_id = item["work_item_id"]
    unsafe = connection.execute(
        "SELECT 1 FROM attempt a "
        "LEFT JOIN quick_scan_attempt_response r ON r.attempt_id=a.attempt_id "
        "WHERE a.work_item_id=? AND ("
        "a.phase IN ('send_intent','response_available','uncertain') "
        "OR ((a.lease_epoch=? OR ?) AND a.phase NOT IN ('prepared','abandoned_unsent')) "
        "OR r.attempt_id IS NOT NULL) LIMIT 1",
        (work_item_id, item["lease_epoch"], int(pure_history)),
    ).fetchone()
    checkpoint = connection.execute(
        "SELECT 1 FROM answer_checkpoint WHERE work_item_id=?", (work_item_id,)
    ).fetchone()
    unsettled = connection.execute(
        "SELECT 1 FROM quick_scan_budget_attempt b WHERE "
        "(b.status!='settled' OR b.in_flight!=0) AND ("
        "b.work_attempt_id IN (SELECT attempt_id FROM attempt WHERE work_item_id=?) "
        "OR b.budget_attempt_id IN (SELECT s.budget_attempt_id "
        "FROM quick_scan_question_pack_send s JOIN quick_scan_question_pack_member m "
        "ON m.pack_id=s.pack_id WHERE m.work_item_id=?)) LIMIT 1",
        (work_item_id, work_item_id),
    ).fetchone()
    return bool(
        unsafe is not None
        or checkpoint is not None
        or unsettled is not None
        or item["uncertain_attempt_id"] is not None
    )


def is_work_released_unsent(
    path: Path,
    work_item_id: str,
    *,
    is_blocked: Callable[..., bool] = unsent_release_blocked,
) -> bool:
    """Observe original never-sent pending work in one read-only snapshot."""
    validate_safe_identifier(work_item_id, "work_item_id")
    if not path.is_file():
        return False
    with closing(
        sqlite3.connect(
            path.resolve().as_uri() + "?mode=ro",
            uri=True,
            timeout=SQLITE_WRITE_TIMEOUT_SECONDS,
            isolation_level=None,
        )
    ) as connection:
        connection.row_factory = sqlite3.Row
        connection.execute("PRAGMA query_only=ON")
        connection.execute("BEGIN")
        try:
            item = connection.execute(
                "SELECT * FROM work_item WHERE work_item_id=?", (work_item_id,)
            ).fetchone()
            if (
                item is None
                or item["status"] != "pending"
                or item["lease_token"] is not None
                or item["lease_expires_at"] is not None
            ):
                return False
            released = connection.execute(
                "SELECT 1 FROM work_event WHERE work_item_id=? AND lease_epoch=? "
                "AND event_type IN ('lease_released_unsent','lease_expired_unsent') "
                "AND from_status='leased' AND to_status='pending' LIMIT 1",
                (work_item_id, item["lease_epoch"]),
            ).fetchone()
            fresh = (
                item["lease_epoch"] == 0
                and connection.execute(
                    "SELECT 1 FROM attempt WHERE work_item_id=? LIMIT 1", (work_item_id,)
                ).fetchone()
                is None
            )
            if (released is None and not fresh) or is_blocked(connection, item, pure_history=True):
                return False
            native_intent = connection.execute(
                "SELECT 1 FROM quick_scan_research_intent i, json_each(i.work_item_ids_json) m "
                "WHERE m.value=? LIMIT 1",
                (work_item_id,),
            ).fetchone()
            return native_intent is None
        finally:
            connection.execute("ROLLBACK")


_SECURITY_ID = re.compile(r"^SEC_[A-Za-z0-9_.-]+$")
_SEGMENT_ID = re.compile(r"^SEG_[A-Za-z0-9_-]+$")


class RefreshBindingWriter(Protocol):
    def __call__(
        self,
        connection: sqlite3.Connection,
        item: dict,
        binding: dict,
        *,
        new_item: bool,
        now: float,
    ) -> None: ...


class WorkItemRepository:
    """Own authoritative lifecycle changes under the ledger's transaction engine."""

    def __init__(
        self,
        transaction: Callable[[], ContextManager[sqlite3.Connection]],
        now: Callable[[], float],
        bind_refresh: RefreshBindingWriter,
    ) -> None:
        self.__transaction = transaction
        self.__now = now
        self.__bind_refresh = bind_refresh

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
        """Atomically attach a run to the one immutable logical work item."""
        if not ENTITY_ID.fullmatch(validate_safe_identifier(entity_id, "entity_id")):
            raise ValueError("invalid entity_id")
        validate_safe_identifier(question_id, "question_id")
        validate_safe_identifier(scope_id, "scope_id")
        if type(generation) is not int or generation < 1:
            raise ValueError("invalid generation")
        if type(identity_revision) is not int or identity_revision < 1:
            raise ValueError("invalid identity_revision")
        if type(source_binding_version) is not int or source_binding_version < 1:
            raise ValueError("invalid source_binding_version")
        if not isinstance(identity_state, str) or identity_state not in {
            "provisional",
            "verified",
        }:
            raise ValueError("invalid identity_state")
        if scope == "entity":
            if scope_id != entity_id:
                raise ValueError("entity scope_id must equal entity_id")
        elif scope == "security":
            if not _SECURITY_ID.fullmatch(scope_id):
                raise ValueError("invalid security scope_id")
        elif scope == "segment":
            if not _SEGMENT_ID.fullmatch(scope_id):
                raise ValueError("invalid segment scope_id")
        else:
            raise ValueError("invalid scope")
        if not BINDING_ID.fullmatch(
            validate_safe_identifier(source_binding_ref, "source_binding_ref")
        ):
            raise ValueError("invalid source_binding_ref")
        source_binding_refs_json = canonical_bindings(source_binding_ref, source_binding_refs)
        if identity_state == "provisional" and len(source_binding_refs) != 1:
            raise ValueError("provisional identity requires one source binding")
        validate_sha256(identity_snapshot_sha256, "identity_snapshot_sha256")
        validate_sha256(question_fingerprint, "question_fingerprint")
        validate_sha256(routing_fingerprint, "routing_fingerprint")
        validate_safe_identifier(run_id, "run_id")
        validate_safe_identifier(scan_id, "scan_id")
        with self.__transaction() as connection:
            now = self.__now()
            row = connection.execute(
                "SELECT * FROM work_item WHERE entity_id=? AND question_id=? "
                "AND generation=? AND scope=? AND scope_id=? AND identity_revision=? "
                "AND source_binding_version=? AND identity_state=? AND source_binding_refs_json=?",
                (
                    entity_id,
                    question_id,
                    generation,
                    scope,
                    scope_id,
                    identity_revision,
                    source_binding_version,
                    identity_state,
                    source_binding_refs_json,
                ),
            ).fetchone()
            if row is None:
                work_item_id = "WORK_" + uuid.uuid4().hex
                connection.execute(
                    "INSERT INTO work_item (work_item_id,entity_id,question_id,generation,scope,scope_id,"
                    "identity_revision,source_binding_version,identity_state,source_binding_ref,"
                    "source_binding_refs_json,identity_snapshot_sha256,"
                    "question_fingerprint,routing_fingerprint,status,lease_epoch,created_at,updated_at) "
                    "VALUES (?,?,?,?,?,?,?,?,?,?,?,?,?,?,'pending',0,?,?)",
                    (
                        work_item_id,
                        entity_id,
                        question_id,
                        generation,
                        scope,
                        scope_id,
                        identity_revision,
                        source_binding_version,
                        identity_state,
                        source_binding_ref,
                        source_binding_refs_json,
                        identity_snapshot_sha256,
                        question_fingerprint,
                        routing_fingerprint,
                        now,
                        now,
                    ),
                )
                append_work_event(connection, work_item_id, "created", 0, now, new="pending")
            else:
                work_item_id = row["work_item_id"]
                frozen = {
                    "identity_snapshot_sha256": identity_snapshot_sha256,
                    "question_fingerprint": question_fingerprint,
                    "routing_fingerprint": routing_fingerprint,
                }
                if any(row[name] != proposed for name, proposed in frozen.items()):
                    raise WorkConflictError("logical work key conflicts with frozen inputs")
            if owner_refresh_binding is not None:
                self.__bind_refresh(
                    connection,
                    dict(read_work_item(connection, work_item_id)),
                    owner_refresh_binding,
                    new_item=row is None,
                    now=self.__now(),
                )
            added = connection.execute(
                "INSERT OR IGNORE INTO work_run_ref (work_item_id,run_id,scan_id,attached_at) "
                "VALUES (?,?,?,?)",
                (work_item_id, run_id, scan_id, now),
            ).rowcount
            if added:
                epoch = 0 if row is None else row["lease_epoch"]
                append_work_event(connection, work_item_id, "attached_run", epoch, now)
            return dict(read_work_item(connection, work_item_id))

    def claim(self, work_item_id: str, *, lease_seconds: float) -> Optional[Lease]:
        """Claim only pending work; expired leases require explicit recovery first."""
        validate_safe_identifier(work_item_id, "work_item_id")
        seconds = validate_positive_number(
            lease_seconds, "lease_seconds", maximum=MAX_WORK_LEASE_SECONDS
        )
        with self.__transaction() as connection:
            now = self.__now()
            return claim_pending(connection, work_item_id, seconds, now)

    def recover_expired(self, work_item_id: str) -> str:
        """Release provably unsent work; a send intent is always uncertain."""
        with self.__transaction() as connection:
            now = self.__now()
            item = read_work_item(connection, work_item_id)
            if item["status"] != "leased" or now < item["lease_expires_at"]:
                return str(item["status"])
            unresolved = connection.execute(
                "SELECT attempt_id FROM attempt WHERE work_item_id=? AND lease_epoch=? "
                "AND phase IN ('send_intent','response_available','uncertain') "
                "ORDER BY ordinal DESC LIMIT 1",
                (work_item_id, item["lease_epoch"]),
            ).fetchone()
            target = "uncertain" if unresolved is not None else "pending"
            attempt_id = unresolved["attempt_id"] if unresolved is not None else None
            if target == "pending":
                abandoned = connection.execute(
                    "SELECT attempt_id FROM attempt WHERE work_item_id=? AND lease_epoch=? "
                    "AND phase='prepared' ORDER BY ordinal",
                    (work_item_id, item["lease_epoch"]),
                ).fetchall()
                for prepared in abandoned:
                    connection.execute(
                        "UPDATE attempt SET phase='abandoned_unsent',completed_at=? "
                        "WHERE attempt_id=? AND phase='prepared'",
                        (now, prepared["attempt_id"]),
                    )
                    append_work_event(
                        connection,
                        work_item_id,
                        "attempt_abandoned_unsent",
                        item["lease_epoch"],
                        now,
                        attempt_id=prepared["attempt_id"],
                    )
            connection.execute(
                "UPDATE work_item SET status=?,lease_token=NULL,lease_expires_at=NULL,"
                "uncertain_attempt_id=?,updated_at=? WHERE work_item_id=? AND status='leased' "
                "AND lease_epoch=?",
                (target, attempt_id, now, work_item_id, item["lease_epoch"]),
            )
            append_work_event(
                connection,
                work_item_id,
                ("lease_expired_uncertain" if unresolved is not None else "lease_expired_unsent"),
                item["lease_epoch"],
                now,
                attempt_id=attempt_id,
                old="leased",
                new=target,
            )
            return target

    def release_unsent(
        self,
        work_item_id: str,
        lease: Lease,
        *,
        is_blocked: Callable[..., bool] = unsent_release_blocked,
    ) -> str:
        """Relinquish an exact live lease only when no request can be in flight."""
        validate_safe_identifier(work_item_id, "work_item_id")
        with self.__transaction() as connection:
            now = self.__now()
            item = read_work_item(connection, work_item_id)
            assert_work_lease(item, lease, now)
            if is_blocked(connection, item):
                raise WorkConflictError("unsent release requires no sent or received request")
            prepared = connection.execute(
                "SELECT attempt_id FROM attempt WHERE work_item_id=? AND lease_epoch=? "
                "AND phase='prepared' ORDER BY ordinal",
                (work_item_id, lease.lease_epoch),
            ).fetchall()
            for attempt in prepared:
                connection.execute(
                    "UPDATE attempt SET phase='abandoned_unsent',completed_at=? "
                    "WHERE attempt_id=? AND phase='prepared'",
                    (now, attempt["attempt_id"]),
                )
                append_work_event(
                    connection,
                    work_item_id,
                    "attempt_abandoned_unsent",
                    lease.lease_epoch,
                    now,
                    attempt_id=attempt["attempt_id"],
                )
            changed = connection.execute(
                "UPDATE work_item SET status='pending',lease_token=NULL,lease_expires_at=NULL,"
                "uncertain_attempt_id=NULL,updated_at=? WHERE work_item_id=? AND status='leased' "
                "AND lease_epoch=? AND lease_token=?",
                (now, work_item_id, lease.lease_epoch, lease.lease_token),
            ).rowcount
            if changed != 1:
                raise LeaseFencedError("unsent release lost original lease")
            append_work_event(
                connection,
                work_item_id,
                "lease_released_unsent",
                lease.lease_epoch,
                now,
                old="leased",
                new="pending",
            )
            return "pending"

    def cancel_pending(self, work_item_id: str) -> str:
        """Cancel work that has not started; active requests remain leased and finish."""
        validate_safe_identifier(work_item_id, "work_item_id")
        with self.__transaction() as connection:
            now = self.__now()
            item = read_work_item(connection, work_item_id)
            if item["status"] == "cancelled":
                return "cancelled"
            if item["status"] != "pending":
                raise WorkConflictError("only pending work can be cancelled")
            changed = connection.execute(
                "UPDATE work_item SET status='cancelled',updated_at=? "
                "WHERE work_item_id=? AND status='pending'",
                (now, work_item_id),
            ).rowcount
            if changed != 1:
                raise WorkConflictError("pending cancellation lost race")
            append_work_event(
                connection,
                work_item_id,
                "cancelled",
                item["lease_epoch"],
                now,
                old="pending",
                new="cancelled",
            )
            return "cancelled"
