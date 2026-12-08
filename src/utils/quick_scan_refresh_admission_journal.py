"""Immutable refresh action metadata in the ORIGINAL Q13 database.

No queue, permission authentication, model dispatch or budget ledger lives here.
The trusted native admission service must authenticate consent independently.
"""

from __future__ import annotations

from src.storage.refresh_admission_repo import (
    ACTION_FIELDS as ACTION_FIELDS,
    ITEM_FIELDS as ITEM_FIELDS,
    MAX_BYTES as MAX_BYTES,
    RefreshAdmissionRowPort as RefreshAdmissionRowPort,
    build_admission_receipt as receipt_for,
    normalize_admission_inputs as inputs,
    publish_admission_record as publish,
    read_admission_receipt as read,
    read_admission_record as read_record,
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
