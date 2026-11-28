"""Durable quick-scan work, normalized answer checkpoints, and transport attempts.

This SQLite store is separate from StockWiki identity authority and stores no
company documents or raw search pages. Checkpoints contain only the validated
answer contract, immutable identity/question fingerprints, and minimal citation
metadata. A caller must still obtain authoritative identity facts from StockWiki.
"""

from __future__ import annotations

import hashlib
import json
import math
import re
import sqlite3
import stat
import threading
import time
import uuid
from contextlib import closing, contextmanager
from dataclasses import dataclass
from pathlib import Path
from typing import Any, Callable, Iterator, Optional, Sequence, cast

from src.core.models import (
    QUICK_SCAN_ANSWER_DESCRIPTION_MAX_CHARS,
    REUSABLE_ANSWER_STATUSES,
)
from src.interfaces.quick_scan_work_values import BINDING_ID as _BINDING_ID
from src.interfaces.quick_scan_work_values import ENTITY_ID as _ENTITY_ID
from src.interfaces.quick_scan_work_values import Lease as Lease
from src.interfaces.quick_scan_work_values import LeaseFencedError as LeaseFencedError
from src.interfaces.quick_scan_work_values import (
    NativeCheckpointReadError,
    ResearchOutputProjectionError,
)
from src.interfaces.quick_scan_work_values import WorkConflictError as WorkConflictError
from src.interfaces.quick_scan_work_values import (
    budget_policy_projection as _budget_policy_projection,
)
from src.interfaces.quick_scan_work_values import (
    canonical_bindings as _canonical_bindings,
)
from src.interfaces.quick_scan_work_values import (
    canonical_native_events as _canonical_native_events,
)
from src.interfaces.quick_scan_work_values import (
    canonical_source_urls as _canonical_source_urls,
)
from src.interfaces.quick_scan_work_values import cost_to_micros as _cost_to_micros
from src.interfaces.quick_scan_work_values import (
    quick_scan_receipt_sha256 as quick_scan_receipt_sha256,
)
from src.interfaces.quick_scan_work_values import (
    sanitize_transport_receipt as _sanitized_receipt,
)
from src.interfaces.quick_scan_work_values import (
    sensitive_query_parameter as _sensitive_query_parameter,
)
from src.interfaces.quick_scan_work_values import validate_safe_identifier as _safe
from src.interfaces.quick_scan_work_values import validate_sha256 as _sha256
from src.interfaces.quick_scan_work_values import validate_timestamp as _timestamp
from src.interfaces.quick_scan_work_values import validate_transport_text as _safe_text
from src.interfaces.sqlite_reader import SQLiteReadConnection
from src.utils.quick_scan_attempt_receipts import resolution_record, response_record
from src.utils.quick_scan_external_journal import DDL_V9_ADDITIONS as _DDL_V9_ADDITIONS
from src.utils.quick_scan_external_journal import (
    DDL_V10_ADDITIONS as _DDL_V10_ADDITIONS,
)
from src.utils.quick_scan_known_outcome_journal import (
    DDL_V19_ADDITIONS as _DDL_V19_ADDITIONS,
)
from src.utils.quick_scan_mcp_journal import DDL_V13_ADDITIONS as _DDL_V13_ADDITIONS
from src.utils.quick_scan_owner_refresh_journal import (
    api_owner_refresh_journal_ddl_v14 as _DDL_V14_ADDITIONS,
)
from src.utils.quick_scan_prepaid_quota import DDL_V21_ADDITIONS as _DDL_V21_ADDITIONS
from src.utils.quick_scan_question_pack_journal import (
    api_question_pack_journal_ddl_v17 as _DDL_V17_ADDITIONS,
)
from src.utils.quick_scan_refresh_admission_journal import (
    DDL_V16_ADDITIONS as _DDL_V16_ADDITIONS,
)
from src.utils.quick_scan_subject_journal import DDL_V15_ADDITIONS as _DDL_V15_ADDITIONS
from src.utils.quick_scan_uncertain_seal import DDL_V20_ADDITIONS as _DDL_V20_ADDITIONS

_MCP_GUARD_OLD = next(
    s
    for s in _DDL_V13_ADDITIONS
    if s.startswith("CREATE TRIGGER quick_scan_mcp_search_insert_guard ")
)
_MCP_GUARD_V21 = _MCP_GUARD_OLD.replace(
    "AND b.status='settled'",
    "AND (b.status='settled' OR EXISTS(SELECT 1 FROM quick_scan_quota_proof qp WHERE qp.budget_attempt_id=b.budget_attempt_id))",
)
_DDL_V21_ADDITIONS += (_MCP_GUARD_V21,)
from src.utils.quick_scan_external_continuation import (
    DDL_V22_ADDITIONS as _DDL_V22_ADDITIONS,
)
from src.utils.quick_scan_owner_budget_continuation import (
    DDL_V24_ADDITIONS as _DDL_V24_ADDITIONS,
)
from src.utils.quick_scan_research_output import (
    api_research_output_ddl_v23 as _DDL_V23_ADDITIONS,
)
from src.utils.quick_scan_research_output import (
    api_research_output_ddl_v27 as _DDL_V27_ADDITIONS,
)

WORK_STORE_API_PROTOCOL = "stockqa.quick_scan_work_store/1.4.0"
SCHEMA_VERSION = 27
# v25 is a table-copy migration, not an additive DDL release; the historical
# fixture helper still asks every later version for its additions tuple.
_DDL_V25_ADDITIONS: tuple[str, ...] = ()
_DDL_V26_ADDITIONS = (
    "ALTER TABLE quick_scan_research_intent ADD COLUMN provided_context_json TEXT",
)
_SECURITY_ID = re.compile(r"^SEC_[A-Za-z0-9_.-]+$")
_SEGMENT_ID = re.compile(r"^SEG_[A-Za-z0-9_-]+$")
_REQUEST_KEY = re.compile(r"^REQ_[a-f0-9]{64}$")
_DELIVERY_NOT_SENT_REASONS = {
    "connection_refused_before_write",
    "dns_resolution_failed_before_connect",
    "request_body_not_dispatched",
    "caller_cancelled_before_send",
}


class BudgetAdmissionError(RuntimeError):
    """A quick-scan dispatch cannot be admitted under its durable policy."""

    def __init__(self, reason: str):
        self.reason = reason
        self.public_code: str | None = None
        super().__init__(reason)

    @classmethod
    def for_rule(cls, code: str):
        """Local policy selected a named rule; external exceptions keep their text private."""
        error = cls(code)
        error.public_code = code
        return error


class BudgetPolicyConflict(ValueError):
    """An immutable budget identity was rebound to an incompatible currency."""


@dataclass(frozen=True)
class SendPermit:
    """Durable intent receipt, not an HTTP one-shot token by itself.

    The future transport hook must consume this for one POST only; merely
    returning a permit cannot prevent a caller from posting twice.
    """

    attempt_id: str
    committed_at: float
    lease_epoch: int


_DDL_V1 = (
    """CREATE TABLE work_item (
        work_item_id TEXT PRIMARY KEY,
        entity_id TEXT NOT NULL,
        question_id TEXT NOT NULL,
        generation INTEGER NOT NULL CHECK (generation >= 1),
        scope TEXT NOT NULL CHECK (scope IN ('entity','security','segment')),
        scope_id TEXT NOT NULL,
        identity_revision INTEGER NOT NULL CHECK (identity_revision >= 1),
        source_binding_version INTEGER NOT NULL CHECK (source_binding_version >= 1),
        identity_state TEXT NOT NULL CHECK (identity_state IN ('provisional','verified')),
        source_binding_ref TEXT NOT NULL,
        source_binding_refs_json TEXT NOT NULL,
        identity_snapshot_sha256 TEXT NOT NULL,
        question_fingerprint TEXT NOT NULL,
        routing_fingerprint TEXT NOT NULL,
        status TEXT NOT NULL CHECK (status IN
            ('pending','leased','uncertain','result_ready','delivered','failed','cancelled')),
        lease_epoch INTEGER NOT NULL DEFAULT 0 CHECK (lease_epoch >= 0),
        lease_token TEXT,
        lease_expires_at REAL,
        uncertain_attempt_id TEXT,
        created_at REAL NOT NULL,
        updated_at REAL NOT NULL,
        UNIQUE (entity_id,question_id,generation,scope,scope_id,
            identity_revision,source_binding_version,identity_state,source_binding_refs_json),
        CHECK ((status='leased' AND lease_token IS NOT NULL AND lease_expires_at IS NOT NULL)
            OR (status!='leased' AND lease_token IS NULL AND lease_expires_at IS NULL))
    )""",
    """CREATE TABLE work_run_ref (
        work_item_id TEXT NOT NULL REFERENCES work_item(work_item_id),
        run_id TEXT NOT NULL,
        scan_id TEXT NOT NULL,
        attached_at REAL NOT NULL,
        PRIMARY KEY (work_item_id,run_id,scan_id)
    )""",
    """CREATE TABLE attempt (
        attempt_id TEXT PRIMARY KEY,
        work_item_id TEXT NOT NULL REFERENCES work_item(work_item_id),
        lease_epoch INTEGER NOT NULL CHECK (lease_epoch >= 1),
        lease_token TEXT NOT NULL,
        ordinal INTEGER NOT NULL CHECK (ordinal >= 1),
        route_id TEXT NOT NULL,
        provider TEXT NOT NULL,
        model_requested TEXT NOT NULL,
        request_cache_key TEXT NOT NULL,
        prompt_sha256 TEXT NOT NULL,
        phase TEXT NOT NULL CHECK (phase IN
            ('prepared','abandoned_unsent','send_intent','confirmed_failure',
             'response_available','uncertain')),
        prepared_at REAL NOT NULL,
        send_intent_at REAL,
        completed_at REAL,
        http_status_code INTEGER,
        request_id TEXT,
        receipt_sha256 TEXT,
        failure_category TEXT,
        provider_error_code TEXT,
        late_receipt_sha256 TEXT,
        UNIQUE (work_item_id,ordinal)
    )""",
    """CREATE TABLE work_event (
        event_id INTEGER PRIMARY KEY AUTOINCREMENT,
        work_item_id TEXT NOT NULL REFERENCES work_item(work_item_id),
        attempt_id TEXT REFERENCES attempt(attempt_id),
        event_type TEXT NOT NULL,
        from_status TEXT,
        to_status TEXT,
        lease_epoch INTEGER NOT NULL,
        occurred_at REAL NOT NULL
    )""",
    "CREATE INDEX work_item_status_expiry_idx ON work_item(status,lease_expires_at)",
    "CREATE INDEX attempt_work_phase_idx ON attempt(work_item_id,phase)",
    "CREATE INDEX attempt_request_cache_key_idx ON attempt(request_cache_key)",
)

_DDL_V2_ADDITIONS = (
    """CREATE TABLE answer_checkpoint (
        checkpoint_id TEXT PRIMARY KEY,
        work_item_id TEXT NOT NULL UNIQUE REFERENCES work_item(work_item_id),
        attempt_id TEXT NOT NULL UNIQUE REFERENCES attempt(attempt_id),
        checkpoint_schema_version INTEGER NOT NULL CHECK (checkpoint_schema_version = 1),
        payload_json TEXT NOT NULL,
        payload_sha256 TEXT NOT NULL CHECK (length(payload_sha256) = 64),
        checkpointed_at REAL NOT NULL
    )""",
    """CREATE TRIGGER answer_checkpoint_no_update
        BEFORE UPDATE ON answer_checkpoint
        BEGIN SELECT RAISE(ABORT,'answer checkpoints are immutable'); END""",
    """CREATE TRIGGER answer_checkpoint_no_delete
        BEFORE DELETE ON answer_checkpoint
        BEGIN SELECT RAISE(ABORT,'answer checkpoints are immutable'); END""",
)

_DDL_V3_ADDITIONS = (
    """CREATE TABLE quick_scan_budget_policy (
        policy_id TEXT PRIMARY KEY,
        policy_version TEXT NOT NULL,
        currency TEXT NOT NULL CHECK (length(currency) = 3),
        pricing_basis TEXT NOT NULL CHECK (pricing_basis IN ('verified_rate_card','user_cap')),
        pricing_ref TEXT,
        max_cost_micros INTEGER NOT NULL CHECK (max_cost_micros > 0),
        max_requests INTEGER NOT NULL CHECK (max_requests > 0),
        max_cost_per_attempt_micros INTEGER NOT NULL
            CHECK (max_cost_per_attempt_micros > 0),
        max_in_flight_total INTEGER NOT NULL CHECK (max_in_flight_total BETWEEN 1 AND 32),
        quota_group_limits_json TEXT NOT NULL,
        route_limits_json TEXT NOT NULL,
        policy_snapshot_sha256 TEXT NOT NULL CHECK (length(policy_snapshot_sha256) = 64),
        updated_at REAL NOT NULL
    )""",
    """CREATE TABLE quick_scan_budget_attempt (
        budget_attempt_id TEXT PRIMARY KEY,
        work_attempt_id TEXT UNIQUE REFERENCES attempt(attempt_id),
        policy_id TEXT NOT NULL REFERENCES quick_scan_budget_policy(policy_id),
        policy_version TEXT NOT NULL,
        route_id TEXT NOT NULL,
        provider TEXT NOT NULL,
        model_requested TEXT NOT NULL,
        quota_group TEXT NOT NULL,
        currency TEXT NOT NULL CHECK (length(currency) = 3),
        pricing_basis TEXT NOT NULL CHECK (pricing_basis IN ('verified_rate_card','user_cap')),
        pricing_ref TEXT,
        reserved_cost_micros INTEGER NOT NULL CHECK (reserved_cost_micros > 0),
        actual_cost_micros INTEGER CHECK (actual_cost_micros >= 0),
        request_counted INTEGER NOT NULL CHECK (request_counted IN (0,1)),
        in_flight INTEGER NOT NULL CHECK (in_flight IN (0,1)),
        cost_source_ref TEXT,
        status TEXT NOT NULL CHECK (status IN
            ('in_flight','response_unpriced','failure_unpriced','outcome_uncertain','settled')),
        http_status_code INTEGER CHECK (http_status_code BETWEEN 100 AND 599),
        created_at REAL NOT NULL,
        send_intent_at REAL NOT NULL,
        completed_at REAL,
        reconciled_at REAL,
        CHECK ((status='settled' AND actual_cost_micros IS NOT NULL
                AND in_flight=0 AND reconciled_at IS NOT NULL)
            OR (status!='settled' AND actual_cost_micros IS NULL
                AND reconciled_at IS NULL))
    )""",
    "CREATE INDEX quick_scan_budget_attempt_policy_idx "
    "ON quick_scan_budget_attempt(policy_id,status,actual_cost_micros)",
    "CREATE INDEX quick_scan_budget_attempt_slots_idx "
    "ON quick_scan_budget_attempt(policy_id,in_flight,quota_group,route_id)",
)

_DDL_V4_ADDITIONS = (
    """CREATE TABLE quick_scan_budget_terminal (
        budget_attempt_id TEXT PRIMARY KEY
            REFERENCES quick_scan_budget_attempt(budget_attempt_id),
        terminal_outcome TEXT NOT NULL CHECK (terminal_outcome IN
            ('completed','confirmed_failure','confirmed_not_sent','unknown','legacy_unverified')),
        settled_at REAL NOT NULL
    )""",
    """CREATE TRIGGER quick_scan_budget_terminal_no_update
        BEFORE UPDATE ON quick_scan_budget_terminal
        BEGIN SELECT RAISE(ABORT,'budget terminal outcomes are immutable'); END""",
    """CREATE TRIGGER quick_scan_budget_terminal_no_delete
        BEFORE DELETE ON quick_scan_budget_terminal
        BEGIN SELECT RAISE(ABORT,'budget terminal outcomes are immutable'); END""",
)

_DDL_V5_ADDITIONS = (
    """CREATE TABLE quick_scan_result_delivery (
        delivery_id TEXT PRIMARY KEY,
        work_item_id TEXT NOT NULL UNIQUE REFERENCES work_item(work_item_id),
        state TEXT NOT NULL CHECK (state IN
            ('blocked','ready','send_uncertain','delivered','rejected','conflict')),
        block_code TEXT,
        package_json TEXT,
        package_sha256 TEXT,
        package_bytes_sha256 TEXT,
        package_id TEXT,
        item_id TEXT,
        observation_id TEXT,
        payload_sha256 TEXT,
        delivery_key TEXT,
        ack_json TEXT,
        ack_sha256 TEXT,
        consumer_store_id TEXT,
        created_at REAL NOT NULL,
        updated_at REAL NOT NULL,
        CHECK (
            (state='blocked' AND block_code IS NOT NULL AND package_json IS NULL
                AND package_sha256 IS NULL AND package_bytes_sha256 IS NULL
                AND package_id IS NULL AND item_id IS NULL
                AND observation_id IS NULL AND payload_sha256 IS NULL AND delivery_key IS NULL
                AND ack_json IS NULL AND ack_sha256 IS NULL AND consumer_store_id IS NULL)
            OR
            (state!='blocked' AND block_code IS NULL AND package_json IS NOT NULL
                AND package_sha256 IS NOT NULL AND length(package_bytes_sha256)=64
                AND package_id IS NOT NULL AND item_id IS NOT NULL
                AND observation_id IS NOT NULL AND payload_sha256 IS NOT NULL
                AND length(delivery_key)=64
                AND ((state IN ('ready','send_uncertain') AND ack_json IS NULL
                        AND ack_sha256 IS NULL AND consumer_store_id IS NULL)
                    OR (state IN ('delivered','rejected','conflict') AND ack_json IS NOT NULL
                        AND length(ack_sha256)=64 AND consumer_store_id IS NOT NULL)))
        )
    )""",
    "CREATE INDEX quick_scan_delivery_state_idx "
    "ON quick_scan_result_delivery(state,updated_at,delivery_id)",
    """CREATE TABLE quick_scan_result_delivery_event (
        event_id INTEGER PRIMARY KEY AUTOINCREMENT,
        delivery_id TEXT NOT NULL REFERENCES quick_scan_result_delivery(delivery_id),
        event_type TEXT NOT NULL CHECK (event_type IN
            ('blocked','package_prepared','send_intent','confirmed_not_sent',
             'accepted','already_present','rejected','conflict')),
        from_state TEXT,
        to_state TEXT NOT NULL CHECK (to_state IN
            ('blocked','ready','send_uncertain','delivered','rejected','conflict')),
        reason_code TEXT,
        ack_sha256 TEXT,
        occurred_at REAL NOT NULL
    )""",
    """CREATE TRIGGER quick_scan_delivery_package_immutable
        BEFORE UPDATE ON quick_scan_result_delivery
        WHEN OLD.package_json IS NOT NULL AND (
            NEW.package_json IS NOT OLD.package_json
            OR NEW.package_sha256 IS NOT OLD.package_sha256
            OR NEW.package_bytes_sha256 IS NOT OLD.package_bytes_sha256
            OR NEW.package_id IS NOT OLD.package_id
            OR NEW.item_id IS NOT OLD.item_id
            OR NEW.observation_id IS NOT OLD.observation_id
            OR NEW.payload_sha256 IS NOT OLD.payload_sha256
            OR NEW.delivery_key IS NOT OLD.delivery_key)
        BEGIN SELECT RAISE(ABORT,'quick-scan delivery package is immutable'); END""",
    """CREATE TRIGGER quick_scan_delivery_state_transition
        BEFORE UPDATE OF state ON quick_scan_result_delivery
        WHEN NOT (
                (OLD.state='blocked' AND NEW.state IN ('blocked','ready'))
                OR (OLD.state='ready' AND NEW.state IN
                    ('send_uncertain','delivered','rejected','conflict'))
                OR (OLD.state='send_uncertain' AND NEW.state IN
                    ('ready','delivered','rejected','conflict')))
            OR (NEW.state IN ('delivered','rejected','conflict') AND NOT COALESCE(
                CASE WHEN json_valid(NEW.ack_json) THEN
                    json_extract(NEW.ack_json,'$.schema_version')='1.0.0'
                    AND json_extract(NEW.ack_json,'$.package_id')=NEW.package_id
                    AND json_extract(NEW.ack_json,'$.item_id')=NEW.item_id
                    AND json_extract(NEW.ack_json,'$.observation_id')=NEW.observation_id
                    AND json_extract(NEW.ack_json,'$.payload_sha256')=NEW.payload_sha256
                    AND json_extract(NEW.ack_json,'$.consumer.component')='StockWiki'
                    AND json_extract(NEW.ack_json,'$.consumer.namespace')='quick_scan'
                    AND json_extract(NEW.ack_json,'$.consumer.store_id')=NEW.consumer_store_id
                    AND (
                        (NEW.state='delivered'
                            AND json_extract(NEW.ack_json,'$.status')
                                IN ('accepted','already_present')
                            AND json_type(NEW.ack_json,'$.error_code')='null')
                        OR (NEW.state='conflict'
                            AND json_extract(NEW.ack_json,'$.status')='conflict'
                            AND json_extract(NEW.ack_json,'$.error_code')
                                ='immutable_key_hash_conflict')
                        OR (NEW.state='rejected'
                            AND json_extract(NEW.ack_json,'$.status')='rejected'
                            AND json_extract(NEW.ack_json,'$.error_code') IN
                                ('unsupported_schema','missing_entity','unknown_question',
                                 'invalid_payload','lineage_violation'))
                    )
                ELSE 0 END,0))
        BEGIN SELECT RAISE(ABORT,'invalid quick-scan delivery state transition'); END""",
    """CREATE TRIGGER quick_scan_delivery_no_delete
        BEFORE DELETE ON quick_scan_result_delivery
        BEGIN SELECT RAISE(ABORT,'quick-scan delivery ledger is immutable'); END""",
    """CREATE TRIGGER quick_scan_delivery_event_no_update
        BEFORE UPDATE ON quick_scan_result_delivery_event
        BEGIN SELECT RAISE(ABORT,'quick-scan delivery events are immutable'); END""",
    """CREATE TRIGGER quick_scan_delivery_event_no_delete
        BEFORE DELETE ON quick_scan_result_delivery_event
        BEGIN SELECT RAISE(ABORT,'quick-scan delivery events are immutable'); END""",
    """CREATE TRIGGER quick_scan_delivery_ack_immutable
        BEFORE UPDATE OF ack_json,ack_sha256,consumer_store_id ON quick_scan_result_delivery
        WHEN OLD.ack_json IS NOT NULL AND (
            NEW.ack_json IS NOT OLD.ack_json
            OR NEW.ack_sha256 IS NOT OLD.ack_sha256
            OR NEW.consumer_store_id IS NOT OLD.consumer_store_id)
        BEGIN SELECT RAISE(ABORT,'quick-scan delivery ACK is immutable'); END""",
)

_DDL_V6_ADDITIONS = (
    # The v5 guard allowed NO package change. v6 keeps the same abort for
    # every rewrite except a deliberate supersede whose new package is already
    # recorded as the head of the append-only revision chain.
    "DROP TRIGGER IF EXISTS quick_scan_delivery_package_immutable",
    """CREATE TRIGGER quick_scan_delivery_package_immutable
        BEFORE UPDATE ON quick_scan_result_delivery
        WHEN OLD.package_json IS NOT NULL AND (
            NEW.package_json IS NOT OLD.package_json
            OR NEW.package_sha256 IS NOT OLD.package_sha256
            OR NEW.package_bytes_sha256 IS NOT OLD.package_bytes_sha256
            OR NEW.package_id IS NOT OLD.package_id
            OR NEW.item_id IS NOT OLD.item_id
            OR NEW.observation_id IS NOT OLD.observation_id
            OR NEW.payload_sha256 IS NOT OLD.payload_sha256
            OR NEW.delivery_key IS NOT OLD.delivery_key)
        BEGIN
            SELECT RAISE(ABORT,'quick-scan delivery package is immutable')
            WHERE NOT EXISTS (
                SELECT 1 FROM quick_scan_delivery_revision r
                WHERE r.work_item_id = OLD.work_item_id
                  AND r.revision = (
                      SELECT MAX(revision) FROM quick_scan_delivery_revision
                      WHERE work_item_id = OLD.work_item_id)
                  AND r.package_sha256 IS NOT OLD.package_sha256
                  AND r.package_json = NEW.package_json
                  AND r.package_sha256 = NEW.package_sha256
                  AND r.package_bytes_sha256 = NEW.package_bytes_sha256
                  AND r.package_id = NEW.package_id
                  AND r.item_id = NEW.item_id
                  AND r.observation_id = NEW.observation_id
                  AND r.payload_sha256 = NEW.payload_sha256
                  AND r.delivery_key = NEW.delivery_key
            );
        END""",
    """CREATE TABLE quick_scan_observation_context (
        context_sha256 TEXT PRIMARY KEY CHECK (length(context_sha256) = 64),
        context_json TEXT NOT NULL,
        created_at REAL NOT NULL
    )""",
    """CREATE TABLE quick_scan_work_context (
        work_item_id TEXT PRIMARY KEY REFERENCES work_item(work_item_id),
        context_sha256 TEXT NOT NULL
            REFERENCES quick_scan_observation_context(context_sha256),
        created_at REAL NOT NULL
    )""",
    """CREATE TABLE quick_scan_standard_answer (
        work_item_id TEXT PRIMARY KEY REFERENCES work_item(work_item_id),
        answer_sha256 TEXT NOT NULL CHECK (length(answer_sha256) = 64),
        answer_json TEXT NOT NULL,
        created_at REAL NOT NULL
    )""",
    """CREATE TABLE quick_scan_delivery_revision (
        revision_id TEXT PRIMARY KEY,
        work_item_id TEXT NOT NULL REFERENCES work_item(work_item_id),
        revision INTEGER NOT NULL CHECK (revision >= 1),
        package_json TEXT NOT NULL,
        package_sha256 TEXT NOT NULL CHECK (length(package_sha256) = 64),
        package_bytes_sha256 TEXT NOT NULL CHECK (length(package_bytes_sha256) = 64),
        package_id TEXT NOT NULL,
        item_id TEXT NOT NULL,
        observation_id TEXT NOT NULL,
        payload_sha256 TEXT NOT NULL,
        delivery_key TEXT NOT NULL,
        supersedes_revision INTEGER,
        supersedes_package_id TEXT,
        created_at REAL NOT NULL,
        UNIQUE (work_item_id, revision),
        UNIQUE (work_item_id, package_id),
        CHECK ((supersedes_revision IS NULL AND supersedes_package_id IS NULL)
            OR (supersedes_revision >= 1 AND supersedes_package_id IS NOT NULL))
    )""",
    "CREATE INDEX quick_scan_delivery_revision_head_idx "
    "ON quick_scan_delivery_revision(work_item_id,revision)",
    """CREATE TRIGGER quick_scan_observation_context_no_update
        BEFORE UPDATE ON quick_scan_observation_context
        BEGIN SELECT RAISE(ABORT,'observation contexts are immutable'); END""",
    """CREATE TRIGGER quick_scan_observation_context_no_delete
        BEFORE DELETE ON quick_scan_observation_context
        BEGIN SELECT RAISE(ABORT,'observation contexts are immutable'); END""",
    """CREATE TRIGGER quick_scan_work_context_no_update
        BEFORE UPDATE ON quick_scan_work_context
        BEGIN SELECT RAISE(ABORT,'work observation context binding is immutable'); END""",
    """CREATE TRIGGER quick_scan_work_context_no_delete
        BEFORE DELETE ON quick_scan_work_context
        BEGIN SELECT RAISE(ABORT,'work observation context binding is immutable'); END""",
    """CREATE TRIGGER quick_scan_standard_answer_no_update
        BEFORE UPDATE ON quick_scan_standard_answer
        BEGIN SELECT RAISE(ABORT,'standard answers are immutable'); END""",
    """CREATE TRIGGER quick_scan_standard_answer_no_delete
        BEFORE DELETE ON quick_scan_standard_answer
        BEGIN SELECT RAISE(ABORT,'standard answers are immutable'); END""",
    """CREATE TRIGGER quick_scan_delivery_revision_no_update
        BEFORE UPDATE ON quick_scan_delivery_revision
        BEGIN SELECT RAISE(ABORT,'delivery revisions are immutable'); END""",
    """CREATE TRIGGER quick_scan_delivery_revision_no_delete
        BEFORE DELETE ON quick_scan_delivery_revision
        BEGIN SELECT RAISE(ABORT,'delivery revisions are immutable'); END""",
)

_DDL_V7_ADDITIONS = (
    # Expected targets are independent of the historical ACK.consumer_store_id.
    # Each immutable revision needs its own explicit, trusted pre-send binding.
    """CREATE TABLE quick_scan_delivery_consumer_binding (
        delivery_id TEXT NOT NULL REFERENCES quick_scan_result_delivery(delivery_id),
        work_item_id TEXT NOT NULL REFERENCES work_item(work_item_id),
        revision_id TEXT NOT NULL UNIQUE REFERENCES quick_scan_delivery_revision(revision_id),
        revision INTEGER NOT NULL CHECK (revision >= 1),
        package_id TEXT NOT NULL,
        component TEXT NOT NULL CHECK (component='StockWiki'),
        namespace TEXT NOT NULL CHECK (namespace='quick_scan'),
        store_id TEXT NOT NULL CHECK (length(store_id) BETWEEN 1 AND 160),
        source_ref TEXT NOT NULL CHECK (length(source_ref) BETWEEN 1 AND 1000),
        binding_json TEXT NOT NULL CHECK (json_valid(binding_json)),
        binding_sha256 TEXT NOT NULL CHECK (length(binding_sha256)=64),
        bound_at REAL NOT NULL,
        PRIMARY KEY (delivery_id,revision)
    )""",
    """CREATE TRIGGER quick_scan_consumer_binding_insert_guard
        BEFORE INSERT ON quick_scan_delivery_consumer_binding
        BEGIN
            SELECT RAISE(ABORT,'invalid quick-scan consumer binding')
            WHERE NOT EXISTS (
                SELECT 1 FROM quick_scan_result_delivery d
                JOIN quick_scan_delivery_revision r USING (work_item_id)
                WHERE d.delivery_id=NEW.delivery_id
                  AND d.work_item_id=NEW.work_item_id AND d.state='ready'
                  AND r.revision_id=NEW.revision_id AND r.revision=NEW.revision
                  AND r.revision=(SELECT MAX(revision) FROM quick_scan_delivery_revision
                      WHERE work_item_id=d.work_item_id)
                  AND r.package_id=d.package_id AND r.package_id=NEW.package_id
                  AND json_extract(NEW.binding_json,'$.schema')='quick-scan-delivery-consumer-binding'
                  AND json_extract(NEW.binding_json,'$.schema_version')=1
                  AND (SELECT COUNT(*) FROM json_each(NEW.binding_json))=16
                  AND (SELECT COUNT(*) FROM json_each(NEW.binding_json,'$.consumer'))=3
                  AND json_extract(NEW.binding_json,'$.delivery_id')=NEW.delivery_id
                  AND json_extract(NEW.binding_json,'$.work_item_id')=NEW.work_item_id
                  AND json_extract(NEW.binding_json,'$.revision_id')=NEW.revision_id
                  AND json_extract(NEW.binding_json,'$.revision')=NEW.revision
                  AND json_extract(NEW.binding_json,'$.package_id')=r.package_id
                  AND json_extract(NEW.binding_json,'$.package_sha256')=r.package_sha256
                  AND json_extract(NEW.binding_json,'$.package_bytes_sha256')=r.package_bytes_sha256
                  AND json_extract(NEW.binding_json,'$.item_id')=r.item_id
                  AND json_extract(NEW.binding_json,'$.observation_id')=r.observation_id
                  AND json_extract(NEW.binding_json,'$.payload_sha256')=r.payload_sha256
                  AND json_extract(NEW.binding_json,'$.delivery_key')=r.delivery_key
                  AND json_extract(NEW.binding_json,'$.consumer.component')=NEW.component
                  AND json_extract(NEW.binding_json,'$.consumer.namespace')=NEW.namespace
                  AND json_extract(NEW.binding_json,'$.consumer.store_id')=NEW.store_id
                  AND json_extract(NEW.binding_json,'$.source_ref')=NEW.source_ref
                  AND json_extract(NEW.binding_json,'$.bound_at')=NEW.bound_at
                  AND NOT EXISTS (
                      SELECT 1 FROM quick_scan_result_delivery_event e
                      WHERE e.delivery_id=d.delivery_id AND e.event_type='send_intent'
                        AND e.event_id>COALESCE((
                            SELECT MAX(event_id) FROM quick_scan_result_delivery_event
                            WHERE delivery_id=d.delivery_id AND event_type='package_prepared'),0))
            );
        END""",
    """CREATE TRIGGER quick_scan_consumer_binding_no_update
        BEFORE UPDATE ON quick_scan_delivery_consumer_binding
        BEGIN SELECT RAISE(ABORT,'quick-scan consumer bindings are immutable'); END""",
    """CREATE TRIGGER quick_scan_consumer_binding_no_delete
        BEFORE DELETE ON quick_scan_delivery_consumer_binding
        BEGIN SELECT RAISE(ABORT,'quick-scan consumer bindings are immutable'); END""",
    """CREATE TRIGGER quick_scan_delivery_consumer_guard
        BEFORE UPDATE OF state,ack_json,consumer_store_id ON quick_scan_result_delivery
        WHEN OLD.state NOT IN ('delivered','rejected','conflict')
          AND NEW.state IN ('send_uncertain','delivered','rejected','conflict')
        BEGIN
            SELECT RAISE(ABORT,'invalid quick-scan consumer binding: missing or mismatched')
            WHERE NOT EXISTS (
                SELECT 1 FROM quick_scan_delivery_consumer_binding b
                JOIN quick_scan_delivery_revision r ON r.revision_id=b.revision_id
                WHERE b.delivery_id=NEW.delivery_id AND b.work_item_id=NEW.work_item_id
                  AND b.revision=r.revision AND b.package_id=NEW.package_id
                  AND r.package_id=NEW.package_id AND r.package_sha256=NEW.package_sha256
                  AND r.package_bytes_sha256=NEW.package_bytes_sha256
                  AND r.revision=(SELECT MAX(revision) FROM quick_scan_delivery_revision
                      WHERE work_item_id=NEW.work_item_id)
                  AND (NEW.state='send_uncertain' OR (
                      json_extract(NEW.ack_json,'$.consumer.component')=b.component
                      AND json_extract(NEW.ack_json,'$.consumer.namespace')=b.namespace
                      AND json_extract(NEW.ack_json,'$.consumer.store_id')=b.store_id
                      AND NEW.consumer_store_id=b.store_id))
            );
        END""",
)

_DDL_V8_ADDITIONS = (
    """CREATE TABLE quick_scan_attempt_resolution (
        attempt_id TEXT PRIMARY KEY,
        work_attempt_id TEXT UNIQUE REFERENCES attempt(attempt_id),
        budget_attempt_id TEXT UNIQUE REFERENCES quick_scan_budget_attempt(budget_attempt_id),
        model_requested TEXT NOT NULL,
        policy_json TEXT NOT NULL,
        policy_sha256 TEXT NOT NULL CHECK(length(policy_sha256)=64),
        prepared_at REAL NOT NULL,
        CHECK ((work_attempt_id IS NOT NULL AND budget_attempt_id IS NULL)
            OR (work_attempt_id IS NULL AND budget_attempt_id IS NOT NULL))
    )""",
    """CREATE TRIGGER quick_scan_resolution_insert_guard
        BEFORE INSERT ON quick_scan_attempt_resolution
        BEGIN
            SELECT RAISE(ABORT,'invalid frozen model resolution') WHERE NOT (
                (NEW.work_attempt_id=NEW.attempt_id AND EXISTS (
                    SELECT 1 FROM attempt WHERE attempt_id=NEW.work_attempt_id
                    AND model_requested=NEW.model_requested AND phase='prepared'))
                OR (NEW.budget_attempt_id=NEW.attempt_id AND EXISTS (
                    SELECT 1 FROM quick_scan_budget_attempt WHERE budget_attempt_id=NEW.budget_attempt_id
                    AND model_requested=NEW.model_requested AND work_attempt_id IS NULL
                    AND status='in_flight')));
        END""",
    """CREATE TRIGGER quick_scan_resolution_no_update BEFORE UPDATE ON quick_scan_attempt_resolution
        BEGIN SELECT RAISE(ABORT,'model resolutions are immutable'); END""",
    """CREATE TRIGGER quick_scan_resolution_no_delete BEFORE DELETE ON quick_scan_attempt_resolution
        BEGIN SELECT RAISE(ABORT,'model resolutions are immutable'); END""",
    """CREATE TABLE quick_scan_attempt_response (
        attempt_id TEXT PRIMARY KEY REFERENCES quick_scan_attempt_resolution(attempt_id),
        receipt_json TEXT NOT NULL,
        receipt_sha256 TEXT NOT NULL CHECK(length(receipt_sha256)=64),
        response_sha256 TEXT NOT NULL CHECK(length(response_sha256)=64),
        provider TEXT NOT NULL,
        protocol TEXT NOT NULL,
        model_requested TEXT NOT NULL,
        model_resolved TEXT,
        response_id TEXT,
        provider_attempt_id TEXT NOT NULL,
        recorded_at REAL NOT NULL
    )""",
    """CREATE TRIGGER quick_scan_response_insert_guard BEFORE INSERT ON quick_scan_attempt_response
        BEGIN SELECT RAISE(ABORT,'invalid durable model response') WHERE NOT EXISTS (
            SELECT 1 FROM quick_scan_attempt_resolution r
            WHERE r.attempt_id=NEW.attempt_id AND r.model_requested=NEW.model_requested
            AND ((r.work_attempt_id IS NOT NULL AND EXISTS (
                SELECT 1 FROM attempt a WHERE a.attempt_id=r.work_attempt_id
                AND (a.phase='send_intent' OR (a.phase='uncertain' AND a.late_receipt_sha256=NEW.receipt_sha256))))
                OR (r.budget_attempt_id IS NOT NULL AND EXISTS (
                SELECT 1 FROM quick_scan_budget_attempt b WHERE b.budget_attempt_id=r.budget_attempt_id
                AND b.status='in_flight')))); END""",
    """CREATE TRIGGER quick_scan_response_no_update BEFORE UPDATE ON quick_scan_attempt_response
        BEGIN SELECT RAISE(ABORT,'model responses are immutable'); END""",
    """CREATE TRIGGER quick_scan_response_no_delete BEFORE DELETE ON quick_scan_attempt_response
        BEGIN SELECT RAISE(ABORT,'model responses are immutable'); END""",
)

_DDL_CHECKPOINT_V11 = _DDL_V2_ADDITIONS[0].replace(
    "CHECK (checkpoint_schema_version = 1)",
    "CHECK (checkpoint_schema_version IN (1,2))",
)

_DDL_CHECKPOINT_V25 = _DDL_CHECKPOINT_V11.replace("IN (1,2)", "IN (1,2,3)")

# Preserve the historical receipt hash recipe. Native event metadata has its
# own immutable binding to the actual HTTP response, never fabricated at resume.
_DDL_V12_ADDITIONS = (
    """CREATE TABLE quick_scan_native_search_events (
        attempt_id TEXT PRIMARY KEY REFERENCES quick_scan_attempt_response(attempt_id),
        native_receipt_sha256 TEXT NOT NULL CHECK(length(native_receipt_sha256)=64),
        response_sha256 TEXT NOT NULL CHECK(length(response_sha256)=64),
        events_json TEXT NOT NULL CHECK(length(events_json)<=60000),
        events_sha256 TEXT NOT NULL CHECK(length(events_sha256)=64)
    )""",
    """CREATE TRIGGER quick_scan_native_events_insert_guard BEFORE INSERT ON quick_scan_native_search_events
        BEGIN SELECT RAISE(ABORT,'native events without matching HTTP response') WHERE NOT EXISTS (
            SELECT 1 FROM quick_scan_attempt_response r WHERE r.attempt_id=NEW.attempt_id
            AND r.receipt_sha256=NEW.native_receipt_sha256 AND r.response_sha256=NEW.response_sha256); END""",
    """CREATE TRIGGER quick_scan_native_events_no_update BEFORE UPDATE ON quick_scan_native_search_events
        BEGIN SELECT RAISE(ABORT,'native events are immutable'); END""",
    """CREATE TRIGGER quick_scan_native_events_no_delete BEFORE DELETE ON quick_scan_native_search_events
        BEGIN SELECT RAISE(ABORT,'native events are immutable'); END""",
)

_DDL_V18_ADDITIONS = (
    """CREATE TRIGGER quick_scan_work_event_no_update BEFORE UPDATE ON work_event
        BEGIN SELECT RAISE(ABORT,'work events are immutable'); END""",
    """CREATE TRIGGER quick_scan_work_event_no_delete BEFORE DELETE ON work_event
        BEGIN SELECT RAISE(ABORT,'work events are immutable'); END""",
)

_DDL = (
    _DDL_V1
    + (_DDL_CHECKPOINT_V25,)
    + _DDL_V2_ADDITIONS[1:]
    + _DDL_V3_ADDITIONS
    + _DDL_V4_ADDITIONS
    + _DDL_V5_ADDITIONS
    + _DDL_V6_ADDITIONS
    + _DDL_V7_ADDITIONS
    + _DDL_V8_ADDITIONS
    + _DDL_V9_ADDITIONS
    + _DDL_V10_ADDITIONS
    + _DDL_V12_ADDITIONS
    + tuple(s for s in _DDL_V13_ADDITIONS if s != _MCP_GUARD_OLD)
    + _DDL_V14_ADDITIONS
    + _DDL_V15_ADDITIONS
    + _DDL_V16_ADDITIONS
    + _DDL_V17_ADDITIONS
    + _DDL_V18_ADDITIONS
    + _DDL_V19_ADDITIONS
    + _DDL_V20_ADDITIONS
    + _DDL_V21_ADDITIONS
    + _DDL_V22_ADDITIONS
    + _DDL_V23_ADDITIONS
    + _DDL_V24_ADDITIONS
    + _DDL_V26_ADDITIONS
    + _DDL_V27_ADDITIONS
)


def _positive_number(value: object, label: str, *, maximum: float) -> float:
    if type(value) is not int and type(value) is not float:
        raise ValueError(f"invalid {label}")
    if not math.isfinite(value):
        raise ValueError(f"invalid {label}")
    number = float(value)
    if number <= 0 or number > maximum:
        raise ValueError(f"invalid {label}")
    return number


def _normalized_sql(value: str) -> str:
    return " ".join(value.split())


#: The exact field set of the historical COMPACT v1 observation. A package
#: whose observation carries anything else claims to be a complete C06
#: Observation and must be rebuilt byte-for-byte from the durable side tables.
_COMPACT_OBSERVATION_FIELDS = frozenset(
    {
        "observation_id",
        "entity_id",
        "question_id",
        "scope",
        "security_id",
        "segment_id",
        "answer",
        "execution",
    }
)


def _unmapped_run_scan_pairs(context: dict, refs) -> set:
    """Frozen run/scan label pairs of ``context`` that ``refs`` does not map.

    The ONE run/scan mapping rule, shared by the seal block path and the
    prepare/supersede write path: every owner-frozen (run_id, scan_id) pair of
    the durable context must already appear in this work item's durable
    ``work_run_ref`` rows. Never re-labelled, never invented.
    """
    pairs = {
        (question["metadata"]["run_id"], question["metadata"]["scan_id"])
        for question in context["questions"].values()
    }
    return pairs - set(refs)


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


READ_ONLY_SCHEMA_VERSIONS = frozenset({18, 22, 23, 24, 25, SCHEMA_VERSION})


class ReadOnlySQLiteEngine:
    """Own a native read snapshot or use the original owner's transaction on loan."""

    def __init__(self, path: Path) -> None:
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

    @staticmethod
    def __validate(connection: sqlite3.Connection) -> None:
        version = connection.execute("PRAGMA user_version").fetchone()[0]
        if version not in READ_ONLY_SCHEMA_VERSIONS:
            raise ValueError("refresh_executor_schema_unavailable")
        WorkLedgerReadQueries.validate_schema(
            connection, schema_version=version, audit_records=False
        )

    def __open(self) -> sqlite3.Connection:
        # mode=ro can see committed WAL state. immutable=1 would lose that state.
        connection = sqlite3.connect(self.path.as_uri() + "?mode=ro", uri=True, timeout=5)
        try:
            connection.row_factory = sqlite3.Row
            connection.execute("PRAGMA query_only=ON")
            return connection
        except BaseException:
            connection.close()
            raise

    def connect(self) -> _Borrowed:
        source = self.__connection
        if isinstance(source, _Borrowed):
            return source._read_loan()
        if source is not None:
            return _Borrowed(source, writer_loan=self.__writer_loan)
        connection = self.__open()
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
        with closing(self.__open()) as connection:
            connection.execute("BEGIN")
            self.__validate(connection)
            self.__connection = connection
            try:
                with closing(self.connect()) as reader:
                    yield reader
            finally:
                self.__connection = None
                connection.rollback()


class WorkLedgerReadQueries:
    """Work, budget and receipt queries over a connection capability.

    Both adapters use the same query code and schema. Only QuickScanWorkStore
    retains initialization, migrations, mutation and writer transactions.
    """

    def __init__(self, open_query_connection: Callable[[], sqlite3.Connection | _Borrowed]) -> None:
        self.__open_query_connection = open_query_connection

    _response_record = staticmethod(response_record)
    _resolution_record = staticmethod(resolution_record)

    @staticmethod
    def _schema_objects(connection: SQLiteReadConnection) -> dict[tuple[str, str], str]:
        rows = connection.execute(
            "SELECT type,name,sql FROM sqlite_master "
            "WHERE name NOT LIKE 'sqlite_%' AND type IN ('table','index','view','trigger')"
        ).fetchall()
        return {(row["type"], row["name"]): row["sql"] for row in rows}

    @classmethod
    def _validate_schema(
        cls,
        connection: SQLiteReadConnection,
        *,
        schema_version: int = SCHEMA_VERSION,
        audit_records: bool = True,
    ) -> None:
        """Check exact layout; deep record auditing remains the writer default.

        Read-only previews inspect their requested rows and live budget in the
        same transaction. They do not re-audit every historical answer/package.
        """
        actual = cls._schema_objects(connection)
        expected = {
            ("table", "work_item"): _DDL_V1[0],
            ("table", "work_run_ref"): _DDL_V1[1],
            ("table", "attempt"): _DDL_V1[2],
            ("table", "work_event"): _DDL_V1[3],
            ("index", "work_item_status_expiry_idx"): _DDL_V1[4],
            ("index", "attempt_work_phase_idx"): _DDL_V1[5],
            ("index", "attempt_request_cache_key_idx"): _DDL_V1[6],
        }
        if schema_version >= 2:
            expected.update(
                {
                    ("table", "answer_checkpoint"): (
                        _DDL_CHECKPOINT_V25
                        if schema_version >= 25
                        else (_DDL_CHECKPOINT_V11 if schema_version >= 11 else _DDL_V2_ADDITIONS[0])
                    ),
                    ("trigger", "answer_checkpoint_no_update"): _DDL_V2_ADDITIONS[1],
                    ("trigger", "answer_checkpoint_no_delete"): _DDL_V2_ADDITIONS[2],
                }
            )
        if schema_version >= 3:
            expected.update(
                {
                    ("table", "quick_scan_budget_policy"): _DDL_V3_ADDITIONS[0],
                    ("table", "quick_scan_budget_attempt"): _DDL_V3_ADDITIONS[1],
                    (
                        "index",
                        "quick_scan_budget_attempt_policy_idx",
                    ): _DDL_V3_ADDITIONS[2],
                    ("index", "quick_scan_budget_attempt_slots_idx"): _DDL_V3_ADDITIONS[3],
                }
            )
        if schema_version >= 4:
            expected.update(
                {
                    ("table", "quick_scan_budget_terminal"): _DDL_V4_ADDITIONS[0],
                    (
                        "trigger",
                        "quick_scan_budget_terminal_no_update",
                    ): _DDL_V4_ADDITIONS[1],
                    (
                        "trigger",
                        "quick_scan_budget_terminal_no_delete",
                    ): _DDL_V4_ADDITIONS[2],
                }
            )
        if schema_version >= 5:
            expected.update(
                {
                    ("table", "quick_scan_result_delivery"): _DDL_V5_ADDITIONS[0],
                    ("index", "quick_scan_delivery_state_idx"): _DDL_V5_ADDITIONS[1],
                    ("table", "quick_scan_result_delivery_event"): _DDL_V5_ADDITIONS[2],
                    (
                        "trigger",
                        "quick_scan_delivery_package_immutable",
                    ): (_DDL_V6_ADDITIONS[1] if schema_version >= 6 else _DDL_V5_ADDITIONS[3]),
                    (
                        "trigger",
                        "quick_scan_delivery_state_transition",
                    ): _DDL_V5_ADDITIONS[4],
                    ("trigger", "quick_scan_delivery_no_delete"): _DDL_V5_ADDITIONS[5],
                    (
                        "trigger",
                        "quick_scan_delivery_event_no_update",
                    ): _DDL_V5_ADDITIONS[6],
                    (
                        "trigger",
                        "quick_scan_delivery_event_no_delete",
                    ): _DDL_V5_ADDITIONS[7],
                    ("trigger", "quick_scan_delivery_ack_immutable"): _DDL_V5_ADDITIONS[8],
                }
            )
        elif schema_version not in {1, 2, 3, 4}:
            raise ValueError("unsupported quick-scan work database schema version")
        if schema_version >= 6:
            expected.update(
                {
                    ("table", "quick_scan_observation_context"): _DDL_V6_ADDITIONS[2],
                    ("table", "quick_scan_work_context"): _DDL_V6_ADDITIONS[3],
                    ("table", "quick_scan_standard_answer"): _DDL_V6_ADDITIONS[4],
                    ("table", "quick_scan_delivery_revision"): _DDL_V6_ADDITIONS[5],
                    (
                        "index",
                        "quick_scan_delivery_revision_head_idx",
                    ): _DDL_V6_ADDITIONS[6],
                    (
                        "trigger",
                        "quick_scan_observation_context_no_update",
                    ): _DDL_V6_ADDITIONS[7],
                    (
                        "trigger",
                        "quick_scan_observation_context_no_delete",
                    ): _DDL_V6_ADDITIONS[8],
                    ("trigger", "quick_scan_work_context_no_update"): _DDL_V6_ADDITIONS[9],
                    ("trigger", "quick_scan_work_context_no_delete"): _DDL_V6_ADDITIONS[10],
                    (
                        "trigger",
                        "quick_scan_standard_answer_no_update",
                    ): _DDL_V6_ADDITIONS[11],
                    (
                        "trigger",
                        "quick_scan_standard_answer_no_delete",
                    ): _DDL_V6_ADDITIONS[12],
                    (
                        "trigger",
                        "quick_scan_delivery_revision_no_update",
                    ): _DDL_V6_ADDITIONS[13],
                    (
                        "trigger",
                        "quick_scan_delivery_revision_no_delete",
                    ): _DDL_V6_ADDITIONS[14],
                }
            )
        if schema_version >= 7:
            expected.update(
                {
                    (
                        "table",
                        "quick_scan_delivery_consumer_binding",
                    ): _DDL_V7_ADDITIONS[0],
                    (
                        "trigger",
                        "quick_scan_consumer_binding_insert_guard",
                    ): _DDL_V7_ADDITIONS[1],
                    (
                        "trigger",
                        "quick_scan_consumer_binding_no_update",
                    ): _DDL_V7_ADDITIONS[2],
                    (
                        "trigger",
                        "quick_scan_consumer_binding_no_delete",
                    ): _DDL_V7_ADDITIONS[3],
                    (
                        "trigger",
                        "quick_scan_delivery_consumer_guard",
                    ): _DDL_V7_ADDITIONS[4],
                }
            )
        if schema_version >= 8:
            for statement in _DDL_V8_ADDITIONS:
                match = re.match(r"CREATE (TABLE|TRIGGER) ([A-Za-z_]+)", statement)
                if match is None:
                    raise ValueError("quick-scan work database schema mismatch")
                expected[(match[1].lower(), match[2])] = statement
        if schema_version >= 9:
            for statement in _DDL_V9_ADDITIONS:
                match = re.match(r"CREATE (TABLE|TRIGGER) ([A-Za-z_]+)", statement)
                if match is None:
                    raise ValueError("quick-scan work database schema mismatch")
                expected[(match[1].lower(), match[2])] = statement
        if schema_version >= 10:
            for statement in _DDL_V10_ADDITIONS:
                match = re.match(r"CREATE (TABLE|TRIGGER) ([A-Za-z_]+)", statement)
                if match is None:
                    raise ValueError("quick-scan work database schema mismatch")
                expected[(match[1].lower(), match[2])] = statement
        if schema_version >= 12:
            for statement in _DDL_V12_ADDITIONS:
                match = re.match(r"CREATE (TABLE|TRIGGER) ([A-Za-z_]+)", statement)
                if match is None:
                    raise ValueError("quick-scan work database schema mismatch")
                expected[(match[1].lower(), match[2])] = statement
        if schema_version >= 13:
            for statement in _DDL_V13_ADDITIONS:
                match = re.match(r"CREATE (TABLE|TRIGGER) ([A-Za-z_]+)", statement)
                if match is None:
                    raise ValueError("quick-scan work database schema mismatch")
                expected[(match[1].lower(), match[2])] = statement
        if schema_version >= 14:
            for statement in _DDL_V14_ADDITIONS:
                match = re.match(r"CREATE (TABLE|TRIGGER) ([A-Za-z_]+)", statement)
                if match is None:
                    raise ValueError("quick-scan work database schema mismatch")
                expected[(match[1].lower(), match[2])] = statement
        if schema_version >= 15:
            for statement in _DDL_V15_ADDITIONS:
                match = re.match(r"CREATE (TABLE|TRIGGER) ([A-Za-z_]+)", statement)
                if match is None:
                    raise ValueError("quick-scan work database schema mismatch")
                expected[(match[1].lower(), match[2])] = statement
        if schema_version >= 16:
            for statement in _DDL_V16_ADDITIONS:
                match = re.match(r"CREATE (TABLE|TRIGGER) ([A-Za-z_]+)", statement)
                if match is None:
                    raise ValueError("quick-scan work database schema mismatch")
                expected[(match[1].lower(), match[2])] = statement
        if schema_version >= 17:
            for statement in _DDL_V17_ADDITIONS:
                match = re.match(r"CREATE (TABLE|TRIGGER) ([A-Za-z_]+)", statement)
                if match is None:
                    raise ValueError("quick-scan work database schema mismatch")
                expected[(match[1].lower(), match[2])] = statement
        if schema_version >= 18:
            for statement in _DDL_V18_ADDITIONS:
                match = re.match(r"CREATE (TABLE|TRIGGER) ([A-Za-z_]+)", statement)
                if match is None:
                    raise ValueError("quick-scan work database schema mismatch")
                expected[(match[1].lower(), match[2])] = statement
        if schema_version >= 19:
            for statement in _DDL_V19_ADDITIONS:
                match = re.match(r"CREATE (TABLE|TRIGGER) ([A-Za-z_]+)", statement)
                if match is None:
                    raise ValueError("quick-scan work database schema mismatch")
                expected[(match[1].lower(), match[2])] = statement
        if schema_version >= 20:
            for statement in _DDL_V20_ADDITIONS:
                match = re.match(r"CREATE (TABLE|TRIGGER) ([A-Za-z_]+)", statement)
                if match is None:
                    raise ValueError("quick-scan work database schema mismatch")
                expected[(match[1].lower(), match[2])] = statement
        if schema_version >= 21:
            for statement in _DDL_V21_ADDITIONS:
                match = re.match(r"CREATE (TABLE|TRIGGER) ([A-Za-z_]+)", statement)
                if match is None:
                    raise ValueError("quota schema mismatch")
                expected[(match[1].lower(), match[2])] = statement
        if schema_version >= 22:
            for statement in _DDL_V22_ADDITIONS:
                match = re.match(r"CREATE (TABLE|TRIGGER) ([A-Za-z_]+)", statement)
                if match is None:
                    raise ValueError("quick-scan work database schema mismatch")
                expected[(match[1].lower(), match[2])] = statement
        if schema_version >= 23:
            for statement in _DDL_V23_ADDITIONS:
                match = re.match(r"CREATE (TABLE|TRIGGER) ([A-Za-z_]+)", statement)
                if match is None:
                    raise ValueError("research output schema mismatch")
                expected[(match[1].lower(), match[2])] = statement
        if schema_version >= 24:
            for statement in _DDL_V24_ADDITIONS:
                match = re.match(r"CREATE (TABLE|TRIGGER) ([A-Za-z_]+)", statement)
                if match is None:
                    raise ValueError("owner exposure schema mismatch")
                expected[(match[1].lower(), match[2])] = statement
        if schema_version >= 26:
            key = ("table", "quick_scan_research_intent")
            expected[key] = expected[key].replace(
                "binding_sha256 TEXT NOT NULL,",
                "binding_sha256 TEXT NOT NULL, provided_context_json TEXT,",
            )
        if schema_version >= 27:
            for statement in _DDL_V27_ADDITIONS:
                match = re.match(r"CREATE (TABLE|TRIGGER) ([A-Za-z_]+)", statement)
                if match is None:
                    raise ValueError("research output recovery schema mismatch")
                expected[(match[1].lower(), match[2])] = statement
        if actual.keys() != expected.keys() or any(
            _normalized_sql(actual[key]) != _normalized_sql(statement)
            for key, statement in expected.items()
        ):
            raise ValueError("quick-scan work database schema mismatch")
        if not audit_records:
            return
        if schema_version >= 22:
            from src.utils.quick_scan_external_continuation import (
                validate_tables as validate_continuation_tables,
            )

            validate_continuation_tables(connection)
        if schema_version >= 21:
            from src.utils.quick_scan_prepaid_quota import validate_tables

            validate_tables(connection)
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
                cls._result_delivery_record(row)
        if schema_version >= 6:
            cls._validate_v6_side_tables(connection)
        if schema_version >= 7:
            for binding in connection.execute("SELECT * FROM quick_scan_delivery_consumer_binding"):
                cls._consumer_binding_record(connection, binding)
            # Legacy terminal/send-uncertain rows legitimately have no target.
            # New bindings, when present, must agree with the immutable terminal ACK.
            for row in connection.execute("SELECT * FROM quick_scan_result_delivery"):
                cls._result_delivery_record(row, connection=connection)
        if schema_version >= 8:
            for row in connection.execute("SELECT * FROM quick_scan_attempt_resolution"):
                cls._resolution_record(row)
            for row in connection.execute("SELECT * FROM quick_scan_attempt_response"):
                cls._response_record(connection, row)
        if schema_version >= 9:
            from src.utils.quick_scan_external_journal import validate_tables

            validate_tables(connection)
        if schema_version >= 13:
            from src.utils.quick_scan_mcp_journal import (
                validate_tables as validate_mcp_tables,
            )

            validate_mcp_tables(connection)
        if schema_version >= 14:
            from src.utils.quick_scan_owner_refresh_journal import (
                api_owner_refresh_journal_validate_tables as validate_refresh_tables,
            )

            validate_refresh_tables(connection)
        if schema_version >= 15:
            from src.utils.quick_scan_subject_journal import (
                validate_tables as validate_subject_tables,
            )

            validate_subject_tables(connection)
        if schema_version >= 16:
            from src.utils.quick_scan_refresh_admission_journal import (
                validate_tables as validate_admission_tables,
            )

            validate_admission_tables(connection)
        if schema_version >= 17:
            from src.utils.quick_scan_question_pack_journal import (
                api_question_pack_journal_validate_tables as validate_pack_tables,
            )

            validate_pack_tables(connection)
        if schema_version >= 19:
            from src.utils.quick_scan_known_outcome_journal import (
                validate_tables as validate_decision_tables,
            )

            validate_decision_tables(connection)
        if schema_version >= 10:
            from src.utils.quick_scan_external_journal import read_use

            for row in connection.execute("SELECT * FROM quick_scan_external_use_intent"):
                read_use(connection, row)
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
                cls._checkpoint_record(connection, row, validate_status=True)

    @classmethod
    def _validate_v6_side_tables(cls, connection: SQLiteReadConnection) -> None:
        """Re-check the immutable side tables and the delivery revision head."""
        from .quick_scan_result_outbox import (
            canonical_sha256,
            delivery_key,
            validate_exchange_package,
        )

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
            cls._canonical_side_record(row["context_json"], row["context_sha256"], "context")
        for row in connection.execute("SELECT * FROM quick_scan_standard_answer"):
            cls._canonical_side_record(row["answer_json"], row["answer_sha256"], "standard answer")

    @staticmethod
    def _canonical_side_record(encoded: str, expected: str, label: str) -> None:
        from .quick_scan_result_outbox import canonical_bytes

        try:
            value = json.loads(encoded)
            canonical = canonical_bytes(value).decode("utf-8")
        except (TypeError, ValueError, json.JSONDecodeError) as error:
            raise ValueError(f"stored {label} is not valid JSON") from error
        if canonical != encoded or hashlib.sha256(encoded.encode("utf-8")).hexdigest() != expected:
            raise ValueError(f"stored {label} hash mismatch")

    @staticmethod
    def _item(connection: SQLiteReadConnection, work_item_id: str) -> sqlite3.Row:
        row: Optional[sqlite3.Row] = connection.execute(
            "SELECT * FROM work_item WHERE work_item_id=?", (work_item_id,)
        ).fetchone()
        if row is None:
            raise KeyError("unknown work item")
        return row

    @classmethod
    def _response_for_checkpoint(
        cls, connection: SQLiteReadConnection, attempt: sqlite3.Row, receipt_sha256: str
    ) -> dict:
        from src.providers.model_resolution import model_resolution_allowed

        final_attempt = connection.execute(
            "SELECT attempt_id FROM attempt WHERE work_item_id=? ORDER BY ordinal DESC LIMIT 1",
            (attempt["work_item_id"],),
        ).fetchone()
        if final_attempt is None or final_attempt["attempt_id"] != attempt["attempt_id"]:
            raise WorkConflictError("checkpoint requires the final attempt")
        row = connection.execute(
            "SELECT * FROM quick_scan_attempt_response WHERE attempt_id=?",
            (attempt["attempt_id"],),
        ).fetchone()
        if row is None:
            raise WorkConflictError("checkpoint requires the durable response")
        response = cls._response_record(connection, row)
        if response["receipt_sha256"] != receipt_sha256 or not model_resolution_allowed(
            response["provider"],
            response["protocol"],
            attempt["model_requested"],
            response["model_resolved"],
            response["model_resolution"],
        ):
            raise WorkConflictError("checkpoint durable response model binding mismatch")
        return response

    def get_attempt_response(self, attempt_id: str) -> Optional[dict]:
        with closing(self.__open_query_connection()) as connection:
            return self._attempt_response(connection, attempt_id)

    @classmethod
    def _attempt_response(cls, connection: SQLiteReadConnection, attempt_id: str) -> dict | None:
        row = connection.execute(
            "SELECT * FROM quick_scan_attempt_response WHERE attempt_id=?",
            (attempt_id,),
        ).fetchone()
        return None if row is None else cls._response_record(connection, row)

    def get_research_visible_output(self, reference: str) -> Optional[dict]:
        """Verify a visible-only original by native physical or SDK attempt ref.

        Absence is unavailable, never permission to resend. A corrupt or
        ambiguous record raises instead of returning replay-safe content.
        """
        from src.utils.quick_scan_research_output import (
            api_research_output_read as read,
        )

        with closing(self.__open_query_connection()) as connection:
            return read(self, connection, reference)

    def get_quick_scan_budget_status(
        self, policy_id: str, *, include_isolation: bool = False
    ) -> dict:
        _safe(policy_id, "policy_id")
        with closing(self.__open_query_connection()) as connection:
            # ReadOnlyWorkView lends the original inspect snapshot. Starting a
            # second transaction breaks the public owner admission path.
            if not connection.in_transaction:
                connection.execute("BEGIN")
            policy = connection.execute(
                "SELECT * FROM quick_scan_budget_policy WHERE policy_id=?", (policy_id,)
            ).fetchone()
            if policy is None:
                raise KeyError("unknown budget policy")
            totals = connection.execute(
                "SELECT COALESCE(SUM(CASE WHEN status='settled' THEN actual_cost_micros ELSE 0 END),0) "
                "AS spent,COALESCE(SUM(CASE WHEN status!='settled' THEN reserved_cost_micros ELSE 0 END),0) "
                "AS reserved,COALESCE(SUM(request_counted),0) AS requests,"
                "COALESCE(SUM(in_flight),0) AS in_flight,"
                "SUM(CASE WHEN status IN ('response_unpriced','failure_unpriced','outcome_uncertain') "
                "THEN 1 ELSE 0 END) AS unreconciled "
                "FROM quick_scan_budget_attempt WHERE policy_id=?",
                (policy_id,),
            ).fetchone()
            result = {
                "policy_id": policy["policy_id"],
                "policy_version": policy["policy_version"],
                "currency": policy["currency"],
                "max_cost_micros": policy["max_cost_micros"],
                "max_requests": policy["max_requests"],
                "spent_micros": totals["spent"],
                "reserved_micros": totals["reserved"],
                "requests": totals["requests"],
                "in_flight": totals["in_flight"],
                "unreconciled_attempts": totals["unreconciled"] or 0,
            }

            # The public read-only inspector explicitly supports historical
            # v18. Its verified schema predates quota/seal metadata. Missing
            # those capabilities does not settle or release any unknown fee.
            legacy_v18 = connection.execute("PRAGMA user_version").fetchone()[0] == 18
            if legacy_v18:
                self._validate_schema(connection, schema_version=18)
                quota = 0
                quota_accounts = []
            else:
                quota = connection.execute(
                    "SELECT COUNT(*) FROM quick_scan_quota_proof p JOIN quick_scan_budget_attempt b USING(budget_attempt_id) WHERE b.policy_id=? AND b.status='response_unpriced'",
                    (policy_id,),
                ).fetchone()[0]
                quota_accounts = [
                    dict(row)
                    for row in connection.execute(
                        "SELECT r.account_group,SUM(COALESCE(p.actual_quota_micros,0)) AS used_quota_micros,SUM(CASE WHEN p.budget_attempt_id IS NULL THEN r.reserved_quota_micros ELSE 0 END) AS held_quota_micros FROM quick_scan_quota_reservation r JOIN quick_scan_budget_attempt b USING(budget_attempt_id) LEFT JOIN quick_scan_quota_proof p USING(budget_attempt_id) WHERE b.policy_id=? GROUP BY r.account_group",
                        (policy_id,),
                    )
                ]
            result["quota_accounted_attempts"] = quota
            result["blocking_unreconciled_attempts"] = result["unreconciled_attempts"] - quota
            result["cash_actual_complete"] = result["unreconciled_attempts"] == 0
            result["quota_accounts"] = quota_accounts
            if include_isolation:
                if legacy_v18:
                    raise ValueError("budget_isolation_unavailable_for_legacy_schema")
                sealed = connection.execute(
                    "SELECT COUNT(*) FROM quick_scan_budget_attempt b "
                    "JOIN quick_scan_uncertain_seal s USING(budget_attempt_id) "
                    "WHERE b.policy_id=? AND b.status='outcome_uncertain' "
                    "AND b.in_flight=1 AND b.actual_cost_micros IS NULL",
                    (policy_id,),
                ).fetchone()[0]
                result.update(
                    sealed_unknown_attempts=sealed,
                    effective_in_flight=result["in_flight"] - sealed,
                    blocking_unreconciled_attempts=result["unreconciled_attempts"] - sealed - quota,
                )
            return result

    @staticmethod
    def _external_checkpoint_projection(
        connection: SQLiteReadConnection,
        attempt_id: str,
        supplied: Optional[dict],
        *,
        original_receipt: dict | None = None,
    ) -> Optional[dict]:
        """Read owner proof, never accept a caller's self-signed replacement."""
        from src.utils.quick_scan_external_journal import read_use

        row = None
        if connection.execute("PRAGMA user_version").fetchone()[0] >= 10:
            row = connection.execute(
                "SELECT * FROM quick_scan_external_use_intent WHERE attempt_id=?",
                (attempt_id,),
            ).fetchone()
        if row is None:
            if supplied is not None:
                raise WorkConflictError("external proof has no actual context-use intent")
            return None
        use = read_use(connection, row)
        proof = use["proof"]
        if (
            proof is None
            or proof.get("schema") != "stockqa.external_context_use/1.1.0"
            or supplied != proof
        ):
            raise WorkConflictError("checkpoint requires the actual external context-use proof")
        if original_receipt is None:
            original = WorkLedgerReadQueries._attempt_response(connection, attempt_id)
            if original is None:
                raise WorkConflictError("external proof has no durable response")
            original_receipt = original["receipt"]
        urls = _canonical_source_urls(
            list(original_receipt.get("source_urls") or []) + proof["source_urls"]
        )
        return {
            "proof": proof,
            "source_urls": urls,
            "search_receipt_id": proof["use_id"],
        }

    @staticmethod
    def _checkpoint_record(
        connection: SQLiteReadConnection,
        row: sqlite3.Row,
        *,
        validate_status: bool = True,
    ) -> dict:
        try:
            payload = json.loads(row["payload_json"])
        except (TypeError, json.JSONDecodeError) as source_error:
            raise ValueError("answer checkpoint payload is invalid") from source_error
        expected_hash = hashlib.sha256(
            json.dumps(payload, sort_keys=True, separators=(",", ":"), ensure_ascii=True).encode(
                "utf-8"
            )
        ).hexdigest()
        if expected_hash != row["payload_sha256"]:
            raise ValueError("answer checkpoint hash mismatch")
        if row["checkpoint_schema_version"] == 3:
            from typing import Any, cast

            from .quick_scan_saved_research_publication import validate_checkpoint

            return cast(
                "dict[Any, Any]",
                validate_checkpoint(connection, row, payload, validate_status=validate_status),
            )
        if (
            not isinstance(payload, dict)
            or payload.get("checkpoint_schema") != "quick-scan-answer"
            or type(payload.get("checkpoint_schema_version")) is not int
            or payload.get("checkpoint_schema_version") not in {1, 2}
            or row["checkpoint_schema_version"] != payload.get("checkpoint_schema_version")
            or payload.get("checkpointed_at") != row["checkpointed_at"]
            or payload.get("attempt_id") != row["attempt_id"]
            or payload.get("work_item_id") != row["work_item_id"]
        ):
            raise ValueError("answer checkpoint binding mismatch")
        item = connection.execute(
            "SELECT * FROM work_item WHERE work_item_id=?", (row["work_item_id"],)
        ).fetchone()
        attempt = connection.execute(
            "SELECT * FROM attempt WHERE attempt_id=? AND work_item_id=?",
            (row["attempt_id"], row["work_item_id"]),
        ).fetchone()
        if item is None or attempt is None:
            raise ValueError("answer checkpoint references missing work")
        expected_work = {
            key: item[key]
            for key in (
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
        }
        if payload.get("work") != expected_work or item["identity_state"] != "verified":
            raise ValueError("answer checkpoint identity/question binding mismatch")
        answer = payload.get("answer")
        answer_status = answer.get("status") if isinstance(answer, dict) else None
        if (
            not isinstance(answer, dict)
            or set(answer) != {"entity_id", "question_id", "status", "score", "description"}
            or answer.get("entity_id") != item["entity_id"]
            or answer.get("question_id") != item["question_id"]
            or not isinstance(answer.get("description"), str)
            or not answer["description"].strip()
            or len(answer["description"]) > QUICK_SCAN_ANSWER_DESCRIPTION_MAX_CHARS
            or not isinstance(answer_status, str)
            or answer_status not in REUSABLE_ANSWER_STATUSES
            or (
                answer_status == "scored"
                and (type(answer.get("score")) is not int or not 1 <= answer["score"] <= 10)
            )
            or (answer_status != "scored" and answer.get("score") is not None)
        ):
            raise ValueError("answer checkpoint answer contract mismatch")
        provenance = payload.get("provenance")
        actual_provider = (
            provenance.get("actual_provider") if isinstance(provenance, dict) else None
        )
        if (
            not isinstance(provenance, dict)
            or provenance.get("route_id") != attempt["route_id"]
            or provenance.get("route_provider") != attempt["provider"]
            or provenance.get("model_requested") != attempt["model_requested"]
            or provenance.get("work_prompt_sha256") != attempt["prompt_sha256"]
            or provenance.get("receipt_sha256") != attempt["receipt_sha256"]
            or provenance.get("attempt_lease_epoch") != attempt["lease_epoch"]
            or not isinstance(actual_provider, str)
            or (
                actual_provider not in {"openai", "minimax", "mimo"}
                and not (
                    actual_provider == "deepseek" and payload["checkpoint_schema_version"] == 2
                )
            )
            or provenance.get("search_status") != "executed"
            or provenance.get("response_status") != "completed"
            or provenance.get("http_status_code") != attempt["http_status_code"]
            or attempt["phase"] != "response_available"
            or attempt["http_status_code"] is None
            or not 200 <= attempt["http_status_code"] < 300
        ):
            raise ValueError("answer checkpoint attempt binding mismatch")
        if provenance.get("model_resolution_binding") == "durable-response-v1":
            response = WorkLedgerReadQueries._response_for_checkpoint(
                connection, attempt, provenance["receipt_sha256"]
            )
            original = response["receipt"]
            expected = {
                "actual_provider": original.get("provider"),
                "actual_model": original.get("actual_model"),
                "request_id": original.get("request_id"),
                "response_id": original.get("response_id"),
                "provider_attempt_id": original.get("attempt_id"),
                "provider_prompt_sha256": original.get("prompt_sha256"),
                "search_receipt_id": original.get("search_receipt_id"),
                "search_status": original.get("search_status"),
                "response_status": original.get("response_status"),
                "http_status_code": original.get("http_status_code"),
                "source_urls": original.get("source_urls"),
                "response_completed_at": original.get("completed_at"),
            }
            if payload["checkpoint_schema_version"] == 2:
                projection = WorkLedgerReadQueries._external_checkpoint_projection(
                    connection,
                    attempt["attempt_id"],
                    provenance.get("external_context_use"),
                )
                if (
                    projection is None
                    or provenance.get("search_binding") != "external-context-use-v1_1"
                ):
                    raise ValueError("external checkpoint has no actual owner proof")
                expected.update(
                    search_status="executed",
                    search_receipt_id=projection["search_receipt_id"],
                    source_urls=projection["source_urls"],
                    native_search_status=original.get("search_status"),
                    native_search_receipt_id=original.get("search_receipt_id"),
                    native_source_urls=original.get("source_urls"),
                )
            else:
                WorkLedgerReadQueries._external_checkpoint_projection(
                    connection, attempt["attempt_id"], None
                )
            if (
                provenance.get("actual_model") != response["model_resolved"]
                or provenance.get("response_sha256") != response["response_sha256"]
                or provenance.get("response_id") != response["response_id"]
                or provenance.get("provider_attempt_id") != response["provider_attempt_id"]
                or any(provenance.get(key) != value for key, value in expected.items())
            ):
                raise ValueError("answer checkpoint durable response binding mismatch")
        else:
            frozen = None
            if connection.execute("PRAGMA user_version").fetchone()[0] >= 8:
                frozen = connection.execute(
                    "SELECT 1 FROM quick_scan_attempt_resolution WHERE attempt_id=?",
                    (attempt["attempt_id"],),
                ).fetchone()
            if (
                payload["checkpoint_schema_version"] != 1
                or frozen is not None
                or provenance.get("model_resolution_binding") is not None
                or provenance.get("actual_model") != attempt["model_requested"]
            ):
                raise ValueError("historical checkpoint exact model binding mismatch")
        from .quick_scan_provided_context import (
            api_provided_context_read_sources as read_sources,
        )

        provided = (
            read_sources(
                connection,
                work_item_id=row["work_item_id"],
                attempt_id=row["attempt_id"],
                receipt=response["receipt"],
            )
            if provenance.get("model_resolution_binding") == "durable-response-v1"
            else []
        )
        if provenance.get("provided_context_sources", []) != provided:
            raise ValueError(
                "checkpoint provided-context summary differs from original sent context"
            )
        try:
            _sha256(provenance.get("receipt_sha256"), "checkpoint receipt hash")
            _sha256(provenance.get("provider_prompt_sha256"), "provider prompt hash")
            _safe_text(
                provenance.get("provider_attempt_id"),
                "provider attempt id",
                maximum=300,
            )
            _timestamp(provenance.get("response_completed_at"), "response completion timestamp")
            _canonical_source_urls(provenance.get("source_urls"))
        except ValueError as error:
            raise ValueError("answer checkpoint provenance is invalid") from error
        if validate_status and item["status"] not in {"result_ready", "delivered"}:
            raise ValueError("answer checkpoint work status mismatch")
        return {
            "checkpoint_id": row["checkpoint_id"],
            "work_item_id": row["work_item_id"],
            "attempt_id": row["attempt_id"],
            "checkpoint_schema_version": row["checkpoint_schema_version"],
            "payload_sha256": row["payload_sha256"],
            "checkpointed_at": row["checkpointed_at"],
            "payload": payload,
        }

    def get_answer_checkpoint(
        self, work_item_id: str, *, allow_research: bool = False, for_recovery: bool = False
    ) -> Optional[dict]:
        """Read the original checkpoint through the same validation for both callers.

        Recovery retains the failed row's identity for the authoritative cold result.
        Direct readers continue to receive the store's original validation error.
        """
        _safe(work_item_id, "work_item_id")
        with closing(self.__open_query_connection()) as connection:
            self._item(connection, work_item_id)
            row = connection.execute(
                "SELECT c.*,w.*,a.attempt_id AS bound_attempt_id "
                "FROM answer_checkpoint c JOIN work_item w ON w.work_item_id=c.work_item_id "
                "LEFT JOIN attempt a ON a.attempt_id=c.attempt_id WHERE c.work_item_id=?",
                (work_item_id,),
            ).fetchone()
            if row is None:
                return None
            if row["checkpoint_schema_version"] == 3 and not allow_research:
                raise WorkConflictError("research_only_checkpoint_does_not_satisfy_verified_search")
            try:
                return self._checkpoint_record(connection, row)
            except (ValueError, KeyError, sqlite3.Error) as error:
                if not for_recovery:
                    raise
                raise NativeCheckpointReadError(work_item_id, row["attempt_id"]) from error

    def get_subject_dispatch_receipt(self, attempt_id: str) -> Optional[dict]:
        from .quick_scan_subject_journal import receipt_record

        with closing(self.__open_query_connection()) as connection:
            row = connection.execute(
                "SELECT * FROM quick_scan_subject_send_receipt WHERE attempt_id=?",
                (attempt_id,),
            ).fetchone()
            return None if row is None else receipt_record(connection, row)

    def get_observation_context(self, work_item_id: str) -> Optional[dict]:
        """The frozen context this task was bound to, or None if it predates v6."""
        _safe(work_item_id, "work_item_id")
        with closing(self.__open_query_connection()) as connection:
            row = connection.execute(
                "SELECT c.context_json,c.context_sha256 FROM quick_scan_work_context w "
                "JOIN quick_scan_observation_context c USING (context_sha256) "
                "WHERE w.work_item_id=?",
                (work_item_id,),
            ).fetchone()
            if row is None:
                return None
            return {
                "context": json.loads(row["context_json"]),
                "context_sha256": row["context_sha256"],
            }

    @classmethod
    def _consumer_binding_body(
        cls,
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

    @classmethod
    def _consumer_binding_record(cls, connection: SQLiteReadConnection, row: sqlite3.Row) -> dict:
        from .quick_scan_result_outbox import (
            canonical_bytes,
            canonical_sha256,
            strict_json_loads,
            validate_delivery_consumer,
        )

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
            source_ref = _safe_text(row["source_ref"], "consumer binding source_ref", maximum=1000)
            if (
                source_ref != row["source_ref"]
                or type(row["bound_at"]) not in (int, float)
                or not math.isfinite(row["bound_at"])
            ):
                raise ValueError("consumer binding provenance mismatch")
            binding = strict_json_loads(row["binding_json"])
            expected = cls._consumer_binding_body(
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

    @classmethod
    def _consumer_binding_for_delivery(
        cls,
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
        result = cls._consumer_binding_record(connection, binding)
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

    @classmethod
    def _result_delivery_record(
        cls,
        row: sqlite3.Row,
        *,
        connection: SQLiteReadConnection | None = None,
    ) -> dict:
        from .quick_scan_result_outbox import (
            canonical_bytes,
            canonical_sha256,
            delivery_key,
            validate_exchange_package,
            validate_import_ack,
        )

        result = dict(row)
        binding = (
            None if connection is None else cls._consumer_binding_for_delivery(connection, row)
        )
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
            from .quick_scan_result_outbox import (
                api_result_outbox_safe_token as _SAFE_TOKEN,
            )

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
                    "delivered"
                    if ack["status"] in {"accepted", "already_present"}
                    else ack["status"]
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

    @staticmethod
    def _delivery_row(connection: SQLiteReadConnection, work_item_id: str) -> Optional[sqlite3.Row]:
        row: Optional[sqlite3.Row] = connection.execute(
            "SELECT * FROM quick_scan_result_delivery WHERE work_item_id=?",
            (work_item_id,),
        ).fetchone()
        return row

    def _assert_complete_observation_binding(
        self,
        connection: SQLiteReadConnection,
        *,
        work_item_id: str,
        item: dict,
        checkpoint: dict,
        package: dict,
    ) -> None:
        """A package that CLAIMS to be a complete Observation must equal a rebuild.

        Envelope and checkpoint bindings alone never prove the full body: a
        NEW complete write must have its durable inputs — the immutable
        context side table, the durable standard answer, the original
        successful attempt's send intent AND the frozen run/scan mapping —
        and the package is re-derived from them byte-for-byte. Missing durable
        data is a refusal (QR4B), never a skip: only historical compact score
        observations keep the legacy checkpoint binding. Any single forged
        claim, typed metric, metadata field or started_at, and any unmapped
        run/scan (QR2B), is refused inside the same transaction — a failed
        check writes no revision and leaves the head untouched.
        """
        from .quick_scan_delivery_seal import (
            api_delivery_seal_send_intent_iso as _send_intent_iso,
        )
        from .quick_scan_observation_context import (
            bind_context_to_work_item,
            build_observation,
            frozen_question_contract,
        )
        from .quick_scan_result_outbox import canonical_sha256

        observation = package["items"][0]["observation"]
        compact = set(observation) == _COMPACT_OBSERVATION_FIELDS
        if compact and (
            observation["answer"]["response_kind"] != "score" or observation["answer"].get("items")
        ):
            raise WorkConflictError("fact delivery requires the complete original")
        context_row = connection.execute(
            "SELECT c.context_json FROM quick_scan_work_context w "
            "JOIN quick_scan_observation_context c USING (context_sha256) "
            "WHERE w.work_item_id=?",
            (work_item_id,),
        ).fetchone()
        answer_row = connection.execute(
            "SELECT answer_json FROM quick_scan_standard_answer WHERE work_item_id=?",
            (work_item_id,),
        ).fetchone()
        context_document = json.loads(context_row["context_json"]) if context_row else None
        standard_answer = json.loads(answer_row["answer_json"]) if answer_row else None
        if compact:
            question_context = (
                context_document["questions"].get(item["question_id"], {})
                if context_document
                else {}
            )
            if (
                frozen_question_contract(question_context).get("response_kind") == "fact"
                or (standard_answer or {}).get("response_kind") == "fact"
            ):
                raise WorkConflictError("fact delivery requires the complete original")
            return
        if context_document is None or standard_answer is None:
            # QR4B: a new complete write without durable complete inputs is
            # refused outright — it can never be re-derived or verified.
            raise WorkConflictError(
                "complete observation write requires the durable context and standard answer"
            )
        refs = {
            (row["run_id"], row["scan_id"])
            for row in connection.execute(
                "SELECT run_id,scan_id FROM work_run_ref WHERE work_item_id=?",
                (work_item_id,),
            )
        }
        if _unmapped_run_scan_pairs(context_document, refs):
            # QR2B: prepare/supersede share the seal-time run/scan gate.
            raise WorkConflictError(
                "complete observation run/scan is not mapped to this work's attempts"
            )
        attempt_row = connection.execute(
            "SELECT send_intent_at FROM attempt WHERE attempt_id=? AND work_item_id=?",
            (checkpoint["attempt_id"], work_item_id),
        ).fetchone()
        started_at = (
            _send_intent_iso(
                attempt_row["send_intent_at"],
                preserve_precision=context_document["schema"]
                == "stockqa.quick_scan_observation_context/2.0.0",
            )
            if attempt_row is not None
            else None
        )
        if started_at is None:
            raise WorkConflictError("complete observation requires the original successful attempt")
        bound = bind_context_to_work_item(
            context_document,
            work_item=item,
            question_id=item["question_id"],
        )
        response = None
        if bound["metadata"]["schema_version"] == "1.2.0":
            # Same transaction, actual owner record; an adapter-supplied hash is not proof.
            actual_attempt = connection.execute(
                "SELECT * FROM attempt WHERE attempt_id=? AND work_item_id=?",
                (checkpoint["attempt_id"], work_item_id),
            ).fetchone()
            if actual_attempt is None:
                raise WorkConflictError("complete vendor observation has no actual attempt")
            response = self._response_for_checkpoint(
                connection,
                actual_attempt,
                checkpoint["payload"]["provenance"]["receipt_sha256"],
            )
        expected = build_observation(
            checkpoint["payload"],
            context=bound,
            standard_answer=standard_answer,
            started_at=started_at,
            durable_response=response,
            answer_source_urls=list(
                dict.fromkeys(
                    list(checkpoint["payload"]["provenance"].get("source_urls") or [])
                    + [
                        r["source_url"]
                        for r in checkpoint["payload"]["provenance"].get(
                            "provided_context_sources", []
                        )
                    ]
                )
            ),
        )
        if canonical_sha256(expected) != canonical_sha256(observation):
            raise WorkConflictError(
                "complete observation differs from the durable body/context/original attempt"
            )

    def get_result_delivery(self, work_item_id: str) -> Optional[dict]:
        _safe(work_item_id, "work_item_id")
        with closing(self.__open_query_connection()) as connection:
            row = self._delivery_row(connection, work_item_id)
            return None if row is None else self._result_delivery_record(row, connection=connection)

    def get_item(self, work_item_id: str) -> dict:
        with closing(self.__open_query_connection()) as connection:
            return dict(self._item(connection, work_item_id))

    def get_owner_refresh_binding(self, work_item_id: str) -> Optional[dict]:
        from src.utils.quick_scan_owner_refresh_journal import (
            api_owner_refresh_journal_read as read,
        )

        with closing(self.__open_query_connection()) as connection:
            return read(connection, work_item_id)

    def owner_refresh_projection(
        self,
        *,
        entity_id: str,
        question_ids: Sequence[str],
        scope_bindings: dict[str, dict[str, str]],
        include_owner_decisions: bool = False,
    ) -> dict[str, dict]:
        """Self-owned complete projection; never trust a caller's generation map."""
        _safe(entity_id, "entity_id")
        if type(include_owner_decisions) is not bool:
            raise ValueError("owner_refresh_projection_invalid")
        if (
            not question_ids
            or len(question_ids) > 500
            or len(set(question_ids)) != len(question_ids)
        ):
            raise ValueError("owner_refresh_projection_invalid")
        result = {}
        with closing(self.__open_query_connection()) as connection:
            for qid in question_ids:
                _safe(qid, "question_id")
                binding = scope_bindings[qid]
                rows = connection.execute(
                    "SELECT * FROM work_item WHERE entity_id=? AND question_id=? AND scope=? AND scope_id=? ORDER BY generation DESC,created_at DESC,work_item_id",
                    (entity_id, qid, binding["scope"], binding["scope_id"]),
                ).fetchall()

                from .quick_scan_owner_refresh_journal import (
                    api_owner_refresh_journal_checkpoint_successor as checkpoint_successor,
                )

                unresolved = [
                    row
                    for row in rows
                    if row["status"] in {"pending", "leased", "uncertain", "result_ready"}
                    and checkpoint_successor(connection, row) is None
                ]
                row = (unresolved or rows or [None])[0]
                if row is not None:
                    result[qid] = {
                        "work_item_id": row["work_item_id"],
                        "generation": row["generation"],
                        "status": row["status"],
                    }
                    if (
                        include_owner_decisions
                        and connection.execute("PRAGMA user_version").fetchone()[0] >= 19
                    ):
                        from src.utils.quick_scan_known_outcome_journal import (
                            projection,
                        )

                        decision = projection(self, connection, row["work_item_id"])
                        if decision is not None:
                            result[qid].update(
                                next_retry_at=decision["next_retry_at"],
                                retry_decision_id=decision["decision_id"],
                                retry_purpose=decision["request"]["purpose"],
                                target_generation=decision["request"]["target_generation"],
                                delivery_required=decision["request"]["requires_prior_delivery"]
                                and row["status"] == "result_ready",
                                comparison_controls=decision["request"]["comparison_controls"],
                            )
        return result

    # Public query contracts also used by the original write owner.
    validate_schema = _validate_schema
    item_in_transaction = _item
    response_record = _response_record
    response_for_checkpoint = _response_for_checkpoint
    checkpoint_record = _checkpoint_record


class QuickScanWorkStore(WorkLedgerReadQueries):
    # Existing-ledger adapters can bypass the initializer to avoid schema writes.
    _create = False

    """SQLite ledger for per-question work, answer checkpoints, and attempts."""

    def __init__(
        self, path: Path, *, clock: Callable[[], float] = time.time, create: bool = True
    ) -> None:
        self._configure(path, clock=clock, create=create)
        if create:
            self.path.parent.mkdir(parents=True, exist_ok=True)
        with closing(self._connect()) as connection:
            if not create and connection.execute("PRAGMA user_version").fetchone()[0] == 0:
                raise WorkConflictError("original_work_ledger_not_initialized")
            self._initialize(connection)

    def _configure(self, path: Path, *, clock: Callable[[], float], create: bool) -> None:
        super().__init__(lambda: self._connect())
        self.path = Path(path)
        self.clock = clock
        self._create = create
        self._transaction_state = threading.local()

    def _connect(self) -> sqlite3.Connection:
        target = str(self.path) if self._create else self.path.absolute().as_uri() + "?mode=rw"
        connection = sqlite3.connect(
            target, uri=not self._create, timeout=120, isolation_level=None
        )
        connection.row_factory = sqlite3.Row
        connection.execute("PRAGMA busy_timeout=120000")
        connection.execute("PRAGMA foreign_keys=ON")
        # A returned SendPermit must survive a power/process crash before POST.
        connection.execute("PRAGMA synchronous=FULL")
        return connection

    @classmethod
    def _validate_current_snapshot(cls, connection: sqlite3.Connection) -> bool:
        """Validate a current database without reserving its sole writer slot.

        Read the version and layout in one snapshot. Operations validate their
        current records; explicit audits and migrations still check history.
        Migrations acquire the writer lock and re-read the version. Always
        restore the connection state when validation rejects the layout.
        """
        if connection.in_transaction:
            raise sqlite3.OperationalError("cannot start a transaction within a transaction")
        query_only = connection.execute("PRAGMA query_only").fetchone()[0]
        connection.execute("PRAGMA query_only=ON")
        try:
            connection.execute("BEGIN")
            if connection.execute("PRAGMA user_version").fetchone()[0] != SCHEMA_VERSION:
                return False
            cls._validate_schema(connection, schema_version=SCHEMA_VERSION, audit_records=False)
            return True
        finally:
            if connection.in_transaction:
                connection.execute("ROLLBACK")
            connection.execute(f"PRAGMA query_only={int(query_only)}")

    @classmethod
    def _initialize(cls, connection: sqlite3.Connection) -> None:
        if connection.execute("PRAGMA user_version").fetchone()[0] == SCHEMA_VERSION:
            if cls._validate_current_snapshot(connection):
                return
        connection.execute("BEGIN IMMEDIATE")
        try:
            version = connection.execute("PRAGMA user_version").fetchone()[0]
            objects = cls._schema_objects(connection)
            if version == 0:
                if objects:
                    raise ValueError("quick-scan work database has an unknown schema")
                for statement in _DDL:
                    connection.execute(statement)
                connection.execute(f"PRAGMA user_version={SCHEMA_VERSION}")
            elif version == 1:
                cls._validate_schema(connection, schema_version=1)
                inconsistent = connection.execute(
                    "SELECT COUNT(*) FROM work_item WHERE status IN ('result_ready','delivered')"
                ).fetchone()[0]
                if inconsistent:
                    raise ValueError("schema v1 contains completed work without answer checkpoints")
                for statement in _DDL_V2_ADDITIONS:
                    connection.execute(statement)
                for statement in _DDL_V3_ADDITIONS:
                    connection.execute(statement)
                cls._apply_v4_migration(connection)
                cls._apply_v5_migration(connection)
                cls._apply_v6_migration(connection)
                cls._apply_v7_migration(connection)
                connection.execute(f"PRAGMA user_version={SCHEMA_VERSION}")
            elif version == 2:
                cls._validate_schema(connection, schema_version=2)
                for statement in _DDL_V3_ADDITIONS:
                    connection.execute(statement)
                cls._apply_v4_migration(connection)
                cls._apply_v5_migration(connection)
                cls._apply_v6_migration(connection)
                cls._apply_v7_migration(connection)
                connection.execute(f"PRAGMA user_version={SCHEMA_VERSION}")
            elif version == 3:
                cls._validate_schema(connection, schema_version=3)
                cls._apply_v4_migration(connection)
                cls._apply_v5_migration(connection)
                cls._apply_v6_migration(connection)
                cls._apply_v7_migration(connection)
                connection.execute(f"PRAGMA user_version={SCHEMA_VERSION}")
            elif version == 4:
                cls._validate_schema(connection, schema_version=4)
                cls._apply_v5_migration(connection)
                cls._apply_v6_migration(connection)
                cls._apply_v7_migration(connection)
                connection.execute(f"PRAGMA user_version={SCHEMA_VERSION}")
            elif version == 5:
                cls._validate_schema(connection, schema_version=5)
                cls._apply_v6_migration(connection)
                cls._apply_v7_migration(connection)
                connection.execute(f"PRAGMA user_version={SCHEMA_VERSION}")
            elif version == 6:
                cls._validate_schema(connection, schema_version=6)
                cls._apply_v7_migration(connection)
                connection.execute(f"PRAGMA user_version={SCHEMA_VERSION}")
            elif version == 7:
                cls._validate_schema(connection, schema_version=7)
            elif version == 8:
                cls._validate_schema(connection, schema_version=8)
            elif version == 9:
                cls._validate_schema(connection, schema_version=9)
            elif version == 10:
                cls._validate_schema(connection, schema_version=10)
            elif version == 11:
                cls._validate_schema(connection, schema_version=11)
            elif version == 12:
                cls._validate_schema(connection, schema_version=12)
            elif version == 13:
                cls._validate_schema(connection, schema_version=13)
            elif version == 14:
                cls._validate_schema(connection, schema_version=14)
            elif version == 15:
                cls._validate_schema(connection, schema_version=15)
            elif version == 16:
                cls._validate_schema(connection, schema_version=16)
            elif version == 17:
                cls._validate_schema(connection, schema_version=17)
            elif version == 18:
                cls._validate_schema(connection, schema_version=18)
            elif version == 19:
                cls._validate_schema(connection, schema_version=19)
            elif version == 20:
                cls._validate_schema(connection, schema_version=20)
            elif version == 21:
                cls._validate_schema(connection, schema_version=21)
            elif version == 22:
                cls._validate_schema(connection, schema_version=22)
            elif version == 23:
                cls._validate_schema(connection, schema_version=23)
            elif version == 24:
                cls._validate_schema(connection, schema_version=24)
            elif version == 25:
                cls._validate_schema(connection, schema_version=25)
            elif version == 26:
                cls._validate_schema(connection, schema_version=26)
            elif version != SCHEMA_VERSION:
                raise ValueError("unsupported quick-scan work database schema version")
            if 1 <= version < 8:
                for statement in _DDL_V8_ADDITIONS:
                    connection.execute(statement)
                connection.execute(f"PRAGMA user_version={SCHEMA_VERSION}")
            if 1 <= version < 9:
                for statement in _DDL_V9_ADDITIONS:
                    connection.execute(statement)
                connection.execute(f"PRAGMA user_version={SCHEMA_VERSION}")
            if 1 <= version < 10:
                for statement in _DDL_V10_ADDITIONS:
                    connection.execute(statement)
                connection.execute(f"PRAGMA user_version={SCHEMA_VERSION}")
            if 1 <= version < 11:
                cls._apply_v11_migration(connection)
                connection.execute(f"PRAGMA user_version={SCHEMA_VERSION}")
            if 1 <= version < 12:
                for statement in _DDL_V12_ADDITIONS:
                    connection.execute(statement)
                connection.execute(f"PRAGMA user_version={SCHEMA_VERSION}")
            if 1 <= version < 13:
                for statement in _DDL_V13_ADDITIONS:
                    connection.execute(statement)
                connection.execute(f"PRAGMA user_version={SCHEMA_VERSION}")
            if 1 <= version < 14:
                for statement in _DDL_V14_ADDITIONS:
                    connection.execute(statement)
                connection.execute(f"PRAGMA user_version={SCHEMA_VERSION}")
            if 1 <= version < 15:
                for statement in _DDL_V15_ADDITIONS:
                    connection.execute(statement)
                connection.execute(f"PRAGMA user_version={SCHEMA_VERSION}")
            if 1 <= version < 16:
                for statement in _DDL_V16_ADDITIONS:
                    connection.execute(statement)
                connection.execute(f"PRAGMA user_version={SCHEMA_VERSION}")
            if 1 <= version < 17:
                for statement in _DDL_V17_ADDITIONS:
                    connection.execute(statement)
                connection.execute(f"PRAGMA user_version={SCHEMA_VERSION}")
            if 1 <= version < 18:
                for statement in _DDL_V18_ADDITIONS:
                    connection.execute(statement)
                connection.execute(f"PRAGMA user_version={SCHEMA_VERSION}")
            if 1 <= version < 19:
                for statement in _DDL_V19_ADDITIONS:
                    connection.execute(statement)
                connection.execute(f"PRAGMA user_version={SCHEMA_VERSION}")
            if 1 <= version < 20:
                for statement in _DDL_V20_ADDITIONS:
                    connection.execute(statement)
                connection.execute(f"PRAGMA user_version={SCHEMA_VERSION}")
            if 1 <= version < 21:
                connection.execute("DROP TRIGGER quick_scan_mcp_search_insert_guard")
                for statement in _DDL_V21_ADDITIONS:
                    connection.execute(statement)
                connection.execute(f"PRAGMA user_version={SCHEMA_VERSION}")
            if 1 <= version < 22:
                for statement in _DDL_V22_ADDITIONS:
                    connection.execute(statement)
                connection.execute(f"PRAGMA user_version={SCHEMA_VERSION}")
            if 1 <= version < 23:
                for statement in _DDL_V23_ADDITIONS:
                    connection.execute(statement)
                connection.execute(f"PRAGMA user_version={SCHEMA_VERSION}")
            if 1 <= version < 24:
                for statement in _DDL_V24_ADDITIONS:
                    connection.execute(statement)
                connection.execute(f"PRAGMA user_version={SCHEMA_VERSION}")
            if 1 <= version < 25:
                cls._apply_v25_migration(connection)
                connection.execute(f"PRAGMA user_version={SCHEMA_VERSION}")
            if 1 <= version < 26:
                for statement in _DDL_V26_ADDITIONS:
                    connection.execute(statement)
                connection.execute(f"PRAGMA user_version={SCHEMA_VERSION}")
            if 1 <= version < 27:
                for statement in _DDL_V27_ADDITIONS:
                    connection.execute(statement)
                connection.execute(f"PRAGMA user_version={SCHEMA_VERSION}")
            cls._validate_schema(connection, schema_version=SCHEMA_VERSION)
            connection.execute("COMMIT")
        except Exception:
            connection.execute("ROLLBACK")
            raise

    @staticmethod
    def _apply_v25_migration(connection: sqlite3.Connection) -> None:
        """Expand only the checkpoint version constraint; old row/JSON bytes survive."""
        connection.execute(
            "CREATE TEMP TABLE checkpoint_v25_original AS SELECT * FROM answer_checkpoint"
        )
        connection.execute("DROP TABLE answer_checkpoint")
        connection.execute(_DDL_CHECKPOINT_V25)
        connection.execute("INSERT INTO answer_checkpoint SELECT * FROM checkpoint_v25_original")
        for statement in _DDL_V2_ADDITIONS[1:]:
            connection.execute(statement)
        connection.execute("DROP TABLE checkpoint_v25_original")

    @staticmethod
    def _apply_v11_migration(connection: sqlite3.Connection) -> None:
        """Expand checkpoint versions atomically, preserving every old row byte."""
        connection.execute(
            "CREATE TEMP TABLE checkpoint_v11_original AS SELECT * FROM answer_checkpoint"
        )
        connection.execute("DROP TABLE answer_checkpoint")
        connection.execute(_DDL_CHECKPOINT_V11)
        connection.execute("INSERT INTO answer_checkpoint SELECT * FROM checkpoint_v11_original")
        for statement in _DDL_V2_ADDITIONS[1:]:
            connection.execute(statement)
        connection.execute("DROP TABLE checkpoint_v11_original")

    @staticmethod
    def _apply_v4_migration(connection: sqlite3.Connection) -> None:
        for statement in _DDL_V4_ADDITIONS:
            connection.execute(statement)
        # Pre-v4 settlements did not retain the terminal outcome. Preserve their
        # ledger rows while explicitly marking that missing historical fact.
        connection.execute(
            "INSERT INTO quick_scan_budget_terminal "
            "(budget_attempt_id,terminal_outcome,settled_at) "
            "SELECT budget_attempt_id,'legacy_unverified',reconciled_at "
            "FROM quick_scan_budget_attempt WHERE status='settled'"
        )

    @staticmethod
    def _apply_v5_migration(connection: sqlite3.Connection) -> None:
        for statement in _DDL_V5_ADDITIONS:
            connection.execute(statement)

    @staticmethod
    def _apply_v6_migration(connection: sqlite3.Connection) -> None:
        for statement in _DDL_V6_ADDITIONS:
            connection.execute(statement)
        # Historical sealed packages become revision 1 of their own chain —
        # their bytes, hashes and ACKs are untouched, only catalogued.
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

    @staticmethod
    def _apply_v7_migration(connection: sqlite3.Connection) -> None:
        """Add an empty target ledger; historical ACKs provide no target evidence."""
        try:
            for statement in _DDL_V7_ADDITIONS:
                connection.execute(statement)
        except sqlite3.Error as error:
            # _initialize rolls back this entire upgrade, including user_version.
            raise ValueError("quick-scan consumer binding migration failed") from error

    @contextmanager
    def _transaction(self) -> Iterator[sqlite3.Connection]:
        # Pack operations call the released logical/budget methods atomically.
        # A thread-local connection preserves each method's rollback boundary.
        active = getattr(self._transaction_state, "connection", None)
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
        with closing(self._connect()) as connection:
            connection.execute("BEGIN IMMEDIATE")
            self._transaction_state.connection = connection
            try:
                yield connection
                connection.execute("COMMIT")
            except BaseException:
                connection.execute("ROLLBACK")
                raise
            finally:
                self._transaction_state.connection = None

    def _now(self) -> float:
        return _positive_number(self.clock(), "clock", maximum=10**12)

    @staticmethod
    def _event(
        connection: sqlite3.Connection,
        work_item_id: str,
        kind: str,
        epoch: int,
        now: float,
        *,
        attempt_id: Optional[str] = None,
        old: Optional[str] = None,
        new: Optional[str] = None,
    ) -> None:
        connection.execute(
            "INSERT INTO work_event "
            "(work_item_id,attempt_id,event_type,from_status,to_status,lease_epoch,occurred_at) "
            "VALUES (?,?,?,?,?,?,?)",
            (work_item_id, attempt_id, kind, old, new, epoch, now),
        )

    @staticmethod
    def _assert_lease(row: sqlite3.Row | dict, lease: Lease, now: float) -> None:
        if (
            row["status"] != "leased"
            or row["lease_token"] != lease.lease_token
            or row["lease_epoch"] != lease.lease_epoch
            or row["lease_expires_at"] is None
            or now >= row["lease_expires_at"]
        ):
            raise LeaseFencedError("quick-scan work lease is stale")

    @staticmethod
    def _freeze_resolution_tx(
        connection: sqlite3.Connection,
        attempt_id: str,
        requested: str,
        policy: object,
        *,
        budget_only: bool,
        now: float,
    ) -> None:
        from src.providers.model_resolution import (
            model_resolution_sha256,
            normalize_model_resolution,
        )

        normalized = normalize_model_resolution(policy)
        encoded = json.dumps(normalized, sort_keys=True, separators=(",", ":"), ensure_ascii=True)
        connection.execute(
            "INSERT INTO quick_scan_attempt_resolution "
            "(attempt_id,work_attempt_id,budget_attempt_id,model_requested,policy_json,policy_sha256,prepared_at) "
            "VALUES (?,?,?,?,?,?,?)",
            (
                attempt_id,
                None if budget_only else attempt_id,
                attempt_id if budget_only else None,
                requested,
                encoded,
                model_resolution_sha256(normalized),
                now,
            ),
        )

    @staticmethod
    def _persist_native_events_tx(
        connection: sqlite3.Connection,
        attempt_id: str,
        receipt: object,
        *,
        new_response: bool = False,
    ) -> None:
        if not isinstance(receipt, dict) or "web_search_calls" not in receipt:
            return  # Historical receipts are never upgraded into invented events.
        canonical = json.dumps(
            _canonical_native_events(receipt["web_search_calls"]),
            ensure_ascii=True,
            sort_keys=True,
            separators=(",", ":"),
        )
        previous = connection.execute(
            "SELECT events_json FROM quick_scan_native_search_events WHERE attempt_id=?",
            (attempt_id,),
        ).fetchone()
        if previous is not None:
            if previous["events_json"] != canonical:
                raise WorkConflictError("durable native events are immutable")
            return
        if not new_response:
            raise WorkConflictError(
                "historical response with absent native events cannot be backfilled"
            )
        connection.execute(
            "INSERT INTO quick_scan_native_search_events VALUES (?,?,?,?,?)",
            (
                attempt_id,
                quick_scan_receipt_sha256(receipt),
                receipt["response_sha256"],
                canonical,
                hashlib.sha256(canonical.encode()).hexdigest(),
            ),
        )

    @classmethod
    def _persist_response_tx(
        cls,
        connection: sqlite3.Connection,
        attempt_id: str,
        receipt: object,
        *,
        receipt_sha256: Optional[str],
        now: float,
    ) -> None:
        safe = _sanitized_receipt(receipt)
        if safe.get("response_sha256") is None:
            return  # No decodable HTTP JSON, not a fabricated response.
        resolution = connection.execute(
            "SELECT * FROM quick_scan_attempt_resolution WHERE attempt_id=?",
            (attempt_id,),
        ).fetchone()
        if resolution is None:
            raise WorkConflictError("durable response requires a frozen dispatch")
        frozen = cls._resolution_record(resolution)
        actual_hash = quick_scan_receipt_sha256(safe)
        if receipt_sha256 is not None and receipt_sha256 != actual_hash:
            raise WorkConflictError("durable response receipt hash mismatch")
        if (
            safe.get("requested_model") != frozen["model_requested"]
            or safe.get("model_resolution_sha256") != frozen["policy_sha256"]
        ):
            raise WorkConflictError("durable response does not match frozen request")
        _sha256(safe.get("response_sha256"), "HTTP canonical JSON hash")
        encoded = json.dumps(safe, sort_keys=True, separators=(",", ":"), ensure_ascii=True)
        previous = connection.execute(
            "SELECT * FROM quick_scan_attempt_response WHERE attempt_id=?",
            (attempt_id,),
        ).fetchone()
        if previous is not None:
            if previous["receipt_json"] != encoded:
                raise WorkConflictError("durable model response is immutable")
            cls._persist_native_events_tx(connection, attempt_id, receipt)
            cls._response_record(connection, previous)
            return
        connection.execute(
            "INSERT INTO quick_scan_attempt_response (attempt_id,receipt_json,receipt_sha256,response_sha256,provider,protocol,model_requested,model_resolved,response_id,provider_attempt_id,recorded_at) VALUES (?,?,?,?,?,?,?,?,?,?,?)",
            (
                attempt_id,
                encoded,
                actual_hash,
                safe["response_sha256"],
                safe.get("provider"),
                safe.get("search_protocol"),
                safe.get("requested_model"),
                safe.get("actual_model"),
                safe.get("response_id"),
                safe.get("attempt_id"),
                now,
            ),
        )
        row = connection.execute(
            "SELECT * FROM quick_scan_attempt_response WHERE attempt_id=?",
            (attempt_id,),
        ).fetchone()
        cls._persist_native_events_tx(connection, attempt_id, receipt, new_response=True)
        cls._response_record(connection, row)

    def read_external_checkpoint_search(
        self, attempt_id: str, original_receipt: dict, proof: dict
    ) -> dict | None:
        """Verify the physical response and external-use proof in the owner."""
        with closing(self._connect()) as connection:
            original = self._attempt_response(connection, attempt_id)
            if original is None or original["receipt"] != original_receipt:
                raise WorkConflictError(
                    "external projection differs from the actual final response"
                )
            return self._external_checkpoint_projection(
                connection, attempt_id, proof, original_receipt=original["receipt"]
            )

    def read_provided_answer_sources(
        self, work_item_id: str, attempt_id: str, original_receipt: dict
    ) -> list[dict]:
        """Read provided sources bound to the original, already recorded attempt."""
        from .quick_scan_provided_context import api_provided_context_read_sources

        with closing(self._connect()) as connection:
            original = self._attempt_response(connection, attempt_id)
            if original is None or original["receipt"] != original_receipt:
                raise WorkConflictError("provided_context_original_receipt_mismatch")
            return cast(
                list[dict],
                api_provided_context_read_sources(
                    connection,
                    work_item_id=work_item_id,
                    attempt_id=attempt_id,
                    receipt=original["receipt"],
                ),
            )

    def save_received_research(
        self,
        attempt_id: str,
        visible_output: dict,
        *,
        record_response: Callable[[], bool],
        stage_for_recovery: bool = False,
    ) -> None:
        """Commit the original transport outcome with a replayable output in one transaction."""
        from src.utils.quick_scan_research_output import (
            api_research_output_persist,
            api_research_output_stage,
        )

        with self._transaction() as connection:
            if not record_response():
                return  # The receipt was retained but the logical attempt is uncertain.
            persist = (
                api_research_output_stage if stage_for_recovery else api_research_output_persist
            )
            try:
                persist(self, connection, attempt_id, visible_output)
            except Exception as error:
                raise ResearchOutputProjectionError(
                    "could not project received research"
                ) from error

    def configure_quick_scan_budget(self, policy: dict) -> dict:
        """Persist a secret-free budget/dispatch snapshot without resetting spend."""
        normalized = _budget_policy_projection(policy)
        with self._transaction() as connection:
            return self._ensure_budget_policy_tx(connection, normalized, now=self._now())

    @staticmethod
    def _ensure_budget_policy_tx(
        connection: sqlite3.Connection, normalized: dict, *, now: float
    ) -> dict:
        """Reuse the Q09 policy owner inside a caller's atomic intent transaction."""
        previous = connection.execute(
            "SELECT * FROM quick_scan_budget_policy WHERE policy_id=?",
            (normalized["policy_id"],),
        ).fetchone()
        attempts = connection.execute(
            "SELECT COUNT(*) FROM quick_scan_budget_attempt WHERE policy_id=?",
            (normalized["policy_id"],),
        ).fetchone()[0]
        if previous is not None:
            if previous["currency"] != normalized["currency"] and attempts:
                raise BudgetPolicyConflict("currency cannot change after budget attempts")
            if (
                previous["policy_version"] != normalized["policy_version"]
                and connection.execute(
                    "SELECT COUNT(*) FROM quick_scan_budget_attempt "
                    "WHERE policy_id=? AND status!='settled'",
                    (normalized["policy_id"],),
                ).fetchone()[0]
            ):
                raise BudgetPolicyConflict(
                    "policy version cannot change while attempts are active or unreconciled"
                )
            if (
                previous["policy_version"] == normalized["policy_version"]
                and previous["policy_snapshot_sha256"] != normalized["policy_snapshot_sha256"]
            ):
                raise BudgetPolicyConflict("policy version has conflicting contents")
        connection.execute(
            "INSERT INTO quick_scan_budget_policy (policy_id,policy_version,currency,"
            "pricing_basis,pricing_ref,max_cost_micros,max_requests,"
            "max_cost_per_attempt_micros,max_in_flight_total,quota_group_limits_json,"
            "route_limits_json,policy_snapshot_sha256,updated_at) "
            "VALUES (?,?,?,?,?,?,?,?,?,?,?,?,?) "
            "ON CONFLICT(policy_id) DO UPDATE SET policy_version=excluded.policy_version,"
            "currency=excluded.currency,pricing_basis=excluded.pricing_basis,"
            "pricing_ref=excluded.pricing_ref,max_cost_micros=excluded.max_cost_micros,"
            "max_requests=excluded.max_requests,"
            "max_cost_per_attempt_micros=excluded.max_cost_per_attempt_micros,"
            "max_in_flight_total=excluded.max_in_flight_total,"
            "quota_group_limits_json=excluded.quota_group_limits_json,"
            "route_limits_json=excluded.route_limits_json,"
            "policy_snapshot_sha256=excluded.policy_snapshot_sha256,updated_at=excluded.updated_at",
            (
                normalized["policy_id"],
                normalized["policy_version"],
                normalized["currency"],
                normalized["pricing_basis"],
                normalized["pricing_ref"],
                normalized["max_cost_micros"],
                normalized["max_requests"],
                normalized["max_cost_per_attempt_micros"],
                normalized["max_in_flight_total"],
                normalized["group_limits_json"],
                normalized["route_limits_json"],
                normalized["policy_snapshot_sha256"],
                now,
            ),
        )
        return normalized

    @staticmethod
    def _reserve_budget_attempt_tx(
        connection: sqlite3.Connection,
        *,
        normalized_policy: dict,
        budget_attempt_id: str,
        work_attempt_id: Optional[str],
        route_id: str,
        provider: str,
        model_requested: str,
        quota_group: str,
        now: float,
        model_resolution: Optional[dict] = None,
        work_item_id: Optional[str] = None,
        independent_task: Optional[dict] = None,
        company_request_scope=None,
    ) -> dict:
        _safe(budget_attempt_id, "budget_attempt_id")
        QuickScanWorkStore._check_company_request_scope_tx(connection, company_request_scope)
        if work_attempt_id is not None:
            _safe(work_attempt_id, "work_attempt_id")
        route_id = _safe_text(route_id, "route_id", maximum=200)
        provider = _safe_text(provider, "provider", maximum=200)
        model_requested = _safe_text(model_requested, "model_requested", maximum=200)
        quota_group = _safe_text(quota_group, "quota_group", maximum=200)
        policy_id = normalized_policy["policy_id"]
        current = connection.execute(
            "SELECT * FROM quick_scan_budget_policy WHERE policy_id=?", (policy_id,)
        ).fetchone()
        if current is None:
            raise BudgetAdmissionError.for_rule("budget_policy_not_configured")
        if (
            current["policy_version"] != normalized_policy["policy_version"]
            or current["policy_snapshot_sha256"] != normalized_policy["policy_snapshot_sha256"]
        ):
            raise BudgetAdmissionError.for_rule("budget_policy_version_stale")
        route_identity = normalized_policy["route_identity"].get(route_id)
        if route_identity != {
            "quota_group": quota_group,
            "provider_config_ref": provider,
            "model": model_requested,
        }:
            raise BudgetAdmissionError.for_rule("budget_route_not_in_policy")
        from src.utils.quick_scan_uncertain_seal import (
            continuation_exclusion,
            normalize_independent_task,
        )

        task = normalize_independent_task(independent_task)
        if task is not None and work_attempt_id is not None:
            raise BudgetAdmissionError.for_rule("research_continuation_cannot_bind_owner_work")
        exclusion = continuation_exclusion(connection, policy_id, task)
        from src.utils.quick_scan_owner_budget_continuation import reserve_projection

        try:
            owner_projection = reserve_projection(
                connection,
                budget_attempt_id=budget_attempt_id,
                work_attempt_id=work_attempt_id,
                policy_id=policy_id,
                route_id=route_id,
                provider=provider,
                model_requested=model_requested,
                quota_group=quota_group,
                now=now,
                work_item_id=work_item_id,
            )
        except ValueError as error:
            raise BudgetAdmissionError(str(error)) from error
        extra_risk_hold = 0
        extra_params: tuple = ()
        if owner_projection is not None:
            if task is not None:
                raise BudgetAdmissionError.for_rule("owner_exposure_cannot_mix_research_task")
            excluded = tuple(owner_projection["excluded_refs"])
            exclusion = "0"
            if excluded:
                # Only '?' placeholders are built here; all ids stay bound params.
                exclusion = "budget_attempt_id IN (" + ",".join("?" for _ in excluded) + ")"
                extra_params = excluded
        # Holds are conservative capacity reservations, never fabricated cash.
        from src.utils.quick_scan_owner_budget_continuation import risk_hold_total

        try:
            extra_risk_hold = risk_hold_total(connection, policy_id)
        except ValueError as error:
            raise BudgetAdmissionError(str(error)) from error
        unreconciled = connection.execute(
            "SELECT COUNT(*) FROM quick_scan_budget_attempt WHERE policy_id=? "  # nosec B608
            "AND status IN ('response_unpriced','failure_unpriced','outcome_uncertain') "
            f"AND NOT ({exclusion}) "
            "AND budget_attempt_id NOT IN (SELECT budget_attempt_id FROM quick_scan_quota_proof)",
            (policy_id, *extra_params),
        ).fetchone()[0]
        if unreconciled:
            raise BudgetAdmissionError.for_rule("budget_reconciliation_required")
        totals = connection.execute(
            "SELECT COALESCE(SUM(CASE WHEN status='settled' THEN actual_cost_micros ELSE 0 END),0) "
            "AS spent,COALESCE(SUM(CASE WHEN status!='settled' THEN reserved_cost_micros ELSE 0 END),0) "
            "AS reserved,COALESCE(SUM(request_counted),0) AS requests "
            "FROM quick_scan_budget_attempt WHERE policy_id=?",
            (policy_id,),
        ).fetchone()
        if (
            totals["spent"]
            + totals["reserved"]
            + extra_risk_hold
            + current["max_cost_per_attempt_micros"]
            > current["max_cost_micros"]
        ):
            raise BudgetAdmissionError.for_rule("budget_cost_limit")
        if totals["requests"] >= current["max_requests"]:
            raise BudgetAdmissionError.for_rule("budget_request_limit")

        # Retained old unknowns keep their original in-flight capacity too.
        # Only the reconciliation pause is narrowly excepted by owner policy.
        capacity_exclusion = "0" if owner_projection is not None else exclusion
        in_flight = connection.execute(
            "SELECT COUNT(*) FROM quick_scan_budget_attempt WHERE policy_id=? AND in_flight=1 "  # nosec B608
            f"AND NOT ({capacity_exclusion})",
            (policy_id,),
        ).fetchone()[0]
        if in_flight >= current["max_in_flight_total"]:
            raise BudgetAdmissionError.for_rule("dispatch_global_capacity_full")
        group_limits = json.loads(current["quota_group_limits_json"])
        route_limits = json.loads(current["route_limits_json"])
        if quota_group not in group_limits or route_id not in route_limits:
            raise BudgetAdmissionError.for_rule("budget_route_limit_missing")
        group_active = connection.execute(
            "SELECT COUNT(*) FROM quick_scan_budget_attempt WHERE policy_id=? "  # nosec B608
            "AND quota_group=? AND in_flight=1 "
            f"AND NOT ({capacity_exclusion})",
            (policy_id, quota_group),
        ).fetchone()[0]
        if group_active >= group_limits[quota_group]:
            raise BudgetAdmissionError.for_rule("dispatch_quota_group_capacity_full")
        route_active = connection.execute(
            "SELECT COUNT(*) FROM quick_scan_budget_attempt WHERE policy_id=? "  # nosec B608
            "AND route_id=? AND in_flight=1 "
            f"AND NOT ({capacity_exclusion})",
            (policy_id, route_id),
        ).fetchone()[0]
        if route_active >= route_limits[route_id]:
            raise BudgetAdmissionError.for_rule("dispatch_route_capacity_full")
        connection.execute(
            "INSERT INTO quick_scan_budget_attempt (budget_attempt_id,work_attempt_id,policy_id,"
            "policy_version,route_id,provider,model_requested,quota_group,currency,pricing_basis,"
            "pricing_ref,reserved_cost_micros,actual_cost_micros,request_counted,in_flight,status,"
            "created_at,send_intent_at) VALUES (?,?,?,?,?,?,?,?,?,?,?, ?,NULL,1,1,'in_flight',?,?)",
            (
                budget_attempt_id,
                work_attempt_id,
                policy_id,
                current["policy_version"],
                route_id,
                provider,
                model_requested,
                quota_group,
                current["currency"],
                current["pricing_basis"],
                current["pricing_ref"],
                current["max_cost_per_attempt_micros"],
                now,
                now,
            ),
        )
        if task is not None:
            connection.execute(
                "INSERT INTO quick_scan_research_attempt VALUES (?,?,?)",
                (budget_attempt_id, policy_id, task["task_id"]),
            )
        if work_attempt_id is None:
            QuickScanWorkStore._freeze_resolution_tx(
                connection,
                budget_attempt_id,
                model_requested,
                model_resolution,
                budget_only=True,
                now=now,
            )
        return dict(
            connection.execute(
                "SELECT * FROM quick_scan_budget_attempt WHERE budget_attempt_id=?",
                (budget_attempt_id,),
            ).fetchone()
        )

    def reserve_budget_attempt(
        self,
        policy: dict,
        *,
        budget_attempt_id: str,
        route_id: str,
        provider: str,
        model_requested: str,
        quota_group: str,
        model_resolution: Optional[dict] = None,
        independent_task: Optional[dict] = None,
        company_request_scope=None,
    ) -> dict:
        """Atomically reserve cost, request count, and global/group/route slots."""
        normalized = self.configure_quick_scan_budget(policy)
        with self._transaction() as connection:
            return self._reserve_budget_attempt_tx(
                connection,
                normalized_policy=normalized,
                budget_attempt_id=budget_attempt_id,
                work_attempt_id=None,
                route_id=route_id,
                provider=provider,
                model_requested=model_requested,
                quota_group=quota_group,
                now=self._now(),
                model_resolution=model_resolution,
                independent_task=independent_task,
                company_request_scope=company_request_scope,
            )

    def configure_prepaid_search_quota(self, budget_policy, search_policy):
        from src.utils.quick_scan_prepaid_quota import configure

        return configure(self, budget_policy, search_policy)

    def register_external_research_continuation(
        self, *, policy: dict, independent_task: dict, registration: dict
    ) -> dict:
        """Admit only the reviewed undispatched difference of a sealed research task."""
        from src.utils.quick_scan_external_continuation import register

        return cast(
            dict,
            register(
                self,
                policy=policy,
                independent_task=independent_task,
                registration=registration,
            ),
        )

    def begin_external_search(
        self,
        work_item_id: str,
        lease: Lease,
        *,
        policy: dict,
        plan: dict,
        route_id: str,
        provider: str,
        quota_group: str,
        adapter_version: str,
        search_policy_sha256: str,
        endpoint: str,
        independent_task: Optional[dict] = None,
    ) -> dict:
        """Reserve a linked external intent in the existing Q09 transaction."""
        from src.utils.quick_scan_external_journal import begin

        return begin(
            self,
            work_item_id,
            lease,
            policy=policy,
            plan=plan,
            route_id=route_id,
            provider=provider,
            quota_group=quota_group,
            adapter_version=adapter_version,
            search_policy_sha256=search_policy_sha256,
            endpoint=endpoint,
            independent_task=independent_task,
        )

    def begin_mcp_stage(
        self, work_item_id: str, lease: Lease, *, stage: str, **request: Any
    ) -> dict:
        from src.utils.quick_scan_mcp_journal import begin

        return begin(self, work_item_id, lease, stage=stage, **request)

    def get_mcp_stage(self, stage_id: str) -> dict:
        from src.utils.quick_scan_mcp_journal import get

        return get(self, stage_id)

    def consume_mcp_stage(self, stage_id: str, *, budget_attempt_id: str) -> None:
        from src.utils.quick_scan_mcp_journal import consume

        consume(self, stage_id, budget_attempt_id=budget_attempt_id)

    def record_mcp_stage(
        self,
        stage_id: str,
        *,
        receipt: dict,
        control: object,
        actual_cost: Optional[object] = None,
        cost_source_ref: Optional[str] = None,
    ) -> dict:
        from src.utils.quick_scan_mcp_journal import record_result

        return record_result(
            self,
            stage_id,
            receipt=receipt,
            control=control,
            actual_cost=actual_cost,
            cost_source_ref=cost_source_ref,
        )

    def get_mcp_binding(self, sequence_key: str) -> dict:
        from src.utils.quick_scan_mcp_journal import get_binding

        return get_binding(self, sequence_key)

    def lookup_external_search(
        self,
        work_item_id: str,
        lease: Lease,
        *,
        policy: dict,
        plan: dict,
        route_id: str,
        provider: str,
        quota_group: str,
        adapter_version: str,
        search_policy_sha256: str,
        endpoint: str,
        independent_task: Optional[dict] = None,
    ) -> Optional[dict]:
        """Read a matching intent/result without reserving another request."""
        from src.utils.quick_scan_external_journal import lookup

        return lookup(
            self,
            work_item_id,
            lease,
            policy=policy,
            plan=plan,
            route_id=route_id,
            provider=provider,
            quota_group=quota_group,
            adapter_version=adapter_version,
            search_policy_sha256=search_policy_sha256,
            endpoint=endpoint,
            independent_task=independent_task,
        )

    def consume_external_search(self, operation_id: str, *, budget_attempt_id: str) -> None:
        from src.utils.quick_scan_external_journal import consume

        consume(self, operation_id, budget_attempt_id=budget_attempt_id)

    def record_external_context_use_intent(
        self, work_item_id: str, lease: Lease, attempt_id: str, **context: Any
    ) -> dict:
        from src.utils.quick_scan_external_journal import record_use

        return record_use(self, work_item_id, lease, attempt_id, **context)

    def get_external_context_use(self, attempt_id: str) -> Optional[dict]:
        from src.utils.quick_scan_external_journal import get_use

        return get_use(self, attempt_id)

    def get_external_search(self, operation_id: str) -> dict:
        from src.utils.quick_scan_external_journal import get

        return get(self, operation_id)

    def record_external_search(
        self,
        operation_id: str,
        *,
        receipt: dict,
        actual_cost: Optional[object] = None,
        cost_source_ref: Optional[str] = None,
    ) -> dict:
        from src.utils.quick_scan_external_journal import record_result

        return record_result(
            self,
            operation_id,
            receipt=receipt,
            actual_cost=actual_cost,
            cost_source_ref=cost_source_ref,
        )

    @staticmethod
    def _record_budget_outcome_tx(
        connection: sqlite3.Connection,
        budget_attempt_id: str,
        *,
        outcome: str,
        http_status_code: Optional[int],
        now: float,
        actual_cost_micros: Optional[int] = None,
        cost_source_ref: Optional[str] = None,
    ) -> dict:
        row = connection.execute(
            "SELECT * FROM quick_scan_budget_attempt WHERE budget_attempt_id=?",
            (budget_attempt_id,),
        ).fetchone()
        if row is None:
            raise KeyError("unknown budget attempt")
        if outcome not in {"confirmed_failure", "response_available", "unknown"}:
            raise ValueError("invalid budget attempt outcome")
        if http_status_code is not None and (
            type(http_status_code) is not int or not 100 <= http_status_code <= 599
        ):
            raise ValueError("invalid http_status_code")
        if outcome == "response_available" and (
            http_status_code is None or not 200 <= http_status_code < 300
        ):
            raise ValueError("successful outcome requires a 2xx response")
        if outcome == "confirmed_failure" and (
            http_status_code is None or not 400 <= http_status_code <= 599
        ):
            raise ValueError("confirmed failure requires a received error response")
        if actual_cost_micros is not None:
            if type(actual_cost_micros) is not int or actual_cost_micros < 0:
                raise ValueError("invalid actual cost")
            if not cost_source_ref:
                raise ValueError("exact actual cost requires a source reference")
            cost_source_ref = _safe_text(cost_source_ref, "cost_source_ref", maximum=300)
        if actual_cost_micros is not None and (
            outcome != "unknown" or http_status_code is not None
        ):
            status = "settled"
            in_flight = 0
            reconciled_at = now
        else:
            reconciled_at = None
            if outcome == "unknown" and http_status_code is None:
                status = "outcome_uncertain"
                in_flight = 1
            elif outcome == "response_available":
                status = "response_unpriced"
                in_flight = 0
            else:
                status = "failure_unpriced"
                in_flight = 0
        expected_cost = actual_cost_micros if status == "settled" else None
        expected_source = cost_source_ref if status == "settled" else None
        if row["status"] != "in_flight":
            terminal_matches = True
            if row["status"] == "settled":
                prior_terminal = connection.execute(
                    "SELECT terminal_outcome FROM quick_scan_budget_terminal "
                    "WHERE budget_attempt_id=?",
                    (budget_attempt_id,),
                ).fetchone()
                expected_terminal = {
                    "response_available": "completed",
                    "confirmed_failure": "confirmed_failure",
                    "unknown": "unknown",
                }[outcome]
                terminal_matches = (
                    prior_terminal is not None
                    and prior_terminal["terminal_outcome"] == expected_terminal
                )
            if (
                row["status"] == status
                and row["in_flight"] == in_flight
                and row["http_status_code"] == http_status_code
                and row["actual_cost_micros"] == expected_cost
                and row["cost_source_ref"] == expected_source
                and terminal_matches
            ):
                return dict(row)
            raise WorkConflictError("budget attempt already has a different outcome")
        connection.execute(
            "UPDATE quick_scan_budget_attempt SET status=?,in_flight=?,http_status_code=?,"
            "actual_cost_micros=?,cost_source_ref=?,completed_at=?,reconciled_at=? "
            "WHERE budget_attempt_id=? AND status='in_flight'",
            (
                status,
                in_flight,
                http_status_code,
                expected_cost,
                expected_source,
                now,
                reconciled_at,
                budget_attempt_id,
            ),
        )
        if status == "settled":
            terminal_outcome = {
                "response_available": "completed",
                "confirmed_failure": "confirmed_failure",
                "unknown": "unknown",
            }[outcome]
            connection.execute(
                "INSERT INTO quick_scan_budget_terminal "
                "(budget_attempt_id,terminal_outcome,settled_at) VALUES (?,?,?)",
                (budget_attempt_id, terminal_outcome, now),
            )
        return dict(
            connection.execute(
                "SELECT * FROM quick_scan_budget_attempt WHERE budget_attempt_id=?",
                (budget_attempt_id,),
            ).fetchone()
        )

    def record_budget_outcome(
        self,
        budget_attempt_id: str,
        *,
        outcome: str,
        http_status_code: Optional[int],
        actual_cost: Optional[object] = None,
        cost_source_ref: Optional[str] = None,
        execution_receipt: Optional[dict] = None,
    ) -> dict:
        """Record transport completion; unknown charges remain reserved and pause admission."""
        actual_micros = (
            None
            if actual_cost is None
            else _cost_to_micros(actual_cost, "actual_cost", allow_zero=True)
        )
        with self._transaction() as connection:
            now = self._now()
            if execution_receipt is not None:
                self._persist_response_tx(
                    connection,
                    budget_attempt_id,
                    execution_receipt,
                    receipt_sha256=None,
                    now=now,
                )
            return self._record_budget_outcome_tx(
                connection,
                budget_attempt_id,
                outcome=outcome,
                http_status_code=http_status_code,
                now=now,
                actual_cost_micros=actual_micros,
                cost_source_ref=cost_source_ref,
            )

    def reconcile_budget_attempt(
        self,
        budget_attempt_id: str,
        *,
        resolved_outcome: str,
        actual_cost: object,
        cost_source_ref: str,
    ) -> dict:
        """Settle a retained reservation only after a verifiable provider cost/outcome."""
        if resolved_outcome not in {
            "completed",
            "confirmed_failure",
            "confirmed_not_sent",
        }:
            raise ValueError("invalid reconciled outcome")
        actual_micros = _cost_to_micros(actual_cost, "actual_cost", allow_zero=True)
        if resolved_outcome == "confirmed_not_sent" and actual_micros != 0:
            raise ValueError("confirmed_not_sent must have zero cost")
        request_counted = 0 if resolved_outcome == "confirmed_not_sent" else 1
        source = _safe_text(cost_source_ref, "cost_source_ref", maximum=300)
        with self._transaction() as connection:
            now = self._now()
            row = connection.execute(
                "SELECT * FROM quick_scan_budget_attempt WHERE budget_attempt_id=?",
                (budget_attempt_id,),
            ).fetchone()
            if row is None:
                raise KeyError("unknown budget attempt")
            quota_proof = connection.execute(
                "SELECT 1 FROM quick_scan_quota_proof WHERE budget_attempt_id=?",
                (budget_attempt_id,),
            ).fetchone()
            if quota_proof is not None and resolved_outcome != "completed":
                raise WorkConflictError(
                    "observed prepaid response cannot be reclassified as not sent or failed"
                )
            if row["status"] == "settled":
                prior_terminal = connection.execute(
                    "SELECT terminal_outcome FROM quick_scan_budget_terminal "
                    "WHERE budget_attempt_id=?",
                    (budget_attempt_id,),
                ).fetchone()
                if (
                    prior_terminal is not None
                    and prior_terminal["terminal_outcome"] == resolved_outcome
                    and row["actual_cost_micros"] == actual_micros
                    and row["cost_source_ref"] == source
                    and row["request_counted"] == request_counted
                ):
                    return dict(row)
                raise WorkConflictError("budget attempt was already reconciled differently")
            prior_terminal = connection.execute(
                "SELECT terminal_outcome FROM quick_scan_budget_terminal "
                "WHERE budget_attempt_id=?",
                (budget_attempt_id,),
            ).fetchone()
            if prior_terminal is not None:
                raise WorkConflictError("budget attempt has an unexpected prior terminal outcome")
            connection.execute(
                "UPDATE quick_scan_budget_attempt SET status='settled',actual_cost_micros=?,"
                "request_counted=?,in_flight=0,cost_source_ref=?,completed_at=?,reconciled_at=? "
                "WHERE budget_attempt_id=?",
                (actual_micros, request_counted, source, now, now, budget_attempt_id),
            )
            connection.execute(
                "INSERT INTO quick_scan_budget_terminal "
                "(budget_attempt_id,terminal_outcome,settled_at) VALUES (?,?,?)",
                (budget_attempt_id, resolved_outcome, now),
            )
            return dict(
                connection.execute(
                    "SELECT * FROM quick_scan_budget_attempt WHERE budget_attempt_id=?",
                    (budget_attempt_id,),
                ).fetchone()
            )

    def amend_isolated_research_budget(
        self,
        *,
        old_policy: dict,
        new_policy: dict,
        expected_policy_snapshot_sha256: str,
        audit: dict,
    ) -> dict:
        """Explicit audited expansion under the existing research budget identity."""
        from src.utils.quick_scan_uncertain_seal import amend_research_budget

        return amend_research_budget(
            self,
            old_policy=old_policy,
            new_policy=new_policy,
            expected_policy_snapshot_sha256=expected_policy_snapshot_sha256,
            audit=audit,
        )

    def seal_uncertain_budget_attempt(
        self, budget_attempt_id: str, *, source_task: dict, audit: dict
    ) -> dict:
        """Record reviewed isolation, preserving unknown outcome and full reservation."""
        from src.utils.quick_scan_uncertain_seal import seal_uncertain

        return seal_uncertain(self, budget_attempt_id, source_task=source_task, audit=audit)

    def count_route_in_flight_budget_attempts(self, policy_id: str, route_id: str) -> int:
        """Count active reservations for one route without exposing ledger SQL."""
        _safe(policy_id, "policy_id")
        _safe(route_id, "route_id")
        with closing(self._connect()) as connection:
            if not connection.in_transaction:
                connection.execute("BEGIN")
            if (
                connection.execute(
                    "SELECT 1 FROM quick_scan_budget_policy WHERE policy_id=?", (policy_id,)
                ).fetchone()
                is None
            ):
                raise KeyError("unknown budget policy")
            row = connection.execute(
                "SELECT COUNT(*) FROM quick_scan_budget_attempt "
                "WHERE policy_id=? AND route_id=? AND in_flight=1",
                (policy_id, route_id),
            ).fetchone()
            return int(row[0] or 0)

    def create_or_attach(
        self,
        *,
        entity_id: str,
        question_id: str,
        generation: int,
        scope: str,
        scope_id: str,
        identity_revision: int,
        source_binding_version: int,
        identity_state: str,
        source_binding_ref: str,
        source_binding_refs: Sequence[str],
        identity_snapshot_sha256: str,
        question_fingerprint: str,
        routing_fingerprint: str,
        run_id: str,
        scan_id: str,
        owner_refresh_binding: Optional[dict] = None,
    ) -> dict:
        """Atomically attach a run to the one immutable logical work item."""
        if not _ENTITY_ID.fullmatch(_safe(entity_id, "entity_id")):
            raise ValueError("invalid entity_id")
        _safe(question_id, "question_id")
        _safe(scope_id, "scope_id")
        if type(generation) is not int or generation < 1:
            raise ValueError("invalid generation")
        if type(identity_revision) is not int or identity_revision < 1:
            raise ValueError("invalid identity_revision")
        if type(source_binding_version) is not int or source_binding_version < 1:
            raise ValueError("invalid source_binding_version")
        if not isinstance(identity_state, str) or identity_state not in {
            "provisional",
            "verified",
        }:
            raise ValueError("invalid identity_state")
        if scope == "entity":
            if scope_id != entity_id:
                raise ValueError("entity scope_id must equal entity_id")
        elif scope == "security":
            if not _SECURITY_ID.fullmatch(scope_id):
                raise ValueError("invalid security scope_id")
        elif scope == "segment":
            if not _SEGMENT_ID.fullmatch(scope_id):
                raise ValueError("invalid segment scope_id")
        else:
            raise ValueError("invalid scope")
        if not _BINDING_ID.fullmatch(_safe(source_binding_ref, "source_binding_ref")):
            raise ValueError("invalid source_binding_ref")
        source_binding_refs_json = _canonical_bindings(source_binding_ref, source_binding_refs)
        if identity_state == "provisional" and len(source_binding_refs) != 1:
            raise ValueError("provisional identity requires one source binding")
        _sha256(identity_snapshot_sha256, "identity_snapshot_sha256")
        _sha256(question_fingerprint, "question_fingerprint")
        _sha256(routing_fingerprint, "routing_fingerprint")
        _safe(run_id, "run_id")
        _safe(scan_id, "scan_id")
        with self._transaction() as connection:
            now = self._now()
            row = connection.execute(
                "SELECT * FROM work_item WHERE entity_id=? AND question_id=? "
                "AND generation=? AND scope=? AND scope_id=? AND identity_revision=? "
                "AND source_binding_version=? AND identity_state=? AND source_binding_refs_json=?",
                (
                    entity_id,
                    question_id,
                    generation,
                    scope,
                    scope_id,
                    identity_revision,
                    source_binding_version,
                    identity_state,
                    source_binding_refs_json,
                ),
            ).fetchone()
            if row is None:
                work_item_id = "WORK_" + uuid.uuid4().hex
                connection.execute(
                    "INSERT INTO work_item (work_item_id,entity_id,question_id,generation,scope,scope_id,"
                    "identity_revision,source_binding_version,identity_state,source_binding_ref,"
                    "source_binding_refs_json,identity_snapshot_sha256,"
                    "question_fingerprint,routing_fingerprint,status,lease_epoch,created_at,updated_at) "
                    "VALUES (?,?,?,?,?,?,?,?,?,?,?,?,?,?,'pending',0,?,?)",
                    (
                        work_item_id,
                        entity_id,
                        question_id,
                        generation,
                        scope,
                        scope_id,
                        identity_revision,
                        source_binding_version,
                        identity_state,
                        source_binding_ref,
                        source_binding_refs_json,
                        identity_snapshot_sha256,
                        question_fingerprint,
                        routing_fingerprint,
                        now,
                        now,
                    ),
                )
                self._event(connection, work_item_id, "created", 0, now, new="pending")
            else:
                work_item_id = row["work_item_id"]
                frozen = (
                    "identity_snapshot_sha256",
                    "question_fingerprint",
                    "routing_fingerprint",
                )
                proposed = locals()
                if any(row[name] != proposed[name] for name in frozen):
                    raise WorkConflictError("logical work key conflicts with frozen inputs")
            if owner_refresh_binding is not None:
                from src.utils.quick_scan_owner_refresh_journal import (
                    api_owner_refresh_journal_bind as bind_owner_refresh,
                )

                bind_owner_refresh(
                    connection,
                    dict(self._item(connection, work_item_id)),
                    owner_refresh_binding,
                    new_item=row is None,
                    now=self._now(),
                )
            added = connection.execute(
                "INSERT OR IGNORE INTO work_run_ref (work_item_id,run_id,scan_id,attached_at) "
                "VALUES (?,?,?,?)",
                (work_item_id, run_id, scan_id, now),
            ).rowcount
            if added:
                epoch = 0 if row is None else row["lease_epoch"]
                self._event(connection, work_item_id, "attached_run", epoch, now)
            return dict(self._item(connection, work_item_id))

    def _claim_pending_in_transaction(
        self, connection, work_item_id, seconds, now
    ) -> Optional[Lease]:
        """Shared original claim transition; its caller owns the SQLite transaction."""
        row = self._item(connection, work_item_id)
        if row["status"] != "pending":
            return None
        token = uuid.uuid4().hex
        epoch = row["lease_epoch"] + 1
        changed = connection.execute(
            "UPDATE work_item SET status='leased', lease_token=?, lease_epoch=?, "
            "lease_expires_at=?, updated_at=? WHERE work_item_id=? AND status='pending' "
            "AND lease_epoch=?",
            (token, epoch, now + seconds, now, work_item_id, row["lease_epoch"]),
        ).rowcount
        if changed != 1:
            raise LeaseFencedError("quick-scan work claim lost race")
        self._event(
            connection,
            work_item_id,
            "claimed",
            epoch,
            now,
            old="pending",
            new="leased",
        )
        return Lease(token, epoch)

    def claim(self, work_item_id: str, *, lease_seconds: float) -> Optional[Lease]:
        """Claim only pending work; expired leases require explicit recovery first."""
        _safe(work_item_id, "work_item_id")
        seconds = _positive_number(lease_seconds, "lease_seconds", maximum=86400)
        with self._transaction() as connection:
            now = self._now()
            return self._claim_pending_in_transaction(connection, work_item_id, seconds, now)

    def claim_refresh_action_batch(
        self,
        *,
        confirmation_id,
        expected_input_sha256,
        work_item_ids,
        run_id,
        scan_id,
        lease_seconds,
        dispatch_deadline=None,
    ):
        """Claim exact existing admitted work atomically; no owner/network authority.

        The original approved session separately checks current native permission.
        This primitive never creates work or reserves a request. Only v1.6
        settled refusals can retain a live lease or use original expired-lease recovery.
        Original transport still authenticates current permission before every POST.
        """
        from .quick_scan_refresh_admission_journal import read_record
        from .quick_scan_result_outbox import canonical_sha256

        _safe(confirmation_id, "confirmation_id")
        _sha256(expected_input_sha256, "expected_input_sha256")
        _safe(run_id, "run_id")
        _safe(scan_id, "scan_id")
        seconds = _positive_number(lease_seconds, "lease_seconds", maximum=86400)
        if (
            not isinstance(work_item_ids, (list, tuple))
            or not 1 <= len(work_item_ids) <= 30
            or any(not isinstance(v, str) for v in work_item_ids)
            or len(set(work_item_ids)) != len(work_item_ids)
        ):
            raise ValueError("refresh_batch_exact_work_ids_required")
        for work_id in work_item_ids:
            _safe(work_id, "work_item_id")
        if dispatch_deadline is not None and (
            type(dispatch_deadline) not in (int, float)
            or not math.isfinite(dispatch_deadline)
            or dispatch_deadline <= 0
        ):
            raise ValueError("refresh_batch_deadline_invalid")
        with self._transaction() as connection:
            record = read_record(connection, confirmation_id)
            if record is None or canonical_sha256(record["inputs"]) != expected_input_sha256:
                raise WorkConflictError("refresh_batch_original_action_changed")
            admitted = {row["work_item_id"] for row in record["receipt"]["items"]}
            if not set(work_item_ids) <= admitted:
                raise WorkConflictError("refresh_batch_work_not_registered")
            pending = []
            for work_id in work_item_ids:
                row = self._item(connection, work_id)
                if row["status"] != "pending":
                    from .quick_scan_owner_refresh_journal import (
                        api_owner_refresh_journal_read as read,
                    )

                    bound = read(connection, work_id)
                    latest = connection.execute(
                        "SELECT * FROM attempt WHERE work_item_id=? "
                        "ORDER BY ordinal DESC LIMIT 1",
                        (work_id,),
                    ).fetchone()
                    if (
                        bound is None
                        or bound["binding"]["protocol"] != "stockqa.owner_refresh_binding/5.0.0"
                        or row["status"] != "leased"
                        or latest is None
                        or latest["phase"] != "confirmed_failure"
                        or latest["lease_epoch"] != row["lease_epoch"]
                        or latest["lease_token"] != row["lease_token"]
                        or not self._attempt_failure_settled_tx(connection, latest)
                        or connection.execute(
                            "SELECT 1 FROM answer_checkpoint WHERE work_item_id=?", (work_id,)
                        ).fetchone()
                        is not None
                    ):
                        raise WorkConflictError("refresh_batch_work_not_pending")
                    if row["lease_expires_at"] <= self._now():
                        # Original expiry logic fences the old worker. Unknown
                        # sends are excluded above and remain unreplayable.
                        self.recover_expired(work_id)
                        row = self._item(connection, work_id)
                        if row["status"] != "pending":
                            raise WorkConflictError("refresh_batch_work_not_pending")
                later = connection.execute(
                    "SELECT 1 FROM work_item WHERE entity_id=? AND question_id=? "
                    "AND scope=? AND scope_id=? AND generation>? LIMIT 1",
                    (
                        row["entity_id"],
                        row["question_id"],
                        row["scope"],
                        row["scope_id"],
                        row["generation"],
                    ),
                ).fetchone()
                if later is not None:
                    raise WorkConflictError("refresh_batch_work_superseded")
                pending.append(row)
            if dispatch_deadline is not None and time.monotonic() >= dispatch_deadline:
                raise WorkConflictError("refresh_batch_dispatch_deadline_reached")
            now = self._now()
            result = []
            for row in pending:
                added = connection.execute(
                    "INSERT OR IGNORE INTO work_run_ref (work_item_id,run_id,scan_id,attached_at) VALUES (?,?,?,?)",
                    (row["work_item_id"], run_id, scan_id, now),
                ).rowcount
                if added:
                    self._event(
                        connection,
                        row["work_item_id"],
                        "attached_run",
                        row["lease_epoch"],
                        now,
                    )
                lease = (
                    Lease(row["lease_token"], row["lease_epoch"])
                    if row["status"] == "leased"
                    else self._claim_pending_in_transaction(
                        connection, row["work_item_id"], seconds, now
                    )
                )
                if lease is None:
                    raise LeaseFencedError("refresh_batch_claim_lost_race")
                result.append({"work_item_id": row["work_item_id"], "lease": lease})
            return result

    def prepare_attempt(
        self,
        work_item_id: str,
        lease: Lease,
        *,
        route_id: str,
        provider: str,
        model_requested: str,
        request_cache_key: str,
        prompt_sha256: str,
        allow_format_repair: bool = False,
        model_resolution: Optional[dict] = None,
        research_session_id: Optional[str] = None,
        research_intent_sha256: Optional[str] = None,
    ) -> dict:
        """Freeze one native send; explicit research turns retain all guards."""
        if type(allow_format_repair) is not bool:
            raise ValueError("allow_format_repair must be a boolean")
        for label, value in (
            ("route_id", route_id),
            ("provider", provider),
            ("model_requested", model_requested),
        ):
            _safe(value, label)
        if not isinstance(request_cache_key, str) or not _REQUEST_KEY.fullmatch(request_cache_key):
            raise ValueError("invalid request_cache_key")
        _sha256(prompt_sha256, "prompt_sha256")
        with self._transaction() as connection:
            now = self._now()
            item = self._item(connection, work_item_id)
            self._assert_lease(item, lease, now)
            previous = connection.execute(
                "SELECT * FROM attempt WHERE work_item_id=? ORDER BY ordinal DESC LIMIT 1",
                (work_item_id,),
            ).fetchone()
            from .quick_scan_owner_refresh_journal import (
                api_owner_refresh_journal_read as read,
            )

            bound = read(connection, work_item_id)
            if (
                bound is not None
                and bound["binding"]["protocol"] == "stockqa.owner_refresh_binding/5.0.0"
            ):
                targets = bound["binding"]["ordered_route_targets"]

                def rank(route, ref, model):
                    found = [
                        i
                        for i, t in enumerate(targets)
                        if (t["route_id"], t["provider_config_ref"], t["model"])
                        == (route, ref, model)
                    ]
                    if len(found) != 1:
                        raise WorkConflictError("ordered_route_not_approved")
                    return found[0]

                current_rank = rank(route_id, provider, model_requested)
                if previous is not None:
                    previous_rank = rank(
                        previous["route_id"], previous["provider"], previous["model_requested"]
                    )
                    if previous["phase"] == "confirmed_failure" and (
                        current_rank <= previous_rank
                        or not self._attempt_failure_settled_tx(connection, previous)
                    ):
                        raise WorkConflictError("ordered_route_must_advance_after_settled_refusal")
                    if previous["phase"] == "abandoned_unsent" and current_rank < previous_rank:
                        raise WorkConflictError("ordered_route_cannot_move_backwards")
            research_turn_index = None
            if research_session_id is None and research_intent_sha256 is not None:
                raise WorkConflictError("research intent requires original registration")
            if research_session_id is not None:
                if allow_format_repair:
                    raise WorkConflictError("research session cannot masquerade as format repair")
                from .quick_scan_research_session import (
                    api_research_session_guard_turn as guard_turn,
                )

                research_turn_index = guard_turn(
                    self,
                    connection,
                    item,
                    lease,
                    previous,
                    session_id=research_session_id,
                    route_id=route_id,
                    provider=provider,
                    model_requested=model_requested,
                    request_cache_key=request_cache_key,
                    model_resolution=model_resolution,
                    intent_sha256=research_intent_sha256,
                )
            if (
                research_turn_index is None
                and previous is not None
                and previous["phase"]
                not in {
                    "confirmed_failure",
                    "abandoned_unsent",
                }
            ):
                if connection.execute(
                    "SELECT 1 FROM quick_scan_question_pack_member WHERE attempt_id=?",
                    (previous["attempt_id"],),
                ).fetchone():
                    raise WorkConflictError(
                        "previous question pack attempt is unresolved; cannot be automatically reasked as a single format repair"
                    )
                is_explicit_format_repair = (
                    allow_format_repair
                    and previous["phase"] == "response_available"
                    and previous["lease_epoch"] == lease.lease_epoch
                    and previous["lease_token"] == lease.lease_token
                    and previous["route_id"] == route_id
                    and previous["provider"] == provider
                    and previous["model_requested"] == model_requested
                    and previous["prompt_sha256"] != prompt_sha256
                    and previous["request_cache_key"] != request_cache_key
                    and connection.execute(
                        "SELECT COUNT(*) FROM attempt WHERE work_item_id=? "
                        "AND lease_epoch=? AND lease_token=? AND phase='response_available'",
                        (work_item_id, lease.lease_epoch, lease.lease_token),
                    ).fetchone()[0]
                    == 1
                )
                if not is_explicit_format_repair:
                    raise WorkConflictError("previous attempt is unresolved")
                from src.providers.model_resolution import model_resolution_sha256

                frozen = connection.execute(
                    "SELECT * FROM quick_scan_attempt_resolution WHERE attempt_id=?",
                    (previous["attempt_id"],),
                ).fetchone()
                if frozen is None or frozen["policy_sha256"] != model_resolution_sha256(
                    model_resolution
                ):
                    raise WorkConflictError("format repair conflicts with frozen model resolution")
            same_key = connection.execute(
                "SELECT attempt_id,work_item_id,provider,model_requested,route_id,prompt_sha256 "
                "FROM attempt WHERE request_cache_key=? LIMIT 1",
                (request_cache_key,),
            ).fetchone()
            exact_request = {
                "provider": provider,
                "model_requested": model_requested,
                "route_id": route_id,
                "prompt_sha256": prompt_sha256,
            }
            if same_key is not None and (
                same_key["work_item_id"] != work_item_id
                or any(same_key[name] != value for name, value in exact_request.items())
            ):
                raise WorkConflictError("request key conflicts with frozen attempt inputs")
            if same_key is not None:
                from src.providers.model_resolution import (
                    model_resolution_sha256,
                    normalize_model_resolution,
                )

                frozen = connection.execute(
                    "SELECT * FROM quick_scan_attempt_resolution WHERE attempt_id=?",
                    (same_key["attempt_id"],),
                ).fetchone()
                requested_policy = normalize_model_resolution(model_resolution)
                if (frozen is None and requested_policy["aliases"]) or (
                    frozen is not None
                    and frozen["policy_sha256"] != model_resolution_sha256(requested_policy)
                ):
                    raise WorkConflictError("request key conflicts with frozen model resolution")
            attempt_id = "ATTEMPT_" + uuid.uuid4().hex
            ordinal = 1 if previous is None else previous["ordinal"] + 1
            connection.execute(
                "INSERT INTO attempt (attempt_id,work_item_id,lease_epoch,lease_token,ordinal,"
                "route_id,provider,model_requested,request_cache_key,prompt_sha256,phase,prepared_at) "
                "VALUES (?,?,?,?,?,?,?,?,?,?,'prepared',?)",
                (
                    attempt_id,
                    work_item_id,
                    lease.lease_epoch,
                    lease.lease_token,
                    ordinal,
                    route_id,
                    provider,
                    model_requested,
                    request_cache_key,
                    prompt_sha256,
                    now,
                ),
            )
            self._freeze_resolution_tx(
                connection,
                attempt_id,
                model_requested,
                model_resolution,
                budget_only=False,
                now=now,
            )
            if research_turn_index is not None:
                from .quick_scan_research_session import (
                    api_research_session_attach_turn as attach_turn,
                )

                attach_turn(
                    connection,
                    research_session_id,
                    research_turn_index,
                    attempt_id,
                    request_cache_key,
                    research_intent_sha256,
                )
            self._event(
                connection,
                work_item_id,
                "attempt_prepared",
                lease.lease_epoch,
                now,
                attempt_id=attempt_id,
            )
            return dict(
                connection.execute(
                    "SELECT * FROM attempt WHERE attempt_id=?", (attempt_id,)
                ).fetchone()
            )

    def mark_send_intent(
        self,
        work_item_id: str,
        lease: Lease,
        attempt_id: str,
        *,
        budget_policy: Optional[dict] = None,
        budget_route: Optional[dict] = None,
        company_request_scope=None,
    ) -> SendPermit:
        """Commit intent with synchronous=FULL before returning permission to POST."""
        _safe(attempt_id, "attempt_id")
        if (budget_policy is None) != (budget_route is None):
            raise ValueError("budget policy and route must be supplied together")
        normalized_policy = (
            None if budget_policy is None else _budget_policy_projection(budget_policy)
        )
        with self._transaction() as connection:
            now = self._now()
            from src.utils.quick_scan_question_pack_journal import (
                api_question_pack_journal_guard_individual as guard_individual,
            )

            guard_individual(connection, self, attempt_id)
            item = self._item(connection, work_item_id)
            self._assert_lease(item, lease, now)
            from src.utils.quick_scan_owner_refresh_journal import (
                api_owner_refresh_journal_guard_send as guard_send,
            )

            guard_send(connection, dict(item), now=self._now())
            from src.utils.quick_scan_subject_journal import (
                guard_send as guard_subject_send,
            )

            guard_subject_send(connection, dict(item), attempt_id)
            if normalized_policy is not None:
                if budget_route is None:
                    raise RuntimeError("mark_send_intent: budget_route is None")
                route_id = budget_route.get("route_id")
                provider = budget_route.get("provider")
                model_requested = budget_route.get("model_requested")
                quota_group = budget_route.get("quota_group")
                if (
                    route_id is None
                    or provider is None
                    or model_requested is None
                    or quota_group is None
                ):
                    raise RuntimeError("mark_send_intent: budget_route fields are missing")
                self._reserve_budget_attempt_tx(
                    connection,
                    normalized_policy=normalized_policy,
                    budget_attempt_id=attempt_id,
                    work_attempt_id=attempt_id,
                    route_id=route_id,
                    provider=provider,
                    model_requested=model_requested,
                    quota_group=quota_group,
                    now=now,
                    company_request_scope=company_request_scope,
                )
            changed = connection.execute(
                "UPDATE attempt SET phase='send_intent',send_intent_at=? "
                "WHERE attempt_id=? AND work_item_id=? AND lease_epoch=? "
                "AND lease_token=? AND phase='prepared'",
                (now, attempt_id, work_item_id, lease.lease_epoch, lease.lease_token),
            ).rowcount
            if changed != 1:
                raise WorkConflictError("attempt is not prepared under this lease")
            self._event(
                connection,
                work_item_id,
                "send_intent",
                lease.lease_epoch,
                now,
                attempt_id=attempt_id,
            )
        return SendPermit(attempt_id, now, lease.lease_epoch)

    def record_attempt_outcome(
        self,
        work_item_id: str,
        lease: Lease,
        attempt_id: str,
        *,
        outcome: str,
        http_status_code: Optional[int] = None,
        receipt_sha256: Optional[str] = None,
        failure_category: Optional[str] = None,
        provider_error_code: Optional[str] = None,
        request_id: Optional[str] = None,
        actual_cost: Optional[object] = None,
        cost_source_ref: Optional[str] = None,
        execution_receipt: Optional[dict] = None,
    ) -> None:
        """Record a sanitized transport outcome; answer checkpoint is Q07."""
        if outcome not in {"confirmed_failure", "response_available", "unknown"}:
            raise ValueError("invalid attempt outcome")
        if http_status_code is not None and (
            type(http_status_code) is not int or not 100 <= http_status_code <= 599
        ):
            raise ValueError("invalid http_status_code")
        if receipt_sha256 is not None:
            _sha256(receipt_sha256, "receipt_sha256")
        if failure_category is not None:
            _safe(failure_category, "failure_category")
        if provider_error_code is not None:
            _safe(provider_error_code, "provider_error_code")
        if request_id is not None:
            _safe(request_id, "request_id")
        actual_cost_micros = (
            None
            if actual_cost is None
            else _cost_to_micros(actual_cost, "actual_cost", allow_zero=True)
        )
        if actual_cost_micros is not None and cost_source_ref is None:
            raise ValueError("exact actual cost requires a source reference")
        if cost_source_ref is not None:
            cost_source_ref = _safe_text(cost_source_ref, "cost_source_ref", maximum=300)
        confirmed_auth_refusal = (
            http_status_code in {401, 403}
            and receipt_sha256 is not None
            and failure_category == "authentication_rejected"
        )
        confirmed_model_refusal = (
            http_status_code == 404
            and receipt_sha256 is not None
            and failure_category == "model_or_endpoint_unavailable"
        )
        confirmed_quota_refusal = (
            http_status_code == 429
            and receipt_sha256 is not None
            and (
                (
                    failure_category == "rate_limited"
                    and provider_error_code
                    in {"rate_limit_exceeded", "too_many_requests", "rate_limited"}
                )
                or (
                    failure_category == "quota_exhausted"
                    and provider_error_code
                    in {
                        "insufficient_quota",
                        "quota_exceeded",
                        "billing_hard_limit_reached",
                        "account_quota_exceeded",
                        "insufficient_funds",
                    }
                )
            )
        )
        confirmed_refusal = (
            confirmed_auth_refusal or confirmed_model_refusal or confirmed_quota_refusal
        )
        if outcome == "confirmed_failure" and not confirmed_refusal:
            raise ValueError("confirmed refusal requires a recognized provider rejection")
        if outcome == "response_available" and (
            http_status_code is None or not 200 <= http_status_code < 300 or receipt_sha256 is None
        ):
            raise ValueError("response requires successful HTTP status and receipt hash")
        with self._transaction() as connection:
            now = self._now()
            from src.utils.quick_scan_question_pack_journal import (
                api_question_pack_journal_guard_individual as guard_individual,
            )

            guard_individual(connection, self, attempt_id)
            item = self._item(connection, work_item_id)
            self._assert_lease(item, lease, now)
            if execution_receipt is not None:
                from src.utils.quick_scan_subject_journal import guard_response

                guard_response(connection, attempt_id, execution_receipt)
                self._persist_response_tx(
                    connection,
                    attempt_id,
                    execution_receipt,
                    receipt_sha256=receipt_sha256,
                    now=now,
                )
            changed = connection.execute(
                "UPDATE attempt SET phase=?,completed_at=?,http_status_code=?,request_id=?,"
                "receipt_sha256=?,failure_category=?,provider_error_code=? "
                "WHERE attempt_id=? AND work_item_id=? "
                "AND lease_epoch=? AND lease_token=? AND phase='send_intent'",
                (
                    "uncertain" if outcome == "unknown" else outcome,
                    now,
                    http_status_code,
                    request_id,
                    receipt_sha256,
                    failure_category,
                    provider_error_code,
                    attempt_id,
                    work_item_id,
                    lease.lease_epoch,
                    lease.lease_token,
                ),
            ).rowcount
            if changed != 1:
                raise WorkConflictError("attempt is not in send_intent")
            if outcome == "unknown":
                connection.execute(
                    "UPDATE work_item SET status='uncertain',uncertain_attempt_id=?,"
                    "lease_token=NULL,lease_expires_at=NULL,updated_at=? WHERE work_item_id=?",
                    (attempt_id, now, work_item_id),
                )
            budget_attempt = connection.execute(
                "SELECT budget_attempt_id FROM quick_scan_budget_attempt "
                "WHERE work_attempt_id=?",
                (attempt_id,),
            ).fetchone()
            if budget_attempt is not None:
                self._record_budget_outcome_tx(
                    connection,
                    budget_attempt["budget_attempt_id"],
                    outcome=outcome,
                    http_status_code=http_status_code,
                    now=now,
                    actual_cost_micros=actual_cost_micros,
                    cost_source_ref=cost_source_ref,
                )
            self._event(
                connection,
                work_item_id,
                outcome,
                lease.lease_epoch,
                now,
                attempt_id=attempt_id,
                old="leased",
                new="uncertain" if outcome == "unknown" else "leased",
            )

    def fail_received_without_answer(
        self, work_item_id: str, lease: Lease, attempt_id: str, *, reason_code: str
    ) -> str:
        """Finish only a known received logical failure; never retry or reprice.

        The trusted runner calls this for explicit missing/invalid pack members.
        Crash recovery, expired leases and uncertain sends are not classified
        by absence of a checkpoint. Physical response/pack/budget rows stay
        immutable, and the owner must separately approve a new generation.
        """
        if reason_code not in {
            "missing_question",
            "invalid_question",
            "answer_generator_rejected_member",
        }:
            raise ValueError("received_without_answer_reason_invalid")
        event_type = "received_without_answer:" + reason_code
        with self._transaction() as connection:
            item = self._item(connection, work_item_id)
            attempt = connection.execute(
                "SELECT * FROM attempt WHERE work_item_id=? ORDER BY ordinal DESC LIMIT 1",
                (work_item_id,),
            ).fetchone()
            if (
                attempt is None
                or attempt["attempt_id"] != attempt_id
                or attempt["phase"] != "response_available"
                or attempt["lease_epoch"] != lease.lease_epoch
                or attempt["lease_token"] != lease.lease_token
            ):
                raise WorkConflictError("received_without_answer_final_attempt_mismatch")
            response = self._response_for_checkpoint(connection, attempt, attempt["receipt_sha256"])
            if (
                response["receipt"].get("http_status_code") != attempt["http_status_code"]
                or attempt["http_status_code"] is None
                or not 200 <= attempt["http_status_code"] < 300
            ):
                raise WorkConflictError("received_without_answer_response_unavailable")
            if (
                connection.execute(
                    "SELECT 1 FROM answer_checkpoint WHERE work_item_id=?",
                    (work_item_id,),
                ).fetchone()
                or connection.execute(
                    "SELECT 1 FROM quick_scan_result_delivery WHERE work_item_id=?",
                    (work_item_id,),
                ).fetchone()
            ):
                raise WorkConflictError("received_without_answer_checkpoint_exists")
            pack_member = connection.execute(
                "SELECT pack_id FROM quick_scan_question_pack_member WHERE attempt_id=?",
                (attempt_id,),
            ).fetchone()
            if pack_member is not None:
                from .quick_scan_question_pack_journal import (
                    api_question_pack_journal_read as _read,
                )

                pack = _read(connection, pack_member["pack_id"])
                if (
                    pack["physical_outcome"] != "response_available"
                    or pack["members_uncertain"]
                    or pack["receipt_sha256"] != response["receipt_sha256"]
                ):
                    raise WorkConflictError("received_without_answer_pack_unresolved")
                budget = connection.execute(
                    "SELECT b.status,t.terminal_outcome FROM quick_scan_budget_attempt b "
                    "JOIN quick_scan_budget_terminal t USING(budget_attempt_id) WHERE b.budget_attempt_id=?",
                    (pack["budget_attempt_id"],),
                ).fetchone()
                if budget is None or tuple(budget) != ("settled", "completed"):
                    raise WorkConflictError("received_without_answer_budget_unresolved")
            if item["status"] == "failed":
                prior = connection.execute(
                    "SELECT event_type,attempt_id,lease_epoch FROM work_event WHERE work_item_id=? AND to_status='failed' ORDER BY event_id DESC LIMIT 1",
                    (work_item_id,),
                ).fetchone()
                if prior is None or tuple(prior) != (
                    event_type,
                    attempt_id,
                    lease.lease_epoch,
                ):
                    raise WorkConflictError("received_without_answer_terminal_conflict")
                return "failed"
            # Capture time after acquiring the SQLite write lock; waiting
            # for another writer cannot extend an expired lease.
            now = self._now()
            self._assert_lease(item, lease, now)
            connection.execute(
                "UPDATE work_item SET status='failed',lease_token=NULL,lease_expires_at=NULL,"
                "uncertain_attempt_id=NULL,updated_at=? WHERE work_item_id=?",
                (now, work_item_id),
            )
            self._event(
                connection,
                work_item_id,
                event_type,
                lease.lease_epoch,
                now,
                attempt_id=attempt_id,
                old="leased",
                new="failed",
            )
            return "failed"

    @staticmethod
    def _unsent_release_blocked(
        connection: sqlite3.Connection, item: sqlite3.Row | dict, *, pure_history: bool = False
    ) -> bool:
        work_item_id = item["work_item_id"]
        unsafe = connection.execute(
            "SELECT 1 FROM attempt a "
            "LEFT JOIN quick_scan_attempt_response r ON r.attempt_id=a.attempt_id "
            "WHERE a.work_item_id=? AND ("
            "a.phase IN ('send_intent','response_available','uncertain') "
            "OR ((a.lease_epoch=? OR ?) AND a.phase NOT IN ('prepared','abandoned_unsent')) "
            "OR r.attempt_id IS NOT NULL) LIMIT 1",
            (work_item_id, item["lease_epoch"], int(pure_history)),
        ).fetchone()
        checkpoint = connection.execute(
            "SELECT 1 FROM answer_checkpoint WHERE work_item_id=?", (work_item_id,)
        ).fetchone()
        unsettled = connection.execute(
            "SELECT 1 FROM quick_scan_budget_attempt b WHERE "
            "(b.status!='settled' OR b.in_flight!=0) AND ("
            "b.work_attempt_id IN (SELECT attempt_id FROM attempt WHERE work_item_id=?) "
            "OR b.budget_attempt_id IN (SELECT s.budget_attempt_id "
            "FROM quick_scan_question_pack_send s JOIN quick_scan_question_pack_member m "
            "ON m.pack_id=s.pack_id WHERE m.work_item_id=?)) LIMIT 1",
            (work_item_id, work_item_id),
        ).fetchone()
        return bool(
            unsafe is not None
            or checkpoint is not None
            or unsettled is not None
            or item["uncertain_attempt_id"] is not None
        )

    def is_released_unsent(self, work_item_id: str) -> bool:
        """Observe original never-sent pending work in one read-only snapshot.

        This is not dispatch authority: a later claimant still needs the normal
        atomic claim, current owner checks and native send permit. An old known
        refusal can permit releasing a fresh lease but cannot turn sent history
        into a never-sent task. No caller-provided status is trusted here.
        """
        _safe(work_item_id, "work_item_id")
        if not self.path.is_file():
            return False
        with closing(
            sqlite3.connect(
                self.path.resolve().as_uri() + "?mode=ro",
                uri=True,
                timeout=120,
                isolation_level=None,
            )
        ) as connection:
            connection.row_factory = sqlite3.Row
            connection.execute("PRAGMA query_only=ON")
            connection.execute("BEGIN")
            try:
                item = connection.execute(
                    "SELECT * FROM work_item WHERE work_item_id=?", (work_item_id,)
                ).fetchone()
                if (
                    item is None
                    or item["status"] != "pending"
                    or item["lease_token"] is not None
                    or item["lease_expires_at"] is not None
                ):
                    return False
                released = connection.execute(
                    "SELECT 1 FROM work_event WHERE work_item_id=? AND lease_epoch=? "
                    "AND event_type IN ('lease_released_unsent','lease_expired_unsent') "
                    "AND from_status='leased' AND to_status='pending' LIMIT 1",
                    (work_item_id, item["lease_epoch"]),
                ).fetchone()
                fresh = (
                    item["lease_epoch"] == 0
                    and connection.execute(
                        "SELECT 1 FROM attempt WHERE work_item_id=? LIMIT 1", (work_item_id,)
                    ).fetchone()
                    is None
                )
                if (released is None and not fresh) or self._unsent_release_blocked(
                    connection, item, pure_history=True
                ):
                    return False
                native_intent = connection.execute(
                    "SELECT 1 FROM quick_scan_research_intent i, json_each(i.work_item_ids_json) m "
                    "WHERE m.value=? LIMIT 1",
                    (work_item_id,),
                ).fetchone()
                return native_intent is None
            finally:
                connection.execute("ROLLBACK")

    def release_unsent(self, work_item_id: str, lease: Lease) -> str:
        """Relinquish an exact live lease only when no request can be in flight.

        Configuration failures before native dispatch need not wait for expiry.
        Sent, received and unresolved attempts are never released. A settled
        refusal from an older epoch remains history, not a reason to hold a new
        unsent lease. The same transaction fences the old worker before it can
        obtain a send permit; neither the work identity nor its epoch is reset.
        """
        _safe(work_item_id, "work_item_id")
        with self._transaction() as connection:
            now = self._now()
            item = self._item(connection, work_item_id)
            self._assert_lease(item, lease, now)
            if self._unsent_release_blocked(connection, item):
                raise WorkConflictError("unsent release requires no sent or received request")
            prepared = connection.execute(
                "SELECT attempt_id FROM attempt WHERE work_item_id=? AND lease_epoch=? "
                "AND phase='prepared' ORDER BY ordinal",
                (work_item_id, lease.lease_epoch),
            ).fetchall()
            for attempt in prepared:
                connection.execute(
                    "UPDATE attempt SET phase='abandoned_unsent',completed_at=? "
                    "WHERE attempt_id=? AND phase='prepared'",
                    (now, attempt["attempt_id"]),
                )
                self._event(
                    connection,
                    work_item_id,
                    "attempt_abandoned_unsent",
                    lease.lease_epoch,
                    now,
                    attempt_id=attempt["attempt_id"],
                )
            changed = connection.execute(
                "UPDATE work_item SET status='pending',lease_token=NULL,lease_expires_at=NULL,"
                "uncertain_attempt_id=NULL,updated_at=? WHERE work_item_id=? AND status='leased' "
                "AND lease_epoch=? AND lease_token=?",
                (now, work_item_id, lease.lease_epoch, lease.lease_token),
            ).rowcount
            if changed != 1:
                raise LeaseFencedError("unsent release lost original lease")
            self._event(
                connection,
                work_item_id,
                "lease_released_unsent",
                lease.lease_epoch,
                now,
                old="leased",
                new="pending",
            )
            return "pending"

    def release_unsent_group(self, members: Sequence[tuple[str, Lease]]) -> None:
        """Release the entire original selection atomically or leave every lease alone."""
        with self._transaction():
            for work_item_id, lease in members:
                self.release_unsent(work_item_id, lease)

    def recover_expired(self, work_item_id: str) -> str:
        """Release provably unsent work; a send intent is always uncertain."""
        with self._transaction() as connection:
            now = self._now()
            item = self._item(connection, work_item_id)
            if item["status"] != "leased" or now < item["lease_expires_at"]:
                return str(item["status"])
            unresolved = connection.execute(
                "SELECT attempt_id FROM attempt WHERE work_item_id=? AND lease_epoch=? "
                "AND phase IN ('send_intent','response_available','uncertain') "
                "ORDER BY ordinal DESC LIMIT 1",
                (work_item_id, item["lease_epoch"]),
            ).fetchone()
            target = "uncertain" if unresolved is not None else "pending"
            attempt_id = unresolved["attempt_id"] if unresolved is not None else None
            if target == "pending":
                abandoned = connection.execute(
                    "SELECT attempt_id FROM attempt WHERE work_item_id=? AND lease_epoch=? "
                    "AND phase='prepared' ORDER BY ordinal",
                    (work_item_id, item["lease_epoch"]),
                ).fetchall()
                for prepared in abandoned:
                    connection.execute(
                        "UPDATE attempt SET phase='abandoned_unsent',completed_at=? "
                        "WHERE attempt_id=? AND phase='prepared'",
                        (now, prepared["attempt_id"]),
                    )
                    self._event(
                        connection,
                        work_item_id,
                        "attempt_abandoned_unsent",
                        item["lease_epoch"],
                        now,
                        attempt_id=prepared["attempt_id"],
                    )
            connection.execute(
                "UPDATE work_item SET status=?,lease_token=NULL,lease_expires_at=NULL,"
                "uncertain_attempt_id=?,updated_at=? WHERE work_item_id=? AND status='leased' "
                "AND lease_epoch=?",
                (target, attempt_id, now, work_item_id, item["lease_epoch"]),
            )
            self._event(
                connection,
                work_item_id,
                ("lease_expired_uncertain" if unresolved is not None else "lease_expired_unsent"),
                item["lease_epoch"],
                now,
                attempt_id=attempt_id,
                old="leased",
                new=target,
            )
            return target

    def note_late_receipt(
        self,
        work_item_id: str,
        lease: Lease,
        attempt_id: str,
        *,
        receipt_sha256: str,
        budget_outcome: Optional[str] = None,
        http_status_code: Optional[int] = None,
        actual_cost: Optional[object] = None,
        cost_source_ref: Optional[str] = None,
        execution_receipt: Optional[dict] = None,
    ) -> None:
        """Keep a late receipt and close its budget transport slot atomically."""
        _sha256(receipt_sha256, "receipt_sha256")
        if budget_outcome is None and any(
            value is not None for value in (http_status_code, actual_cost, cost_source_ref)
        ):
            raise ValueError("late budget details require a budget outcome")
        actual_cost_micros = (
            None
            if actual_cost is None
            else _cost_to_micros(actual_cost, "actual_cost", allow_zero=True)
        )
        if actual_cost_micros is not None and not cost_source_ref:
            raise ValueError("exact actual cost requires a source reference")
        with self._transaction() as connection:
            now = self._now()
            item = self._item(connection, work_item_id)
            attempt = connection.execute(
                "SELECT * FROM attempt WHERE attempt_id=? AND work_item_id=? "
                "AND lease_epoch=? AND lease_token=?",
                (attempt_id, work_item_id, lease.lease_epoch, lease.lease_token),
            ).fetchone()
            if attempt is None or attempt["phase"] not in {
                "send_intent",
                "response_available",
                "uncertain",
            }:
                raise WorkConflictError("late receipt does not match a sent attempt")
            if (
                item["status"] == "leased"
                and item["lease_epoch"] == lease.lease_epoch
                and item["lease_token"] == lease.lease_token
                and now < item["lease_expires_at"]
            ):
                raise WorkConflictError("attempt still has a current lease")
            previous = attempt["late_receipt_sha256"]
            if (
                attempt["receipt_sha256"] is not None
                and attempt["receipt_sha256"] != receipt_sha256
            ):
                raise WorkConflictError("late receipt hash conflicts with attempt receipt")
            if previous is not None:
                if previous != receipt_sha256:
                    raise WorkConflictError("late receipt hash conflicts with stored receipt")
            else:
                connection.execute(
                    "UPDATE attempt SET late_receipt_sha256=? WHERE attempt_id=?",
                    (receipt_sha256, attempt_id),
                )
                self._event(
                    connection,
                    work_item_id,
                    "late_receipt",
                    lease.lease_epoch,
                    now,
                    attempt_id=attempt_id,
                )
            if execution_receipt is not None:
                self._persist_response_tx(
                    connection,
                    attempt_id,
                    execution_receipt,
                    receipt_sha256=receipt_sha256,
                    now=now,
                )
            if budget_outcome is not None:
                budget_attempt = connection.execute(
                    "SELECT budget_attempt_id,status FROM quick_scan_budget_attempt "
                    "WHERE work_attempt_id=?",
                    (attempt_id,),
                ).fetchone()
                if budget_attempt is None:
                    raise WorkConflictError("late budget outcome has no linked reservation")
                if budget_attempt["status"] != "in_flight" and previous is None:
                    raise WorkConflictError("late budget reservation is no longer in flight")
                self._record_budget_outcome_tx(
                    connection,
                    budget_attempt["budget_attempt_id"],
                    outcome=budget_outcome,
                    http_status_code=http_status_code,
                    now=now,
                    actual_cost_micros=actual_cost_micros,
                    cost_source_ref=cost_source_ref,
                )

    def save_answer_checkpoint(
        self,
        work_item_id: str,
        lease: Lease,
        attempt_id: str,
        *,
        answer: dict,
        execution_receipt: dict,
        observation_context: Optional[dict] = None,
        standard_answer: Optional[dict] = None,
        external_context_use: Optional[dict] = None,
        _recovery_session: object = None,
    ) -> dict:
        """Atomically persist one validated answer and mark its question complete.

        ``observation_context`` + ``standard_answer`` are the Q10 complete
        path: the frozen owner context and the model's full standard body are
        validated FIRST and then written to immutable side tables in the same
        transaction as the compact checkpoint, so a sealed package can never
        be built from a body that was not checked.
        """
        _safe(work_item_id, "work_item_id")
        _safe(attempt_id, "attempt_id")
        owner_port = None
        if _recovery_session is not None:
            if observation_context is None or standard_answer is None:
                raise ValueError("received_checkpoint_full_standard_inputs_required")
            from .quick_scan_owner_refresh_api import adapt_owner_refresh

            try:
                owner_port = adapt_owner_refresh(_recovery_session)
            except ValueError as error:
                raise TypeError("received_checkpoint_approved_owner_required") from error
            snapshot = owner_port.snapshot()
            # Both approved modes can recover a settled failed response.
            # The recovery-only mode is checked separately for leased work.
            if snapshot.kind != "approved" or not owner_port.is_bound_to(self):
                raise TypeError("received_checkpoint_recovery_owner_required")
            owner_port.assert_received_checkpoint_recovery(work_item_id, attempt_id, store=self)
        if not isinstance(answer, dict) or set(answer) != {
            "entity_id",
            "question_id",
            "status",
            "score",
            "description",
        }:
            raise ValueError("answer must match the normalized checkpoint contract")
        entity_id = answer["entity_id"]
        question_id = _safe(answer["question_id"], "question_id")
        if not _ENTITY_ID.fullmatch(_safe(entity_id, "entity_id")):
            raise ValueError("invalid answer entity_id")
        status = answer["status"]
        score = answer["score"]
        description = _safe_text(
            answer["description"],
            "answer description",
            maximum=QUICK_SCAN_ANSWER_DESCRIPTION_MAX_CHARS,
        )
        if not isinstance(status, str) or status not in REUSABLE_ANSWER_STATUSES:
            raise ValueError("answer status is not reusable")
        if status == "scored":
            if type(score) is not int or not 1 <= score <= 10:
                raise ValueError("scored answer requires an integer score from 1 to 10")
        elif score is not None:
            raise ValueError("non-scored answer must have a null score")
        normalized_answer = {
            "entity_id": entity_id,
            "question_id": question_id,
            "status": status,
            "score": score,
            "description": description,
        }

        if not isinstance(execution_receipt, dict):
            raise ValueError("execution receipt is required")
        receipt = _sanitized_receipt(execution_receipt)
        if not receipt:
            raise ValueError("execution receipt is empty")
        with closing(self._connect()) as connection:
            external_projection = self._external_checkpoint_projection(
                connection, attempt_id, external_context_use
            )
        if external_projection is None and receipt.get("search_status") != "executed":
            raise ValueError("answer checkpoint requires a verified search")
        actual_provider = receipt.get("provider")
        if not isinstance(actual_provider, str) or (
            actual_provider
            not in {
                "openai",
                "minimax",
                "mimo",
            }
            and not (actual_provider == "deepseek" and external_projection is not None)
        ):
            raise ValueError("execution receipt has no verified provider")
        actual_model = _safe_text(receipt.get("actual_model"), "actual_model", maximum=160)
        response_id = _safe_text(receipt.get("response_id"), "response_id", maximum=300)
        provider_attempt_id = _safe_text(
            receipt.get("attempt_id"), "provider_attempt_id", maximum=300
        )
        search_receipt_id = _safe_text(
            (
                receipt.get("search_receipt_id")
                if external_projection is None
                else external_projection["search_receipt_id"]
            ),
            "search_receipt_id",
            maximum=300,
        )
        if receipt.get("response_status") != "completed":
            raise ValueError("execution receipt response is not complete")
        if type(receipt.get("http_status_code")) is not int or not (
            200 <= receipt["http_status_code"] < 300
        ):
            raise ValueError("execution receipt has no successful HTTP status")
        completed_at = _timestamp(receipt.get("completed_at"), "response completion timestamp")
        source_urls = _canonical_source_urls(
            receipt.get("source_urls")
            if external_projection is None
            else external_projection["source_urls"]
        )
        from .quick_scan_provided_context import (
            api_provided_context_read_sources as read_sources,
        )

        with closing(self._connect()) as connection:
            provided_sources = read_sources(
                connection, work_item_id=work_item_id, attempt_id=attempt_id, receipt=receipt
            )
        answer_source_urls = list(
            dict.fromkeys(source_urls + [r["source_url"] for r in provided_sources])
        )
        if provided_sources and (
            not source_urls
            or (receipt.get("search_status") != "executed" and external_projection is None)
        ):
            raise ValueError("provided_context_requires_original_executed_search")
        request_id = receipt.get("request_id")
        if request_id is not None:
            request_id = _safe_text(request_id, "request_id", maximum=300)
        receipt_sha256 = quick_scan_receipt_sha256(execution_receipt)
        side_tables: Optional[dict] = None
        if observation_context is not None or standard_answer is not None:
            side_tables = self._prepare_standard_inputs(
                question_id=question_id,
                normalized_answer=normalized_answer,
                source_urls=answer_source_urls,
                observation_context=observation_context,
                standard_answer=standard_answer,
            )
        if status == "answered" and (
            side_tables is None or side_tables["standard_encoded"] is None
        ):
            raise ValueError("fact checkpoint requires its frozen context and complete body")
        with self._transaction() as connection:
            now = self._now()
            item = self._item(connection, work_item_id)
            if (
                self._external_checkpoint_projection(connection, attempt_id, external_context_use)
                != external_projection
            ):
                raise WorkConflictError("external proof changed before checkpoint transaction")
            if side_tables is not None:
                self._store_side_tables(
                    connection,
                    work_item_id=work_item_id,
                    item=dict(item),
                    now=now,
                    **side_tables,
                )
                self._record_frozen_run_refs(
                    connection,
                    work_item_id=work_item_id,
                    context_encoded=side_tables["context_encoded"],
                    now=now,
                )
            existing = connection.execute(
                "SELECT * FROM answer_checkpoint WHERE work_item_id=?", (work_item_id,)
            ).fetchone()
            if existing is not None:
                saved = self._checkpoint_record(connection, existing)
                saved_provenance = saved["payload"]["provenance"]
                if (
                    saved["attempt_id"] == attempt_id
                    and saved["payload"]["answer"] == normalized_answer
                    and saved_provenance.get("receipt_sha256") == receipt_sha256
                ):
                    return saved
                raise WorkConflictError("answer checkpoint is immutable")
            recovered_received = owner_port is not None
            if owner_port is not None:
                from .quick_scan_known_outcome_journal import (
                    api_known_outcome_journal_physical as _physical,
                )
                from .quick_scan_known_outcome_journal import (
                    terminal_received_failure,
                )

                attempt_for_recovery = connection.execute(
                    "SELECT * FROM attempt WHERE attempt_id=? AND work_item_id=?",
                    (attempt_id, work_item_id),
                ).fetchone()
                recovering_leased_response = bool(
                    owner_port.snapshot().recovery_only
                    and item["status"] == "leased"
                    and attempt_for_recovery is not None
                    and attempt_for_recovery["phase"] == "response_available"
                )
                if attempt_for_recovery is None or not (
                    recovering_leased_response
                    or terminal_received_failure(
                        connection, item, attempt_for_recovery, "answer_validation_rejected"
                    )
                ):
                    raise WorkConflictError("received_checkpoint_original_failed_member_required")
                if connection.execute(
                    "SELECT 1 FROM work_item WHERE entity_id=? AND question_id=? AND scope=? "
                    "AND scope_id=? AND generation>? LIMIT 1",
                    (
                        item["entity_id"],
                        item["question_id"],
                        item["scope"],
                        item["scope_id"],
                        item["generation"],
                    ),
                ).fetchone():
                    raise WorkConflictError("received_checkpoint_later_generation_exists")
                physical = _physical(self, connection, item, attempt_for_recovery)
                if (
                    physical["receipt_sha256"] != receipt_sha256
                    or physical["response_status"] != "completed"
                    or physical["lease_token"] != lease.lease_token
                    or physical["lease_epoch"] != lease.lease_epoch
                ):
                    raise WorkConflictError("received_checkpoint_original_response_mismatch")
                owner_port.assert_received_checkpoint_recovery(work_item_id, attempt_id, store=self)
            else:
                self._assert_lease(item, lease, now)
            if item["identity_state"] != "verified":
                raise WorkConflictError("answer checkpoint requires verified identity")
            if entity_id != item["entity_id"] or question_id != item["question_id"]:
                raise WorkConflictError("answer entity/question does not match work item")
            attempt = connection.execute(
                "SELECT * FROM attempt WHERE attempt_id=? AND work_item_id=?",
                (attempt_id, work_item_id),
            ).fetchone()
            if (
                attempt is None
                or attempt["phase"] != "response_available"
                or attempt["lease_epoch"] != lease.lease_epoch
                or attempt["lease_token"] != lease.lease_token
                or attempt["http_status_code"] != receipt["http_status_code"]
                or attempt["receipt_sha256"] != receipt_sha256
                or attempt["request_id"] != request_id
            ):
                raise WorkConflictError("execution receipt does not match successful attempt")
            response = self._response_for_checkpoint(connection, attempt, receipt_sha256)
            if response["receipt"] != receipt or response["model_resolved"] != actual_model:
                raise WorkConflictError("checkpoint receipt differs from durable response")
            work = {
                key: item[key]
                for key in (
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
            }
            payload: dict[str, Any] = {
                "checkpoint_schema": "quick-scan-answer",
                "checkpoint_schema_version": 1 if external_projection is None else 2,
                "work_item_id": work_item_id,
                "attempt_id": attempt_id,
                "work": work,
                "answer": normalized_answer,
                "provenance": {
                    "attempt_lease_epoch": attempt["lease_epoch"],
                    "route_id": attempt["route_id"],
                    "route_provider": attempt["provider"],
                    "actual_provider": actual_provider,
                    "model_requested": attempt["model_requested"],
                    "actual_model": actual_model,
                    "model_resolution_binding": "durable-response-v1",
                    "response_sha256": response["response_sha256"],
                    "work_prompt_sha256": attempt["prompt_sha256"],
                    "provider_prompt_sha256": receipt.get("prompt_sha256"),
                    "request_id": request_id,
                    "provider_attempt_id": provider_attempt_id,
                    "response_id": response_id,
                    "search_receipt_id": search_receipt_id,
                    "response_status": "completed",
                    "http_status_code": receipt["http_status_code"],
                    "search_status": "executed",
                    "source_urls": source_urls,
                    "response_completed_at": completed_at,
                    "receipt_sha256": receipt_sha256,
                    "answer_contract": "validated-normalized-v1",
                },
                "checkpointed_at": now,
            }
            if provided_sources:
                payload["provenance"]["provided_context_sources"] = provided_sources
            if external_projection is not None:
                payload["provenance"].update(
                    search_binding="external-context-use-v1_1",
                    external_context_use=external_projection["proof"],
                    native_search_status=receipt.get("search_status"),
                    native_search_receipt_id=receipt.get("search_receipt_id"),
                    native_source_urls=receipt.get("source_urls"),
                )
            encoded = json.dumps(payload, sort_keys=True, separators=(",", ":"), ensure_ascii=True)
            payload_sha256 = hashlib.sha256(encoded.encode("utf-8")).hexdigest()
            checkpoint_id = "CHECKPOINT_" + uuid.uuid4().hex
            connection.execute(
                "INSERT INTO answer_checkpoint (checkpoint_id,work_item_id,attempt_id,"
                "checkpoint_schema_version,payload_json,payload_sha256,checkpointed_at) "
                "VALUES (?,?,?,?,?,?,?)",
                (
                    checkpoint_id,
                    work_item_id,
                    attempt_id,
                    payload["checkpoint_schema_version"],
                    encoded,
                    payload_sha256,
                    now,
                ),
            )
            if owner_port is not None and not recovering_leased_response:
                owner_port.assert_received_checkpoint_recovery(work_item_id, attempt_id, store=self)
                changed = connection.execute(
                    "UPDATE work_item SET status='result_ready',updated_at=? "
                    "WHERE work_item_id=? AND status='failed' AND lease_epoch=? "
                    "AND lease_token IS NULL AND lease_expires_at IS NULL AND uncertain_attempt_id IS NULL",
                    (now, work_item_id, lease.lease_epoch),
                ).rowcount
            else:
                if owner_port is not None:
                    owner_port.assert_received_checkpoint_recovery(
                        work_item_id, attempt_id, store=self
                    )
                changed = connection.execute(
                    "UPDATE work_item SET status='result_ready',lease_token=NULL,"
                    "lease_expires_at=NULL,uncertain_attempt_id=NULL,updated_at=? "
                    "WHERE work_item_id=? AND status='leased' AND lease_epoch=? AND lease_token=?",
                    (now, work_item_id, lease.lease_epoch, lease.lease_token),
                ).rowcount
            if changed != 1:
                raise LeaseFencedError("quick-scan work lease changed before checkpoint commit")
            self._event(
                connection,
                work_item_id,
                "received_answer_checkpointed" if recovered_received else "answer_checkpointed",
                lease.lease_epoch,
                now,
                attempt_id=attempt_id,
                old=item["status"],
                new="result_ready",
            )
            row = connection.execute(
                "SELECT c.*,w.*,a.attempt_id AS bound_attempt_id "
                "FROM answer_checkpoint c JOIN work_item w ON w.work_item_id=c.work_item_id "
                "JOIN attempt a ON a.attempt_id=c.attempt_id WHERE c.work_item_id=?",
                (work_item_id,),
            ).fetchone()
            return self._checkpoint_record(connection, row)

    @staticmethod
    def _store_side_tables(
        connection: sqlite3.Connection,
        *,
        work_item_id: str,
        item: dict,
        now: float,
        context_encoded: str,
        context_sha256: str,
        standard_encoded: Optional[str],
        standard_sha256: Optional[str],
    ) -> None:
        """Persist the frozen context and the complete standard answer.

        Both tables are append-only. Binding a DIFFERENT frozen context to a
        task that already has one is a conflict — the second writer never
        silently wins, and neither row can be rewritten or deleted.
        """
        from .quick_scan_observation_context import bind_context_to_work_item

        context_document = json.loads(context_encoded)
        bind_context_to_work_item(context_document, work_item=item, question_id=item["question_id"])
        connection.execute(
            "INSERT OR IGNORE INTO quick_scan_observation_context "
            "(context_sha256,context_json,created_at) VALUES (?,?,?)",
            (context_sha256, context_encoded, now),
        )
        stored = connection.execute(
            "SELECT context_sha256 FROM quick_scan_observation_context WHERE context_sha256=?",
            (context_sha256,),
        ).fetchone()
        if stored is None or stored["context_sha256"] != context_sha256:
            raise WorkConflictError("observation context could not be persisted")
        bound = connection.execute(
            "SELECT context_sha256 FROM quick_scan_work_context WHERE work_item_id=?",
            (work_item_id,),
        ).fetchone()
        if bound is None:
            connection.execute(
                "INSERT INTO quick_scan_work_context "
                "(work_item_id,context_sha256,created_at) VALUES (?,?,?)",
                (work_item_id, context_sha256, now),
            )
        elif bound["context_sha256"] != context_sha256:
            raise WorkConflictError("task already bound to a different observation context")
        if standard_encoded is None or standard_sha256 is None:
            return
        answer_row = connection.execute(
            "SELECT answer_sha256 FROM quick_scan_standard_answer WHERE work_item_id=?",
            (work_item_id,),
        ).fetchone()
        if answer_row is None:
            connection.execute(
                "INSERT INTO quick_scan_standard_answer "
                "(work_item_id,answer_sha256,answer_json,created_at) VALUES (?,?,?,?)",
                (work_item_id, standard_sha256, standard_encoded, now),
            )
        elif answer_row["answer_sha256"] != standard_sha256:
            raise WorkConflictError("task already has a different complete standard answer")

    @staticmethod
    def _record_frozen_run_refs(
        connection: sqlite3.Connection,
        *,
        work_item_id: str,
        context_encoded: str,
        now: float,
    ) -> None:
        """Persist the frozen context's run/scan labels against THIS work item.

        Written in the SAME transaction as the answer checkpoint, the row is
        the immutable mapping between the owner's frozen namespace and the
        dispatch run/attempt that actually produced the answer. Later attach
        and seal paths only VERIFY this mapping — they never invent one —
        so a foreign run/scan can never impersonate the real execution.
        """
        context = json.loads(context_encoded)
        pairs = {
            (question["metadata"]["run_id"], question["metadata"]["scan_id"])
            for question in context["questions"].values()
        }
        for run_id, scan_id in sorted(pairs):
            connection.execute(
                "INSERT OR IGNORE INTO work_run_ref (work_item_id,run_id,scan_id,attached_at) "
                "VALUES (?,?,?,?)",
                (work_item_id, _safe(run_id, "run_id"), _safe(scan_id, "scan_id"), now),
            )

    @staticmethod
    def _prepare_standard_inputs(
        *,
        question_id: str,
        normalized_answer: dict,
        source_urls: list,
        observation_context: Optional[dict],
        standard_answer: Optional[dict],
        research_only: bool = False,
    ) -> dict:
        """Validate the frozen context and (when present) the body BEFORE any write."""
        if observation_context is None:
            raise ValueError("a complete standard answer requires the frozen observation context")
        from .quick_scan_observation_context import (
            frozen_question_contract,
            validate_context_document,
            validate_standard_answer,
        )
        from .quick_scan_result_outbox import canonical_bytes, canonical_sha256

        context_document = validate_context_document(
            observation_context,
            expected_sha256=canonical_sha256(observation_context),
        )
        if question_id not in context_document["questions"]:
            raise ValueError("standard answer question is absent from the frozen context")
        standard_encoded: Optional[str] = None
        if standard_answer is not None:
            validate_standard_answer(
                standard_answer,
                metadata=context_document["questions"][question_id]["metadata"],
                normalized_answer=normalized_answer,
                source_urls=source_urls,
                question_contract=frozen_question_contract(
                    context_document["questions"][question_id]
                ),
                research_only=research_only,
            )
            standard_encoded = canonical_bytes(standard_answer).decode("utf-8")
        context_encoded = canonical_bytes(context_document).decode("utf-8")
        return {
            "context_encoded": context_encoded,
            "context_sha256": hashlib.sha256(context_encoded.encode("utf-8")).hexdigest(),
            "standard_encoded": standard_encoded,
            "standard_sha256": (
                hashlib.sha256(standard_encoded.encode("utf-8")).hexdigest()
                if standard_encoded is not None
                else None
            ),
        }

    def attach_standard_inputs(
        self,
        work_item_id: str,
        *,
        observation_context: dict,
        standard_answer: dict,
    ) -> dict:
        """Supplement an EXISTING checkpoint with its frozen context and body.

        The supplement path: a checkpoint that was saved before the complete inputs
        were available can gain them later WITHOUT any model call. Binding a
        different context (or a different body) to the same task is a conflict,
        and a checkpoint that does not match the supplied body is refused.
        """
        _safe(work_item_id, "work_item_id")
        if not isinstance(observation_context, dict) or not isinstance(standard_answer, dict):
            raise ValueError("standard inputs must be documents")
        with self._transaction() as connection:
            item = self._item(connection, work_item_id)
            row = connection.execute(
                "SELECT c.*,w.*,a.attempt_id AS bound_attempt_id "
                "FROM answer_checkpoint c JOIN work_item w ON w.work_item_id=c.work_item_id "
                "JOIN attempt a ON a.attempt_id=c.attempt_id WHERE c.work_item_id=?",
                (work_item_id,),
            ).fetchone()
            if row is None:
                raise WorkConflictError("standard inputs require an existing answer checkpoint")
            checkpoint = self._checkpoint_record(connection, row, validate_status=True)
            payload = checkpoint["payload"]
            side_tables = self._prepare_standard_inputs(
                question_id=item["question_id"],
                normalized_answer=payload["answer"],
                source_urls=list(
                    dict.fromkeys(
                        list(payload["provenance"].get("source_urls") or [])
                        + [
                            r["source_url"]
                            for r in payload["provenance"].get("provided_context_sources", [])
                        ]
                    )
                ),
                observation_context=observation_context,
                standard_answer=standard_answer,
            )
            self._store_side_tables(
                connection,
                work_item_id=work_item_id,
                item=dict(item),
                now=self._now(),
                **side_tables,
            )
            return {
                "context_sha256": side_tables["context_sha256"],
                "answer_sha256": side_tables["standard_sha256"],
            }

    def freeze_observation_context_before_send(
        self, work_item_id: str, lease: Lease, context: dict
    ) -> dict:
        """Freeze context2 before the first transport attempt; no answer required."""
        from .quick_scan_observation_context import validate_context_document
        from .quick_scan_result_outbox import canonical_bytes, canonical_sha256
        from .quick_scan_subject_context import CONTEXT_SCHEMA

        document = validate_context_document(context, expected_sha256=canonical_sha256(context))
        if document["schema"] != CONTEXT_SCHEMA:
            raise ValueError("subject_dispatch_context2_required")
        with self._transaction() as connection:
            now = self._now()
            item = self._item(connection, work_item_id)
            self._assert_lease(item, lease, now)
            existing = connection.execute(
                "SELECT context_sha256 FROM quick_scan_work_context WHERE work_item_id=?",
                (work_item_id,),
            ).fetchone()
            if (
                existing is None
                and connection.execute(
                    "SELECT 1 FROM attempt WHERE work_item_id=? LIMIT 1",
                    (work_item_id,),
                ).fetchone()
                is not None
            ):
                raise WorkConflictError("subject context must be frozen before any attempt")
            self._store_side_tables(
                connection,
                work_item_id=work_item_id,
                item=dict(item),
                now=now,
                context_encoded=canonical_bytes(document).decode("utf-8"),
                context_sha256=canonical_sha256(document),
                standard_encoded=None,
                standard_sha256=None,
            )
        return {"context_sha256": canonical_sha256(document)}

    def persist_subject_dispatch_receipt(
        self,
        work_item_id: str,
        lease: Lease,
        attempt_id: str,
        receipt: dict,
        *,
        expected_request: dict,
    ) -> dict:
        """Re-derive the request from durable inputs before committing an owner ACK."""
        from . import quick_scan_subject_journal as journal
        from .quick_scan_result_outbox import canonical_bytes, canonical_sha256

        with self._transaction() as connection:
            now = self._now()
            item = self._item(connection, work_item_id)
            self._assert_lease(item, lease, now)
            attempt = connection.execute(
                "SELECT * FROM attempt WHERE attempt_id=? AND work_item_id=?",
                (attempt_id, work_item_id),
            ).fetchone()
            if attempt is None:
                raise WorkConflictError("subject_dispatch_attempt_missing")
            context = journal.bound_context(connection, item)
            if context is None:
                raise WorkConflictError("subject_dispatch_context2_required")
            expected = journal.dispatch_request(
                item,
                attempt,
                context,
                execution_attempt_id=expected_request["execution_attempt_id"],
                provider_actual=expected_request["provider"],
                provider_prompt_sha256=expected_request["dispatch_prompt_sha256"],
            )
            if expected != expected_request:
                raise WorkConflictError("subject_dispatch_request_work_mismatch")
            validated = journal.validate_receipt(receipt, expected, received_at=now)
            existing = connection.execute(
                "SELECT * FROM quick_scan_subject_send_receipt WHERE attempt_id=?",
                (attempt_id,),
            ).fetchone()
            if existing is not None:
                original = journal.receipt_record(connection, existing)
                if original["receipt"] != validated:
                    raise WorkConflictError("subject_dispatch_immutable_conflict")
                return original
            if (
                attempt["phase"] != "prepared"
                or attempt["lease_epoch"] != lease.lease_epoch
                or attempt["lease_token"] != lease.lease_token
            ):
                raise WorkConflictError("subject_dispatch_before_send_required")
            connection.execute(
                "INSERT INTO quick_scan_subject_send_receipt "
                "(attempt_id,work_item_id,receipt_id,receipt_sha256,receipt_json,received_at) VALUES (?,?,?,?,?,?)",
                (
                    attempt_id,
                    work_item_id,
                    validated["receipt_id"],
                    canonical_sha256(validated),
                    canonical_bytes(validated).decode("utf-8"),
                    now,
                ),
            )
            return {
                "receipt": validated,
                "receipt_sha256": canonical_sha256(validated),
                "received_at": now,
            }

    def get_standard_answer(self, work_item_id: str) -> Optional[dict]:
        """The complete standard answer body stored with this task, if any."""
        _safe(work_item_id, "work_item_id")
        with closing(self._connect()) as connection:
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
        _safe(attempt_id, "attempt_id")
        with closing(self._connect()) as connection:
            row = connection.execute(
                "SELECT attempt_id,send_intent_at,completed_at FROM attempt WHERE attempt_id=?",
                (attempt_id,),
            ).fetchone()
            if row is None:
                raise KeyError("unknown attempt")
            return dict(row)

    @staticmethod
    def _revision_record(row: sqlite3.Row) -> dict:
        return dict(row)

    def list_delivery_revisions(self, work_item_id: str) -> list[dict]:
        """The append-only package chain for one work item, oldest first."""
        _safe(work_item_id, "work_item_id")
        with closing(self._connect()) as connection:
            self._item(connection, work_item_id)
            return [
                self._revision_record(row)
                for row in connection.execute(
                    "SELECT revision,package_id,item_id,observation_id,payload_sha256,"
                    "delivery_key,supersedes_revision,supersedes_package_id,created_at "
                    "FROM quick_scan_delivery_revision WHERE work_item_id=? "
                    "ORDER BY revision",
                    (work_item_id,),
                )
            ]

    @staticmethod
    def _delivery_event(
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

    def list_result_ready_without_delivery(self, *, limit: int = 100) -> list[str]:
        """Return checkpointed results that still need an adapter or package."""
        if type(limit) is not int or not 1 <= limit <= 1000:
            raise ValueError("delivery candidate limit must be from 1 to 1000")
        with closing(self._connect()) as connection:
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
        with closing(self._connect()) as connection:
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

    def mark_result_delivery_blocked(self, work_item_id: str, reason_code: str) -> dict:
        """Durably record why a completed answer cannot yet form a C06 package."""
        from .quick_scan_result_outbox import (
            api_result_outbox_safe_token as _SAFE_TOKEN,
        )

        _safe(work_item_id, "work_item_id")
        reason_code = _safe_text(reason_code, "delivery block reason", maximum=160)
        if not _SAFE_TOKEN.fullmatch(reason_code):
            raise ValueError("invalid delivery block reason")
        with self._transaction() as connection:
            now = self._now()
            item = self._item(connection, work_item_id)
            if item["status"] != "result_ready":
                raise WorkConflictError("delivery can only be blocked for a result-ready item")
            checkpoint = connection.execute(
                "SELECT 1 FROM answer_checkpoint WHERE work_item_id=?", (work_item_id,)
            ).fetchone()
            if checkpoint is None:
                raise WorkConflictError("result-ready work has no answer checkpoint")
            current = self._delivery_row(connection, work_item_id)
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
                    return self._result_delivery_record(current, connection=connection)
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
            self._delivery_event(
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
            return self._result_delivery_record(row, connection=connection)

    @staticmethod
    def _insert_revision(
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
        from .quick_scan_result_outbox import (
            canonical_bytes,
            delivery_key,
            validate_checkpoint_binding,
            validate_exchange_package,
        )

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
        with self._transaction() as connection:
            now = self._now()
            item = self._item(connection, work_item_id)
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
            checkpoint = self._checkpoint_record(connection, checkpoint_row, validate_status=True)
            if checkpoint["checkpoint_schema_version"] == 3:
                from .quick_scan_saved_research_publication import require_publisher

                require_publisher(
                    self,
                    connection,
                    work_item_id,
                    publisher_authority,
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
            self._assert_complete_observation_binding(
                connection,
                work_item_id=work_item_id,
                item=dict(item),
                checkpoint=checkpoint,
                package=validated,
            )
            current = self._delivery_row(connection, work_item_id)
            if current is not None and current["package_json"] is not None:
                existing = self._result_delivery_record(current, connection=connection)
                if existing["package_bytes"] != package_bytes:
                    raise WorkConflictError("quick-scan delivery package is immutable")
                self._insert_revision(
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
                self._insert_revision(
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
                self._insert_revision(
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
            self._delivery_event(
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
            return self._result_delivery_record(row, connection=connection)

    def supersede_result_delivery(self, work_item_id: str, package: dict) -> dict:
        """Append a new head revision over a sealed-but-not-yet-dispatched package.

        The previous package bytes stay readable in the revision chain and its
        ACK (if any) can never settle the new head. Only a ``ready`` delivery
        may be superseded: ``send_uncertain`` must be reconciled first and a
        terminal delivery is never re-opened or re-sent.
        """
        from .quick_scan_result_outbox import (
            canonical_bytes,
            delivery_key,
            validate_checkpoint_binding,
            validate_exchange_package,
        )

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
        with self._transaction() as connection:
            now = self._now()
            item = self._item(connection, work_item_id)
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
            checkpoint = self._checkpoint_record(connection, checkpoint_row, validate_status=True)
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
            self._assert_complete_observation_binding(
                connection,
                work_item_id=work_item_id,
                item=dict(item),
                checkpoint=checkpoint,
                package=validated,
            )
            current = self._delivery_row(connection, work_item_id)
            if current is None or current["package_json"] is None:
                raise WorkConflictError("only a sealed delivery can be superseded")
            existing = self._result_delivery_record(current, connection=connection)
            if existing["package_bytes"] == package_bytes:
                return {
                    **existing,
                    "revision": self._head_revision(connection, work_item_id),
                }
            if current["state"] != "ready":
                raise WorkConflictError(
                    "only a ready delivery can be superseded; reconcile or keep history"
                )
            head = self._head_revision(connection, work_item_id)
            head_row = connection.execute(
                "SELECT package_id FROM quick_scan_delivery_revision "
                "WHERE work_item_id=? AND revision=?",
                (work_item_id, head),
            ).fetchone()
            if head_row is None:
                raise WorkConflictError("delivery revision chain is missing its head")
            self._insert_revision(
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
            self._delivery_event(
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
                **self._result_delivery_record(row, connection=connection),
                "revision": head + 1,
                "superseded": True,
                "supersedes_revision": head,
                "supersedes_package_id": head_row["package_id"],
            }

    @staticmethod
    def _head_revision(connection: sqlite3.Connection, work_item_id: str) -> int:
        row = connection.execute(
            "SELECT COALESCE(MAX(revision),0) AS head FROM quick_scan_delivery_revision "
            "WHERE work_item_id=?",
            (work_item_id,),
        ).fetchone()
        return int(row["head"])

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
        with closing(self._connect()) as connection:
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
            return [self._result_delivery_record(row, connection=connection) for row in rows]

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
        from .quick_scan_result_outbox import (
            canonical_bytes,
            canonical_sha256,
            validate_delivery_consumer,
        )

        _safe(work_item_id, "work_item_id")
        target = validate_delivery_consumer(consumer)
        source_ref = _safe_text(source_ref, "consumer binding source_ref", maximum=1000)
        with self._transaction() as connection:
            now = self._now()
            row = self._delivery_row(connection, work_item_id)
            if row is None or row["package_json"] is None:
                raise WorkConflictError("consumer binding requires a prepared ready delivery")
            self._result_delivery_record(row, connection=connection)
            current = self._consumer_binding_for_delivery(connection, row)
            if current is not None:
                if current["consumer"] == target and current["source_ref"] == source_ref:
                    return current
                raise WorkConflictError(
                    "result delivery consumer binding is immutable; cannot retarget"
                )
            if (
                row["state"] != "ready"
                or self._item(connection, work_item_id)["status"] != "result_ready"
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
            binding = self._consumer_binding_body(row, revision, target, source_ref, now)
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

    def begin_result_delivery(
        self, work_item_id: str, *, publisher_authority: object = None
    ) -> dict:
        """Commit send intent before returning the exact immutable bytes once."""
        _safe(work_item_id, "work_item_id")
        with self._transaction() as connection:
            now = self._now()
            row = self._delivery_row(connection, work_item_id)
            if row is None or row["state"] != "ready":
                raise WorkConflictError("delivery is not safely dispatchable")
            self._result_delivery_record(row, connection=connection)
            self._consumer_binding_for_delivery(connection, row, required=True)
            from .quick_scan_saved_research_publication import require_publisher

            require_publisher(self, connection, work_item_id, publisher_authority)
            item = self._item(connection, work_item_id)
            if item["status"] != "result_ready":
                raise WorkConflictError("delivery work item is not result-ready")
            changed = connection.execute(
                "UPDATE quick_scan_result_delivery SET state='send_uncertain',updated_at=? "
                "WHERE delivery_id=? AND state='ready'",
                (now, row["delivery_id"]),
            ).rowcount
            if changed != 1:
                raise WorkConflictError("delivery state changed before send intent")
            self._delivery_event(
                connection,
                row["delivery_id"],
                "send_intent",
                old="ready",
                new="send_uncertain",
                now=now,
            )
            result = self._result_delivery_record(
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
        _safe(work_item_id, "work_item_id")
        reason_code = _safe_text(reason_code, "not-sent reason", maximum=160)
        if reason_code not in _DELIVERY_NOT_SENT_REASONS:
            raise ValueError("invalid not-sent reason")
        with self._transaction() as connection:
            now = self._now()
            row = self._delivery_row(connection, work_item_id)
            if row is None or row["state"] != "send_uncertain":
                raise WorkConflictError("only an uncertain delivery can be confirmed not sent")
            connection.execute(
                "UPDATE quick_scan_result_delivery SET state='ready',updated_at=? "
                "WHERE delivery_id=? AND state='send_uncertain'",
                (now, row["delivery_id"]),
            )
            self._delivery_event(
                connection,
                row["delivery_id"],
                "confirmed_not_sent",
                old="send_uncertain",
                new="ready",
                now=now,
                reason_code=reason_code,
            )
            return self._result_delivery_record(
                connection.execute(
                    "SELECT * FROM quick_scan_result_delivery WHERE delivery_id=?",
                    (row["delivery_id"],),
                ).fetchone(),
                connection=connection,
            )

    def apply_result_delivery_ack(self, work_item_id: str, ack: dict) -> dict:
        """Persist an exact C06 ACK and mark work delivered in the same transaction."""
        from .quick_scan_result_outbox import (
            canonical_bytes,
            canonical_sha256,
            validate_import_ack,
        )

        _safe(work_item_id, "work_item_id")
        ack_bytes = canonical_bytes(ack)
        ack_json = ack_bytes.decode("utf-8")
        ack_sha256 = canonical_sha256(ack)
        with self._transaction() as connection:
            now = self._now()
            row = self._delivery_row(connection, work_item_id)
            if row is None or row["package_json"] is None:
                raise WorkConflictError("result delivery package is not prepared")
            if row["state"] in {"delivered", "rejected", "conflict"}:
                current = self._result_delivery_record(row, connection=connection)
                if current["ack_json"] == ack_json:
                    return current
                raise WorkConflictError("terminal result delivery ACK is immutable")
            binding = self._consumer_binding_for_delivery(connection, row, required=True)
            if binding is None:
                raise WorkConflictError("result delivery consumer binding is missing")
            self._result_delivery_record(row, connection=connection)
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
                item = self._item(connection, work_item_id)
                if item["status"] != "result_ready":
                    raise WorkConflictError("ACK work item is not result-ready")
                changed = connection.execute(
                    "UPDATE work_item SET status='delivered',updated_at=? "
                    "WHERE work_item_id=? AND status='result_ready'",
                    (now, work_item_id),
                ).rowcount
                if changed != 1:
                    raise WorkConflictError("ACK work item changed before delivery commit")
                self._event(
                    connection,
                    work_item_id,
                    "result_delivered",
                    item["lease_epoch"],
                    now,
                    old="result_ready",
                    new="delivered",
                )
            self._delivery_event(
                connection,
                row["delivery_id"],
                ack["status"],
                old=row["state"],
                new=final_state,
                now=now,
                ack_sha256=ack_sha256,
            )
            return self._result_delivery_record(
                connection.execute(
                    "SELECT * FROM quick_scan_result_delivery WHERE delivery_id=?",
                    (row["delivery_id"],),
                ).fetchone(),
                connection=connection,
            )

    def list_result_delivery_events(self, work_item_id: str) -> list[dict]:
        _safe(work_item_id, "work_item_id")
        with closing(self._connect()) as connection:
            row = self._delivery_row(connection, work_item_id)
            if row is None:
                return []
            return [
                dict(event)
                for event in connection.execute(
                    "SELECT * FROM quick_scan_result_delivery_event "
                    "WHERE delivery_id=? ORDER BY event_id",
                    (row["delivery_id"],),
                )
            ]

    def list_run_items(
        self, run_id: str, scan_id: str, *, include_checkpoints: bool = True
    ) -> list[dict]:
        """List scan work, optionally loading validated checkpoint content."""
        _safe(run_id, "run_id")
        _safe(scan_id, "scan_id")
        with closing(self._connect()) as connection:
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
                    None if checkpoint is None else self._checkpoint_record(connection, checkpoint)
                )
                result.append(entry)
            return result

    def cancel_pending(self, work_item_id: str) -> str:
        """Cancel work that has not started; active requests remain leased and finish."""
        _safe(work_item_id, "work_item_id")
        with self._transaction() as connection:
            now = self._now()
            item = self._item(connection, work_item_id)
            if item["status"] == "cancelled":
                return "cancelled"
            if item["status"] != "pending":
                raise WorkConflictError("only pending work can be cancelled")
            changed = connection.execute(
                "UPDATE work_item SET status='cancelled',updated_at=? "
                "WHERE work_item_id=? AND status='pending'",
                (now, work_item_id),
            ).rowcount
            if changed != 1:
                raise WorkConflictError("pending cancellation lost race")
            self._event(
                connection,
                work_item_id,
                "cancelled",
                item["lease_epoch"],
                now,
                old="pending",
                new="cancelled",
            )
            return "cancelled"

    @staticmethod
    def _company_request_count_tx(connection, work_ids):
        encoded_ids = json.dumps(list(work_ids))
        return connection.execute(
            "SELECT COUNT(DISTINCT b.budget_attempt_id) FROM quick_scan_budget_attempt b "
            "LEFT JOIN attempt a ON a.attempt_id=b.work_attempt_id "
            "LEFT JOIN quick_scan_question_pack_send s ON s.budget_attempt_id=b.budget_attempt_id "
            "LEFT JOIN quick_scan_question_pack_member m ON m.pack_id=s.pack_id "
            "WHERE b.request_counted=1 "
            "AND (a.work_item_id IN (SELECT value FROM json_each(?)) "
            "OR m.work_item_id IN (SELECT value FROM json_each(?)))",
            (encoded_ids, encoded_ids),
        ).fetchone()[0]

    @staticmethod
    def _attempt_failure_settled_tx(connection, attempt):
        return (
            connection.execute(
                "SELECT 1 FROM quick_scan_budget_attempt b "
                "JOIN quick_scan_budget_terminal t USING(budget_attempt_id) "
                "LEFT JOIN quick_scan_question_pack_send s USING(budget_attempt_id) "
                "LEFT JOIN quick_scan_question_pack_member m ON m.pack_id=s.pack_id "
                "WHERE (b.work_attempt_id=? OR m.attempt_id=?) AND b.status='settled' "
                "AND t.terminal_outcome='confirmed_failure' LIMIT 1",
                (attempt["attempt_id"], attempt["attempt_id"]),
            ).fetchone()
            is not None
        )

    @staticmethod
    def _check_company_request_scope_tx(connection, scope):
        if scope is None:
            return
        work_ids, cap = scope
        if (
            not isinstance(work_ids, (list, tuple))
            or not work_ids
            or len(set(work_ids)) != len(work_ids)
            or type(cap) is not int
            or cap < 1
        ):
            raise ValueError("original_company_request_scope_required")
        from .quick_scan_owner_refresh_journal import (
            api_owner_refresh_journal_read as read,
        )

        for wid in work_ids:
            binding = read(connection, wid)
            if (
                binding is None
                or binding["binding"]["protocol"] != "stockqa.owner_refresh_binding/5.0.0"
            ):
                raise ValueError("original_company_ordered_binding_required")
        if QuickScanWorkStore._company_request_count_tx(connection, work_ids) >= cap:
            raise BudgetAdmissionError.for_rule("shared_company_model_request_cap_reached")

    def company_scan_progress(self, work_item_ids):
        """Original native rows and physical request count; detached, read-only."""
        if (
            not isinstance(work_item_ids, (list, tuple))
            or not work_item_ids
            or len(set(work_item_ids)) != len(work_item_ids)
        ):
            raise ValueError("company_scan_exact_work_scope_required")
        rows = []
        with closing(self._connect()) as connection:
            connection.execute("BEGIN")
            for wid in work_item_ids:
                item = self._item(connection, wid)
                last = connection.execute(
                    "SELECT * FROM attempt WHERE work_item_id=? " "ORDER BY ordinal DESC LIMIT 1",
                    (wid,),
                ).fetchone()
                checkpoint = connection.execute(
                    "SELECT checkpoint_id FROM answer_checkpoint " "WHERE work_item_id=?", (wid,)
                ).fetchone()
                attempt = None if last is None else dict(last)
                if attempt is not None:
                    attempt["settled"] = self._attempt_failure_settled_tx(connection, last)
                rows.append(
                    dict(
                        question_id=item["question_id"],
                        checkpoint_id=None if checkpoint is None else checkpoint[0],
                        latest_attempt=attempt,
                    )
                )
            count = self._company_request_count_tx(connection, work_item_ids)
        return dict(rows=rows, model_requests=count)

    def list_run_refs(self, work_item_id: str) -> list[dict]:
        with closing(self._connect()) as connection:
            return [
                dict(row)
                for row in connection.execute(
                    "SELECT * FROM work_run_ref WHERE work_item_id=? ORDER BY run_id,scan_id",
                    (work_item_id,),
                )
            ]

    def list_attempts(self, work_item_id: str) -> list[dict]:
        with closing(self._connect()) as connection:
            return [
                dict(row)
                for row in connection.execute(
                    "SELECT * FROM attempt WHERE work_item_id=? ORDER BY ordinal",
                    (work_item_id,),
                )
            ]

    def list_events(self, work_item_id: str) -> list[dict]:
        with closing(self._connect()) as connection:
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
        _safe(entity_id, "entity_id")
        cleaned = [_safe(question_id, "question_id") for question_id in question_ids]
        if len(set(cleaned)) != len(cleaned):
            raise ValueError("question_ids must be unique")
        with closing(self._connect()) as connection:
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

    def prepare_question_pack(
        self,
        members: Sequence[dict],
        *,
        route_id: str,
        provider: str,
        model_requested: str,
        execution_attempt_id: str,
        prompt_sha256: str,
        provider_prompt_sha256: str,
        request_payload_sha256: str,
        model_resolution: Optional[dict] = None,
        search_mode: str = "native_search",
    ) -> dict:
        """Freeze native physical request membership; never dispatch or charge here."""
        from src.utils.quick_scan_question_pack_journal import (
            api_question_pack_journal_prepare as prepare,
        )

        return cast(
            dict,
            prepare(
                self,
                members,
                route_id=route_id,
                provider=provider,
                model_requested=model_requested,
                execution_attempt_id=execution_attempt_id,
                prompt_sha256=prompt_sha256,
                provider_prompt_sha256=provider_prompt_sha256,
                request_payload_sha256=request_payload_sha256,
                model_resolution=model_resolution,
                search_mode=search_mode,
            ),
        )

    def mark_question_pack_send_intent(
        self, pack_id: str, *, budget_policy: dict, budget_route: dict, company_request_scope=None
    ) -> dict:
        """Atomically mark every member and reserve exactly one physical budget."""
        from src.utils.quick_scan_question_pack_journal import (
            api_question_pack_journal_mark as mark,
        )

        return cast(
            dict,
            mark(
                self,
                pack_id,
                budget_policy=budget_policy,
                budget_route=budget_route,
                company_request_scope=company_request_scope,
            ),
        )

    def validate_question_pack_for_post(self, pack_id: str) -> dict:
        """Re-read all current leases, owner refreshes and subject receipts at POST."""
        from src.utils.quick_scan_question_pack_journal import (
            api_question_pack_journal_validate_for_post as validate_for_post,
        )

        return cast(dict, validate_for_post(self, pack_id))

    def record_question_pack_outcome(
        self,
        pack_id: str,
        *,
        outcome: str,
        execution_receipt: dict,
        http_status_code: Optional[int] = None,
        request_id: Optional[str] = None,
        failure_category: Optional[str] = None,
        provider_error_code: Optional[str] = None,
        actual_cost: Optional[object] = None,
        cost_source_ref: Optional[str] = None,
    ) -> dict:
        """Preserve the physical original once and update independent logical attempts."""
        from src.utils.quick_scan_question_pack_journal import (
            api_question_pack_journal_record as record,
        )

        return cast(
            dict,
            record(
                self,
                pack_id,
                outcome=outcome,
                execution_receipt=execution_receipt,
                http_status_code=http_status_code,
                request_id=request_id,
                failure_category=failure_category,
                provider_error_code=provider_error_code,
                actual_cost=actual_cost,
                cost_source_ref=cost_source_ref,
            ),
        )

    def get_question_pack(self, pack_id: str) -> Optional[dict]:
        """Read immutable membership plus the physical send/outcome projection."""
        from src.utils.quick_scan_question_pack_journal import (
            api_question_pack_journal_get as get,
        )

        return cast(Optional[dict], get(self, pack_id))

    def resolve_known_response(
        self,
        work_item_id: str,
        *,
        attempt_id: str,
        expected_lease: Lease,
        receipt_sha256: str,
        request_payload_sha256: str,
        reason: str,
        owner_authority: object,
        idempotency_key: str,
        diagnostic: Optional[dict] = None,
    ) -> dict:
        """Close one unusable known answer after settlement and original lease expiry."""
        from src.utils.quick_scan_known_outcome_journal import resolve

        return cast(
            dict,
            resolve(
                self,
                work_item_id,
                attempt_id=attempt_id,
                expected_lease=expected_lease,
                receipt_sha256=receipt_sha256,
                request_payload_sha256=request_payload_sha256,
                reason=reason,
                owner_authority=owner_authority,
                idempotency_key=idempotency_key,
                diagnostic=diagnostic,
            ),
        )

    def record_owner_retry_decision(
        self,
        work_item_id: str,
        *,
        purpose: str,
        retry_after_seconds: float,
        owner_authority: object,
        idempotency_key: str,
        comparison_controls: Optional[dict] = None,
    ) -> dict:
        """Persist owner intent; original refresh admission must create any new generation."""
        from src.utils.quick_scan_known_outcome_journal import retry

        return cast(
            dict,
            retry(
                self,
                work_item_id,
                purpose=purpose,
                retry_after_seconds=retry_after_seconds,
                owner_authority=owner_authority,
                idempotency_key=idempotency_key,
                comparison_controls=comparison_controls,
            ),
        )

    def get_owner_retry_decision(self, work_item_id: str) -> Optional[dict]:
        from src.utils.quick_scan_known_outcome_journal import get

        return cast(Optional[dict], get(self, work_item_id))

    @classmethod
    def for_existing_ledger(
        cls, path: Path, *, clock: Callable[[], float] = time.time
    ) -> "QuickScanWorkStore":
        """Attach to an existing ledger without initializing or migrating it."""
        store = cls.__new__(cls)
        store._configure(path, clock=clock, create=False)
        return store

    @contextmanager
    def question_pack_operation(
        self, pack_id: str, *, capability: object = None
    ) -> Iterator[sqlite3.Connection]:
        """Run the journal-owned atomic pack operation within one owner transaction.

        The question-pack journal supplies its opaque module capability. This prevents
        callers from selecting an arbitrary pack scope and receiving a raw connection.
        """
        from src.utils.quick_scan_question_pack_journal import (
            api_question_pack_journal_validates_operation_capability,
        )

        if not api_question_pack_journal_validates_operation_capability(capability):
            raise WorkConflictError("question_pack_operation_capability_required")
        previous_id = getattr(self._transaction_state, "question_pack_id", None)
        previous_capability = getattr(self._transaction_state, "question_pack_capability", None)
        self._transaction_state.question_pack_capability = capability
        self._transaction_state.question_pack_id = pack_id
        try:
            with self.transaction() as connection:
                yield connection
        finally:
            self._transaction_state.question_pack_id = previous_id
            self._transaction_state.question_pack_capability = previous_capability

    @property
    def current_question_pack_id(self) -> Optional[str]:
        """Return the active pack only while its journal capability is present."""
        from src.utils.quick_scan_question_pack_journal import (
            api_question_pack_journal_validates_operation_capability,
        )

        capability = getattr(self._transaction_state, "question_pack_capability", None)
        if not api_question_pack_journal_validates_operation_capability(capability):
            return None
        return getattr(self._transaction_state, "question_pack_id", None)

    def assert_question_pack_terminal_persistence(
        self,
        handles: list[dict],
        failures: dict[str, str],
        *,
        entity_id: str,
        expected_bindings: dict[str, tuple[str, str, int]],
    ) -> list[str]:
        """Verify persisted terminal evidence without exposing SQL schema to callers.

        The return value contains only detached question IDs in original pack
        order. Current owner authority remains the lifecycle adapter's job.
        """
        from contextlib import closing

        from src.utils.quick_scan_question_pack_journal import (
            api_question_pack_journal_read_question_pack as read_question_pack,
        )

        if (
            not isinstance(handles, list)
            or not handles
            or not isinstance(failures, dict)
            or not isinstance(expected_bindings, dict)
            or not isinstance(entity_id, str)
            or not entity_id
        ):
            raise WorkConflictError("question_pack_terminal_proof_not_supported")

        with closing(self.connect()) as connection:
            connection.execute("BEGIN")
            attempts = []
            for handle in handles:
                if not isinstance(handle, dict) or handle.get("claimed") is not True:
                    raise WorkConflictError("question_pack_terminal_handle_invalid")
                lease = handle.get("lease")
                work_item_id = handle.get("work_item_id")
                if not isinstance(work_item_id, str) or not work_item_id:
                    raise WorkConflictError("question_pack_terminal_handle_invalid")
                attempt = connection.execute(
                    "SELECT * FROM attempt WHERE work_item_id=? ORDER BY ordinal DESC LIMIT 1",
                    (work_item_id,),
                ).fetchone()
                if (
                    attempt is None
                    or attempt["lease_epoch"] != getattr(lease, "lease_epoch", None)
                    or attempt["lease_token"] != getattr(lease, "lease_token", None)
                ):
                    raise WorkConflictError("question_pack_terminal_attempt_changed")
                attempts.append(attempt)

            if len({attempt["work_item_id"] for attempt in attempts}) != len(handles):
                raise WorkConflictError("question_pack_terminal_duplicate_member")
            attempt_ids = [attempt["attempt_id"] for attempt in attempts]
            membership = connection.execute(
                "SELECT pack_id,attempt_id FROM quick_scan_question_pack_member "
                "WHERE attempt_id IN (SELECT value FROM json_each(?))",
                (json.dumps(attempt_ids),),
            ).fetchall()
            if (
                len(membership) != len(attempt_ids)
                or len({member["pack_id"] for member in membership}) != 1
            ):
                raise WorkConflictError("question_pack_terminal_membership_changed")
            pack = read_question_pack(connection, membership[0]["pack_id"])
            if (
                pack is None
                or {member["attempt_id"] for member in pack["members"]} != set(attempt_ids)
                or pack["physical_outcome"] != "response_available"
                or pack["members_uncertain"]
            ):
                raise WorkConflictError("question_pack_terminal_physical_unresolved")
            receipt = pack["execution_receipt"]
            if (
                not isinstance(receipt, dict)
                or receipt.get("search_status") != "executed"
                or not receipt.get("search_receipt_id")
                or not receipt.get("source_urls")
                or receipt.get("response_status") != "completed"
                or type(receipt.get("http_status_code")) is not int
                or not 200 <= receipt["http_status_code"] < 300
            ):
                raise WorkConflictError("question_pack_terminal_response_unknown")
            budget = connection.execute(
                "SELECT b.status,b.in_flight,b.http_status_code,t.terminal_outcome "
                "FROM quick_scan_budget_attempt b "
                "JOIN quick_scan_budget_terminal t USING(budget_attempt_id) "
                "WHERE b.budget_attempt_id=?",
                (pack["budget_attempt_id"],),
            ).fetchone()
            if budget is None or tuple(budget) != (
                "settled",
                0,
                receipt["http_status_code"],
                "completed",
            ):
                raise WorkConflictError("question_pack_terminal_fee_unresolved")

            question_ids = []
            found_failures = set()
            for attempt in attempts:
                work_item_id = attempt["work_item_id"]
                item = self.item_in_transaction(connection, work_item_id)
                question_id = item["question_id"]
                binding = expected_bindings.get(question_id)
                if (
                    not isinstance(binding, tuple)
                    or len(binding) != 3
                    or binding[0] not in {"entity", "security", "segment"}
                    or not isinstance(binding[1], str)
                    or not binding[1]
                    or type(binding[2]) is not int
                ):
                    raise WorkConflictError("question_pack_terminal_scope_unresolved")
                scope, scope_id, generation = binding
                if (
                    item["entity_id"] != entity_id
                    or item["scope"] != scope
                    or item["scope_id"] != scope_id
                    or item["generation"] != generation
                    or item["lease_epoch"] != attempt["lease_epoch"]
                    or item["uncertain_attempt_id"] is not None
                    or attempt["phase"] != "response_available"
                    or attempt["receipt_sha256"] != pack["receipt_sha256"]
                ):
                    raise WorkConflictError("question_pack_terminal_work_changed")
                original = self.response_for_checkpoint(connection, attempt, pack["receipt_sha256"])
                if (
                    original["receipt_sha256"] != pack["receipt_sha256"]
                    or original["receipt"].get("http_status_code") != receipt["http_status_code"]
                ):
                    raise WorkConflictError("question_pack_terminal_receipt_conflict")
                checkpoint = connection.execute(
                    "SELECT c.*,w.*,a.attempt_id AS bound_attempt_id "
                    "FROM answer_checkpoint c "
                    "JOIN work_item w ON w.work_item_id=c.work_item_id "
                    "JOIN attempt a ON a.attempt_id=c.attempt_id "
                    "WHERE c.work_item_id=?",
                    (work_item_id,),
                ).fetchone()
                if question_id in failures:
                    found_failures.add(question_id)
                    event = connection.execute(
                        "SELECT event_type,attempt_id,lease_epoch FROM work_event "
                        "WHERE work_item_id=? AND to_status='failed' "
                        "ORDER BY event_id DESC LIMIT 1",
                        (work_item_id,),
                    ).fetchone()
                    if (
                        item["status"] != "failed"
                        or checkpoint is not None
                        or event is None
                        or tuple(event)
                        != (
                            "received_without_answer:" + failures[question_id],
                            attempt["attempt_id"],
                            attempt["lease_epoch"],
                        )
                    ):
                        raise WorkConflictError("question_pack_terminal_failure_not_durable")
                else:
                    if (
                        item["status"] not in {"result_ready", "delivered"}
                        or checkpoint is None
                        or checkpoint["attempt_id"] != attempt["attempt_id"]
                    ):
                        raise WorkConflictError("question_pack_terminal_checkpoint_missing")
                    self.checkpoint_record(connection, checkpoint)
                unresolved = connection.execute(
                    "SELECT 1 FROM work_item w WHERE w.entity_id=? AND w.scope=? "
                    "AND w.scope_id=? AND (w.status='uncertain' OR "
                    "(w.status='leased' AND EXISTS (SELECT 1 FROM attempt a "
                    "WHERE a.work_item_id=w.work_item_id AND a.phase IN "
                    "('send_intent','response_available','uncertain')))) LIMIT 1",
                    (entity_id, scope, scope_id),
                ).fetchone()
                if unresolved is not None:
                    raise WorkConflictError("question_pack_terminal_owner_scope_unresolved")
                question_ids.append(question_id)
            if found_failures != set(failures):
                raise WorkConflictError("question_pack_terminal_foreign_failure")
            return question_ids

    def inspect_question_skip_terminal(
        self,
        work_item_id: str,
        *,
        question_id: str,
        entity_id: str,
        scope: str,
        scope_id: str,
        generation: int,
        identity: dict,
        question_fingerprint: str,
        subject_binding: dict,
    ) -> dict:
        """Return detached persistence evidence for a skipped failed question.

        This is the storage owner's read-only snapshot operation. Owner-plan
        policy remains with the lifecycle adapter that consumes the returned
        binding; table names and SQL never escape this module.
        """
        from contextlib import closing

        from src.utils.quick_scan_known_outcome_journal import derive_physical_receipt
        from src.utils.quick_scan_owner_refresh_journal import (
            api_owner_refresh_journal_read as read_owner_binding,
        )
        from src.utils.quick_scan_question_pack_journal import (
            api_question_pack_journal_read_question_pack as read_question_pack,
        )

        if (
            not isinstance(work_item_id, str)
            or not work_item_id
            or not isinstance(question_id, str)
            or not question_id
            or not isinstance(entity_id, str)
            or not entity_id
            or scope not in {"entity", "security", "segment"}
            or not isinstance(scope_id, str)
            or not scope_id
            or type(generation) is not int
            or not isinstance(identity, dict)
            or not isinstance(subject_binding, dict)
        ):
            raise WorkConflictError("question_skip_terminal_request_invalid")

        with closing(self.connect()) as connection:
            connection.execute("BEGIN")
            item = self.item_in_transaction(connection, work_item_id)
            if (
                item["status"] != "failed"
                or item["question_id"] != question_id
                or item["entity_id"] != entity_id
                or item["scope"] != scope
                or item["scope_id"] != scope_id
                or item["generation"] != generation
                or item["identity_revision"] != identity.get("identity_revision")
                or item["source_binding_version"] != identity.get("source_binding_version")
                or item["identity_state"] != identity.get("identity_state")
                or item["source_binding_ref"] != identity.get("source_binding_ref")
                or sorted(json.loads(item["source_binding_refs_json"]))
                != sorted(identity.get("source_binding_refs") or [])
                or item["identity_snapshot_sha256"] != identity.get("identity_snapshot_sha256")
                or item["question_fingerprint"] != question_fingerprint
                or item["lease_token"] is not None
                or item["uncertain_attempt_id"] is not None
            ):
                raise WorkConflictError("question_skip_terminal_work_mismatch")
            bound = read_owner_binding(connection, work_item_id)
            if bound is None:
                raise WorkConflictError("question_skip_terminal_registered_binding_mismatch")
            if (
                connection.execute(
                    "SELECT 1 FROM answer_checkpoint WHERE work_item_id=?", (work_item_id,)
                ).fetchone()
                is not None
            ):
                raise WorkConflictError("question_skip_terminal_checkpoint_conflict")
            attempt = connection.execute(
                "SELECT * FROM attempt WHERE work_item_id=? ORDER BY ordinal DESC LIMIT 1",
                (work_item_id,),
            ).fetchone()
            if attempt is None or attempt["phase"] != "response_available":
                raise WorkConflictError("question_skip_terminal_known_response_required")
            physical = derive_physical_receipt(self, connection, item, attempt)
            if physical.get("pack_id") is None or physical["subject_binding"] != subject_binding:
                raise WorkConflictError("question_skip_terminal_original_pack_required")
            pack = read_question_pack(connection, physical["pack_id"])
            if (
                pack is None
                or pack["members_uncertain"]
                or pack["physical_outcome"] != "response_available"
            ):
                raise WorkConflictError("question_skip_terminal_pack_unresolved")

            for member in pack["members"]:
                sibling = self.item_in_transaction(connection, member["work_item_id"])
                latest = connection.execute(
                    "SELECT attempt_id,phase,receipt_sha256 FROM attempt "
                    "WHERE work_item_id=? ORDER BY ordinal DESC LIMIT 1",
                    (member["work_item_id"],),
                ).fetchone()
                if latest is None or tuple(latest) != (
                    member["attempt_id"],
                    "response_available",
                    pack["receipt_sha256"],
                ):
                    raise WorkConflictError("question_skip_terminal_sibling_attempt_changed")
                checkpoint = connection.execute(
                    "SELECT c.*,w.*,a.attempt_id AS bound_attempt_id "
                    "FROM answer_checkpoint c "
                    "JOIN work_item w ON w.work_item_id=c.work_item_id "
                    "JOIN attempt a ON a.attempt_id=c.attempt_id "
                    "WHERE c.work_item_id=?",
                    (member["work_item_id"],),
                ).fetchone()
                if sibling["status"] == "failed":
                    if checkpoint is not None:
                        raise WorkConflictError(
                            "question_skip_terminal_sibling_checkpoint_conflict"
                        )
                elif sibling["status"] in {"result_ready", "delivered"} and checkpoint is not None:
                    self.checkpoint_record(connection, checkpoint)
                else:
                    raise WorkConflictError("question_skip_terminal_sibling_unresolved")

            unresolved = connection.execute(
                "SELECT 1 FROM work_item w WHERE w.entity_id=? AND w.scope=? "
                "AND w.scope_id=? AND (w.status='uncertain' OR "
                "(w.status='leased' AND EXISTS (SELECT 1 FROM attempt a "
                "WHERE a.work_item_id=w.work_item_id AND a.phase IN "
                "('send_intent','response_available','uncertain')))) LIMIT 1",
                (entity_id, scope, scope_id),
            ).fetchone()
            if unresolved is not None:
                raise WorkConflictError("question_skip_terminal_owner_scope_unresolved")
            return {"item": dict(item), "owner_binding": dict(bound)}

    # Stable v1.1 operations shared with journal and transport components.
    def connect(self):
        """Open an owner writer connection for an established storage adapter."""
        return self._connect()

    @contextmanager
    def transaction(self) -> Iterator[sqlite3.Connection]:
        """Delegate to the active owner transaction implementation."""
        with self._transaction() as connection:
            yield connection

    now = _now
    record_event = _event
    assert_lease = _assert_lease
    ensure_budget_policy_tx = _ensure_budget_policy_tx
    reserve_budget_attempt_tx = _reserve_budget_attempt_tx
    record_budget_outcome_tx = _record_budget_outcome_tx
    external_checkpoint_projection = WorkLedgerReadQueries._external_checkpoint_projection
    store_side_tables = _store_side_tables
    record_frozen_run_refs = _record_frozen_run_refs
    prepare_standard_inputs = _prepare_standard_inputs
    delivery_row = WorkLedgerReadQueries._delivery_row
    result_delivery_record = WorkLedgerReadQueries._result_delivery_record


# Versioned cross-module contract. Consumers use these exports, never owner internals.
MODULE_API_PROTOCOL = "stockqa.quick-scan-work-store-module/1.10.0"
WORK_STORE_API_METHODS = frozenset(
    {
        "amend_isolated_research_budget",
        "apply_result_delivery_ack",
        "assert_lease",
        "attach_standard_inputs",
        "begin_external_search",
        "begin_mcp_stage",
        "begin_result_delivery",
        "bind_result_delivery_consumer",
        "cancel_pending",
        "claim_refresh_action_batch",
        "confirm_result_delivery_not_sent",
        "checkpoint_record",
        "claim",
        "company_scan_progress",
        "count_route_in_flight_budget_attempts",
        "configure_prepaid_search_quota",
        "configure_quick_scan_budget",
        "connect",
        "consume_external_search",
        "consume_mcp_stage",
        "create_or_attach",
        "current_question_pack_id",
        "delivery_row",
        "ensure_budget_policy_tx",
        "external_checkpoint_projection",
        "fail_received_without_answer",
        "find_work_items",
        "for_existing_ledger",
        "freeze_observation_context_before_send",
        "get_answer_checkpoint",
        "get_attempt_response",
        "get_attempt_transmission",
        "get_external_context_use",
        "get_external_search",
        "get_item",
        "get_mcp_binding",
        "get_mcp_stage",
        "get_observation_context",
        "get_owner_refresh_binding",
        "get_question_pack",
        "get_research_visible_output",
        "get_result_delivery",
        "get_standard_answer",
        "get_subject_dispatch_receipt",
        "get_owner_retry_decision",
        "get_quick_scan_budget_status",
        "item_in_transaction",
        "is_released_unsent",
        "list_attempts",
        "list_delivery_revisions",
        "list_events",
        "list_result_deliveries",
        "list_result_delivery_events",
        "list_result_ready_without_delivery",
        "list_result_seal_candidates",
        "list_run_items",
        "list_run_refs",
        "lookup_external_search",
        "mark_question_pack_send_intent",
        "mark_result_delivery_blocked",
        "mark_send_intent",
        "now",
        "note_late_receipt",
        "owner_refresh_projection",
        "persist_subject_dispatch_receipt",
        "prepare_attempt",
        "prepare_question_pack",
        "prepare_result_delivery",
        "prepare_standard_inputs",
        "read_external_checkpoint_search",
        "read_provided_answer_sources",
        "reconcile_budget_attempt",
        "register_external_research_continuation",
        "release_unsent",
        "release_unsent_group",
        "assert_question_pack_terminal_persistence",
        "inspect_question_skip_terminal",
        "question_pack_operation",
        "record_attempt_outcome",
        "record_budget_outcome",
        "record_budget_outcome_tx",
        "record_event",
        "record_external_context_use_intent",
        "record_external_search",
        "record_frozen_run_refs",
        "record_mcp_stage",
        "record_owner_retry_decision",
        "record_question_pack_outcome",
        "recover_expired",
        "reserve_budget_attempt",
        "reserve_budget_attempt_tx",
        "resolve_known_response",
        "seal_uncertain_budget_attempt",
        "response_for_checkpoint",
        "response_record",
        "result_delivery_record",
        "save_answer_checkpoint",
        "save_received_research",
        "store_side_tables",
        "supersede_result_delivery",
        "transaction",
        "validate_question_pack_for_post",
        "validate_schema",
    }
)
MODULE_API_EXPORTS = frozenset(
    {
        "BudgetAdmissionError",
        "BudgetPolicyConflict",
        "ENTITY_ID",
        "Lease",
        "LeaseFencedError",
        "QuickScanWorkStore",
        "READ_ONLY_SCHEMA_VERSIONS",
        "ReadOnlySQLiteEngine",
        "SendPermit",
        "WorkLedgerReadQueries",
        "WORK_STORE_API_METHODS",
        "WorkConflictError",
        "SCHEMA_VERSION",
        "budget_policy_projection",
        "canonical_native_events",
        "canonical_source_urls",
        "cost_to_micros",
        "quick_scan_receipt_sha256",
        "sanitize_transport_receipt",
        "unmapped_run_scan_pairs",
        "validate_safe_identifier",
        "validate_timestamp",
        "validate_transport_text",
    }
)
ENTITY_ID = _ENTITY_ID
canonical_native_events = _canonical_native_events
cost_to_micros = _cost_to_micros
sanitize_transport_receipt = _sanitized_receipt
validate_transport_text = _safe_text
budget_policy_projection = _budget_policy_projection
canonical_source_urls = _canonical_source_urls
validate_safe_identifier = _safe
validate_timestamp = _timestamp
unmapped_run_scan_pairs = _unmapped_run_scan_pairs


# Additive, versioned owner exports for cross-module consumers.
MODULE_API_PROTOCOL = "stockqa.quick-scan-work-store-module/1.10.0"
api_work_store_budget_policy_projection = _budget_policy_projection
api_work_store_canonical_bindings = _canonical_bindings
api_work_store_canonical_source_urls = _canonical_source_urls
api_work_store_safe = _safe
api_work_store_sanitized_receipt = _sanitized_receipt
api_work_store_sensitive_query_parameter = _sensitive_query_parameter
api_work_store_sha256 = _sha256
MODULE_API_EXPORTS = frozenset(
    set(globals().get("MODULE_API_EXPORTS", ()))
    | {
        "api_work_store_budget_policy_projection",
        "api_work_store_canonical_bindings",
        "api_work_store_canonical_source_urls",
        "api_work_store_safe",
        "api_work_store_sanitized_receipt",
        "api_work_store_sensitive_query_parameter",
        "api_work_store_sha256",
    }
)
