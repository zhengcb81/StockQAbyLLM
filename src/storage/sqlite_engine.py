"""Native SQLite connectivity and transaction lifetimes for the work ledger."""

from __future__ import annotations

import sqlite3
import stat
import threading
import uuid
from contextlib import AbstractContextManager, closing, contextmanager
from pathlib import Path
from typing import Callable, Iterator

from src.config.settings import (
    SQLITE_BUSY_TIMEOUT_MS,
    SQLITE_READ_TIMEOUT_SECONDS,
    SQLITE_WRITE_TIMEOUT_SECONDS,
)
from src.interfaces.sqlite_reader import SQLiteReadConnection


def open_owned_read_connection(path: Path) -> sqlite3.Connection:
    """Open a query-only read of an existing owner database with native WAL support."""
    # mode=ro can see committed WAL state. immutable=1 would lose that state.
    connection = sqlite3.connect(
        path.absolute().as_uri() + "?mode=ro", uri=True, timeout=SQLITE_READ_TIMEOUT_SECONDS
    )
    try:
        connection.row_factory = sqlite3.Row
        connection.execute(f"PRAGMA busy_timeout={int(SQLITE_READ_TIMEOUT_SECONDS * 1000)}")
        connection.execute("PRAGMA query_only=ON")
        return connection
    except BaseException:
        connection.close()
        raise


def open_owned_read_snapshot(path: Path) -> sqlite3.Connection:
    """Start a read transaction on a new connection owned by the caller."""
    connection = open_owned_read_connection(path)
    try:
        connection.execute("BEGIN")
        return connection
    except BaseException:
        connection.close()
        raise


class WriteSQLiteEngine:
    """Own native writer setup, savepoints and the outer commit/rollback."""

    def __init__(self, path: Path, *, create: bool) -> None:
        self.path = path
        self.__create = create
        self.__active = threading.local()

    def connect(self) -> sqlite3.Connection:
        return self.__connect(create=self.__create)

    def existing_transaction(self) -> AbstractContextManager[sqlite3.Connection]:
        """Work tied to a stored response cannot initialize another ledger."""
        return self.transaction(self.__connect_existing)

    def __connect_existing(self) -> sqlite3.Connection:
        return self.__connect(create=False)

    def __connect(self, *, create: bool) -> sqlite3.Connection:
        target = str(self.path) if create else self.path.absolute().as_uri() + "?mode=rw"
        connection = sqlite3.connect(
            target, uri=not create, timeout=SQLITE_WRITE_TIMEOUT_SECONDS, isolation_level=None
        )
        connection.row_factory = sqlite3.Row
        connection.execute(f"PRAGMA busy_timeout={SQLITE_BUSY_TIMEOUT_MS}")
        connection.execute("PRAGMA foreign_keys=ON")
        # A returned SendPermit must survive a power/process crash before POST.
        connection.execute("PRAGMA synchronous=FULL")
        return connection

    @contextmanager
    def transaction(
        self, open_connection: Callable[[], sqlite3.Connection]
    ) -> Iterator[sqlite3.Connection]:
        # Pack operations call the released logical/budget methods atomically.
        # A thread-local connection preserves each method's rollback boundary.
        active = getattr(self.__active, "connection", None)
        if active is not None:
            savepoint = "nested_" + uuid.uuid4().hex
            active.execute(f"SAVEPOINT {savepoint}")
            try:
                yield active
                active.execute(f"RELEASE SAVEPOINT {savepoint}")
            except BaseException:
                active.execute(f"ROLLBACK TO SAVEPOINT {savepoint}")
                active.execute(f"RELEASE SAVEPOINT {savepoint}")
                raise
            return
        with closing(open_connection()) as connection:
            connection.execute("BEGIN IMMEDIATE")
            self.__active.connection = connection
            try:
                yield connection
                connection.execute("COMMIT")
            except BaseException:
                connection.execute("ROLLBACK")
                raise
            finally:
                self.__active.connection = None


class _ReadOnlyCursor:
    __slots__ = ("__cursor", "__connection")

    def __init__(self, cursor: sqlite3.Cursor, connection: _Borrowed) -> None:
        self.__cursor = cursor
        self.__connection = connection

    def __active_cursor(self) -> sqlite3.Cursor:
        self.__connection._require_open()
        return self.__cursor

    def execute(self, sql, parameters=()):
        self.__connection._execute(self.__cursor.execute, sql, parameters)
        return self

    def executemany(self, sql, parameters):
        raise sqlite3.OperationalError("read-only view does not allow executemany")

    def executescript(self, sql):
        raise sqlite3.OperationalError("read-only view does not allow executescript")

    def fetchone(self):
        return self.__active_cursor().fetchone()

    def fetchmany(self, size=None):
        cursor = self.__active_cursor()
        return cursor.fetchmany() if size is None else cursor.fetchmany(size)

    def fetchall(self):
        return self.__active_cursor().fetchall()

    @property
    def description(self):
        return self.__active_cursor().description

    @property
    def rowcount(self):
        return self.__active_cursor().rowcount

    @property
    def lastrowid(self):
        return self.__active_cursor().lastrowid

    def close(self):
        self.__cursor.close()

    def __iter__(self):
        self.__connection._require_open()
        return self

    def __next__(self):
        return next(self.__active_cursor())


def _assert_read_only_sql(sql, *, owns_transaction):
    if not isinstance(sql, str):
        raise sqlite3.OperationalError("read-only view requires a SQL query")
    statement = sql.lstrip()
    while statement.startswith("--"):
        _, separator, statement = statement.partition("\n")
        if not separator:
            statement = ""
            break
        statement = statement.lstrip()
    keyword = statement.split(None, 1)[0].upper() if statement else ""
    if statement.strip().rstrip(";").upper() in {
        "BEGIN",
        "BEGIN TRANSACTION",
        "COMMIT",
        "COMMIT TRANSACTION",
        "END",
        "ROLLBACK",
        "ROLLBACK TRANSACTION",
    }:
        if not owns_transaction:
            raise sqlite3.OperationalError("read-only view does not own this transaction")
        return
    if keyword in {"SELECT", "WITH", "EXPLAIN"}:
        return
    if keyword == "PRAGMA":
        pragma = statement[6:].strip().split("=", 1)[0].strip().split("(", 1)[0].strip().lower()
        readonly_pragmas = {
            "application_id",
            "compile_options",
            "database_list",
            "foreign_key_check",
            "foreign_key_list",
            "foreign_keys",
            "freelist_count",
            "index_info",
            "index_list",
            "index_xinfo",
            "integrity_check",
            "journal_mode",
            "max_page_count",
            "page_count",
            "quick_check",
            "query_only",
            "schema_version",
            "table_info",
            "table_list",
            "table_xinfo",
            "user_version",
        }
        has_assignment = "=" in statement
        has_arguments = "(" in statement
        if (
            pragma in readonly_pragmas
            and not has_assignment
            and (
                not has_arguments
                or pragma
                in {
                    "foreign_key_list",
                    "index_info",
                    "index_list",
                    "index_xinfo",
                    "table_info",
                    "table_xinfo",
                }
            )
        ):
            return
    raise sqlite3.OperationalError("read-only view does not allow this SQL operation")


class _Borrowed:
    __slots__ = (
        "__connection",
        "__query_only_before",
        "__closed",
        "__owns_connection",
        "__writer_loan",
        "__parent",
    )

    def __init__(
        self,
        connection: sqlite3.Connection,
        *,
        owns_connection: bool = False,
        writer_loan: bool = False,
        parent: _Borrowed | None = None,
    ) -> None:
        self.__connection = connection
        self.__closed = False
        self.__owns_connection = owns_connection
        self.__writer_loan = writer_loan
        self.__parent = parent
        self.__query_only_before: int | None = None
        if parent is None:
            self.__query_only_before = connection.execute("PRAGMA query_only").fetchone()[0]
            if self.__query_only_before == 0:
                connection.execute("PRAGMA query_only=ON")

    def _require_open(self) -> None:
        current: _Borrowed | None = self
        while current is not None:
            if current.__closed:
                raise sqlite3.ProgrammingError("read-only view connection is closed")
            current = current.__parent

    def _read_loan(self) -> _Borrowed:
        """Issue a dependent capability without giving its holder the SQLite handle."""
        self._require_open()
        return _Borrowed(self.__connection, writer_loan=self.__writer_loan, parent=self)

    def _execute(self, execute, sql, parameters):
        self._require_open()
        _assert_read_only_sql(sql, owns_transaction=self.__owns_connection)
        writer_enabled = (
            self.__writer_loan and not self.__connection.execute("PRAGMA query_only").fetchone()[0]
        )
        if writer_enabled:
            self.__connection.execute("PRAGMA query_only=ON")
        try:
            return execute(sql, parameters)
        finally:
            if writer_enabled:
                self.__connection.execute("PRAGMA query_only=OFF")

    def execute(self, sql, parameters=()):
        return _ReadOnlyCursor(self._execute(self.__connection.execute, sql, parameters), self)

    def cursor(self):
        self._require_open()
        return _ReadOnlyCursor(self.__connection.cursor(), self)

    def executemany(self, sql, parameters):
        raise sqlite3.OperationalError("read-only view does not allow executemany")

    def executescript(self, sql):
        raise sqlite3.OperationalError("read-only view does not allow executescript")

    @property
    def in_transaction(self):
        self._require_open()
        return self.__connection.in_transaction

    def close(self):
        if self.__closed:
            return
        self.__closed = True
        if self.__query_only_before == 0:
            self.__connection.execute("PRAGMA query_only=OFF")
        if self.__owns_connection:
            self.__connection.close()

    def __enter__(self):
        self._require_open()
        return self

    def __exit__(self, exc_type, exc, traceback):
        self.close()


class ReadOnlySQLiteEngine:
    """Own a native read snapshot or use the original owner's transaction on loan."""

    def __init__(self, path: Path, validate: Callable[[SQLiteReadConnection], None]) -> None:
        self.__validate = validate
        raw_path = Path(path)
        sidecars = tuple(
            raw_path.with_name(raw_path.name + suffix) for suffix in ("-wal", "-shm", "-journal")
        )
        for entry in (raw_path, *raw_path.parents, *sidecars):
            try:
                meta = entry.lstat()
            except FileNotFoundError:
                continue
            if entry.is_symlink() or getattr(meta, "st_file_attributes", 0) & getattr(
                stat, "FILE_ATTRIBUTE_REPARSE_POINT", 0
            ):
                raise ValueError("refresh_executor_store_unavailable")
        self.path = raw_path.resolve()
        self.__connection: sqlite3.Connection | _Borrowed | None = None
        self.__writer_loan = False
        if not self.path.is_file() or any(p.exists() and not p.is_file() for p in sidecars):
            raise ValueError("refresh_executor_store_unavailable")

    def borrow_transaction(self, connection: sqlite3.Connection | SQLiteReadConnection) -> None:
        """Read the current owner's pending state within its existing transaction."""
        if not isinstance(connection, (sqlite3.Connection, _Borrowed)):
            raise TypeError("read-only SQLite connection port required")
        self.__connection = connection
        self.__writer_loan = isinstance(connection, sqlite3.Connection)

    def __open(self) -> sqlite3.Connection:
        return open_owned_read_connection(self.path)

    def connect(self) -> _Borrowed:
        return self.__connect(snapshot=False)

    def connect_snapshot(self) -> _Borrowed:
        """Open a stable native read or borrow the existing owner capability."""
        return self.__connect(snapshot=True)

    def __connect(self, *, snapshot: bool) -> _Borrowed:
        source = self.__connection
        if isinstance(source, _Borrowed):
            return source._read_loan()
        if source is not None:
            return _Borrowed(source, writer_loan=self.__writer_loan)
        connection = open_owned_read_snapshot(self.path) if snapshot else self.__open()
        try:
            self.__validate(connection)
            return _Borrowed(connection, owns_connection=True)
        except BaseException:
            connection.close()
            raise

    @contextmanager
    def snapshot(self) -> Iterator[SQLiteReadConnection]:
        if self.__connection is not None:
            raise ValueError("refresh_inspection_transaction_already_active")
        with closing(open_owned_read_snapshot(self.path)) as connection:
            self.__validate(connection)
            self.__connection = connection
            try:
                with closing(self.connect()) as reader:
                    yield reader
            finally:
                self.__connection = None
                connection.rollback()
