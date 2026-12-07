"""Writer-side SQLite lifecycle owner for the native quick-scan work ledger."""

from __future__ import annotations

import sqlite3
from contextlib import AbstractContextManager, closing, contextmanager
from pathlib import Path
from typing import Iterator

from src.interfaces.quick_scan_work_values import WorkConflictError
from src.storage.sqlite_engine import (
    WriteSQLiteEngine,
    open_owned_read_connection,
    open_owned_read_snapshot,
)
from src.storage.work_ledger_queries import WorkLedgerReadQueries
from src.storage.work_schema_program import initialize_native_work_ledger


class WorkLedgerWriteOwner(WorkLedgerReadQueries):
    """Own writer SQLite connections, initialization, and transaction boundaries."""

    path: Path

    def _configure_ledger(self, path: Path, *, create: bool) -> None:
        self.path = Path(path)
        self.__writer = WriteSQLiteEngine(self.path, create=create)
        super().__init__(self._open_read_connection, self._open_snapshot_connection)

    def _open_read_connection(self) -> sqlite3.Connection:
        return open_owned_read_connection(self.path)

    def _open_snapshot_connection(self) -> sqlite3.Connection:
        return open_owned_read_snapshot(self.path)

    def _open_and_initialize(self, *, create: bool) -> None:
        if create:
            self.path.parent.mkdir(parents=True, exist_ok=True)
        with closing(self._connect()) as connection:
            if not create and connection.execute("PRAGMA user_version").fetchone()[0] == 0:
                raise WorkConflictError("original_work_ledger_not_initialized")
            self._initialize(connection)

    def _connect(self) -> sqlite3.Connection:
        return self.__writer.connect()

    def _open_connect(self) -> sqlite3.Connection:
        return self._connect()

    @classmethod
    def _initialize(cls, connection: sqlite3.Connection) -> None:
        initialize_native_work_ledger(connection, cls._validate_schema)

    @contextmanager
    def _transaction(self) -> Iterator[sqlite3.Connection]:
        with self.__writer.transaction(self._connect) as connection:
            yield connection

    def _open_transaction(self) -> AbstractContextManager[sqlite3.Connection]:
        return self._transaction()

    def _existing_transaction(self) -> AbstractContextManager[sqlite3.Connection]:
        return self.__writer.existing_transaction()

    def connect(self) -> sqlite3.Connection:
        """Open an owner writer connection for an established storage adapter."""
        return self._connect()

    @contextmanager
    def transaction(self) -> Iterator[sqlite3.Connection]:
        """Delegate to the active owner transaction implementation."""
        with self._transaction() as connection:
            yield connection
