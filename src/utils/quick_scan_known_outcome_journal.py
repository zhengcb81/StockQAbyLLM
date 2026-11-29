"""Owner-authorized logical resolutions over immutable, settled native receipts.

No HTTP, new work generation, fee ledger or provider-failure classification lives
here. This candidate requires a trusted deployment owner port; a consumer dict
is never an approval. The production StockWiki confirmation adapter is separate.
"""

from __future__ import annotations

import copy
import math
from contextlib import closing

from src.interfaces.owner_work_decision_authority import (
    OwnerWorkDecisionAuthority as OwnerWorkDecisionAuthority,
)
from src.interfaces.owner_work_decision_authority import (
    OwnerWorkDecisionGrant as OwnerWorkDecisionGrant,
)
from src.interfaces.owner_work_decision_authority import (
    authorize_owner_work_decision,
)
from src.interfaces.owner_work_decision_values import format_decision_time as _utc
from src.interfaces.owner_work_decision_values import (
    validate_comparison_target as validate_comparison_target,
)
from src.interfaces.owner_work_decision_values import (
    validate_decision_identifier as _safe,
)
from src.interfaces.quick_scan_work_values import (
    LeaseFencedError,
    WorkConflictError,
)
from src.interfaces.sqlite_reader import SQLiteReadConnection
from src.storage.owner_decision_history_repo import (
    derive_original_physical_receipt as derive_original_physical_receipt,
)
from src.storage.owner_decision_history_repo import (
    read_existing_owner_resolution as read_existing_owner_resolution,
)
from src.storage.owner_decision_history_repo import (
    read_native_owner_work_decision as read_native_owner_work_decision,
)
from src.storage.owner_decision_history_repo import (
    read_owner_retry_projection as read_owner_retry_projection,
)
from src.storage.owner_decision_history_repo import (
    read_unusable_checkpoint_proof,
)
from src.storage.owner_decision_history_repo import (
    validate_decision_records as validate_tables,
)
from src.storage.work_decision_request_repo import (
    derive_retry_request,
)
from src.storage.work_decision_request_repo import (
    read_resolution_request as read_resolution_request,
)
from src.storage.work_decision_request_repo import (
    read_retry_request as read_retry_request,
)
from src.storage.work_decision_request_repo import (
    terminal_received_failure as terminal_received_failure,
)
from src.storage.work_item_repo import read_work_item
from src.storage.work_schema_control import DDL_V19_ADDITIONS as DDL_V19_ADDITIONS

from .quick_scan_result_outbox import (
    canonical_bytes,
    canonical_sha256,
)


def _persist(con, request, grant, now, *, next_retry_at=None):
    document = dict(
        protocol=(
            "stockqa.owner_work_decision/1.2.0"
            if request.get("purpose") == "retry_unusable_checkpoint"
            else (
                "stockqa.owner_work_decision/1.1.0"
                if "comparison_target" in grant
                else "stockqa.owner_work_decision/1.0.0"
            )
        ),
        request=request,
        grant=grant,
        decided_at=_utc(now),
        next_retry_at=next_retry_at,
    )
    document["decision_id"] = "owd1_" + canonical_sha256(document)
    encoded = canonical_bytes(document).decode()
    con.execute(
        "INSERT INTO quick_scan_owner_work_decision "
        "(decision_id,work_item_id,attempt_id,kind,idempotency_key,document_json,document_sha256,decided_at) "
        "VALUES (?,?,?,?,?,?,?,?)",
        (
            document["decision_id"],
            request["work_item_id"],
            request["attempt_id"],
            request["kind"],
            request["idempotency_key"],
            encoded,
            canonical_sha256(document),
            now,
        ),
    )
    return document


def resolve(
    store,
    work_item_id,
    *,
    attempt_id,
    expected_lease,
    receipt_sha256,
    request_payload_sha256,
    reason,
    owner_authority,
    idempotency_key,
    diagnostic=None,
):
    with store.transaction() as con:
        now = store.now()
        request, item = read_resolution_request(
            con,
            work_item_id,
            attempt_id=attempt_id,
            expected_lease=expected_lease,
            receipt_sha256=receipt_sha256,
            request_payload_sha256=request_payload_sha256,
            reason=reason,
            idempotency_key=idempotency_key,
            diagnostic=diagnostic,
            now=now,
        )
        old = read_existing_owner_resolution(con, work_item_id, idempotency_key, request)
        grant = authorize_owner_work_decision(owner_authority, request, now)
        commit_now = store.now()
        if not math.isfinite(commit_now) or commit_now < now:
            raise ValueError("owner_work_commit_clock_invalid")
        if old is not None:
            return old
        terminal = terminal_received_failure(
            con,
            item,
            con.execute(
                "SELECT * FROM attempt WHERE attempt_id=? AND work_item_id=?",
                (attempt_id, work_item_id),
            ).fetchone(),
            reason,
        )
        if item["status"] not in {"leased", "uncertain"} and not terminal:
            raise WorkConflictError("owner_work_resolution_state_invalid")
        saved = _persist(con, request, grant, commit_now)
        count = (
            1
            if terminal
            else con.execute(
                "UPDATE work_item SET status='failed',lease_token=NULL,lease_expires_at=NULL,"
                "uncertain_attempt_id=NULL,updated_at=? WHERE work_item_id=? AND status=? AND lease_epoch=?",
                (commit_now, work_item_id, item["status"], expected_lease.lease_epoch),
            ).rowcount
        )
        if count != 1:
            raise LeaseFencedError("owner_work_commit_fence_changed")
        store.record_event(
            con,
            work_item_id,
            "known_response_resolved",
            expected_lease.lease_epoch,
            commit_now,
            attempt_id=attempt_id,
            old=item["status"],
            new="failed",
        )
        return saved


def retry(
    store,
    work_item_id,
    *,
    purpose,
    retry_after_seconds,
    owner_authority,
    idempotency_key,
    comparison_controls=None,
):
    with store.transaction() as con:
        now = store.now()
        request, _, old = derive_retry_request(
            con,
            store.get_answer_checkpoint,
            work_item_id,
            purpose=purpose,
            retry_after_seconds=retry_after_seconds,
            idempotency_key=idempotency_key,
            comparison_controls=comparison_controls,
            now=now,
        )
        grant = authorize_owner_work_decision(owner_authority, request, now)
        commit_now = store.now()
        if not math.isfinite(commit_now) or commit_now < now:
            raise ValueError("owner_work_commit_clock_invalid")
        if old is not None:
            return old
        return _persist(
            con,
            request,
            grant,
            commit_now,
            next_retry_at=_utc(commit_now + retry_after_seconds),
        )


def get(store, work_item_id):
    _safe(work_item_id, "work_id")
    with closing(store.connect()) as con:
        return read_owner_retry_projection(con, work_item_id)


def _physical(_store, con, item, attempt):
    return derive_original_physical_receipt(con, item, attempt)


def _read(_store, con, row):
    return read_native_owner_work_decision(con, row)


def projection(_store, con, work_item_id):
    return read_owner_retry_projection(con, work_item_id)


def unusable_checkpoint_proof(_store, con, item, attempt):
    return read_unusable_checkpoint_proof(con, item, attempt)


def existing_owner_resolution(store, con, work_id, key, request):
    return read_existing_owner_resolution(con, work_id, key, request)


def resolution_request(store, con, work_item_id, **options):
    return read_resolution_request(con, work_item_id, **options)


def retry_request(store, con, work_item_id, **options):
    return read_retry_request(con, store.get_answer_checkpoint, work_item_id, **options)


# Versioned cross-module contract. Consumers use only names listed here.
MODULE_API_PROTOCOL = "stockqa.known-outcome-journal-module/1.3.0"
derive_physical_receipt = _physical
read_owner_work_decision = _read
physical_attempt_projection = _physical
api_known_outcome_journal_authorize = authorize_owner_work_decision
api_known_outcome_journal_physical = _physical
api_known_outcome_journal_read = _read
MODULE_API_EXPORTS = frozenset(
    {
        "DDL_V19_ADDITIONS",
        "OwnerWorkDecisionAuthority",
        "OwnerWorkDecisionGrant",
        "api_known_outcome_journal_authorize",
        "api_known_outcome_journal_physical",
        "api_known_outcome_journal_read",
        "derive_original_physical_receipt",
        "derive_physical_receipt",
        "existing_owner_resolution",
        "get",
        "physical_attempt_projection",
        "projection",
        "read_existing_owner_resolution",
        "read_native_owner_work_decision",
        "read_resolution_request",
        "read_retry_request",
        "read_owner_retry_projection",
        "read_owner_work_decision",
        "resolution_request",
        "resolve",
        "retry",
        "retry_request",
        "terminal_received_failure",
        "validate_comparison_target",
        "validate_tables",
    }
)
