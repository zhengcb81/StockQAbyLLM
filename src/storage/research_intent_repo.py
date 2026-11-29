"""Original research-intent lookup and relationship to the native payment ledger."""

from __future__ import annotations

import sqlite3
from contextlib import closing
from dataclasses import dataclass
from typing import Callable

from src.interfaces.sqlite_reader import CloseableSQLiteReader

RESEARCH_INTENT_SCHEMA = (
    """CREATE TABLE quick_scan_research_intent (
        task_sha256 TEXT NOT NULL,
        intent_sha256 TEXT NOT NULL,
        native_attempt_id TEXT NOT NULL REFERENCES quick_scan_budget_attempt(budget_attempt_id),
        request_payload_sha256 TEXT NOT NULL,
        work_item_ids_json TEXT NOT NULL,
        binding_sha256 TEXT NOT NULL,
        PRIMARY KEY(task_sha256,intent_sha256),
        UNIQUE(native_attempt_id))""",
    """CREATE TRIGGER quick_scan_research_intent_no_update BEFORE UPDATE ON quick_scan_research_intent
        BEGIN SELECT RAISE(ABORT,'research intent is immutable'); END""",
    """CREATE TRIGGER quick_scan_research_intent_no_delete BEFORE DELETE ON quick_scan_research_intent
        BEGIN SELECT RAISE(ABORT,'research intent is immutable'); END""",
)


@dataclass(frozen=True, slots=True)
class ResearchIntentLink:
    task_sha256: str
    intent_sha256: str
    native_attempt_id: str
    request_payload_sha256: str
    work_item_ids_json: str
    binding_sha256: str
    provided_context_json: str | None


@dataclass(frozen=True, slots=True)
class ResearchIntentMatch:
    record: sqlite3.Row
    single_work_item_id: str | None
    physical_pack_id: str | None


class ResearchIntentQueries:
    """Read the data of an original intent without returning a SQLite connection."""

    def __init__(self, connect_read: Callable[[], CloseableSQLiteReader]) -> None:
        self.__connect_read = connect_read

    def lookup(self, task_sha256: str, intent_sha256: str) -> ResearchIntentMatch | None:
        with closing(self.__connect_read()) as connection:
            row = connection.execute(
                "SELECT i.*,a.work_item_id AS single_work_item_id,p.pack_id AS physical_pack_id "
                "FROM quick_scan_research_intent i "
                "LEFT JOIN attempt a ON a.attempt_id=i.native_attempt_id "
                "LEFT JOIN quick_scan_question_pack_send p ON p.budget_attempt_id=i.native_attempt_id "
                "WHERE i.task_sha256=? AND i.intent_sha256=?",
                (task_sha256, intent_sha256),
            ).fetchone()
        if row is None:
            return None
        return ResearchIntentMatch(row, row["single_work_item_id"], row["physical_pack_id"])

    def receipt_anchor(
        self, task_sha256: str, intent_sha256: str, attempt_id: str
    ) -> sqlite3.Row | None:
        with closing(self.__connect_read()) as connection:
            row: sqlite3.Row | None = connection.execute(
                "SELECT request_payload_sha256,binding_sha256 "
                "FROM quick_scan_research_intent "
                "WHERE task_sha256=? AND intent_sha256=? AND native_attempt_id=?",
                (task_sha256, intent_sha256, attempt_id),
            ).fetchone()
        return row


def insert_research_intent(connection: sqlite3.Connection, link: ResearchIntentLink) -> None:
    connection.execute(
        "INSERT INTO quick_scan_research_intent"
        "(task_sha256,intent_sha256,native_attempt_id,request_payload_sha256,"
        "work_item_ids_json,binding_sha256,provided_context_json) VALUES (?,?,?,?,?,?,?)",
        (
            link.task_sha256,
            link.intent_sha256,
            link.native_attempt_id,
            link.request_payload_sha256,
            link.work_item_ids_json,
            link.binding_sha256,
            link.provided_context_json,
        ),
    )
