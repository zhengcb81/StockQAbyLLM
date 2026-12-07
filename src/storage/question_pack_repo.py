"""Native frozen question-pack, member and receipt queries."""

from __future__ import annotations

import hashlib
import json
import sqlite3
from typing import Any, Callable, Protocol, Sequence, TypeVar

from src.interfaces.model_resolution import model_resolution_sha256
from src.interfaces.quick_scan_work_values import (
    WorkConflictError,
    quick_scan_receipt_sha256,
)
from src.interfaces.quick_scan_work_values import validate_safe_identifier as _safe
from src.interfaces.quick_scan_work_values import validate_sha256 as _sha256
from src.interfaces.sqlite_reader import SQLiteReadConnection
from src.storage.attempt_repo import response_record

T = TypeVar("T")

_FINGERPRINT_FIELDS = (
    "entity_id",
    "question_id",
    "generation",
    "scope",
    "scope_id",
    "identity_revision",
    "source_binding_version",
    "identity_state",
    "source_binding_ref",
    "source_binding_refs_json",
    "identity_snapshot_sha256",
    "question_fingerprint",
    "routing_fingerprint",
)
COMMON_MEMBER_FIELDS = tuple(
    k
    for k in _FINGERPRINT_FIELDS
    if k not in {"question_id", "question_fingerprint", "routing_fingerprint", "generation"}
)


def canonical_pack(value):
    return json.dumps(
        value, ensure_ascii=False, sort_keys=True, separators=(",", ":"), allow_nan=False
    )


def pack_sha256(value):
    return hashlib.sha256(canonical_pack(value).encode("utf-8")).hexdigest()


def pack_member_fingerprint(item):
    return {key: item[key] for key in _FINGERPRINT_FIELDS}


def read_question_pack(connection, pack_id):
    header = connection.execute(
        "SELECT * FROM quick_scan_question_pack WHERE pack_id=?", (pack_id,)
    ).fetchone()
    if header is None:
        return None
    result = dict(header)
    members = [
        dict(row)
        for row in connection.execute(
            "SELECT * FROM quick_scan_question_pack_member WHERE pack_id=? ORDER BY ordinal",
            (pack_id,),
        )
    ]
    manifest = json.loads(result.pop("manifest_json"))
    expected = [
        {
            k: row[k]
            for k in (
                "ordinal",
                "work_item_id",
                "question_id",
                "attempt_id",
                "lease_epoch",
                "lease_token",
                "fingerprint_json",
            )
        }
        for row in members
    ]
    if (
        manifest != expected
        or pack_sha256(manifest) != result["manifest_sha256"]
        or len(members) != result["member_count"]
        or [row["ordinal"] for row in members] != list(range(len(members)))
    ):
        raise WorkConflictError("question pack immutable membership mismatch")
    result["members"] = members
    result["model_resolution"] = json.loads(result.pop("model_resolution_json"))
    _validate_frozen(connection, result)
    send = connection.execute(
        "SELECT * FROM quick_scan_question_pack_send WHERE pack_id=?", (pack_id,)
    ).fetchone()
    result.update(
        budget_attempt_id=None,
        intent_time=None,
        phase="prepared",
        physical_outcome=None,
        members_uncertain=False,
        execution_receipt=None,
        receipt_sha256=None,
    )
    if send is not None:
        result.update(
            budget_attempt_id=send["budget_attempt_id"],
            intent_time=send["intent_time"],
            phase="send_intent",
        )
    outcome = connection.execute(
        "SELECT * FROM quick_scan_question_pack_outcome WHERE pack_id=?", (pack_id,)
    ).fetchone()
    if outcome is not None:
        frozen_receipt = json.loads(outcome["receipt_json"])
        if quick_scan_receipt_sha256(frozen_receipt) != outcome["receipt_sha256"]:
            raise WorkConflictError("question pack physical receipt hash mismatch")
        result.update(
            physical_outcome=outcome["physical_outcome"],
            members_uncertain=bool(outcome["members_uncertain"]),
            phase=(
                "uncertain"
                if outcome["members_uncertain"] or outcome["physical_outcome"] == "unknown"
                else outcome["physical_outcome"]
            ),
            execution_receipt=json.loads(outcome["receipt_json"]),
            receipt_sha256=outcome["receipt_sha256"],
        )
        physical = connection.execute(
            "SELECT * FROM quick_scan_attempt_response WHERE attempt_id=?",
            (result["budget_attempt_id"],),
        ).fetchone()
        if physical is not None:
            physical_record = response_record(connection, physical)
            if "native_search_events" in physical_record:
                result["native_search_events"] = physical_record["native_search_events"]
                result["execution_receipt"]["web_search_calls"] = physical_record[
                    "native_search_events"
                ]
    return result


def _validate_frozen(connection, pack):
    for key in ("pack_id", "execution_attempt_id", "route_id", "provider", "model_requested"):
        _safe(pack[key], key)
    for key in (
        "prompt_sha256",
        "provider_prompt_sha256",
        "request_payload_sha256",
        "manifest_sha256",
    ):
        _sha256(pack[key], key)
    frozen_resolution_sha = model_resolution_sha256(pack["model_resolution"])
    common = None
    for member in pack["members"]:
        item = connection.execute(
            "SELECT * FROM work_item WHERE work_item_id=?", (member["work_item_id"],)
        ).fetchone()
        attempt = connection.execute(
            "SELECT * FROM attempt WHERE attempt_id=?", (member["attempt_id"],)
        ).fetchone()
        resolution = connection.execute(
            "SELECT policy_sha256 FROM quick_scan_attempt_resolution WHERE attempt_id=?",
            (member["attempt_id"],),
        ).fetchone()
        request_key = "REQ_" + pack_sha256(
            {
                "pack_id": pack["pack_id"],
                "work_item_id": member["work_item_id"],
                "ordinal": member["ordinal"],
                "payload_sha256": pack["request_payload_sha256"],
                "model_resolution": pack["model_resolution"],
            }
        )
        if (
            item is None
            or attempt is None
            or resolution is None
            or member["question_id"] != item["question_id"]
            or item["identity_state"] != "verified"
            or canonical_pack(pack_member_fingerprint(item)) != member["fingerprint_json"]
            or attempt["work_item_id"] != member["work_item_id"]
            or attempt["lease_epoch"] != member["lease_epoch"]
            or attempt["lease_token"] != member["lease_token"]
            or attempt["request_cache_key"] != request_key
            or any(
                attempt[k] != pack[k]
                for k in ("route_id", "provider", "model_requested", "prompt_sha256")
            )
            or resolution["policy_sha256"] != frozen_resolution_sha
        ):
            raise WorkConflictError("question pack frozen request/member identity mismatch")
        actual_common = {k: item[k] for k in COMMON_MEMBER_FIELDS}
        if common is not None and common != actual_common:
            raise WorkConflictError("question pack frozen company/scope mismatch")
        common = actual_common


def validate_pack_records(connection):
    for row in connection.execute("SELECT pack_id FROM quick_scan_question_pack"):
        pack = read_question_pack(connection, row["pack_id"])
        for member in pack["members"]:
            attempt = connection.execute(
                "SELECT * FROM attempt WHERE attempt_id=?", (member["attempt_id"],)
            ).fetchone()
            if attempt is None or attempt["work_item_id"] != member["work_item_id"]:
                raise ValueError("question pack logical attempt mismatch")


class QuestionPackStoragePort(Protocol):
    """Row-level SQLite storage port for the question-pack journal."""

    def find_pack_id_for_attempt(
        self, connection: SQLiteReadConnection, attempt_id: str
    ) -> str | None: ...

    def read_pack_member_attempt(
        self, connection: SQLiteReadConnection, attempt_id: str
    ) -> Any | None: ...

    def has_answer_checkpoint(
        self, connection: SQLiteReadConnection, work_item_id: str
    ) -> bool: ...

    def read_subject_send_receipt_json(
        self, connection: SQLiteReadConnection, attempt_id: str
    ) -> str | None: ...

    def execution_attempt_exists(
        self, connection: SQLiteReadConnection, execution_attempt_id: str
    ) -> bool: ...

    def insert_question_pack(
        self,
        connection: Any,
        *,
        header_values: tuple[Any, ...],
        member_rows: Sequence[dict[str, Any]],
    ) -> None: ...

    def insert_question_pack_send(
        self, connection: Any, pack_id: str, budget_attempt_id: str, now: float
    ) -> None: ...

    def insert_question_pack_outcome(
        self,
        connection: Any,
        *,
        pack_id: str,
        outcome: str,
        members_uncertain: bool,
        receipt_json: str,
        receipt_sha256: str,
        now: float,
    ) -> None: ...

    def read_pack(self, connection: SQLiteReadConnection, pack_id: str) -> dict | None: ...

    def run_read_transaction(self, store: Any, body: Callable[[Any], T]) -> T: ...


def find_pack_id_for_attempt(connection: SQLiteReadConnection, attempt_id: str) -> str | None:
    row = connection.execute(
        "SELECT pack_id FROM quick_scan_question_pack_member WHERE attempt_id=?", (attempt_id,)
    ).fetchone()
    return None if row is None else str(row["pack_id"])


def read_pack_member_attempt(
    connection: SQLiteReadConnection, attempt_id: str
) -> sqlite3.Row | None:
    row: sqlite3.Row | None = connection.execute(
        "SELECT * FROM attempt WHERE attempt_id=?", (attempt_id,)
    ).fetchone()
    return row


def has_answer_checkpoint(connection: SQLiteReadConnection, work_item_id: str) -> bool:
    return (
        connection.execute(
            "SELECT 1 FROM answer_checkpoint WHERE work_item_id=?", (work_item_id,)
        ).fetchone()
        is not None
    )


def read_subject_send_receipt_json(connection: SQLiteReadConnection, attempt_id: str) -> str | None:
    row = connection.execute(
        "SELECT receipt_json FROM quick_scan_subject_send_receipt WHERE attempt_id=?",
        (attempt_id,),
    ).fetchone()
    return None if row is None else str(row["receipt_json"])


def execution_attempt_exists(connection: SQLiteReadConnection, execution_attempt_id: str) -> bool:
    return (
        connection.execute(
            "SELECT 1 FROM quick_scan_question_pack WHERE execution_attempt_id=?",
            (execution_attempt_id,),
        ).fetchone()
        is not None
    )


def insert_question_pack(
    connection: sqlite3.Connection,
    *,
    header_values: tuple[Any, ...],
    member_rows: Sequence[dict[str, Any]],
) -> None:
    pack_id = header_values[0]
    connection.execute(
        "INSERT INTO quick_scan_question_pack VALUES (?,?,?,?,?,?,?,?,?,?,?,?,?)",
        header_values,
    )
    for row in member_rows:
        connection.execute(
            "INSERT INTO quick_scan_question_pack_member VALUES (?,?,?,?,?,?,?,?)",
            (
                pack_id,
                row["ordinal"],
                row["work_item_id"],
                row["question_id"],
                row["attempt_id"],
                row["lease_epoch"],
                row["lease_token"],
                row["fingerprint_json"],
            ),
        )


def insert_question_pack_send(
    connection: sqlite3.Connection, pack_id: str, budget_attempt_id: str, now: float
) -> None:
    connection.execute(
        "INSERT INTO quick_scan_question_pack_send VALUES (?,?,?)",
        (pack_id, budget_attempt_id, now),
    )


def insert_question_pack_outcome(
    connection: sqlite3.Connection,
    *,
    pack_id: str,
    outcome: str,
    members_uncertain: bool,
    receipt_json: str,
    receipt_sha256: str,
    now: float,
) -> None:
    connection.execute(
        "INSERT INTO quick_scan_question_pack_outcome VALUES (?,?,?,?,?,?)",
        (
            pack_id,
            outcome,
            int(members_uncertain),
            receipt_json,
            receipt_sha256,
            now,
        ),
    )


def run_pack_read_transaction(store: Any, body: Callable[[sqlite3.Connection], T]) -> T:
    with store.transaction() as connection:
        return body(connection)


class SQLiteQuestionPackStorage:
    """Default SQLite implementation of :class:`QuestionPackStoragePort`."""

    def find_pack_id_for_attempt(
        self, connection: SQLiteReadConnection, attempt_id: str
    ) -> str | None:
        return find_pack_id_for_attempt(connection, attempt_id)

    def read_pack_member_attempt(
        self, connection: SQLiteReadConnection, attempt_id: str
    ) -> sqlite3.Row | None:
        return read_pack_member_attempt(connection, attempt_id)

    def has_answer_checkpoint(self, connection: SQLiteReadConnection, work_item_id: str) -> bool:
        return has_answer_checkpoint(connection, work_item_id)

    def read_subject_send_receipt_json(
        self, connection: SQLiteReadConnection, attempt_id: str
    ) -> str | None:
        return read_subject_send_receipt_json(connection, attempt_id)

    def execution_attempt_exists(
        self, connection: SQLiteReadConnection, execution_attempt_id: str
    ) -> bool:
        return execution_attempt_exists(connection, execution_attempt_id)

    def insert_question_pack(
        self,
        connection: Any,
        *,
        header_values: tuple[Any, ...],
        member_rows: Sequence[dict[str, Any]],
    ) -> None:
        insert_question_pack(connection, header_values=header_values, member_rows=member_rows)

    def insert_question_pack_send(
        self, connection: Any, pack_id: str, budget_attempt_id: str, now: float
    ) -> None:
        insert_question_pack_send(connection, pack_id, budget_attempt_id, now)

    def insert_question_pack_outcome(
        self,
        connection: Any,
        *,
        pack_id: str,
        outcome: str,
        members_uncertain: bool,
        receipt_json: str,
        receipt_sha256: str,
        now: float,
    ) -> None:
        insert_question_pack_outcome(
            connection,
            pack_id=pack_id,
            outcome=outcome,
            members_uncertain=members_uncertain,
            receipt_json=receipt_json,
            receipt_sha256=receipt_sha256,
            now=now,
        )

    def read_pack(self, connection: SQLiteReadConnection, pack_id: str) -> dict | None:
        result: dict | None = read_question_pack(connection, pack_id)
        return result

    def run_read_transaction(self, store: Any, body: Callable[[Any], T]) -> T:
        return run_pack_read_transaction(store, body)


_QUESTION_PACK_STORAGE = SQLiteQuestionPackStorage()


def question_pack_storage() -> SQLiteQuestionPackStorage:
    return _QUESTION_PACK_STORAGE
