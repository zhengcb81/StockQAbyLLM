"""Owner-authorized logical resolutions over immutable, settled native receipts.

No HTTP, new work generation, fee ledger or provider-failure classification lives
here. This candidate requires a trusted deployment owner port; a consumer dict
is never an approval. The production StockWiki confirmation adapter is separate.
"""

from __future__ import annotations

from src.interfaces.owner_work_decision_authority import (
    OwnerWorkDecisionAuthority as OwnerWorkDecisionAuthority,
)
from src.interfaces.owner_work_decision_authority import (
    OwnerWorkDecisionGrant as OwnerWorkDecisionGrant,
)
from src.interfaces.owner_work_decision_authority import (
    authorize_owner_work_decision,
)
from src.interfaces.owner_work_decision_values import (
    validate_comparison_target as validate_comparison_target,
)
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
    read_resolution_request as read_resolution_request,
)
from src.storage.work_decision_request_repo import (
    read_retry_request as read_retry_request,
)
from src.storage.work_decision_request_repo import (
    terminal_received_failure as terminal_received_failure,
)
from src.storage.work_schema_control import DDL_V19_ADDITIONS as DDL_V19_ADDITIONS


def resolve(store, work_item_id, **options):
    return store.resolve_known_response(work_item_id, **options)


def retry(store, work_item_id, **options):
    return store.record_owner_retry_decision(work_item_id, **options)


def get(store, work_item_id):
    return store.get_owner_retry_decision(work_item_id)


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
