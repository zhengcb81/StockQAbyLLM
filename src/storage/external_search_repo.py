"""Storage owner for the paid external search journal.

``src.utils.quick_scan_external_journal`` keeps the retrieval identity,
receipt, dispatch and context-use rules; this module owns every SQL statement
those rules read or write, so the journal holds no literal SQL and no
connection of its own.

The paid invariants stay in the owner's transaction: a dispatch row, a result
row and the charge ledger move together or not at all. Reads inside a caller
transaction use the caller's connection, and path reads use the owner's
query-only snapshot.
"""

from __future__ import annotations

import sqlite3
from collections.abc import Callable, Iterable
from contextlib import AbstractContextManager
from pathlib import Path
from typing import Any, Protocol, cast, runtime_checkable

from src.interfaces.sqlite_reader import SQLiteReadConnection
from src.storage import external_journal_reads
from src.storage.attempt_repo import response_record
from src.storage.prepaid_quota_repo import projection
from src.storage.work_item_repo import find_work_item

RecordDecoder = Callable[[SQLiteReadConnection, sqlite3.Row], dict]


@runtime_checkable
class ExternalSearchPort(Protocol):
    """Row, path and transaction surface consumed by the search journal."""

    def owner_transaction(self, store: Any) -> AbstractContextManager[sqlite3.Connection]: ...

    def work_item_row(
        self, connection: SQLiteReadConnection, work_item_id: str
    ) -> sqlite3.Row | None: ...

    def budget_attempt_row(
        self, connection: SQLiteReadConnection, budget_attempt_id: str
    ) -> sqlite3.Row | None: ...

    def quota_projection(
        self, connection: SQLiteReadConnection, budget_attempt_id: str
    ) -> dict: ...

    def result_row(
        self, connection: SQLiteReadConnection, operation_id: str
    ) -> sqlite3.Row | None: ...

    def dispatch_row(
        self, connection: SQLiteReadConnection, operation_id: str
    ) -> sqlite3.Row | None: ...

    def operation_row(
        self, connection: SQLiteReadConnection, operation_id: str
    ) -> sqlite3.Row | None: ...

    def operation_row_by_cache_key(
        self, connection: SQLiteReadConnection, cache_key: str
    ) -> sqlite3.Row | None: ...

    def iter_operations(self, connection: SQLiteReadConnection) -> Iterable[sqlite3.Row]: ...

    def iter_work_operations(
        self, connection: SQLiteReadConnection, work_item_id: str
    ) -> Iterable[sqlite3.Row]: ...

    def iter_over_bound_operations(
        self,
        connection: SQLiteReadConnection,
        policy_id: str,
        provider: str,
        quota_group: str,
    ) -> Iterable[sqlite3.Row]: ...

    def attempt_row(
        self, connection: SQLiteReadConnection, attempt_id: str
    ) -> sqlite3.Row | None: ...

    def attempt_response_row(
        self, connection: SQLiteReadConnection, attempt_id: str
    ) -> sqlite3.Row | None: ...

    def response_record(self, connection: SQLiteReadConnection, row: sqlite3.Row) -> dict: ...

    def use_intent_row(
        self, connection: SQLiteReadConnection, attempt_id: str
    ) -> sqlite3.Row | None: ...

    def insert_operation(
        self,
        connection: sqlite3.Connection,
        *,
        operation_id: str,
        cache_key: str,
        corpus_key: str,
        work_item_id: str,
        budget_attempt_id: str,
        lease_epoch: int,
        lease_token: str,
        context_json: str,
        context_sha256: str,
        created_at: float,
    ) -> None: ...

    def insert_dispatch(
        self, connection: sqlite3.Connection, operation_id: str, sent_at: float
    ) -> None: ...

    def latest_dispatch_sent_at(
        self, connection: SQLiteReadConnection, provider: str
    ) -> float | None: ...

    def insert_result(
        self,
        connection: sqlite3.Connection,
        *,
        operation_id: str,
        receipt_json: str,
        receipt_sha256: str,
        input_receipt_sha256: str,
        charge_json: str,
        retained_entry_chars: int,
        entries_retention_truncated: int,
        recorded_at: float,
        late: int,
    ) -> None: ...

    def insert_use_intent(
        self,
        connection: sqlite3.Connection,
        *,
        attempt_id: str,
        work_item_id: str,
        use_id: str,
        metadata_json: str,
        metadata_sha256: str,
        created_at: float,
    ) -> None: ...

    def operation_by_id(self, path: Path, operation_id: str, decode: RecordDecoder) -> dict: ...

    def operation_for_request(
        self,
        path: Path,
        *,
        build_context: Callable[[SQLiteReadConnection], dict],
        verify_scope: Callable[[SQLiteReadConnection, dict], None],
        decode: RecordDecoder,
    ) -> dict | None: ...

    def use_by_attempt(self, path: Path, attempt_id: str, decode: RecordDecoder) -> dict | None: ...


class ExternalSearchRepository:
    """Native SQLite owner of the external search journal rows."""

    def owner_transaction(self, store: Any) -> AbstractContextManager[sqlite3.Connection]:
        """Open the owner store's write transaction; the journal never opens one."""
        return cast(AbstractContextManager[sqlite3.Connection], store.transaction())

    def work_item_row(
        self, connection: SQLiteReadConnection, work_item_id: str
    ) -> sqlite3.Row | None:
        return find_work_item(connection, work_item_id)

    def budget_attempt_row(
        self, connection: SQLiteReadConnection, budget_attempt_id: str
    ) -> sqlite3.Row | None:
        row: sqlite3.Row | None = connection.execute(
            "SELECT * FROM quick_scan_budget_attempt WHERE budget_attempt_id=?",
            (budget_attempt_id,),
        ).fetchone()
        return row

    def quota_projection(self, connection: SQLiteReadConnection, budget_attempt_id: str) -> dict:
        return cast(dict, projection(connection, budget_attempt_id))

    def result_row(self, connection: SQLiteReadConnection, operation_id: str) -> sqlite3.Row | None:
        row: sqlite3.Row | None = connection.execute(
            "SELECT * FROM quick_scan_external_result WHERE operation_id=?", (operation_id,)
        ).fetchone()
        return row

    def dispatch_row(
        self, connection: SQLiteReadConnection, operation_id: str
    ) -> sqlite3.Row | None:
        row: sqlite3.Row | None = connection.execute(
            "SELECT * FROM quick_scan_external_dispatch WHERE operation_id=?", (operation_id,)
        ).fetchone()
        return row

    def operation_row(
        self, connection: SQLiteReadConnection, operation_id: str
    ) -> sqlite3.Row | None:
        row: sqlite3.Row | None = connection.execute(
            "SELECT * FROM quick_scan_external_operation WHERE operation_id=?", (operation_id,)
        ).fetchone()
        return row

    def operation_row_by_cache_key(
        self, connection: SQLiteReadConnection, cache_key: str
    ) -> sqlite3.Row | None:
        row: sqlite3.Row | None = connection.execute(
            "SELECT * FROM quick_scan_external_operation WHERE cache_key=?", (cache_key,)
        ).fetchone()
        return row

    def iter_operations(self, connection: SQLiteReadConnection) -> Iterable[sqlite3.Row]:
        return connection.execute("SELECT * FROM quick_scan_external_operation")

    def iter_work_operations(
        self, connection: SQLiteReadConnection, work_item_id: str
    ) -> Iterable[sqlite3.Row]:
        return connection.execute(
            "SELECT * FROM quick_scan_external_operation WHERE work_item_id=?", (work_item_id,)
        )

    def iter_over_bound_operations(
        self,
        connection: SQLiteReadConnection,
        policy_id: str,
        provider: str,
        quota_group: str,
    ) -> Iterable[sqlite3.Row]:
        # Only a receipt that already records an exceeded verified bound is a
        # pricing precedent; everything else is a different question.
        return connection.execute(
            "SELECT o.* FROM quick_scan_external_operation o JOIN quick_scan_budget_attempt b "
            "USING(budget_attempt_id) JOIN quick_scan_external_result r USING(operation_id) "
            "WHERE b.policy_id=? AND b.provider=? AND b.quota_group=? "
            "AND json_extract(r.receipt_json,'$.usage_status')='exceeds_verified_bound'",
            (policy_id, provider, quota_group),
        )

    def attempt_row(self, connection: SQLiteReadConnection, attempt_id: str) -> sqlite3.Row | None:
        row: sqlite3.Row | None = connection.execute(
            "SELECT * FROM attempt WHERE attempt_id=?", (attempt_id,)
        ).fetchone()
        return row

    def attempt_response_row(
        self, connection: SQLiteReadConnection, attempt_id: str
    ) -> sqlite3.Row | None:
        row: sqlite3.Row | None = connection.execute(
            "SELECT * FROM quick_scan_attempt_response WHERE attempt_id=?", (attempt_id,)
        ).fetchone()
        return row

    def response_record(self, connection: SQLiteReadConnection, row: sqlite3.Row) -> dict:
        return response_record(connection, row)

    def use_intent_row(
        self, connection: SQLiteReadConnection, attempt_id: str
    ) -> sqlite3.Row | None:
        row: sqlite3.Row | None = connection.execute(
            "SELECT * FROM quick_scan_external_use_intent WHERE attempt_id=?", (attempt_id,)
        ).fetchone()
        return row

    def insert_operation(
        self,
        connection: sqlite3.Connection,
        *,
        operation_id: str,
        cache_key: str,
        corpus_key: str,
        work_item_id: str,
        budget_attempt_id: str,
        lease_epoch: int,
        lease_token: str,
        context_json: str,
        context_sha256: str,
        created_at: float,
    ) -> None:
        connection.execute(
            "INSERT INTO quick_scan_external_operation "
            "(operation_id,cache_key,corpus_key,work_item_id,budget_attempt_id,"
            "lease_epoch,lease_token,context_json,context_sha256,created_at) "
            "VALUES (?,?,?,?,?,?,?,?,?,?)",
            (
                operation_id,
                cache_key,
                corpus_key,
                work_item_id,
                budget_attempt_id,
                lease_epoch,
                lease_token,
                context_json,
                context_sha256,
                created_at,
            ),
        )

    def insert_dispatch(
        self, connection: sqlite3.Connection, operation_id: str, sent_at: float
    ) -> None:
        connection.execute(
            "INSERT INTO quick_scan_external_dispatch (operation_id,sent_at) VALUES (?,?)",
            (operation_id, sent_at),
        )

    def latest_dispatch_sent_at(
        self, connection: SQLiteReadConnection, provider: str
    ) -> float | None:
        # Account-level spacing is independent of route aliases and keys.
        row = connection.execute(
            "SELECT MAX(d.sent_at) FROM quick_scan_external_dispatch d "
            "JOIN quick_scan_external_operation o USING(operation_id) "
            "WHERE json_extract(o.context_json,'$.route.provider')=?",
            (provider,),
        ).fetchone()
        value: float | None = None if row is None else row[0]
        return value

    def insert_result(
        self,
        connection: sqlite3.Connection,
        *,
        operation_id: str,
        receipt_json: str,
        receipt_sha256: str,
        input_receipt_sha256: str,
        charge_json: str,
        retained_entry_chars: int,
        entries_retention_truncated: int,
        recorded_at: float,
        late: int,
    ) -> None:
        connection.execute(
            "INSERT INTO quick_scan_external_result "
            "(operation_id,receipt_json,receipt_sha256,input_receipt_sha256,charge_json,"
            "retained_entry_chars,entries_retention_truncated,recorded_at,late) "
            "VALUES (?,?,?,?,?,?,?,?,?)",
            (
                operation_id,
                receipt_json,
                receipt_sha256,
                input_receipt_sha256,
                charge_json,
                retained_entry_chars,
                entries_retention_truncated,
                recorded_at,
                late,
            ),
        )

    def insert_use_intent(
        self,
        connection: sqlite3.Connection,
        *,
        attempt_id: str,
        work_item_id: str,
        use_id: str,
        metadata_json: str,
        metadata_sha256: str,
        created_at: float,
    ) -> None:
        connection.execute(
            "INSERT INTO quick_scan_external_use_intent "
            "(attempt_id,work_item_id,use_id,metadata_json,metadata_sha256,created_at) "
            "VALUES (?,?,?,?,?,?)",
            (attempt_id, work_item_id, use_id, metadata_json, metadata_sha256, created_at),
        )

    def operation_by_id(self, path: Path, operation_id: str, decode: RecordDecoder) -> dict:
        return external_journal_reads.operation_by_id(path, operation_id, decode)

    def operation_for_request(
        self,
        path: Path,
        *,
        build_context: Callable[[SQLiteReadConnection], dict],
        verify_scope: Callable[[SQLiteReadConnection, dict], None],
        decode: RecordDecoder,
    ) -> dict | None:
        return external_journal_reads.operation_for_request(
            path, build_context=build_context, verify_scope=verify_scope, decode=decode
        )

    def use_by_attempt(self, path: Path, attempt_id: str, decode: RecordDecoder) -> dict | None:
        return external_journal_reads.use_by_attempt(path, attempt_id, decode)


_REPOSITORY = ExternalSearchRepository()


def external_search_repository() -> ExternalSearchRepository:
    """Return the process-wide external search journal repository."""
    return _REPOSITORY


__all__ = [
    "ExternalSearchPort",
    "ExternalSearchRepository",
    "external_search_repository",
]
