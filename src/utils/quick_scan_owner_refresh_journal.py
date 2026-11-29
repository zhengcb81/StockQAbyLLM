"""Registered v14 immutable owner refresh bindings in the existing work ledger.

This is request lineage, not a second fee ledger or source authentication.
Only a configured first-party owner transport may construct a binding for run.
"""

from __future__ import annotations

from src.interfaces.quick_scan_work_values import (
    WorkConflictError,
)
from src.storage.native_send_admission_repo import bind_owner_refresh as bind
from src.storage.native_send_admission_repo import (
    guard_owner_refresh_send as guard_send,
)
from src.storage.native_send_admission_repo import guard_unresolved as guard_unresolved
from src.storage.owner_decision_history_repo import (
    checkpoint_successor as checkpoint_successor,
)
from src.storage.owner_decision_history_repo import (
    projected_checkpoint_successor,
)
from src.storage.owner_decision_history_repo import read_original_binding as read
from src.storage.owner_decision_history_repo import (
    validate_refresh_records as validate_tables,
)
from src.storage.owner_decision_history_repo import (
    verify_original_native_control as native_control,
)
from src.storage.owner_refresh_binding_repo import canonical as canonical
from src.storage.owner_refresh_binding_repo import normalize as normalize
from src.storage.owner_refresh_binding_repo import (
    ordered_targets,
)
from src.storage.owner_refresh_binding_repo import sha as sha
from src.storage.work_schema_control import DDL_V14_ADDITIONS as DDL_V14_ADDITIONS

# The journal is a persistence owner. Other transaction adapters use only this
# versioned surface; the SQL helpers above remain implementation details.
MODULE_API_PROTOCOL = "stockqa.owner-refresh-journal-module/1.0.0"
api_owner_refresh_journal_bind = bind
api_owner_refresh_journal_checkpoint_successor = checkpoint_successor
api_owner_refresh_journal_ddl_v14 = DDL_V14_ADDITIONS
api_owner_refresh_journal_guard_send = guard_send
api_owner_refresh_journal_native_control = native_control
api_owner_refresh_journal_ordered_targets = ordered_targets
api_owner_refresh_journal_read = read
api_owner_refresh_journal_projected_checkpoint_successor = projected_checkpoint_successor
api_owner_refresh_journal_validate_tables = validate_tables
MODULE_API_EXPORTS = frozenset(
    {
        "api_owner_refresh_journal_bind",
        "api_owner_refresh_journal_checkpoint_successor",
        "api_owner_refresh_journal_ddl_v14",
        "api_owner_refresh_journal_guard_send",
        "api_owner_refresh_journal_native_control",
        "api_owner_refresh_journal_ordered_targets",
        "api_owner_refresh_journal_projected_checkpoint_successor",
        "api_owner_refresh_journal_read",
        "api_owner_refresh_journal_validate_tables",
    }
)
