"""Verify the physical ledger and its retained original records in one transaction."""

import hashlib
import json
import logging
import sqlite3
from contextlib import closing
from pathlib import Path

from src.interfaces.sqlite_reader import SQLiteReadConnection
from src.storage.attempt_repo import resolution_record, response_record
from src.storage.delivery_outbox_repo import (
    decode_consumer_binding,
    read_delivery_record,
)
from src.storage.mcp_stage_repo import validate_tables as validate_mcp_tables
from src.storage.owner_decision_history_repo import (
    validate_decision_records as validate_decision_tables,
)
from src.storage.owner_decision_history_repo import (
    validate_refresh_records as validate_refresh_tables,
)
from src.storage.prepaid_quota_repo import validate_tables as validate_quota_tables
from src.storage.question_pack_repo import validate_pack_records as validate_pack_tables
from src.storage.subject_dispatch_repo import validate_tables as validate_subject_tables
from src.storage.work_checkpoint_query import read_verified_checkpoint
from src.storage.work_schema_base import SCHEMA_VERSION
from src.storage.work_schema_program import verify_work_ledger_layout
from src.utils import quick_scan_external_journal
from src.utils.logger import get_package_logger, log_caught_failure
from src.utils.quick_scan_external_continuation import (
    validate_tables as validate_continuation_tables,
)
from src.utils.quick_scan_refresh_admission_journal import (
    validate_tables as validate_admission_tables,
)
from src.utils.quick_scan_result_outbox import (
    canonical_bytes,
    canonical_sha256,
    delivery_key,
    validate_exchange_package,
)

_logger = get_package_logger(__name__)


def verify_work_ledger_records(
    connection: SQLiteReadConnection,
    *,
    schema_version: int = SCHEMA_VERSION,
    audit_records: bool = True,
) -> None:
    """Check exact layout; deep record auditing remains the writer default.

    Read-only previews inspect their requested rows and live budget in the
    same transaction. They do not re-audit every historical answer/package.
    """
    verify_work_ledger_layout(connection, schema_version=schema_version)
    if not audit_records:
        return
    if schema_version >= 22:
        validate_continuation_tables(connection)
    if schema_version >= 21:
        validate_quota_tables(connection)
    if connection.execute("PRAGMA quick_check").fetchone()[0] != "ok":
        raise ValueError("quick-scan work database integrity check failed")
    if connection.execute("PRAGMA foreign_key_check").fetchone() is not None:
        raise ValueError("quick-scan work database foreign key check failed")
    if schema_version >= 4:
        inconsistent_terminals = connection.execute(
            "SELECT COUNT(*) FROM quick_scan_budget_attempt a "
            "LEFT JOIN quick_scan_budget_terminal t USING (budget_attempt_id) "
            "WHERE (a.status='settled' AND (t.budget_attempt_id IS NULL "
            "OR t.settled_at!=a.reconciled_at)) "
            "OR (a.status!='settled' AND t.budget_attempt_id IS NOT NULL) "
            "OR (t.terminal_outcome='confirmed_not_sent' "
            "AND (a.actual_cost_micros!=0 OR a.request_counted!=0)) "
            "OR (t.terminal_outcome IN ('completed','confirmed_failure','unknown') "
            "AND a.request_counted!=1)"
        ).fetchone()[0]
        if inconsistent_terminals:
            raise ValueError("quick-scan budget terminal outcome state mismatch")
    if schema_version >= 5:
        inconsistent_delivery = connection.execute(
            "SELECT COUNT(*) FROM quick_scan_result_delivery d "
            "JOIN work_item w USING (work_item_id) "
            "WHERE (d.state='delivered' AND w.status!='delivered') "
            "OR (d.state!='delivered' AND w.status!='result_ready')"
        ).fetchone()[0]
        if inconsistent_delivery:
            raise ValueError("quick-scan result delivery/work status mismatch")
        for row in connection.execute("SELECT * FROM quick_scan_result_delivery"):
            read_delivery_record(row)
    if schema_version >= 6:
        _validate_v6_side_tables(connection)
    if schema_version >= 7:
        for binding in connection.execute("SELECT * FROM quick_scan_delivery_consumer_binding"):
            decode_consumer_binding(connection, binding)
        # Legacy terminal/send-uncertain rows legitimately have no target.
        # New bindings, when present, must agree with the immutable terminal ACK.
        for row in connection.execute("SELECT * FROM quick_scan_result_delivery"):
            read_delivery_record(row, connection=connection)
    if schema_version >= 8:
        for row in connection.execute("SELECT * FROM quick_scan_attempt_resolution"):
            resolution_record(row)
        for row in connection.execute("SELECT * FROM quick_scan_attempt_response"):
            response_record(connection, row)
    if schema_version >= 9:
        quick_scan_external_journal.validate_tables(connection)
    if schema_version >= 13:
        validate_mcp_tables(connection)
    if schema_version >= 14:
        validate_refresh_tables(connection)
    if schema_version >= 15:
        validate_subject_tables(connection)
    if schema_version >= 16:
        validate_admission_tables(connection)
    if schema_version >= 17:
        validate_pack_tables(connection)
    if schema_version >= 19:
        validate_decision_tables(connection)
    if schema_version >= 10:
        for row in connection.execute("SELECT * FROM quick_scan_external_use_intent"):
            quick_scan_external_journal.read_use(connection, row)
    if schema_version >= 2:
        inconsistent = connection.execute(
            "SELECT COUNT(*) FROM work_item w LEFT JOIN answer_checkpoint c "
            "ON c.work_item_id=w.work_item_id "
            "WHERE (w.status IN ('result_ready','delivered') AND c.work_item_id IS NULL) "
            "OR (c.work_item_id IS NOT NULL AND w.status NOT IN ('result_ready','delivered'))"
        ).fetchone()[0]
        if inconsistent:
            raise ValueError("quick-scan work/checkpoint status mismatch")
        for row in connection.execute(
            "SELECT c.*,w.*,a.attempt_id AS bound_attempt_id "
            "FROM answer_checkpoint c JOIN work_item w ON w.work_item_id=c.work_item_id "
            "JOIN attempt a ON a.attempt_id=c.attempt_id"
        ):
            read_verified_checkpoint(connection, row, validate_status=True)


def _validate_v6_side_tables(connection: SQLiteReadConnection) -> None:
    """Re-check the immutable side tables and the delivery revision head."""
    orphan_revision = connection.execute(
        "SELECT COUNT(*) FROM quick_scan_delivery_revision r "
        "LEFT JOIN quick_scan_result_delivery d USING (work_item_id) "
        "WHERE d.work_item_id IS NULL OR d.package_json IS NULL"
    ).fetchone()[0]
    if orphan_revision:
        raise ValueError("quick-scan delivery revision has no sealed head row")
    unsealed = connection.execute(
        "SELECT COUNT(*) FROM quick_scan_result_delivery d "
        "WHERE d.package_json IS NOT NULL AND NOT EXISTS ("
        " SELECT 1 FROM quick_scan_delivery_revision r"
        " WHERE r.work_item_id=d.work_item_id"
        " AND r.package_sha256=d.package_sha256"
        " AND r.revision=(SELECT MAX(revision) FROM quick_scan_delivery_revision"
        " WHERE work_item_id=d.work_item_id))"
    ).fetchone()[0]
    if unsealed:
        raise ValueError("quick-scan delivery head is not its newest revision")
    supersede_gap = connection.execute(
        "SELECT COUNT(*) FROM quick_scan_delivery_revision "
        "WHERE revision>1 AND (supersedes_revision IS NULL "
        "OR supersedes_revision!=revision-1)"
    ).fetchone()[0]
    if supersede_gap:
        raise ValueError("quick-scan delivery revision chain is broken")
    for row in connection.execute("SELECT * FROM quick_scan_delivery_revision"):
        try:
            package = json.loads(row["package_json"])
            item = validate_exchange_package(package)["items"][0]
        except (TypeError, ValueError, json.JSONDecodeError) as error:
            raise ValueError("quick-scan delivery revision package is invalid") from error
        if (
            canonical_sha256(
                {
                    key: value
                    for key, value in package.items()
                    if key not in {"package_id", "package_sha256"}
                }
            )
            != row["package_sha256"]
            or item["observation_id"] != row["observation_id"]
            or item["item_id"] != row["item_id"]
            or item["payload_sha256"] != row["payload_sha256"]
            or delivery_key(row["package_id"], row["item_id"], row["payload_sha256"])
            != row["delivery_key"]
            or row["package_id"] != package["package_id"]
        ):
            raise ValueError("quick-scan delivery revision binding is corrupt")
    for row in connection.execute("SELECT * FROM quick_scan_observation_context"):
        _canonical_side_record(row["context_json"], row["context_sha256"], "context")
    for row in connection.execute("SELECT * FROM quick_scan_standard_answer"):
        _canonical_side_record(row["answer_json"], row["answer_sha256"], "standard answer")


def _canonical_side_record(encoded: str, expected: str, label: str) -> None:
    try:
        value = json.loads(encoded)
        canonical = canonical_bytes(value).decode("utf-8")
    except (TypeError, ValueError, json.JSONDecodeError) as error:
        raise ValueError(f"stored {label} is not valid JSON") from error
    if canonical != encoded or hashlib.sha256(encoded.encode("utf-8")).hexdigest() != expected:
        raise ValueError(f"stored {label} hash mismatch")


def audit_work_ledger_isolated(
    connection: SQLiteReadConnection,
    *,
    schema_version: int | None = None,
) -> dict:
    """Deep full-ledger audit with per-row fault isolation for read-only diagnostics.

    Unlike normal open/init (which only runs an O(1) layout check), this doctor
    scans every historical table and reports all isolated corrupt rows without
    stopping on the first bad record or mutating the ledger.
    """
    actual_version = int(connection.execute("PRAGMA user_version").fetchone()[0])
    version = actual_version if schema_version is None else schema_version
    issues: list[dict[str, str]] = []

    def record_issue(table: str, row_key: str, error: Exception | str) -> None:
        issues.append({"table": table, "row_key": row_key, "error": str(error)})

    try:
        verify_work_ledger_layout(connection, schema_version=version)
    except Exception as error:
        log_caught_failure(
            _logger,
            error,
            logging.WARNING,
            "台账结构校验异常 user_version=%s (%s)",
            version,
            type(error).__name__,
        )
        record_issue("sqlite_master", f"user_version={version}", error)
        return {
            "ok": False,
            "schema_version": actual_version,
            "pragma_quick_check": "skipped_schema_mismatch",
            "foreign_key_errors": 0,
            "issues": issues,
        }

    quick_check = str(connection.execute("PRAGMA quick_check").fetchone()[0])
    if quick_check != "ok":
        record_issue("sqlite", "pragma_quick_check", quick_check)

    fk_rows = connection.execute("PRAGMA foreign_key_check").fetchall()
    for fk in fk_rows:
        record_issue(str(fk[0]), f"rowid={fk[1]}", f"foreign key violation referencing {fk[2]}")

    def check_whole_table(table: str, validator) -> None:
        try:
            validator(connection)
        except Exception as error:
            log_caught_failure(
                _logger,
                error,
                logging.WARNING,
                "台账表级校验异常 table=%s (%s)",
                table,
                type(error).__name__,
            )
            record_issue(table, "*", error)

    def check_rows(table: str, sql: str, key_fn, validator) -> None:
        for row in connection.execute(sql):
            try:
                validator(row)
            except Exception as error:
                log_caught_failure(
                    _logger,
                    error,
                    logging.WARNING,
                    "台账行级校验异常 table=%s (%s)",
                    table,
                    type(error).__name__,
                )
                record_issue(table, str(key_fn(row)), error)

    if version >= 22:
        check_whole_table("quick_scan_external_continuation", validate_continuation_tables)
    if version >= 21:
        check_whole_table("quick_scan_quota_reservation", validate_quota_tables)
    if version >= 4:
        inconsistent_terminals = connection.execute(
            "SELECT COUNT(*) FROM quick_scan_budget_attempt a "
            "LEFT JOIN quick_scan_budget_terminal t USING (budget_attempt_id) "
            "WHERE (a.status='settled' AND (t.budget_attempt_id IS NULL "
            "OR t.settled_at!=a.reconciled_at)) "
            "OR (a.status!='settled' AND t.budget_attempt_id IS NOT NULL) "
            "OR (t.terminal_outcome='confirmed_not_sent' "
            "AND (a.actual_cost_micros!=0 OR a.request_counted!=0)) "
            "OR (t.terminal_outcome IN ('completed','confirmed_failure','unknown') "
            "AND a.request_counted!=1)"
        ).fetchone()[0]
        if inconsistent_terminals:
            record_issue(
                "quick_scan_budget_terminal",
                f"count={inconsistent_terminals}",
                "quick-scan budget terminal outcome state mismatch",
            )
    if version >= 5:
        inconsistent_delivery = connection.execute(
            "SELECT COUNT(*) FROM quick_scan_result_delivery d "
            "JOIN work_item w USING (work_item_id) "
            "WHERE (d.state='delivered' AND w.status!='delivered') "
            "OR (d.state!='delivered' AND w.status!='result_ready')"
        ).fetchone()[0]
        if inconsistent_delivery:
            record_issue(
                "quick_scan_result_delivery",
                f"count={inconsistent_delivery}",
                "quick-scan result delivery/work status mismatch",
            )
        check_rows(
            "quick_scan_result_delivery",
            "SELECT * FROM quick_scan_result_delivery",
            lambda r: r["work_item_id"],
            lambda r: read_delivery_record(r, connection=connection if version >= 7 else None),
        )
    if version >= 6:
        check_rows(
            "quick_scan_delivery_revision",
            "SELECT * FROM quick_scan_delivery_revision",
            lambda r: f"{r['work_item_id']}@{r['revision']}",
            _validate_single_delivery_revision,
        )
        check_rows(
            "quick_scan_observation_context",
            "SELECT * FROM quick_scan_observation_context",
            lambda r: r["context_sha256"],
            lambda r: _canonical_side_record(r["context_json"], r["context_sha256"], "context"),
        )
        check_rows(
            "quick_scan_standard_answer",
            "SELECT * FROM quick_scan_standard_answer",
            lambda r: r["work_item_id"],
            lambda r: _canonical_side_record(
                r["answer_json"], r["answer_sha256"], "standard answer"
            ),
        )
    if version >= 7:
        check_rows(
            "quick_scan_delivery_consumer_binding",
            "SELECT * FROM quick_scan_delivery_consumer_binding",
            lambda r: r["work_item_id"],
            lambda r: decode_consumer_binding(connection, r),
        )
    if version >= 8:
        check_rows(
            "quick_scan_attempt_resolution",
            "SELECT * FROM quick_scan_attempt_resolution",
            lambda r: r["attempt_id"],
            resolution_record,
        )
        check_rows(
            "quick_scan_attempt_response",
            "SELECT * FROM quick_scan_attempt_response",
            lambda r: r["attempt_id"],
            lambda r: response_record(connection, r),
        )
    if version >= 9:
        check_whole_table(
            "quick_scan_external_operation", quick_scan_external_journal.validate_tables
        )
    if version >= 13:
        check_whole_table("quick_scan_mcp_stage", validate_mcp_tables)
    if version >= 14:
        check_whole_table("quick_scan_owner_refresh", validate_refresh_tables)
    if version >= 15:
        check_whole_table("quick_scan_subject_send_receipt", validate_subject_tables)
    if version >= 16:
        check_whole_table("quick_scan_refresh_admission", validate_admission_tables)
    if version >= 17:
        check_whole_table("quick_scan_question_pack", validate_pack_tables)
    if version >= 19:
        check_whole_table("quick_scan_work_decision", validate_decision_tables)
    if version >= 10:
        check_rows(
            "quick_scan_external_use_intent",
            "SELECT * FROM quick_scan_external_use_intent",
            lambda r: r["attempt_id"],
            lambda r: quick_scan_external_journal.read_use(connection, r),
        )
    if version >= 2:
        check_rows(
            "answer_checkpoint",
            "SELECT c.*,w.*,a.attempt_id AS bound_attempt_id "
            "FROM answer_checkpoint c JOIN work_item w ON w.work_item_id=c.work_item_id "
            "JOIN attempt a ON a.attempt_id=c.attempt_id",
            lambda r: r["work_item_id"],
            lambda r: read_verified_checkpoint(connection, r, validate_status=True),
        )

    return {
        "ok": len(issues) == 0,
        "schema_version": actual_version,
        "pragma_quick_check": quick_check,
        "foreign_key_errors": len(fk_rows),
        "issues": issues,
    }


def _validate_single_delivery_revision(row) -> None:
    try:
        package = json.loads(row["package_json"])
        item = validate_exchange_package(package)["items"][0]
    except (TypeError, ValueError, json.JSONDecodeError) as error:
        raise ValueError("quick-scan delivery revision package is invalid") from error
    if (
        canonical_sha256(
            {
                key: value
                for key, value in package.items()
                if key not in {"package_id", "package_sha256"}
            }
        )
        != row["package_sha256"]
        or item["observation_id"] != row["observation_id"]
        or item["item_id"] != row["item_id"]
        or item["payload_sha256"] != row["payload_sha256"]
        or delivery_key(row["package_id"], row["item_id"], row["payload_sha256"])
        != row["delivery_key"]
        or row["package_id"] != package["package_id"]
    ):
        raise ValueError("quick-scan delivery revision binding is corrupt")


def diagnose_work_ledger(ledger_path) -> dict:
    """Inspect every table in an existing work ledger without writing or creating files."""
    path = Path(ledger_path).resolve()
    if not path.is_file():
        raise FileNotFoundError(f"work ledger not found: {path}")
    uri = f"{path.as_uri()}?mode=ro"
    with closing(sqlite3.connect(uri, uri=True, isolation_level=None)) as connection:
        connection.row_factory = sqlite3.Row
        connection.execute("PRAGMA query_only=ON")
        connection.execute("BEGIN")
        try:
            report = audit_work_ledger_isolated(connection)
        finally:
            if connection.in_transaction:
                connection.execute("ROLLBACK")
    return {
        "protocol": "stockqa.quick_scan_ledger_doctor/1.0.0",
        "ledger_path": str(path),
        **report,
    }
