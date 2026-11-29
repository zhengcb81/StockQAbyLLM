"""Owner persistence for original delivery records and committed dispatch transitions."""

from __future__ import annotations

import hashlib
import json
import math
import sqlite3
from dataclasses import dataclass
from typing import Callable, ContextManager, Optional

from src.interfaces.quick_scan_work_values import (
    WorkConflictError,
    validate_safe_identifier,
    validate_transport_text,
)
from src.interfaces.sqlite_reader import SQLiteReadConnection
from src.storage.work_item_repo import mark_work_delivered, read_work_item
from src.utils.quick_scan_result_outbox import (
    api_result_outbox_safe_token as _SAFE_TOKEN,
)
from src.utils.quick_scan_result_outbox import (
    canonical_bytes,
    canonical_sha256,
    delivery_key,
    strict_json_loads,
    validate_delivery_consumer,
    validate_exchange_package,
    validate_import_ack,
)

_DELIVERY_NOT_SENT_REASONS = {
    "connection_refused_before_write",
    "dns_resolution_failed_before_connect",
    "request_body_not_dispatched",
    "caller_cancelled_before_send",
}


def consumer_binding_payload(
    delivery: sqlite3.Row,
    revision: sqlite3.Row,
    consumer: dict,
    source_ref: str,
    bound_at: float,
) -> dict:
    return {
        "schema": "quick-scan-delivery-consumer-binding",
        "schema_version": 1,
        "delivery_id": delivery["delivery_id"],
        "work_item_id": delivery["work_item_id"],
        "revision_id": revision["revision_id"],
        "revision": revision["revision"],
        **{
            key: revision[key]
            for key in (
                "package_id",
                "package_sha256",
                "package_bytes_sha256",
                "item_id",
                "observation_id",
                "payload_sha256",
                "delivery_key",
            )
        },
        "consumer": consumer,
        "source_ref": source_ref,
        "bound_at": bound_at,
    }


def decode_consumer_binding(connection: SQLiteReadConnection, row: sqlite3.Row) -> dict:
    try:
        delivery = connection.execute(
            "SELECT * FROM quick_scan_result_delivery WHERE delivery_id=?",
            (row["delivery_id"],),
        ).fetchone()
        revision = connection.execute(
            "SELECT * FROM quick_scan_delivery_revision WHERE revision_id=?",
            (row["revision_id"],),
        ).fetchone()
        if (
            delivery is None
            or revision is None
            or delivery["work_item_id"] != row["work_item_id"]
            or revision["work_item_id"] != row["work_item_id"]
            or revision["revision"] != row["revision"]
            or revision["package_id"] != row["package_id"]
        ):
            raise ValueError("consumer binding revision mismatch")
        consumer = validate_delivery_consumer(
            {
                "component": row["component"],
                "namespace": row["namespace"],
                "store_id": row["store_id"],
            }
        )
        source_ref = validate_transport_text(
            row["source_ref"], "consumer binding source_ref", maximum=1000
        )
        if (
            source_ref != row["source_ref"]
            or type(row["bound_at"]) not in (int, float)
            or not math.isfinite(row["bound_at"])
        ):
            raise ValueError("consumer binding provenance mismatch")
        binding = strict_json_loads(row["binding_json"])
        expected = consumer_binding_payload(
            delivery, revision, consumer, source_ref, row["bound_at"]
        )
        if (
            binding != expected
            or canonical_bytes(binding).decode("utf-8") != row["binding_json"]
            or canonical_sha256(binding) != row["binding_sha256"]
        ):
            raise ValueError("consumer binding content/hash mismatch")
        return {**binding, "binding_sha256": row["binding_sha256"]}
    except (TypeError, ValueError, KeyError) as error:
        raise ValueError("quick-scan consumer binding is corrupt") from error


def read_consumer_binding(
    connection: SQLiteReadConnection,
    delivery: sqlite3.Row,
    *,
    required: bool = False,
) -> Optional[dict]:
    binding = connection.execute(
        "SELECT b.* FROM quick_scan_delivery_consumer_binding b "
        "JOIN quick_scan_delivery_revision r ON r.revision_id=b.revision_id "
        "WHERE b.delivery_id=? AND r.package_id=? "
        "AND r.revision=(SELECT MAX(revision) FROM quick_scan_delivery_revision WHERE work_item_id=?)",
        (delivery["delivery_id"], delivery["package_id"], delivery["work_item_id"]),
    ).fetchone()
    if binding is None:
        if required:
            raise WorkConflictError("result delivery consumer target binding is missing")
        return None
    result = decode_consumer_binding(connection, binding)
    if any(
        result[key] != delivery[key]
        for key in (
            "package_id",
            "package_sha256",
            "package_bytes_sha256",
            "item_id",
            "observation_id",
            "payload_sha256",
            "delivery_key",
        )
    ):
        raise WorkConflictError("result delivery consumer binding head mismatch")
    return result


def read_delivery_record(
    row: sqlite3.Row,
    *,
    connection: SQLiteReadConnection | None = None,
) -> dict:
    result = dict(row)
    binding = None if connection is None else read_consumer_binding(connection, row)
    result["consumer_binding"] = binding
    if result["package_json"] is not None:
        try:
            package = json.loads(result["package_json"])
            canonical = canonical_bytes(package)
            validated = validate_exchange_package(package)
        except (TypeError, ValueError, json.JSONDecodeError) as error:
            raise ValueError("quick-scan delivery package is invalid") from error
        item = validated["items"][0]
        if (
            canonical.decode("utf-8") != result["package_json"]
            or hashlib.sha256(canonical).hexdigest() != result["package_bytes_sha256"]
            or validated["package_sha256"] != result["package_sha256"]
            or validated["package_id"] != result["package_id"]
            or item["item_id"] != result["item_id"]
            or item["observation_id"] != result["observation_id"]
            or item["payload_sha256"] != result["payload_sha256"]
            or delivery_key(result["package_id"], result["item_id"], result["payload_sha256"])
            != result["delivery_key"]
        ):
            raise ValueError("quick-scan delivery package binding is corrupt")
        result["package"] = validated
        result["package_bytes"] = canonical
    else:
        result["package"] = None
        result["package_bytes"] = None
    if result["state"] == "blocked":
        if not isinstance(result["block_code"], str) or not _SAFE_TOKEN.fullmatch(
            result["block_code"]
        ):
            raise ValueError("quick-scan delivery block reason is invalid")
    if result["ack_json"] is not None:
        try:
            ack = json.loads(result["ack_json"])
            if canonical_bytes(ack).decode("utf-8") != result["ack_json"]:
                raise ValueError("ACK serialization is not canonical")
            if canonical_sha256(ack) != result["ack_sha256"]:
                raise ValueError("ACK hash mismatch")
            validate_import_ack(
                ack,
                result,
                expected_consumer=None if binding is None else binding["consumer"],
            )
            expected_state = (
                "delivered" if ack["status"] in {"accepted", "already_present"} else ack["status"]
            )
            if (
                expected_state != result["state"]
                or ack["consumer"]["store_id"] != result["consumer_store_id"]
            ):
                raise ValueError("ACK outcome does not match delivery terminal state")
        except (TypeError, ValueError, json.JSONDecodeError) as error:
            raise ValueError("quick-scan delivery ACK is invalid") from error
        result["ack"] = ack
    else:
        result["ack"] = None
    return result


def read_result_delivery(connection: SQLiteReadConnection, work_item_id: str) -> dict | None:
    validate_safe_identifier(work_item_id, "work_item_id")
    row = read_delivery_row(connection, work_item_id)
    return None if row is None else read_delivery_record(row, connection=connection)


def read_delivery_row(connection: SQLiteReadConnection, work_item_id: str) -> Optional[sqlite3.Row]:
    row: Optional[sqlite3.Row] = connection.execute(
        "SELECT * FROM quick_scan_result_delivery WHERE work_item_id=?",
        (work_item_id,),
    ).fetchone()
    return row


def append_delivery_event(
    connection: sqlite3.Connection,
    delivery_id: str,
    event_type: str,
    *,
    old: Optional[str],
    new: str,
    now: float,
    reason_code: Optional[str] = None,
    ack_sha256: Optional[str] = None,
) -> None:
    connection.execute(
        "INSERT INTO quick_scan_result_delivery_event "
        "(delivery_id,event_type,from_state,to_state,reason_code,ack_sha256,occurred_at) "
        "VALUES (?,?,?,?,?,?,?)",
        (delivery_id, event_type, old, new, reason_code, ack_sha256, now),
    )


def read_delivery_events(connection: SQLiteReadConnection, work_item_id: str) -> list[dict]:
    validate_safe_identifier(work_item_id, "work_item_id")
    return [
        dict(row)
        for row in connection.execute(
            "SELECT events.* FROM quick_scan_result_delivery_event events "
            "JOIN quick_scan_result_delivery delivery USING (delivery_id) "
            "WHERE delivery.work_item_id=? ORDER BY events.event_id",
            (work_item_id,),
        )
    ]


@dataclass(frozen=True)
class DeliveryBlockProof:
    outbox_sha256: str
    outbox_events_sha256: str


def read_delivery_block_proof(
    connection: SQLiteReadConnection,
    work_item_id: str,
    block_code: str,
    *,
    historical: DeliveryBlockProof | None = None,
) -> DeliveryBlockProof | None:
    """Check current admission or replay a previously verified immutable prefix."""
    delivery = read_delivery_row(connection, work_item_id)
    if delivery is None:
        return None
    events = read_delivery_events(connection, work_item_id)
    if historical is None:
        if (
            delivery["state"] != "blocked"
            or delivery["block_code"] != block_code
            or not events
            or any(event["event_type"] != "blocked" for event in events)
        ):
            return None
        return DeliveryBlockProof(canonical_sha256(dict(delivery)), canonical_sha256(events))

    # The original blocked row had only its IDs, block code and times. Its
    # package/ACK columns were NULL by the native SQLite CHECK constraint.
    # Later diagnostic, preparation and ACK events are real but do not change
    # the exact prefix a prior decision committed. Match the original hashes,
    # so neither a time approximation nor today's state stands in for proof.
    original = dict.fromkeys(delivery.keys())
    original.update(
        delivery_id=delivery["delivery_id"],
        work_item_id=delivery["work_item_id"],
        state="blocked",
        block_code=block_code,
        created_at=delivery["created_at"],
    )
    prefix = hashlib.sha256(b"[")
    for index, event in enumerate(events):
        if event["event_type"] != "blocked":
            break
        if index:
            prefix.update(b",")
        prefix.update(canonical_bytes(event))
        if event["reason_code"] != block_code:
            continue
        original["updated_at"] = event["occurred_at"]
        if canonical_sha256(original) == historical.outbox_sha256:
            candidate = prefix.copy()
            candidate.update(b"]")
            if candidate.hexdigest() == historical.outbox_events_sha256:
                return historical
    return None


class DeliveryDispatchRepository:
    """Persist one original receipt and work item settlement in the same transaction."""

    def __init__(
        self,
        transaction: Callable[[], ContextManager[sqlite3.Connection]],
        clock: Callable[[], float],
        authorize: Callable[[sqlite3.Connection, str, object], None],
    ) -> None:
        self.__transaction = transaction
        self.__clock = clock
        self.__authorize = authorize

    def begin_result_delivery(
        self, work_item_id: str, *, publisher_authority: object = None
    ) -> dict:
        """Commit send intent before returning the exact immutable bytes once."""
        validate_safe_identifier(work_item_id, "work_item_id")
        with self.__transaction() as connection:
            now = self.__clock()
            row = read_delivery_row(connection, work_item_id)
            if row is None or row["state"] != "ready":
                raise WorkConflictError("delivery is not safely dispatchable")
            read_delivery_record(row, connection=connection)
            read_consumer_binding(connection, row, required=True)
            self.__authorize(connection, work_item_id, publisher_authority)
            item = read_work_item(connection, work_item_id)
            if item["status"] != "result_ready":
                raise WorkConflictError("delivery work item is not result-ready")
            changed = connection.execute(
                "UPDATE quick_scan_result_delivery SET state='send_uncertain',updated_at=? "
                "WHERE delivery_id=? AND state='ready'",
                (now, row["delivery_id"]),
            ).rowcount
            if changed != 1:
                raise WorkConflictError("delivery state changed before send intent")
            append_delivery_event(
                connection,
                row["delivery_id"],
                "send_intent",
                old="ready",
                new="send_uncertain",
                now=now,
            )
            result = read_delivery_record(
                connection.execute(
                    "SELECT * FROM quick_scan_result_delivery WHERE delivery_id=?",
                    (row["delivery_id"],),
                ).fetchone(),
                connection=connection,
            )
            result["request_bytes"] = result["package_bytes"]
            result["idempotency_key"] = result["delivery_key"]
            return result

    def confirm_result_delivery_not_sent(self, work_item_id: str, reason_code: str) -> dict:
        """Re-arm only when the transport proves no request bytes were dispatched."""
        validate_safe_identifier(work_item_id, "work_item_id")
        reason_code = validate_transport_text(reason_code, "not-sent reason", maximum=160)
        if reason_code not in _DELIVERY_NOT_SENT_REASONS:
            raise ValueError("invalid not-sent reason")
        with self.__transaction() as connection:
            now = self.__clock()
            row = read_delivery_row(connection, work_item_id)
            if row is None or row["state"] != "send_uncertain":
                raise WorkConflictError("only an uncertain delivery can be confirmed not sent")
            connection.execute(
                "UPDATE quick_scan_result_delivery SET state='ready',updated_at=? "
                "WHERE delivery_id=? AND state='send_uncertain'",
                (now, row["delivery_id"]),
            )
            append_delivery_event(
                connection,
                row["delivery_id"],
                "confirmed_not_sent",
                old="send_uncertain",
                new="ready",
                now=now,
                reason_code=reason_code,
            )
            return read_delivery_record(
                connection.execute(
                    "SELECT * FROM quick_scan_result_delivery WHERE delivery_id=?",
                    (row["delivery_id"],),
                ).fetchone(),
                connection=connection,
            )

    def apply_result_delivery_ack(self, work_item_id: str, ack: dict) -> dict:
        """Persist an exact C06 ACK and mark work delivered in the same transaction."""
        validate_safe_identifier(work_item_id, "work_item_id")
        ack_bytes = canonical_bytes(ack)
        ack_json = ack_bytes.decode("utf-8")
        ack_sha256 = canonical_sha256(ack)
        with self.__transaction() as connection:
            now = self.__clock()
            row = read_delivery_row(connection, work_item_id)
            if row is None or row["package_json"] is None:
                raise WorkConflictError("result delivery package is not prepared")
            if row["state"] in {"delivered", "rejected", "conflict"}:
                current = read_delivery_record(row, connection=connection)
                if current["ack_json"] == ack_json:
                    return current
                raise WorkConflictError("terminal result delivery ACK is immutable")
            binding = read_consumer_binding(connection, row, required=True)
            if binding is None:
                raise WorkConflictError("result delivery consumer binding is missing")
            read_delivery_record(row, connection=connection)
            validate_import_ack(ack, dict(row), expected_consumer=binding["consumer"])
            if row["state"] not in {"ready", "send_uncertain"}:
                raise WorkConflictError("result delivery cannot accept an ACK in this state")
            final_state = {
                "accepted": "delivered",
                "already_present": "delivered",
                "rejected": "rejected",
                "conflict": "conflict",
            }[ack["status"]]
            changed = connection.execute(
                "UPDATE quick_scan_result_delivery SET state=?,ack_json=?,ack_sha256=?,"
                "consumer_store_id=?,updated_at=? WHERE delivery_id=? AND state=?",
                (
                    final_state,
                    ack_json,
                    ack_sha256,
                    ack["consumer"]["store_id"],
                    now,
                    row["delivery_id"],
                    row["state"],
                ),
            ).rowcount
            if changed != 1:
                raise WorkConflictError("result delivery state changed before ACK commit")
            if final_state == "delivered":
                mark_work_delivered(connection, work_item_id, now)
            append_delivery_event(
                connection,
                row["delivery_id"],
                ack["status"],
                old=row["state"],
                new=final_state,
                now=now,
                ack_sha256=ack_sha256,
            )
            return read_delivery_record(
                connection.execute(
                    "SELECT * FROM quick_scan_result_delivery WHERE delivery_id=?",
                    (row["delivery_id"],),
                ).fetchone(),
                connection=connection,
            )
