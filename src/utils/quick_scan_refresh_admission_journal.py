"""Immutable refresh action metadata in the ORIGINAL Q13 database.

No queue, permission authentication, model dispatch or budget ledger lives here.
The trusted native admission service must authenticate consent independently.
"""

from __future__ import annotations

from src.storage.refresh_admission_repo import ACTION_FIELDS as ACTION_FIELDS
from src.storage.refresh_admission_repo import ITEM_FIELDS as ITEM_FIELDS
from src.storage.refresh_admission_repo import MAX_BYTES as MAX_BYTES
from src.storage.refresh_admission_repo import (
    RefreshAdmissionRowPort as RefreshAdmissionRowPort,
)
from src.storage.refresh_admission_repo import build_admission_receipt as receipt_for
from src.storage.refresh_admission_repo import normalize_admission_inputs as inputs
from src.storage.refresh_admission_repo import publish_admission_record as publish
from src.storage.refresh_admission_repo import read_admission_receipt as read
from src.storage.refresh_admission_repo import read_admission_record as read_record
from src.storage.refresh_admission_repo import (
    validate_admission_tables as validate_tables,
)
from src.storage.work_schema_control import DDL_V16_ADDITIONS as DDL_V16_ADDITIONS

__all__ = [
    "ACTION_FIELDS",
    "DDL_V16_ADDITIONS",
    "ITEM_FIELDS",
    "MAX_BYTES",
    "RefreshAdmissionRowPort",
    "inputs",
    "publish",
    "read",
    "read_record",
    "receipt_for",
    "validate_tables",
]
