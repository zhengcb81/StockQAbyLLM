"""Prepare, revise and address one native C06 delivery under the original ledger transaction."""

from __future__ import annotations

import hashlib
import sqlite3
import uuid
from collections.abc import Callable
from typing import ContextManager, Optional

from src.interfaces.quick_scan_work_values import WorkConflictError
from src.interfaces.quick_scan_work_values import validate_safe_identifier as _safe
from src.interfaces.quick_scan_work_values import validate_transport_text as _safe_text
from src.storage.c06_observation_repo import assert_complete_observation_binding
from src.storage.delivery_outbox_repo import (
    append_delivery_event,
    consumer_binding_payload,
    read_consumer_binding,
    read_delivery_record,
    read_delivery_row,
)
from src.storage.research_delivery_authority import require_saved_publication_authority
from src.storage.work_checkpoint_query import read_verified_checkpoint
from src.storage.work_item_repo import read_work_item
from src.utils.quick_scan_result_outbox import (
    api_result_outbox_safe_token as _SAFE_TOKEN,
)
from src.utils.quick_scan_result_outbox import (
    canonical_bytes,
    canonical_sha256,
    delivery_key,
    validate_checkpoint_binding,
    validate_delivery_consumer,
    validate_exchange_package,
)


class DeliveryPreparationRepository:
    """Keep each package head, its revision, consumer binding and event atomic."""

    def __init__(
        self,
        transaction: Callable[[], ContextManager[sqlite3.Connection]],
        clock: Callable[[], float],
    ) -> None:
        self.__transaction = transaction
        self.__clock = clock

    def mark_result_delivery_blocked(self, work_item_id: str, reason_code: str) -> dict:
        """Durably record why a completed answer cannot yet form a C06 package."""

        _safe(work_item_id, "work_item_id")
        reason_code = _safe_text(reason_code, "delivery block reason", maximum=160)
        if not _SAFE_TOKEN.fullmatch(reason_code):
            raise ValueError("invalid delivery block reason")
        with self.__transaction() as connection:
            now = self.__clock()
            item = read_work_item(connection, work_item_id)
            if item["status"] != "result_ready":
                raise WorkConflictError("delivery can only be blocked for a result-ready item")
            checkpoint = connection.execute(
                "SELECT 1 FROM answer_checkpoint WHERE work_item_id=?", (work_item_id,)
            ).fetchone()
            if checkpoint is None:
                raise WorkConflictError("result-ready work has no answer checkpoint")
            current = read_delivery_row(connection, work_item_id)
            if current is None:
                delivery_id = "DELIVERY_" + uuid.uuid4().hex
                connection.execute(
                    "INSERT INTO quick_scan_result_delivery "
                    "(delivery_id,work_item_id,state,block_code,created_at,updated_at) "
                    "VALUES (?,?,'blocked',?,?,?)",
                    (delivery_id, work_item_id, reason_code, now, now),
                )
                old_state = None
                event_type = "blocked"
            elif current["state"] == "blocked":
                if current["block_code"] == reason_code:
                    return read_delivery_record(current, connection=connection)
                connection.execute(
                    "UPDATE quick_scan_result_delivery SET block_code=?,updated_at=? "
                    "WHERE delivery_id=? AND state='blocked'",
                    (reason_code, now, current["delivery_id"]),
                )
                delivery_id = current["delivery_id"]
                old_state = "blocked"
                event_type = "blocked"
            else:
                raise WorkConflictError("a prepared delivery cannot be replaced by a block")
            append_delivery_event(
                connection,
                delivery_id,
                event_type,
                old=old_state,
                new="blocked",
                now=now,
                reason_code=reason_code,
            )
            row = connection.execute(
                "SELECT * FROM quick_scan_result_delivery WHERE delivery_id=?",
                (delivery_id,),
            ).fetchone()
            return read_delivery_record(row, connection=connection)

    @staticmethod
    def __insert_revision(
        connection: sqlite3.Connection,
        *,
        work_item_id: str,
        package: dict,
        package_json: str,
        package_bytes_sha256: str,
        item_id: str,
        observation_id: str,
        payload_sha256: str,
        delivery_key_value: str,
        now: float,
        supersedes_revision: Optional[int] = None,
        supersedes_package_id: Optional[str] = None,
    ) -> int:
        """Append one immutable revision; sealing the same bytes is idempotent."""
        existing = connection.execute(
            "SELECT revision FROM quick_scan_delivery_revision "
            "WHERE work_item_id=? AND package_id=?",
            (work_item_id, package["package_id"]),
        ).fetchone()
        if existing is not None:
            return int(existing["revision"])
        head = int(
            connection.execute(
                "SELECT COALESCE(MAX(revision),0) AS head FROM quick_scan_delivery_revision "
                "WHERE work_item_id=?",
                (work_item_id,),
            ).fetchone()["head"]
        )
        revision = head + 1
        if revision == 1:
            if supersedes_revision is not None or supersedes_package_id is not None:
                raise WorkConflictError("the first revision cannot supersede anything")
        elif supersedes_revision != head or not supersedes_package_id:
            raise WorkConflictError("a new revision must supersede the current head")
        connection.execute(
            "INSERT INTO quick_scan_delivery_revision "
            "(revision_id,work_item_id,revision,package_json,package_sha256,"
            "package_bytes_sha256,package_id,item_id,observation_id,payload_sha256,"
            "delivery_key,supersedes_revision,supersedes_package_id,created_at) "
            "VALUES (?,?,?,?,?,?,?,?,?,?,?,?,?,?)",
            (
                f"REVISION_{work_item_id}_{revision}",
                work_item_id,
                revision,
                package_json,
                package["package_sha256"],
                package_bytes_sha256,
                package["package_id"],
                item_id,
                observation_id,
                payload_sha256,
                delivery_key_value,
                supersedes_revision,
                supersedes_package_id,
                now,
            ),
        )
        return revision

    def prepare_result_delivery(
        self,
        work_item_id: str,
        package: dict,
        *,
        publisher_authority: object = None,
        preauthorized_grant: dict | None = None,
    ) -> dict:
        """Seal a complete one-item package supplied by a verified C06 adapter."""

        _safe(work_item_id, "work_item_id")
        validated = validate_exchange_package(package)
        item_data = validated["items"][0]
        package_bytes = canonical_bytes(validated)
        package_json = package_bytes.decode("utf-8")
        package_bytes_sha256 = hashlib.sha256(package_bytes).hexdigest()
        item_id = item_data["item_id"]
        observation_id = item_data["observation_id"]
        payload_sha256 = item_data["payload_sha256"]
        idempotency_key = delivery_key(validated["package_id"], item_id, payload_sha256)
        with self.__transaction() as connection:
            now = self.__clock()
            item = read_work_item(connection, work_item_id)
            if item["status"] != "result_ready":
                raise WorkConflictError("only result-ready work can be exported")
            checkpoint_row = connection.execute(
                "SELECT c.*,w.*,a.attempt_id AS bound_attempt_id "
                "FROM answer_checkpoint c JOIN work_item w USING (work_item_id) "
                "JOIN attempt a ON a.attempt_id=c.attempt_id WHERE c.work_item_id=?",
                (work_item_id,),
            ).fetchone()
            if checkpoint_row is None:
                raise WorkConflictError("result-ready work has no answer checkpoint")
            checkpoint = read_verified_checkpoint(connection, checkpoint_row, validate_status=True)
            if checkpoint["checkpoint_schema_version"] == 3:
                require_saved_publication_authority(
                    checkpoint["payload"]["publication"],
                    publisher_authority,
                    clock=self.__clock,
                    preauthorized_grant=preauthorized_grant,
                )
            # _checkpoint_record has just revalidated these sources against the
            # original sent intent/receipt in this same transaction. Do not let
            # the pure package validator trust an arbitrary checkpoint summary.
            validate_checkpoint_binding(
                validated,
                checkpoint,
                verified_provided_source_urls=tuple(
                    row["source_url"]
                    for row in checkpoint["payload"]["provenance"].get(
                        "provided_context_sources", []
                    )
                ),
            )
            assert_complete_observation_binding(
                connection,
                work_item_id=work_item_id,
                item=dict(item),
                checkpoint=checkpoint,
                package=validated,
            )
            current = read_delivery_row(connection, work_item_id)
            if current is not None and current["package_json"] is not None:
                existing = read_delivery_record(current, connection=connection)
                if existing["package_bytes"] != package_bytes:
                    raise WorkConflictError("quick-scan delivery package is immutable")
                self.__insert_revision(
                    connection,
                    work_item_id=work_item_id,
                    package=validated,
                    package_json=package_json,
                    package_bytes_sha256=package_bytes_sha256,
                    item_id=item_id,
                    observation_id=observation_id,
                    payload_sha256=payload_sha256,
                    delivery_key_value=idempotency_key,
                    now=now,
                )
                return existing
            if current is None:
                delivery_id = "DELIVERY_" + uuid.uuid4().hex
                self.__insert_revision(
                    connection,
                    work_item_id=work_item_id,
                    package=validated,
                    package_json=package_json,
                    package_bytes_sha256=package_bytes_sha256,
                    item_id=item_id,
                    observation_id=observation_id,
                    payload_sha256=payload_sha256,
                    delivery_key_value=idempotency_key,
                    now=now,
                )
                connection.execute(
                    "INSERT INTO quick_scan_result_delivery "
                    "(delivery_id,work_item_id,state,package_json,package_sha256,"
                    "package_bytes_sha256,package_id,item_id,observation_id,payload_sha256,"
                    "delivery_key,created_at,updated_at) "
                    "VALUES (?,?,'ready',?,?,?,?,?,?,?,?,?,?)",
                    (
                        delivery_id,
                        work_item_id,
                        package_json,
                        validated["package_sha256"],
                        package_bytes_sha256,
                        validated["package_id"],
                        item_id,
                        observation_id,
                        payload_sha256,
                        idempotency_key,
                        now,
                        now,
                    ),
                )
                old_state = None
            elif current["state"] == "blocked":
                delivery_id = current["delivery_id"]
                old_state = "blocked"
                self.__insert_revision(
                    connection,
                    work_item_id=work_item_id,
                    package=validated,
                    package_json=package_json,
                    package_bytes_sha256=package_bytes_sha256,
                    item_id=item_id,
                    observation_id=observation_id,
                    payload_sha256=payload_sha256,
                    delivery_key_value=idempotency_key,
                    now=now,
                )
                connection.execute(
                    "UPDATE quick_scan_result_delivery SET state='ready',block_code=NULL,"
                    "package_json=?,package_sha256=?,package_bytes_sha256=?,package_id=?,"
                    "item_id=?,observation_id=?,payload_sha256=?,delivery_key=?,updated_at=? "
                    "WHERE delivery_id=? AND state='blocked'",
                    (
                        package_json,
                        validated["package_sha256"],
                        package_bytes_sha256,
                        validated["package_id"],
                        item_id,
                        observation_id,
                        payload_sha256,
                        idempotency_key,
                        now,
                        delivery_id,
                    ),
                )
            else:
                raise WorkConflictError("quick-scan delivery state cannot accept a new package")
            append_delivery_event(
                connection,
                delivery_id,
                "package_prepared",
                old=old_state,
                new="ready",
                now=now,
            )
            row = connection.execute(
                "SELECT * FROM quick_scan_result_delivery WHERE delivery_id=?",
                (delivery_id,),
            ).fetchone()
            return read_delivery_record(row, connection=connection)

    def supersede_result_delivery(self, work_item_id: str, package: dict) -> dict:
        """Append a new head revision over a sealed-but-not-yet-dispatched package.

        The previous package bytes stay readable in the revision chain and its
        ACK (if any) can never settle the new head. Only a ``ready`` delivery
        may be superseded: ``send_uncertain`` must be reconciled first and a
        terminal delivery is never re-opened or re-sent.
        """

        _safe(work_item_id, "work_item_id")
        validated = validate_exchange_package(package)
        item_data = validated["items"][0]
        package_bytes = canonical_bytes(validated)
        package_json = package_bytes.decode("utf-8")
        package_bytes_sha256 = hashlib.sha256(package_bytes).hexdigest()
        item_id = item_data["item_id"]
        observation_id = item_data["observation_id"]
        payload_sha256 = item_data["payload_sha256"]
        idempotency_key = delivery_key(validated["package_id"], item_id, payload_sha256)
        with self.__transaction() as connection:
            now = self.__clock()
            item = read_work_item(connection, work_item_id)
            if item["status"] != "result_ready":
                raise WorkConflictError("only result-ready work can be superseded")
            checkpoint_row = connection.execute(
                "SELECT c.*,w.*,a.attempt_id AS bound_attempt_id "
                "FROM answer_checkpoint c JOIN work_item w USING (work_item_id) "
                "JOIN attempt a ON a.attempt_id=c.attempt_id WHERE c.work_item_id=?",
                (work_item_id,),
            ).fetchone()
            if checkpoint_row is None:
                raise WorkConflictError("result-ready work has no answer checkpoint")
            checkpoint = read_verified_checkpoint(connection, checkpoint_row, validate_status=True)
            # _checkpoint_record has just revalidated these sources against the
            # original sent intent/receipt in this same transaction. Do not let
            # the pure package validator trust an arbitrary checkpoint summary.
            validate_checkpoint_binding(
                validated,
                checkpoint,
                verified_provided_source_urls=tuple(
                    row["source_url"]
                    for row in checkpoint["payload"]["provenance"].get(
                        "provided_context_sources", []
                    )
                ),
            )
            assert_complete_observation_binding(
                connection,
                work_item_id=work_item_id,
                item=dict(item),
                checkpoint=checkpoint,
                package=validated,
            )
            current = read_delivery_row(connection, work_item_id)
            if current is None or current["package_json"] is None:
                raise WorkConflictError("only a sealed delivery can be superseded")
            existing = read_delivery_record(current, connection=connection)
            if existing["package_bytes"] == package_bytes:
                return {
                    **existing,
                    "revision": self.__head_revision(connection, work_item_id),
                }
            if current["state"] != "ready":
                raise WorkConflictError(
                    "only a ready delivery can be superseded; reconcile or keep history"
                )
            head = self.__head_revision(connection, work_item_id)
            head_row = connection.execute(
                "SELECT package_id FROM quick_scan_delivery_revision "
                "WHERE work_item_id=? AND revision=?",
                (work_item_id, head),
            ).fetchone()
            if head_row is None:
                raise WorkConflictError("delivery revision chain is missing its head")
            self.__insert_revision(
                connection,
                work_item_id=work_item_id,
                package=validated,
                package_json=package_json,
                package_bytes_sha256=package_bytes_sha256,
                item_id=item_id,
                observation_id=observation_id,
                payload_sha256=payload_sha256,
                delivery_key_value=idempotency_key,
                now=now,
                supersedes_revision=head,
                supersedes_package_id=head_row["package_id"],
            )
            connection.execute(
                "UPDATE quick_scan_result_delivery SET package_json=?,package_sha256=?,"
                "package_bytes_sha256=?,package_id=?,item_id=?,observation_id=?,"
                "payload_sha256=?,delivery_key=?,updated_at=? "
                "WHERE delivery_id=? AND state='ready'",
                (
                    package_json,
                    validated["package_sha256"],
                    package_bytes_sha256,
                    validated["package_id"],
                    item_id,
                    observation_id,
                    payload_sha256,
                    idempotency_key,
                    now,
                    current["delivery_id"],
                ),
            )
            append_delivery_event(
                connection,
                current["delivery_id"],
                "package_prepared",
                old="ready",
                new="ready",
                now=now,
                reason_code="revision_superseded",
            )
            row = connection.execute(
                "SELECT * FROM quick_scan_result_delivery WHERE delivery_id=?",
                (current["delivery_id"],),
            ).fetchone()
            return {
                **read_delivery_record(row, connection=connection),
                "revision": head + 1,
                "superseded": True,
                "supersedes_revision": head,
                "supersedes_package_id": head_row["package_id"],
            }

    @staticmethod
    def __head_revision(connection: sqlite3.Connection, work_item_id: str) -> int:
        row = connection.execute(
            "SELECT COALESCE(MAX(revision),0) AS head FROM quick_scan_delivery_revision "
            "WHERE work_item_id=?",
            (work_item_id,),
        ).fetchone()
        return int(row["head"])

    def bind_result_delivery_consumer(
        self,
        work_item_id: str,
        consumer: dict,
        *,
        source_ref: str,
    ) -> dict:
        """Freeze a trusted consumer for this ready delivery head before sending.

        The caller supplies operator configuration or a receiver's public owner
        DTO and its source pointer. Incoming ACKs and generated answers are not
        authority for this API. Rebinding a revision is forbidden; repeating the
        same consumer and source returns the original record, including its time
        and hash. Superseding a package requires a fresh explicit head binding.
        """

        _safe(work_item_id, "work_item_id")
        target = validate_delivery_consumer(consumer)
        source_ref = _safe_text(source_ref, "consumer binding source_ref", maximum=1000)
        with self.__transaction() as connection:
            now = self.__clock()
            row = read_delivery_row(connection, work_item_id)
            if row is None or row["package_json"] is None:
                raise WorkConflictError("consumer binding requires a prepared ready delivery")
            read_delivery_record(row, connection=connection)
            current = read_consumer_binding(connection, row)
            if current is not None:
                if current["consumer"] == target and current["source_ref"] == source_ref:
                    return current
                raise WorkConflictError(
                    "result delivery consumer binding is immutable; cannot retarget"
                )
            if (
                row["state"] != "ready"
                or read_work_item(connection, work_item_id)["status"] != "result_ready"
            ):
                raise WorkConflictError("new consumer binding requires a ready unsent delivery")
            sent = connection.execute(
                "SELECT 1 FROM quick_scan_result_delivery_event WHERE delivery_id=? "
                "AND event_type='send_intent' AND event_id>COALESCE(("
                "SELECT MAX(event_id) FROM quick_scan_result_delivery_event "
                "WHERE delivery_id=? AND event_type='package_prepared'),0) LIMIT 1",
                (row["delivery_id"], row["delivery_id"]),
            ).fetchone()
            if sent is not None:
                raise WorkConflictError("consumer binding cannot be learned after send intent")
            revision = connection.execute(
                "SELECT * FROM quick_scan_delivery_revision WHERE work_item_id=? "
                "ORDER BY revision DESC LIMIT 1",
                (work_item_id,),
            ).fetchone()
            if revision is None or revision["package_id"] != row["package_id"]:
                raise WorkConflictError(
                    "consumer binding requires the current delivery revision head"
                )
            binding = consumer_binding_payload(row, revision, target, source_ref, now)
            binding_sha256 = canonical_sha256(binding)
            connection.execute(
                "INSERT INTO quick_scan_delivery_consumer_binding "
                "(delivery_id,work_item_id,revision_id,revision,package_id,component,namespace,"
                "store_id,source_ref,binding_json,binding_sha256,bound_at) VALUES (?,?,?,?,?,?,?,?,?,?,?,?)",
                (
                    row["delivery_id"],
                    work_item_id,
                    revision["revision_id"],
                    revision["revision"],
                    row["package_id"],
                    target["component"],
                    target["namespace"],
                    target["store_id"],
                    source_ref,
                    canonical_bytes(binding).decode("utf-8"),
                    binding_sha256,
                    now,
                ),
            )
            return {**binding, "binding_sha256": binding_sha256}
