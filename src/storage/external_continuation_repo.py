"""Storage owner for research-only external continuation admission.

``src.utils.quick_scan_external_continuation`` keeps the continuation policy:
which already sealed, never dispatched difference may be sent once, and why a
relabelled slot is still the same physical query. This module owns every SQL
statement that policy reads or writes.

Admission is research only. The repository neither authenticates an owner nor
grants production dispatch rights; the native budget/route guards remain
authoritative.

Reads hand back the owner cursor or rows. ``sealed_rows`` therefore streams its
rows instead of materializing them, which stays safe because the caller drains
it inside the owning transaction.
"""

from __future__ import annotations

import sqlite3
from collections.abc import Iterable
from contextlib import AbstractContextManager
from typing import Any, Protocol, cast, runtime_checkable

from src.interfaces.sqlite_reader import SQLiteReadConnection


@runtime_checkable
class ExternalContinuationPort(Protocol):
    """Row and transaction surface consumed by the continuation policy."""

    def owner_transaction(self, store: Any) -> AbstractContextManager[sqlite3.Connection]: ...

    def admission_row(
        self, connection: SQLiteReadConnection, policy_id: str, task_id: str
    ) -> sqlite3.Row | None: ...

    def registration_sha(
        self, connection: SQLiteReadConnection, policy_id: str, task_id: str
    ) -> sqlite3.Row | None: ...

    def registered_task_row(
        self, connection: SQLiteReadConnection, policy_id: str, task_id: str
    ) -> sqlite3.Row | None: ...

    def policy_snapshot_sha(
        self, connection: SQLiteReadConnection, policy_id: str
    ) -> sqlite3.Row | None: ...

    def sealed_rows(
        self, connection: SQLiteReadConnection, policy_id: str, task_id: str, task_sha256: str
    ) -> Iterable[sqlite3.Row]: ...

    def operation_id_for_attempt(
        self, connection: SQLiteReadConnection, budget_attempt_id: str
    ) -> sqlite3.Row | None: ...

    def iter_unsettled_attempts(
        self, connection: SQLiteReadConnection, policy_id: str
    ) -> Iterable[sqlite3.Row]: ...

    def iter_known_operations(
        self, connection: SQLiteReadConnection, policy_id: str
    ) -> Iterable[sqlite3.Row]: ...

    def budget_status_row(
        self, connection: SQLiteReadConnection, budget_attempt_id: str
    ) -> sqlite3.Row | None: ...

    def iter_operation_contexts(
        self, connection: SQLiteReadConnection
    ) -> Iterable[sqlite3.Row]: ...

    def iter_admissions(self, connection: SQLiteReadConnection) -> Iterable[sqlite3.Row]: ...

    def insert_admission(
        self,
        connection: sqlite3.Connection,
        *,
        policy_id: str,
        task_id: str,
        task_sha256: str,
        registration_json: str,
        registration_sha256: str,
        created_at: float,
    ) -> None: ...


class ExternalContinuationRepository:
    """Native SQLite owner of the continuation admission rows."""

    def owner_transaction(self, store: Any) -> AbstractContextManager[sqlite3.Connection]:
        """Open the owner store's write transaction; the policy never opens one."""
        return cast(AbstractContextManager[sqlite3.Connection], store.transaction())

    def admission_row(
        self, connection: SQLiteReadConnection, policy_id: str, task_id: str
    ) -> sqlite3.Row | None:
        row: sqlite3.Row | None = connection.execute(
            "SELECT * FROM quick_scan_external_research_admission "
            "WHERE policy_id=? AND task_id=?",
            (policy_id, task_id),
        ).fetchone()
        return row

    def registration_sha(
        self, connection: SQLiteReadConnection, policy_id: str, task_id: str
    ) -> sqlite3.Row | None:
        row: sqlite3.Row | None = connection.execute(
            "SELECT registration_sha256 FROM quick_scan_external_research_admission "
            "WHERE policy_id=? AND task_id=?",
            (policy_id, task_id),
        ).fetchone()
        return row

    def registered_task_row(
        self, connection: SQLiteReadConnection, policy_id: str, task_id: str
    ) -> sqlite3.Row | None:
        row: sqlite3.Row | None = connection.execute(
            "SELECT task_sha256 FROM quick_scan_research_task WHERE policy_id=? AND task_id=?",
            (policy_id, task_id),
        ).fetchone()
        return row

    def policy_snapshot_sha(
        self, connection: SQLiteReadConnection, policy_id: str
    ) -> sqlite3.Row | None:
        row: sqlite3.Row | None = connection.execute(
            "SELECT policy_snapshot_sha256 FROM quick_scan_budget_policy WHERE policy_id=?",
            (policy_id,),
        ).fetchone()
        return row

    def sealed_rows(
        self, connection: SQLiteReadConnection, policy_id: str, task_id: str, task_sha256: str
    ) -> Iterable[sqlite3.Row]:
        # The seal must belong to this exact source task identity, not merely
        # to a policy that once contained it.
        return connection.execute(
            "SELECT b.*,s.audit_json FROM quick_scan_uncertain_seal s "
            "JOIN quick_scan_budget_attempt b USING(budget_attempt_id) "
            "JOIN quick_scan_research_task t ON t.policy_id=s.policy_id AND t.task_id=s.task_id "
            "WHERE s.policy_id=? AND s.task_id=? AND t.task_sha256=?",
            (policy_id, task_id, task_sha256),
        )

    def operation_id_for_attempt(
        self, connection: SQLiteReadConnection, budget_attempt_id: str
    ) -> sqlite3.Row | None:
        row: sqlite3.Row | None = connection.execute(
            "SELECT o.operation_id FROM quick_scan_external_operation o "
            "JOIN quick_scan_external_dispatch d USING(operation_id) WHERE o.budget_attempt_id=?",
            (budget_attempt_id,),
        ).fetchone()
        return row

    def iter_unsettled_attempts(
        self, connection: SQLiteReadConnection, policy_id: str
    ) -> Iterable[sqlite3.Row]:
        return connection.execute(
            "SELECT budget_attempt_id FROM quick_scan_budget_attempt "
            "WHERE policy_id=? AND status!='settled'",
            (policy_id,),
        )

    def iter_known_operations(
        self, connection: SQLiteReadConnection, policy_id: str
    ) -> Iterable[sqlite3.Row]:
        return connection.execute(
            "SELECT o.context_json,o.budget_attempt_id,d.sent_at FROM quick_scan_external_operation o "
            "LEFT JOIN quick_scan_external_dispatch d USING(operation_id) "
            "JOIN quick_scan_budget_attempt b USING(budget_attempt_id) WHERE b.policy_id=?",
            (policy_id,),
        )

    def budget_status_row(
        self, connection: SQLiteReadConnection, budget_attempt_id: str
    ) -> sqlite3.Row | None:
        row: sqlite3.Row | None = connection.execute(
            "SELECT status FROM quick_scan_budget_attempt WHERE budget_attempt_id=?",
            (budget_attempt_id,),
        ).fetchone()
        return row

    def iter_operation_contexts(self, connection: SQLiteReadConnection) -> Iterable[sqlite3.Row]:
        return connection.execute(
            "SELECT operation_id,context_json FROM quick_scan_external_operation"
        )

    def iter_admissions(self, connection: SQLiteReadConnection) -> Iterable[sqlite3.Row]:
        return connection.execute(
            "SELECT policy_id,task_id,task_sha256 FROM quick_scan_external_research_admission"
        )

    def insert_admission(
        self,
        connection: sqlite3.Connection,
        *,
        policy_id: str,
        task_id: str,
        task_sha256: str,
        registration_json: str,
        registration_sha256: str,
        created_at: float,
    ) -> None:
        connection.execute(
            "INSERT OR IGNORE INTO quick_scan_external_research_admission " "VALUES (?,?,?,?,?,?)",
            (policy_id, task_id, task_sha256, registration_json, registration_sha256, created_at),
        )


_REPOSITORY = ExternalContinuationRepository()


def external_continuation_repository() -> ExternalContinuationRepository:
    """Return the process-wide external continuation repository."""
    return _REPOSITORY


__all__ = [
    "ExternalContinuationPort",
    "ExternalContinuationRepository",
    "external_continuation_repository",
]
