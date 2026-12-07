"""Original research-intent lookup and relationship to the native payment ledger."""

from __future__ import annotations

import json
import sqlite3
from contextlib import closing
from dataclasses import dataclass
from hashlib import sha256
from typing import Callable

from src.interfaces.quick_scan_work_values import (
    validate_safe_identifier,
    validate_sha256,
)
from src.interfaces.research_intent_codec import binding_from_row
from src.interfaces.sqlite_reader import CloseableSQLiteReader, SQLiteReadConnection
from src.storage.attempt_repo import read_attempt_response
from src.storage.question_pack_repo import read_question_pack
from src.storage.research_output_repo import read_visible_output
from src.storage.work_schema_research import (
    RESEARCH_INTENT_SCHEMA as RESEARCH_INTENT_SCHEMA,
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
            return _lookup(connection, task_sha256, intent_sha256)

    def response(self, task_sha256: str, intent_sha256: str) -> dict | None:
        with closing(self.__connect_read()) as connection:
            return read_original_intent_response(connection, task_sha256, intent_sha256)

    def work_ids_for_task(self, task_sha256: str) -> tuple[str, ...]:
        with closing(self.__connect_read()) as connection:
            return original_task_work_ids(connection, task_sha256)

    def hashes_for_sdk(self, task_sha256: str, sdk_id: str) -> tuple[str, ...]:
        with closing(self.__connect_read()) as connection:
            return research_intent_hashes_for_sdk(connection, task_sha256, sdk_id)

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


def _lookup(
    connection: SQLiteReadConnection,
    task_sha256: str,
    intent_sha256: str,
) -> ResearchIntentMatch | None:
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


def read_original_intent_response(
    connection: SQLiteReadConnection,
    task_sha256: str,
    intent_sha256: str,
) -> dict | None:
    """Only original DB rows are returned, including a truthful missing output."""
    validate_sha256(task_sha256, "research task hash")
    validate_sha256(intent_sha256, "research intent hash")
    matched = _lookup(connection, task_sha256, intent_sha256)
    if matched is None:
        return None
    row = matched.record
    binding = binding_from_row(row)
    members = binding["work_item_ids"]
    single = matched.single_work_item_id
    pack = matched.physical_pack_id
    if (single is None) == (pack is None):
        raise ValueError("native_research_intent_original_members_missing_or_ambiguous")
    if pack is not None:
        validate_safe_identifier(pack, "pack_id")
        original_pack = read_question_pack(connection, pack)
        if original_pack is None:
            raise ValueError("native_research_intent_original_pack_missing")
        actual = sorted(m["work_item_id"] for m in original_pack["members"])
        if original_pack["request_payload_sha256"] != row["request_payload_sha256"]:
            raise ValueError("native_research_intent_original_pack_payload_mismatch")
    else:
        if single is None:
            raise ValueError("native_research_intent_original_single_missing")
        actual = [single]
    if members != actual:
        raise ValueError("native_research_intent_original_members_mismatch")
    original = read_attempt_response(connection, row["native_attempt_id"])
    if (
        original is not None
        and original["receipt"].get("request_payload_sha256") != row["request_payload_sha256"]
    ):
        raise ValueError("native_research_intent_response_mismatch")
    if (
        original is not None
        and original["receipt"].get("research_intent_binding_sha256") != row["binding_sha256"]
    ):
        raise ValueError("native_research_intent_original_anchor_mismatch")
    output = read_visible_output(connection, row["native_attempt_id"])
    return dict(
        binding,
        native_receipt=None if original is None else original["receipt"],
        visible_output=output,
    )


def research_intent_hashes_for_sdk(
    connection: SQLiteReadConnection,
    task_sha256: str,
    sdk_id: str,
) -> tuple[str, ...]:
    rows = connection.execute(
        "SELECT i.intent_sha256 FROM quick_scan_research_intent i "
        "JOIN quick_scan_attempt_response r ON r.attempt_id=i.native_attempt_id "
        "WHERE i.task_sha256=? AND json_extract(r.receipt_json,'$.attempt_id')=?",
        (task_sha256, sdk_id),
    ).fetchall()
    return tuple(row[0] for row in rows)


def original_task_work_ids(connection: SQLiteReadConnection, task_sha256: str) -> tuple[str, ...]:
    """Read the original task's physical members, including starts without a response."""
    intents = connection.execute(
        "SELECT intent_sha256 FROM quick_scan_research_intent WHERE task_sha256=?",
        (task_sha256,),
    )
    work_ids: dict[str, None] = {}
    for row in intents:
        original = read_original_intent_response(connection, task_sha256, row[0])
        if original is None:
            raise ValueError("original_task_intent_missing")
        work_ids.update(dict.fromkeys(original["work_item_ids"]))
    sessions = connection.execute(
        "SELECT work_item_id,registration_json,registration_sha256 FROM quick_scan_research_session "
        "WHERE json_extract(registration_json,'$.task_sha256')=?",
        (task_sha256,),
    )
    for row in sessions:
        record = json.loads(row[1])
        if (
            sha256(row[1].encode("utf8")).hexdigest() != row[2]
            or record["work_item_id"] != row[0]
            or record["task_sha256"] != task_sha256
        ):
            raise ValueError("original_task_work_binding_changed")
        work_ids[row[0]] = None
    return tuple(work_ids)


def research_intent_links_for_attempt(
    connection: SQLiteReadConnection,
    attempt_id: str,
) -> list[dict]:
    rows = connection.execute(
        "SELECT task_sha256,intent_sha256,request_payload_sha256,binding_sha256 "
        "FROM quick_scan_research_intent WHERE native_attempt_id=?",
        (attempt_id,),
    ).fetchall()
    return [dict(row) for row in rows]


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
