"""Single storage owner for the feedback subsystem's SQLite projections.

The pure feedback upper modules (``quick_scan_feedback_observation`` and
``quick_scan_feedback_registry``) depend only on narrow consumer-side Protocols
and never import ``sqlite3`` or ``src.storage``. The CLI composition root
(``quick_scan_feedback_owner``) wires ``feedback_repository()`` at the top level
(keeping ``AT-06`` clean) while routing all SQLite work and error classification
through the injected storage port. Every state database statement for bindings,
owner actions and ledger fact projections lives here, keeping the historical
schemas, journal modes, read-only URI semantics and native ``sqlite3.Error``
propagation byte-for-byte compatible with the original implementation.
"""

from __future__ import annotations

import json
import sqlite3
from contextlib import closing
from pathlib import Path
from typing import Callable, Sequence, cast

from src.config.settings import (
    SQLITE_ACTION_TIMEOUT_SECONDS,
    SQLITE_READ_TIMEOUT_SECONDS,
)
from src.storage.sqlite_engine import open_owned_read_connection
from src.storage.work_ledger_queries import ReadOnlyWorkView


class OwnerStateWriteView:
    """Narrow read view over one open owner-action write transaction."""

    def __init__(self, connection: sqlite3.Connection) -> None:
        self.__connection = connection

    def replay_action_rows(self, occurrence: object) -> list[tuple[bytes, bytes]]:
        """Return the recorded replay actions for one occurrence id."""
        return [
            (row[0], row[1])
            for row in self.__connection.execute(
                "SELECT request, result FROM feedback_actions WHERE kind = 'replay' AND occurrence = ?",
                (occurrence,),
            ).fetchall()
        ]


class FeedbackRepository:
    """Own every SQLite statement behind the feedback subsystem."""

    # ------------------------------------------------------------------
    # Native ledger fact projections (read-only owner snapshot connection)
    # ------------------------------------------------------------------

    def open_read_only_work_view(self, ledger_path: Path) -> ReadOnlyWorkView:
        """Open a read-only work ledger view through the storage boundary."""
        return ReadOnlyWorkView(ledger_path)

    def ledger_user_version(self, connection) -> int:
        """Read the ledger schema version visible in this snapshot."""
        return int(connection.execute("PRAGMA user_version").fetchone()[0])

    def fetch_work_item_row(self, connection, work_item_id: str):
        return connection.execute(
            "SELECT * FROM work_item WHERE work_item_id=?", (work_item_id,)
        ).fetchone()

    def fetch_attempts_ordered(self, connection, work_item_id: str):
        return connection.execute(
            "SELECT * FROM attempt WHERE work_item_id=? ORDER BY ordinal", (work_item_id,)
        ).fetchall()

    def fetch_highest_generation(
        self, connection, entity_id: str, question_id: str, scope: str, scope_id: str
    ):
        return connection.execute(
            "SELECT MAX(generation) FROM work_item WHERE entity_id=? AND question_id=? "
            "AND scope=? AND scope_id=?",
            (entity_id, question_id, scope, scope_id),
        ).fetchone()[0]

    def exists_newer_unresolved_generation(
        self,
        connection,
        entity_id: str,
        question_id: str,
        scope: str,
        scope_id: str,
        generation: int,
    ) -> bool:
        return (
            connection.execute(
                "SELECT 1 FROM work_item WHERE entity_id=? AND question_id=? AND scope=? "
                "AND scope_id=? AND generation>? AND status IN "
                "('pending','leased','uncertain','result_ready') LIMIT 1",
                (entity_id, question_id, scope, scope_id, generation),
            ).fetchone()
            is not None
        )

    def fetch_attempt_response_row(self, connection, attempt_id: str):
        return connection.execute(
            "SELECT * FROM quick_scan_attempt_response WHERE attempt_id=?",
            (attempt_id,),
        ).fetchone()

    def fetch_settled_event_row(self, connection, work_item_id: str, attempt_id: str):
        return connection.execute(
            "SELECT event_type FROM work_event WHERE work_item_id=? AND attempt_id=? "
            "AND event_type LIKE 'received_without_answer:%' ORDER BY event_id DESC LIMIT 1",
            (work_item_id, attempt_id),
        ).fetchone()

    def fetch_budget_state_row(self, connection, attempt_id: str):
        return connection.execute(
            "SELECT b.status,b.actual_cost_micros,b.cost_source_ref,t.terminal_outcome "
            "FROM quick_scan_budget_attempt b "
            "LEFT JOIN quick_scan_budget_terminal t USING(budget_attempt_id) "
            "WHERE b.work_attempt_id=?",
            (attempt_id,),
        ).fetchone()

    def fetch_checkpoint_join_row(self, connection, work_item_id: str):
        return connection.execute(
            "SELECT c.*,w.*,a.attempt_id AS bound_attempt_id FROM answer_checkpoint c "
            "JOIN work_item w ON w.work_item_id=c.work_item_id "
            "JOIN attempt a ON a.attempt_id=c.attempt_id WHERE c.work_item_id=?",
            (work_item_id,),
        ).fetchone()

    # ------------------------------------------------------------------
    # Feedback state database: native observation ledger bindings
    # ------------------------------------------------------------------

    def is_storage_error(self, error: BaseException) -> bool:
        """Classify native SQLite failures without leaking the driver upward."""
        return isinstance(error, sqlite3.Error)

    def bind_ledger_rows(
        self,
        state: Path,
        bindings: Sequence[tuple[str, str, str]],
        observed: Sequence[tuple[str, str, str, str, str]],
    ) -> None:
        """Commit evidence-to-ledger bindings with native SQLite errors intact."""
        with (
            closing(sqlite3.connect(state, timeout=SQLITE_READ_TIMEOUT_SECONDS)) as connection,
            connection,
        ):
            connection.execute("""
                CREATE TABLE IF NOT EXISTS ledger_bindings (
                    evidence TEXT NOT NULL, attempt TEXT NOT NULL, ledger TEXT NOT NULL,
                    PRIMARY KEY (evidence, attempt, ledger)
                )""")
            connection.executemany(
                "INSERT OR IGNORE INTO ledger_bindings VALUES (?, ?, ?)", list(bindings)
            )
            connection.execute("""
                CREATE TABLE IF NOT EXISTS observed_ledger_bindings (
                    evidence TEXT NOT NULL, attempt TEXT NOT NULL, ledger TEXT NOT NULL,
                    run_id TEXT NOT NULL, host_attempt_id TEXT NOT NULL,
                    PRIMARY KEY (evidence, attempt, ledger, run_id, host_attempt_id)
                )""")
            connection.executemany(
                "INSERT OR IGNORE INTO observed_ledger_bindings VALUES (?, ?, ?, ?, ?)",
                list(observed),
            )

    def ledger_binding_paths(self, state: Path, evidence: str, attempt_key: str) -> list[str]:
        """Committed ledger paths for one binding key; native errors propagate."""
        with closing(open_owned_read_connection(state)) as connection:
            return [
                row[0]
                for row in connection.execute(
                    "SELECT ledger FROM ledger_bindings WHERE evidence=? AND attempt=?",
                    (evidence, attempt_key),
                ).fetchall()
            ]

    def observed_ledger_rows(
        self, state: Path, evidence: str, attempt_key: str
    ) -> list[tuple[str, str, str]]:
        """Observed (ledger, run, host attempt) rows for one binding key."""
        with closing(open_owned_read_connection(state)) as connection:
            return [
                (row[0], row[1], row[2])
                for row in connection.execute(
                    "SELECT ledger, run_id, host_attempt_id FROM observed_ledger_bindings "
                    "WHERE evidence=? AND attempt=?",
                    (evidence, attempt_key),
                ).fetchall()
            ]

    # ------------------------------------------------------------------
    # Feedback state database: durable owner action receipts
    # ------------------------------------------------------------------

    def load_owner_action(self, state: Path, key: str) -> tuple[bytes, bytes] | None:
        """Read one stored owner action; a missing table or row yields None."""
        with closing(open_owned_read_connection(state)) as connection:
            if (
                connection.execute(
                    "SELECT 1 FROM sqlite_master WHERE type='table' AND name='feedback_actions'"
                ).fetchone()
                is None
            ):
                return None
            row = connection.execute(
                "SELECT request, result FROM feedback_actions WHERE id = ?", (key,)
            ).fetchone()
        return (row[0], row[1]) if row else None

    def submit_owner_action(
        self,
        state: Path,
        *,
        key: str,
        kind: str,
        occurrence: str | None,
        raw_request: bytes,
        produce_result: Callable[[OwnerStateWriteView], tuple[dict, bytes]],
    ) -> dict:
        """Store one owner action idempotently; returns the settled result.

        A stored identical request returns its recorded result unchanged. A
        stored different request is rejected. Fresh results are computed by
        ``produce_result`` inside one immediate write transaction and their
        canonical bytes are persisted with it.
        """
        with (
            closing(sqlite3.connect(state, timeout=SQLITE_ACTION_TIMEOUT_SECONDS)) as connection,
            connection,
        ):
            connection.execute("""
                CREATE TABLE IF NOT EXISTS feedback_actions (
                    id TEXT PRIMARY KEY, kind TEXT NOT NULL, occurrence TEXT,
                    request BLOB NOT NULL, result BLOB NOT NULL
                )""")
            connection.execute("BEGIN IMMEDIATE")
            previous = connection.execute(
                "SELECT request,result FROM feedback_actions WHERE id = ?", (key,)
            ).fetchone()
            if previous:
                if previous[0] != raw_request:
                    raise ValueError("action request changed")
                return cast(dict, json.loads(previous[1]))
            result, encoded = produce_result(OwnerStateWriteView(connection))
            connection.execute(
                "INSERT INTO feedback_actions VALUES (?, ?, ?, ?, ?)",
                (key, kind, occurrence, raw_request, encoded),
            )
            return result


_FEEDBACK_REPOSITORY = FeedbackRepository()


def feedback_repository() -> FeedbackRepository:
    """Return the process-wide storage owner instance for feedback state."""
    return _FEEDBACK_REPOSITORY


__all__ = [
    "FeedbackRepository",
    "OwnerStateWriteView",
    "feedback_repository",
]
