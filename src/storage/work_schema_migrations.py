"""Own ordered upgrades and commit their version and original data together."""

from __future__ import annotations

import inspect
import sqlite3
from contextlib import closing
from dataclasses import dataclass
from functools import cached_property
from types import MappingProxyType
from typing import Callable, Mapping, Protocol

from src.interfaces.sqlite_reader import SQLiteReadConnection

MigrationStep = tuple[str, ...] | Callable[[sqlite3.Connection], None]


class SchemaValidator(Protocol):
    def __call__(
        self,
        connection: SQLiteReadConnection,
        *,
        schema_version: int,
        audit_records: bool = True,
    ) -> None: ...


@dataclass(frozen=True, slots=True)
class WorkSchemaPlan:
    version: int
    original_schema: tuple[str, ...]
    fresh_schema: tuple[str, ...]
    steps: Mapping[int, MigrationStep]

    def __post_init__(self) -> None:
        object.__setattr__(self, "steps", MappingProxyType(dict(self.steps)))


class WorkSchemaLayout:
    """Verify physical owners against one authoritative native migration plan."""

    def __init__(self, plan: WorkSchemaPlan) -> None:
        self.__plan = plan

    @cached_property
    def __versions(self) -> dict[int, dict[tuple[str, str], str]]:
        # The canonical shape depends only on the plan and SQLite itself.
        # The reference lives in memory, isolated from the owner's ledger.
        versions = {}
        with closing(sqlite3.connect(":memory:", isolation_level=None)) as reference:
            reference.row_factory = sqlite3.Row
            reference.execute("PRAGMA foreign_keys=ON")
            reference.execute("PRAGMA user_version=1")
            _execute_schema(reference, self.__plan.original_schema)
            versions[1] = _normalized_objects(reference)
            for version in range(2, self.__plan.version + 1):
                _apply_step(reference, self.__plan.steps[version])
                versions[version] = _normalized_objects(reference)
        return versions

    def verify(self, connection: SQLiteReadConnection, *, schema_version: int) -> None:
        if schema_version < 1:
            raise ValueError("unsupported quick-scan work database schema version")
        expected = self.__versions[min(schema_version, self.__plan.version)]
        if _normalized_objects(connection) != expected:
            raise ValueError("quick-scan work database schema mismatch")


def schema_objects(connection: SQLiteReadConnection) -> dict[tuple[str, str], str]:
    rows = connection.execute(
        "SELECT type,name,sql FROM sqlite_master "
        "WHERE name NOT LIKE 'sqlite_%' AND type IN ('table','index','view','trigger')"
    ).fetchall()
    return {(row["type"], row["name"]): row["sql"] for row in rows}


def _normalized_objects(connection: SQLiteReadConnection) -> dict[tuple[str, str], str]:
    return {key: " ".join(sql.split()) for key, sql in schema_objects(connection).items()}


def _apply_step(connection: sqlite3.Connection, operation: MigrationStep) -> None:
    if callable(operation):
        operation(connection)
    else:
        _execute_schema(connection, operation)


def _execute_schema(connection: sqlite3.Connection, statements: tuple[str, ...]) -> None:
    for sql in statements:
        connection.execute(sql)


def _validate_layout_only(
    validate: SchemaValidator, connection: SQLiteReadConnection, *, schema_version: int
) -> None:
    if "audit_records" in inspect.signature(validate).parameters:
        validate(connection, schema_version=schema_version, audit_records=False)
    else:
        validate(connection, schema_version=schema_version)


def _already_current(
    connection: sqlite3.Connection, version: int, validate: SchemaValidator
) -> bool:
    if connection.in_transaction:
        raise sqlite3.OperationalError("cannot start a transaction within a transaction")
    query_only = connection.execute("PRAGMA query_only").fetchone()[0]
    connection.execute("PRAGMA query_only=ON")
    try:
        connection.execute("BEGIN")
        if connection.execute("PRAGMA user_version").fetchone()[0] != version:
            return False
        _validate_layout_only(validate, connection, schema_version=version)
        return True
    finally:
        if connection.in_transaction:
            connection.execute("ROLLBACK")
        connection.execute(f"PRAGMA query_only={int(query_only)}")


def initialize_work_ledger(
    connection: sqlite3.Connection, plan: WorkSchemaPlan, validate: SchemaValidator
) -> None:
    """Create or upgrade once under the original native SQLite writer lock."""
    if connection.execute("PRAGMA user_version").fetchone()[0] == plan.version:
        if _already_current(connection, plan.version, validate):
            return
    connection.execute("BEGIN IMMEDIATE")
    try:
        original = connection.execute("PRAGMA user_version").fetchone()[0]
        if original == 0:
            if schema_objects(connection):
                raise ValueError("quick-scan work database has an unknown schema")
            _execute_schema(connection, plan.fresh_schema)
        elif 1 <= original < plan.version:
            # Upgrading an older schema MUST audit existing historical rows and roll back
            # on any corruption before bumping user_version (SQA-G09 preserves migration safety).
            validate(connection, schema_version=original)
            for target in range(original + 1, plan.version + 1):
                _apply_step(connection, plan.steps[target])
        elif original == plan.version:
            _validate_layout_only(validate, connection, schema_version=original)
        else:
            raise ValueError("unsupported quick-scan work database schema version")
        if original != plan.version:
            connection.execute(f"PRAGMA user_version={plan.version}")
            if original == 0:
                _validate_layout_only(validate, connection, schema_version=plan.version)
            else:
                validate(connection, schema_version=plan.version)
        connection.execute("COMMIT")
    except BaseException:
        if connection.in_transaction:
            connection.execute("ROLLBACK")
        raise


def migrate_initial_checkpoint(
    connection: sqlite3.Connection, *, statements: tuple[str, ...]
) -> None:
    inconsistent = connection.execute(
        "SELECT COUNT(*) FROM work_item WHERE status IN ('result_ready','delivered')"
    ).fetchone()[0]
    if inconsistent:
        raise ValueError("schema v1 contains completed work without answer checkpoints")
    _execute_schema(connection, statements)


def migrate_terminal_budget(connection: sqlite3.Connection, *, statements: tuple[str, ...]) -> None:
    _execute_schema(connection, statements)
    # Older settlements left no durable terminal outcome. Preserve the known
    # identity and mark the missing historical outcome explicitly.
    connection.execute(
        "INSERT INTO quick_scan_budget_terminal "
        "(budget_attempt_id,terminal_outcome,settled_at) "
        "SELECT budget_attempt_id,'legacy_unverified',reconciled_at "
        "FROM quick_scan_budget_attempt WHERE status='settled'"
    )


def migrate_original_delivery_revisions(
    connection: sqlite3.Connection, *, statements: tuple[str, ...]
) -> None:
    _execute_schema(connection, statements)
    # Existing sealed packages become revision one without rewriting their bytes or ACK.
    connection.execute(
        "INSERT INTO quick_scan_delivery_revision "
        "(revision_id,work_item_id,revision,package_json,package_sha256,"
        "package_bytes_sha256,package_id,item_id,observation_id,payload_sha256,"
        "delivery_key,supersedes_revision,supersedes_package_id,created_at) "
        "SELECT 'REVISION_' || work_item_id || '_1',work_item_id,1,package_json,"
        "package_sha256,package_bytes_sha256,package_id,item_id,observation_id,"
        "payload_sha256,delivery_key,NULL,NULL,created_at "
        "FROM quick_scan_result_delivery WHERE package_json IS NOT NULL"
    )


def migrate_consumer_binding(
    connection: sqlite3.Connection, *, statements: tuple[str, ...]
) -> None:
    """Start an empty target ledger rather than inferring authority from an old ACK."""
    try:
        _execute_schema(connection, statements)
    except sqlite3.Error as error:
        raise ValueError("quick-scan consumer binding migration failed") from error


def expand_checkpoint_schema(
    connection: sqlite3.Connection, *, checkpoint: str, remaining: tuple[str, ...]
) -> None:
    """Expand the checkpoint schema without changing its historical row values."""
    connection.execute(
        "CREATE TEMP TABLE checkpoint_migration_original AS SELECT * FROM answer_checkpoint"
    )
    connection.execute("DROP TABLE answer_checkpoint")
    connection.execute(checkpoint)
    connection.execute("INSERT INTO answer_checkpoint SELECT * FROM checkpoint_migration_original")
    _execute_schema(connection, remaining)
    connection.execute("DROP TABLE checkpoint_migration_original")
