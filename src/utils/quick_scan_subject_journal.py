"""Subject send guard over the native original receipt owner."""

from src.interfaces.quick_scan_work_values import WorkConflictError
from src.storage.owner_decision_history_repo import read_original_binding
from src.storage.subject_dispatch_repo import bound_context as bound_context
from src.storage.subject_dispatch_repo import dispatch_request as dispatch_request
from src.storage.subject_dispatch_repo import guard_response as guard_response
from src.storage.subject_dispatch_repo import receipt_record as receipt_record
from src.storage.subject_dispatch_repo import validate_receipt as validate_receipt
from src.storage.subject_dispatch_repo import validate_tables as validate_tables
from src.storage.work_schema_control import DDL_V15_ADDITIONS as DDL_V15_ADDITIONS


def guard_send(connection, item, attempt_id):
    context = bound_context(connection, item)
    owner_bound = read_original_binding(connection, item["work_item_id"])
    if context is None:
        if owner_bound is not None and owner_bound["binding"]["protocol"] in {
            "stockqa.owner_refresh_binding/2.0.0",
            "stockqa.owner_refresh_binding/3.0.0",
            "stockqa.owner_refresh_binding/4.0.0",
        }:
            raise WorkConflictError("subject_dispatch_context2_required")
        return
    row = connection.execute(
        "SELECT * FROM quick_scan_subject_send_receipt WHERE attempt_id=?",
        (attempt_id,),
    ).fetchone()
    if row is None:
        raise WorkConflictError("subject_dispatch_receipt_required")
    receipt_record(connection, row)
