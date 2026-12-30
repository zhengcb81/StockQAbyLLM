"""SQLite repository for immutable refresh-admission records and batch claim."""

from __future__ import annotations

import copy
import math
import re
import sqlite3
import time
from contextlib import AbstractContextManager, closing
from pathlib import Path
from typing import Any, Callable, Protocol, Sequence, TypeVar

from src.interfaces.quick_scan_work_values import (
    Lease,
    LeaseFencedError,
    WorkConflictError,
    validate_positive_number,
    validate_safe_identifier,
    validate_sha256,
)
from src.interfaces.refresh_admission_values import SPEC_FIELDS
from src.interfaces.sqlite_reader import SQLiteReadConnection
from src.storage import work_item_repo
from src.storage.budget_journal import attempt_failure_is_settled
from src.storage.owner_decision_history_repo import (
    read_original_binding,
    verify_original_native_control,
)
from src.storage.refresh_admission_inputs import (
    AdmissionRejected,
    verified_admission_path,
)
from src.storage.work_item_repo import claim_pending, read_work_item
from src.storage.work_schema_base import SCHEMA_VERSION
from src.storage.work_schema_migrations import SchemaValidator
from src.utils.quick_scan_result_outbox import (
    canonical_bytes,
    canonical_sha256,
    strict_json_loads,
)
from src.utils.quick_scan_subject_context import SUBJECT_FIELDS

T = TypeVar("T")

ACTION_FIELDS = {
    "confirmation_id",
    "confirmation_sha256",
    "preview_id",
    "scope_sha256",
    "policy_sha256",
    "execution_inputs_sha256",
}
ITEM_FIELDS = ("work_item_id", "entity_id", "question_id", "generation", "scope", "scope_id")
MAX_BYTES = 64 * 1024 * 1024


class RefreshAdmissionRowPort(Protocol):
    """Row-level persistence port for refresh-admission records."""

    def admission_row(
        self, connection: SQLiteReadConnection, confirmation_id: str
    ) -> Any | None: ...

    def work_item_row(self, connection: SQLiteReadConnection, work_item_id: str) -> Any | None: ...

    def binding_record(
        self, connection: SQLiteReadConnection, work_item_id: str
    ) -> dict | None: ...

    def has_run_ref(
        self, connection: SQLiteReadConnection, work_item_id: str, run_id: str, scan_id: str
    ) -> bool: ...

    def insert_admission(
        self,
        connection: Any,
        *,
        confirmation_id: str,
        input_sha256: str,
        input_json: str,
        receipt_sha256: str,
        receipt_json: str,
        registered_at: float,
    ) -> None: ...

    def list_confirmation_ids(self, connection: SQLiteReadConnection) -> list[str]: ...


class SQLiteRefreshAdmissionRepository:
    """Default SQLite row adapter for refresh-admission storage."""

    def admission_row(
        self, connection: SQLiteReadConnection, confirmation_id: str
    ) -> sqlite3.Row | None:
        row: sqlite3.Row | None = connection.execute(
            "SELECT * FROM quick_scan_refresh_admission WHERE confirmation_id=?",
            (confirmation_id,),
        ).fetchone()
        return row

    def work_item_row(
        self, connection: SQLiteReadConnection, work_item_id: str
    ) -> sqlite3.Row | None:
        row: sqlite3.Row | None = connection.execute(
            "SELECT * FROM work_item WHERE work_item_id=?", (work_item_id,)
        ).fetchone()
        return row

    def binding_record(self, connection: SQLiteReadConnection, work_item_id: str) -> dict | None:
        return read_original_binding(connection, work_item_id)

    def has_run_ref(
        self, connection: SQLiteReadConnection, work_item_id: str, run_id: str, scan_id: str
    ) -> bool:
        return (
            connection.execute(
                "SELECT 1 FROM work_run_ref WHERE work_item_id=? AND run_id=? AND scan_id=?",
                (work_item_id, run_id, scan_id),
            ).fetchone()
            is not None
        )

    def insert_admission(
        self,
        connection: Any,
        *,
        confirmation_id: str,
        input_sha256: str,
        input_json: str,
        receipt_sha256: str,
        receipt_json: str,
        registered_at: float,
    ) -> None:
        connection.execute(
            "INSERT INTO quick_scan_refresh_admission VALUES (?,?,?,?,?,?)",
            (
                confirmation_id,
                input_sha256,
                input_json,
                receipt_sha256,
                receipt_json,
                registered_at,
            ),
        )

    def list_confirmation_ids(self, connection: SQLiteReadConnection) -> list[str]:
        return [
            str(row["confirmation_id"])
            for row in connection.execute(
                "SELECT confirmation_id FROM quick_scan_refresh_admission"
            )
        ]


_REPOSITORY = SQLiteRefreshAdmissionRepository()


def refresh_admission_repository() -> SQLiteRefreshAdmissionRepository:
    return _REPOSITORY


def _references(values: Any) -> list[dict]:
    if not isinstance(values, list) or len(values) > 20000:
        raise ValueError("refresh_admission_references_invalid")
    seen = set()
    for value in values:
        if not isinstance(value, dict) or set(value) != {
            "subject_ref",
            "question_id",
            "field_id",
            "observation_id",
            "payload_sha256",
        }:
            raise ValueError("refresh_admission_reference_invalid")
        ref = value["subject_ref"]
        if (
            not isinstance(ref, dict)
            or set(ref) != SUBJECT_FIELDS
            or ref["scope"] not in {"entity", "security", "segment"}
            or type(ref["analysis_subject_revision"]) is not int
            or ref["analysis_subject_revision"] < 1
            or not isinstance(ref["perimeter_sha256"], str)
            or not re.fullmatch("[a-f0-9]{64}", ref["perimeter_sha256"])
            or any(
                not isinstance(value[k], str) or not 1 <= len(value[k]) <= 160
                for k in ("question_id", "field_id", "observation_id")
            )
            or not isinstance(value["payload_sha256"], str)
            or not re.fullmatch("[a-f0-9]{64}", value["payload_sha256"])
        ):
            raise ValueError("refresh_admission_reference_invalid")
        key = (canonical_sha256(ref), value["question_id"])
        if key in seen:
            raise ValueError("refresh_admission_duplicate_reference")
        seen.add(key)
    return copy.deepcopy(values)


def normalize_admission_inputs(
    action: Any, specifications: Any, run_id: Any, scan_id: Any, references: Any = None
) -> dict:
    if not isinstance(action, dict) or set(action) != ACTION_FIELDS:
        raise ValueError("refresh_admission_action_invalid")
    for name, prefix in [("confirmation_id", "rc[12]_"), ("preview_id", "rv1_")]:
        if not isinstance(action[name], str) or not re.fullmatch(
            prefix + "[a-f0-9]{64}", action[name]
        ):
            raise ValueError("refresh_admission_action_invalid")
    if any(
        not isinstance(action[k], str) or not re.fullmatch("[a-f0-9]{64}", action[k])
        for k in ACTION_FIELDS - {"confirmation_id", "preview_id"}
    ):
        raise ValueError("refresh_admission_action_invalid")
    if any(
        not isinstance(v, str) or not re.fullmatch("[A-Za-z0-9_.-]{1,160}", v)
        for v in (run_id, scan_id)
    ):
        raise ValueError("refresh_admission_run_invalid")
    value: dict[str, Any] = dict(
        action=copy.deepcopy(action),
        specifications=copy.deepcopy(specifications),
        run_id=run_id,
        scan_id=scan_id,
    )
    if references is not None:
        value["references"] = _references(references)
    if (
        not isinstance(specifications, list)
        or len(specifications) > 20000
        or not specifications
        and not value.get("references")
    ):
        raise ValueError("refresh_admission_empty_or_invalid_scope")
    raw = canonical_bytes(value)
    if len(raw) > MAX_BYTES:
        raise ValueError("refresh_admission_input_too_large")
    # Normalize native tuples through the same JSON boundary used on restart.
    normalized: dict = strict_json_loads(raw.decode())
    return normalized


def build_admission_receipt(value: dict, items: list[dict]) -> dict:
    action = value["action"]
    receipt: dict[str, Any] = dict(
        protocol="stockqa.refresh_action_registration/1.0.0",
        confirmation_id=action["confirmation_id"],
        scope_sha256=action["scope_sha256"],
        policy_sha256=action["policy_sha256"],
        input_sha256=canonical_sha256(value),
        run_id=value["run_id"],
        scan_id=value["scan_id"],
        items=copy.deepcopy(items),
        dispatch_started=False,
        API_requests=0,
        permission_authenticated=False,
    )
    if "references" in value:
        receipt.update(
            protocol="stockqa.refresh_action_registration/1.1.0",
            observation_references=copy.deepcopy(value["references"]),
        )
    return receipt


def read_admission_record(
    connection: SQLiteReadConnection,
    confirmation_id: str,
    *,
    repo: RefreshAdmissionRowPort | None = None,
) -> dict | None:
    port = _REPOSITORY if repo is None else repo
    row = port.admission_row(connection, confirmation_id)
    if row is None:
        return None
    if (
        len(row["input_json"].encode("utf-8")) > MAX_BYTES
        or len(row["receipt_json"].encode("utf-8")) > MAX_BYTES
        or not math.isfinite(row["registered_at"])
        or row["registered_at"] < 0
    ):
        raise ValueError("refresh_admission_record_invalid")
    value = strict_json_loads(row["input_json"])
    receipt = strict_json_loads(row["receipt_json"])
    if (
        not isinstance(value, dict)
        or set(value)
        not in (
            {"action", "specifications", "run_id", "scan_id"},
            {"action", "specifications", "run_id", "scan_id", "references"},
        )
        or normalize_admission_inputs(**value) != value
        or value["action"]["confirmation_id"] != row["confirmation_id"]
        or canonical_sha256(value) != row["input_sha256"]
        or canonical_bytes(value).decode() != row["input_json"]
        or canonical_sha256(receipt) != row["receipt_sha256"]
        or canonical_bytes(receipt).decode() != row["receipt_json"]
    ):
        raise ValueError("refresh_admission_record_integrity_invalid")
    specs = value["specifications"]
    items = receipt.get("items")
    if (
        not isinstance(specs, list)
        or len(specs) > 20000
        or not isinstance(items, list)
        or len(items) != len(specs)
    ):
        raise ValueError("refresh_admission_work_mismatch")
    expected = []
    seen = set()
    for spec, item in zip(specs, items):
        if (
            not isinstance(spec, dict)
            or not SPEC_FIELDS.issubset(spec)
            or not isinstance(item, dict)
            or set(item) != set(ITEM_FIELDS)
        ):
            raise ValueError("refresh_admission_work_mismatch")
        work = port.work_item_row(connection, item["work_item_id"])
        if work is None or item["work_item_id"] in seen:
            raise ValueError("refresh_admission_work_mismatch")
        seen.add(item["work_item_id"])
        for key in SPEC_FIELDS - {"owner_refresh_binding", "source_binding_refs"}:
            if canonical_bytes(work[key]) != canonical_bytes(spec[key]):
                raise ValueError("refresh_admission_work_mismatch")
        if strict_json_loads(work["source_binding_refs_json"]) != sorted(
            spec["source_binding_refs"]
        ):
            raise ValueError("refresh_admission_work_mismatch")
        binding = port.binding_record(connection, item["work_item_id"])
        if binding is None or binding["binding"] != spec["owner_refresh_binding"]:
            raise ValueError("refresh_admission_binding_mismatch")
        if not port.has_run_ref(
            connection, item["work_item_id"], value["run_id"], value["scan_id"]
        ):
            raise ValueError("refresh_admission_run_ref_missing")
        expected.append({k: work[k] for k in ITEM_FIELDS})
    if canonical_bytes(receipt) != canonical_bytes(build_admission_receipt(value, expected)):
        raise ValueError("refresh_admission_receipt_mismatch")
    return dict(inputs=value, receipt=receipt, registered_at=row["registered_at"])


def read_admission_receipt(
    connection: SQLiteReadConnection,
    confirmation_id: str,
    *,
    repo: RefreshAdmissionRowPort | None = None,
) -> dict | None:
    record = read_admission_record(connection, confirmation_id, repo=repo)
    return None if record is None else copy.deepcopy(record["receipt"])


def publish_admission_record(
    connection: sqlite3.Connection,
    value: dict,
    items: list[dict],
    *,
    registered_at: float,
    repo: RefreshAdmissionRowPort | None = None,
) -> dict:
    port = _REPOSITORY if repo is None else repo
    receipt = build_admission_receipt(value, items)
    port.insert_admission(
        connection,
        confirmation_id=value["action"]["confirmation_id"],
        input_sha256=canonical_sha256(value),
        input_json=canonical_bytes(value).decode(),
        receipt_sha256=canonical_sha256(receipt),
        receipt_json=canonical_bytes(receipt).decode(),
        registered_at=registered_at,
    )
    if read_admission_receipt(connection, value["action"]["confirmation_id"], repo=port) != receipt:
        raise ValueError("refresh_admission_publication_failed")
    return receipt


def validate_admission_tables(
    connection: SQLiteReadConnection, *, repo: RefreshAdmissionRowPort | None = None
) -> None:
    port = _REPOSITORY if repo is None else repo
    for confirmation_id in port.list_confirmation_ids(connection):
        read_admission_record(connection, confirmation_id, repo=port)


def is_storage_error(error: BaseException) -> bool:
    """Return True when *error* is a native SQLite storage exception."""
    return isinstance(error, sqlite3.Error)


def assert_admission_ledger_ready(path: Path, *, validate_schema: SchemaValidator) -> None:
    """Verify the existing ledger is readable at SCHEMA_VERSION without auditing old payloads."""
    verified = verified_admission_path(path)
    # A live SQLite writer legitimately retains WAL/SHM. Read committed
    # state through SQLite's own snapshot/locking, never immutable=1 or a
    # copied main file that silently omits the WAL. Path guards still apply.
    for suffix in ("-wal", "-shm", "-journal"):
        sidecar = Path(str(verified) + suffix)
        if sidecar.exists() or sidecar.is_symlink():
            verified_admission_path(sidecar)
    try:
        with closing(
            sqlite3.connect(verified.as_uri() + "?mode=ro", uri=True, isolation_level=None)
        ) as connection:
            connection.row_factory = sqlite3.Row
            connection.execute("PRAGMA query_only=ON")
            connection.execute("BEGIN")
            if connection.execute("PRAGMA user_version").fetchone()[0] != SCHEMA_VERSION:
                raise AdmissionRejected("refresh_admission_explicit_setup_required")
            # Operations validate their current scope, work and budget;
            # readiness does not re-audit unrelated historical payloads.
            validate_schema(connection, schema_version=SCHEMA_VERSION, audit_records=False)
    except (OSError, sqlite3.Error) as error:
        raise AdmissionRejected("refresh_admission_ledger_unavailable") from error
    except ValueError as error:
        if isinstance(error, AdmissionRejected):
            raise
        raise AdmissionRejected("refresh_admission_ledger_invalid") from error


def read_registered_admission(store: Any, confirmation_id: str) -> dict | None:
    """Read the original persisted registration by its confirmation ID."""
    with closing(store.connect()) as connection:
        return read_admission_record(connection, confirmation_id)


def verify_admitted_native_control(store: Any, target_item: dict, binding: dict) -> dict:
    """Verify controlled new-generation admission against the original ledger."""
    with closing(store.connect()) as connection:
        result: dict = verify_original_native_control(
            connection,
            target_item,
            binding,
            now=store.now(),
            require_ready=True,
        )
        return result


def run_owner_refresh_batch_transaction(
    store: Any,
    *,
    schema_error: str,
    body: Callable[[sqlite3.Connection], T],
) -> T:
    """Run an atomic refresh batch operation after enforcing exact SCHEMA_VERSION."""
    with store.transaction() as connection:
        if connection.execute("PRAGMA user_version").fetchone()[0] != SCHEMA_VERSION:
            raise ValueError(schema_error)
        store.validate_schema(connection, schema_version=SCHEMA_VERSION, audit_records=False)
        return body(connection)


def claim_refresh_action_batch(
    transaction: Callable[[], AbstractContextManager[sqlite3.Connection]],
    now: Callable[[], float],
    recover_expired: Callable[[str], str],
    *,
    confirmation_id: str | None = None,
    expected_input_sha256: str | None = None,
    native_bindings: dict[str, str] | None = None,
    work_item_ids: Sequence[str],
    run_id: str,
    scan_id: str,
    lease_seconds: float,
    dispatch_deadline: float | None = None,
) -> list[dict]:
    """Claim exact existing admitted work atomically; no owner/network authority."""
    validated_confirmation_id: str | None = None
    if native_bindings is None:
        validated_confirmation_id = validate_safe_identifier(confirmation_id, "confirmation_id")
        validate_sha256(expected_input_sha256, "expected_input_sha256")
    validate_safe_identifier(run_id, "run_id")
    validate_safe_identifier(scan_id, "scan_id")
    seconds = validate_positive_number(lease_seconds, "lease_seconds", maximum=86400)
    if (
        not isinstance(work_item_ids, (list, tuple))
        or len(work_item_ids) < 1
        or any(not isinstance(v, str) for v in work_item_ids)
        or len(set(work_item_ids)) != len(work_item_ids)
    ):
        raise ValueError("refresh_batch_exact_work_ids_required")
    for work_id in work_item_ids:
        validate_safe_identifier(work_id, "work_item_id")
    if dispatch_deadline is not None and (
        type(dispatch_deadline) not in (int, float)
        or not math.isfinite(dispatch_deadline)
        or dispatch_deadline <= 0
    ):
        raise ValueError("refresh_batch_deadline_invalid")
    with transaction() as connection:
        if native_bindings is None:
            record = read_admission_record(
                connection,
                (
                    validated_confirmation_id
                    if validated_confirmation_id is not None
                    else validate_safe_identifier(confirmation_id, "confirmation_id")
                ),
            )
            if record is None or canonical_sha256(record["inputs"]) != expected_input_sha256:
                raise WorkConflictError("refresh_batch_original_action_changed")
            admitted = {row["work_item_id"] for row in record["receipt"]["items"]}
            if not set(work_item_ids) <= admitted:
                raise WorkConflictError("refresh_batch_work_not_registered")
        else:
            for work_id in work_item_ids:
                binding = read_original_binding(connection, work_id)
                if binding is None or native_bindings.get(work_id) != canonical_sha256(
                    binding["binding"]
                ):
                    raise WorkConflictError("refresh_batch_original_binding_changed")
        pending = []
        for work_id in work_item_ids:
            row = read_work_item(connection, work_id)
            if row["status"] != "pending":
                bound = read_original_binding(connection, work_id)
                latest = connection.execute(
                    "SELECT * FROM attempt WHERE work_item_id=? ORDER BY ordinal DESC LIMIT 1",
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
                    or not attempt_failure_is_settled(connection, latest["attempt_id"])
                    or connection.execute(
                        "SELECT 1 FROM answer_checkpoint WHERE work_item_id=?", (work_id,)
                    ).fetchone()
                    is not None
                ):
                    raise WorkConflictError("refresh_batch_work_not_pending")
                if row["lease_expires_at"] <= now():
                    # Original expiry logic fences the old worker. Unknown
                    # sends are excluded above and remain unreplayable.
                    recover_expired(work_id)
                    row = read_work_item(connection, work_id)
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
        claimed_at = now()
        result = []
        for row in pending:
            added = connection.execute(
                "INSERT OR IGNORE INTO work_run_ref (work_item_id,run_id,scan_id,attached_at) "
                "VALUES (?,?,?,?)",
                (row["work_item_id"], run_id, scan_id, claimed_at),
            ).rowcount
            if added:
                work_item_repo.append_work_event(
                    connection,
                    row["work_item_id"],
                    "attached_run",
                    row["lease_epoch"],
                    claimed_at,
                )
            lease = (
                Lease(row["lease_token"], row["lease_epoch"])
                if row["status"] == "leased"
                else claim_pending(connection, row["work_item_id"], seconds, claimed_at)
            )
            if lease is None:
                raise LeaseFencedError("refresh_batch_claim_lost_race")
            result.append({"work_item_id": row["work_item_id"], "lease": lease})
        return result
