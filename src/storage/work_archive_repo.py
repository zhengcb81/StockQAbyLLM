"""Committed work archive, delivery catalog and original-attempt projections."""

from __future__ import annotations

import json
import sqlite3
from contextlib import closing, contextmanager
from typing import Callable, Iterator, Optional, Sequence

from src.interfaces.quick_scan_work_values import validate_safe_identifier
from src.interfaces.sqlite_reader import CloseableSQLiteReader, SQLiteReadConnection
from src.storage.delivery_outbox_repo import read_delivery_record
from src.storage.work_item_repo import read_work_item


class WorkArchiveQueries:
    """Query the original ledger through its read capability and one stable snapshot."""

    def __init__(
        self,
        connect_read: Callable[[], CloseableSQLiteReader],
        checkpoint_reader: Callable[[SQLiteReadConnection, sqlite3.Row], dict],
    ) -> None:
        self.__connect_read = connect_read
        self.__checkpoint_reader = checkpoint_reader

    @contextmanager
    def __snapshot(self) -> Iterator[SQLiteReadConnection]:
        with closing(self.__connect_read()) as connection:
            if not connection.in_transaction:
                connection.execute("BEGIN")
            yield connection

    def get_standard_answer(self, work_item_id: str) -> Optional[dict]:
        """The complete standard answer body stored with this task, if any."""
        validate_safe_identifier(work_item_id, "work_item_id")
        with self.__snapshot() as connection:
            row = connection.execute(
                "SELECT answer_json,answer_sha256 FROM quick_scan_standard_answer "
                "WHERE work_item_id=?",
                (work_item_id,),
            ).fetchone()
            if row is None:
                return None
            return {
                "answer": json.loads(row["answer_json"]),
                "answer_sha256": row["answer_sha256"],
            }

    def get_attempt_transmission(self, attempt_id: str) -> dict:
        """Original dispatch instant of one durable attempt — never a clock read.

        The complete Observation's ``execution.started_at`` must be the moment
        this attempt's send intent was committed, not the moment a package
        happened to be sealed.
        """
        validate_safe_identifier(attempt_id, "attempt_id")
        with self.__snapshot() as connection:
            row = connection.execute(
                "SELECT attempt_id,send_intent_at,completed_at FROM attempt WHERE attempt_id=?",
                (attempt_id,),
            ).fetchone()
            if row is None:
                raise KeyError("unknown attempt")
            return dict(row)

    def list_delivery_revisions(self, work_item_id: str) -> list[dict]:
        """The append-only package chain for one work item, oldest first."""
        validate_safe_identifier(work_item_id, "work_item_id")
        with self.__snapshot() as connection:
            read_work_item(connection, work_item_id)
            return [
                dict(row)
                for row in connection.execute(
                    "SELECT revision,package_id,item_id,observation_id,payload_sha256,"
                    "delivery_key,supersedes_revision,supersedes_package_id,created_at "
                    "FROM quick_scan_delivery_revision WHERE work_item_id=? "
                    "ORDER BY revision",
                    (work_item_id,),
                )
            ]

    def list_result_ready_without_delivery(self, *, limit: int = 100) -> list[str]:
        """Return checkpointed results that still need an adapter or package."""
        if type(limit) is not int or not 1 <= limit <= 1000:
            raise ValueError("delivery candidate limit must be from 1 to 1000")
        with self.__snapshot() as connection:
            rows = connection.execute(
                "SELECT w.work_item_id FROM work_item w "
                "JOIN answer_checkpoint c USING (work_item_id) "
                "LEFT JOIN quick_scan_result_delivery d USING (work_item_id) "
                "WHERE w.status='result_ready' AND d.work_item_id IS NULL "
                "ORDER BY w.updated_at,w.work_item_id LIMIT ?",
                (limit,),
            ).fetchall()
            return [row["work_item_id"] for row in rows]

    def list_result_seal_candidates(self) -> list[str]:
        """Snapshot IDs needing first sealing or an unsent revision check.

        One read fixes this invocation's finite candidate set before any seal
        updates timestamps. IDs only keep package blobs out of batch discovery;
        the sealer still rechecks each work's current state and authority.
        """
        with self.__snapshot() as connection:
            rows = connection.execute(
                "SELECT work_item_id FROM ("
                "SELECT w.work_item_id,0 AS priority,w.updated_at AS sort_time "
                "FROM work_item w JOIN answer_checkpoint c USING (work_item_id) "
                "LEFT JOIN quick_scan_result_delivery d USING (work_item_id) "
                "WHERE w.status='result_ready' AND d.work_item_id IS NULL "
                "UNION ALL "
                "SELECT work_item_id,CASE state WHEN 'blocked' THEN 1 ELSE 2 END,updated_at "
                "FROM quick_scan_result_delivery WHERE state IN ('blocked','ready')"
                ") ORDER BY priority,sort_time,work_item_id"
            ).fetchall()
            return [row["work_item_id"] for row in rows]

    def list_result_deliveries(
        self, *, states: Optional[Sequence[str]] = None, limit: int = 100
    ) -> list[dict]:
        """List durable deliveries without choosing retry behavior for the caller."""
        allowed = {
            "blocked",
            "ready",
            "send_uncertain",
            "delivered",
            "rejected",
            "conflict",
        }
        if type(limit) is not int or not 1 <= limit <= 1000:
            raise ValueError("delivery limit must be from 1 to 1000")
        if states is not None:
            if isinstance(states, (str, bytes)) or not isinstance(states, (list, tuple)):
                raise ValueError("delivery states must be a sequence")
            if not states or any(
                not isinstance(state, str) or state not in allowed for state in states
            ):
                raise ValueError("invalid delivery state filter")
            if len(set(states)) != len(states):
                raise ValueError("duplicate delivery state filter")
        with self.__snapshot() as connection:
            if states is None:
                rows = connection.execute(
                    "SELECT * FROM quick_scan_result_delivery "
                    "ORDER BY updated_at,delivery_id LIMIT ?",
                    (limit,),
                ).fetchall()
            else:
                placeholders = ",".join("?" for _ in states)
                rows = connection.execute(
                    "SELECT * FROM quick_scan_result_delivery WHERE state IN ("  # nosec B608 -- only literal "?" placeholders are joined; all values bound as parameters
                    + placeholders
                    + ") ORDER BY updated_at,delivery_id LIMIT ?",
                    (*states, limit),
                ).fetchall()
            return [read_delivery_record(row, connection=connection) for row in rows]

    def list_run_items(
        self, run_id: str, scan_id: str, *, include_checkpoints: bool = True
    ) -> list[dict]:
        """List scan work, optionally loading validated checkpoint content."""
        validate_safe_identifier(run_id, "run_id")
        validate_safe_identifier(scan_id, "scan_id")
        with self.__snapshot() as connection:
            rows = connection.execute(
                "SELECT w.* FROM work_item w JOIN work_run_ref r "
                "ON r.work_item_id=w.work_item_id WHERE r.run_id=? AND r.scan_id=? "
                "ORDER BY w.question_id,w.work_item_id",
                (run_id, scan_id),
            ).fetchall()
            if not include_checkpoints:
                return [dict(item) for item in rows]
            result = []
            for item in rows:
                entry = dict(item)
                checkpoint = connection.execute(
                    "SELECT c.*,w.*,a.attempt_id AS bound_attempt_id "
                    "FROM answer_checkpoint c JOIN work_item w ON w.work_item_id=c.work_item_id "
                    "JOIN attempt a ON a.attempt_id=c.attempt_id WHERE c.work_item_id=?",
                    (item["work_item_id"],),
                ).fetchone()
                entry["checkpoint"] = (
                    None if checkpoint is None else self.__checkpoint_reader(connection, checkpoint)
                )
                result.append(entry)
            return result

    def list_run_refs(self, work_item_id: str) -> list[dict]:
        with self.__snapshot() as connection:
            return [
                dict(row)
                for row in connection.execute(
                    "SELECT * FROM work_run_ref WHERE work_item_id=? ORDER BY run_id,scan_id",
                    (work_item_id,),
                )
            ]

    def list_attempts(self, work_item_id: str) -> list[dict]:
        with self.__snapshot() as connection:
            return [
                dict(row)
                for row in connection.execute(
                    "SELECT * FROM attempt WHERE work_item_id=? ORDER BY ordinal",
                    (work_item_id,),
                )
            ]

    def list_events(self, work_item_id: str) -> list[dict]:
        with self.__snapshot() as connection:
            return [
                dict(row)
                for row in connection.execute(
                    "SELECT * FROM work_event WHERE work_item_id=? ORDER BY event_id",
                    (work_item_id,),
                )
            ]

    def find_work_items(
        self,
        *,
        entity_id: str,
        question_ids: Sequence[str],
        limit: int = 1000,
    ) -> dict[str, list[dict]]:
        """Q13: read-only lookup of every generation of given logical questions.

        The incremental manifest plan needs stored frozen fingerprints and
        statuses WITHOUT claiming, mutating or re-binding anything; the caller
        decides which questions still need dispatch.
        """
        if not isinstance(question_ids, (list, tuple)) or not question_ids:
            raise ValueError("question_ids must be a non-empty sequence")
        if len(question_ids) > 500:
            raise ValueError("question_ids lookup is bounded to 500 ids")
        if type(limit) is not int or not 1 <= limit <= 1000:
            raise ValueError("work item lookup limit must be from 1 to 1000")
        validate_safe_identifier(entity_id, "entity_id")
        cleaned = [
            validate_safe_identifier(question_id, "question_id") for question_id in question_ids
        ]
        if len(set(cleaned)) != len(cleaned):
            raise ValueError("question_ids must be unique")
        with self.__snapshot() as connection:
            placeholders = ",".join("?" for _ in cleaned)
            rows = connection.execute(
                "SELECT work_item_id,question_id,generation,scope,scope_id,status,"
                "question_fingerprint,identity_snapshot_sha256,identity_state,updated_at "
                "FROM work_item WHERE entity_id=? AND question_id IN ("  # nosec B608 -- literal placeholders only
                + placeholders
                + ") ORDER BY question_id,generation LIMIT ?",
                (entity_id, *cleaned, limit),
            ).fetchall()
        grouped: dict[str, list[dict]] = {question_id: [] for question_id in cleaned}
        for row in rows:
            grouped[row["question_id"]].append(dict(row))
        return grouped
