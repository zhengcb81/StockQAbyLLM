"""Frozen owner controls, refresh admission, question packs and decision tables."""

DDL_V14_ADDITIONS = (
    """CREATE TABLE quick_scan_owner_refresh_binding (
        work_item_id TEXT PRIMARY KEY REFERENCES work_item(work_item_id),
        binding_key TEXT NOT NULL UNIQUE,
        binding_json TEXT NOT NULL,
        binding_sha256 TEXT NOT NULL
    )""",
    """CREATE TRIGGER quick_scan_owner_refresh_no_update BEFORE UPDATE ON quick_scan_owner_refresh_binding
        BEGIN SELECT RAISE(ABORT,'owner refresh binding is immutable'); END""",
    """CREATE TRIGGER quick_scan_owner_refresh_no_delete BEFORE DELETE ON quick_scan_owner_refresh_binding
        BEGIN SELECT RAISE(ABORT,'owner refresh binding is immutable'); END""",
)

DDL_V15_ADDITIONS = (
    """CREATE TABLE quick_scan_subject_send_receipt (
        attempt_id TEXT PRIMARY KEY REFERENCES attempt(attempt_id),
        work_item_id TEXT NOT NULL REFERENCES work_item(work_item_id),
        receipt_id TEXT NOT NULL UNIQUE,
        receipt_sha256 TEXT NOT NULL,
        receipt_json TEXT NOT NULL,
        received_at REAL NOT NULL)""",
    """CREATE TRIGGER quick_scan_subject_send_receipt_no_update
       BEFORE UPDATE ON quick_scan_subject_send_receipt
       BEGIN SELECT RAISE(ABORT,'subject send receipt is immutable'); END""",
    """CREATE TRIGGER quick_scan_subject_send_receipt_no_delete
       BEFORE DELETE ON quick_scan_subject_send_receipt
       BEGIN SELECT RAISE(ABORT,'subject send receipt is immutable'); END""",
)

DDL_V16_ADDITIONS = (
    """CREATE TABLE quick_scan_refresh_admission (
        confirmation_id TEXT PRIMARY KEY,
        input_sha256 TEXT NOT NULL,
        input_json TEXT NOT NULL,
        receipt_sha256 TEXT NOT NULL,
        receipt_json TEXT NOT NULL,
        registered_at REAL NOT NULL)""",
    """CREATE TRIGGER quick_scan_refresh_admission_no_update
       BEFORE UPDATE ON quick_scan_refresh_admission
       BEGIN SELECT RAISE(ABORT,'refresh admission is immutable'); END""",
    """CREATE TRIGGER quick_scan_refresh_admission_no_delete
       BEFORE DELETE ON quick_scan_refresh_admission
       BEGIN SELECT RAISE(ABORT,'refresh admission is immutable'); END""",
)

_DDL_V17_ADDITIONS = [
    """CREATE TABLE quick_scan_question_pack (
        pack_id TEXT PRIMARY KEY, execution_attempt_id TEXT NOT NULL UNIQUE,
        route_id TEXT NOT NULL, provider TEXT NOT NULL, model_requested TEXT NOT NULL,
        prompt_sha256 TEXT NOT NULL, provider_prompt_sha256 TEXT NOT NULL,
        request_payload_sha256 TEXT NOT NULL,
        model_resolution_json TEXT NOT NULL CHECK(json_valid(model_resolution_json)),
        manifest_json TEXT NOT NULL CHECK(json_valid(manifest_json)),
        manifest_sha256 TEXT NOT NULL, member_count INTEGER NOT NULL CHECK(member_count BETWEEN 1 AND 30),
        prepared_at REAL NOT NULL)""",
    """CREATE TABLE quick_scan_question_pack_member (
        pack_id TEXT NOT NULL REFERENCES quick_scan_question_pack(pack_id),
        ordinal INTEGER NOT NULL CHECK(ordinal BETWEEN 0 AND 29),
        work_item_id TEXT NOT NULL REFERENCES work_item(work_item_id),
        question_id TEXT NOT NULL, attempt_id TEXT NOT NULL UNIQUE REFERENCES attempt(attempt_id),
        lease_epoch INTEGER NOT NULL CHECK(lease_epoch>0), lease_token TEXT NOT NULL,
        fingerprint_json TEXT NOT NULL CHECK(json_valid(fingerprint_json)),
        PRIMARY KEY(pack_id,ordinal), UNIQUE(pack_id,work_item_id), UNIQUE(pack_id,question_id))""",
    """CREATE TABLE quick_scan_question_pack_send (
        pack_id TEXT PRIMARY KEY REFERENCES quick_scan_question_pack(pack_id),
        budget_attempt_id TEXT NOT NULL UNIQUE REFERENCES quick_scan_budget_attempt(budget_attempt_id),
        intent_time REAL NOT NULL)""",
    """CREATE TABLE quick_scan_question_pack_outcome (
        pack_id TEXT PRIMARY KEY REFERENCES quick_scan_question_pack_send(pack_id),
        physical_outcome TEXT NOT NULL CHECK(physical_outcome IN ('response_available','unknown','confirmed_failure')),
        members_uncertain INTEGER NOT NULL CHECK(members_uncertain IN (0,1)),
        receipt_json TEXT NOT NULL CHECK(json_valid(receipt_json)), receipt_sha256 TEXT NOT NULL,
        recorded_at REAL NOT NULL)""",
]
for _table in (
    "quick_scan_question_pack",
    "quick_scan_question_pack_member",
    "quick_scan_question_pack_send",
    "quick_scan_question_pack_outcome",
):
    for _action in ("UPDATE", "DELETE"):
        _DDL_V17_ADDITIONS.append(
            f"CREATE TRIGGER {_table}_no_{_action.lower()} BEFORE {_action} ON {_table} "
            f"BEGIN SELECT RAISE(ABORT,'immutable question pack'); END"
        )

DDL_V17_ADDITIONS: tuple[str, ...] = tuple(_DDL_V17_ADDITIONS)

DDL_V19_ADDITIONS = (
    """CREATE TABLE quick_scan_owner_work_decision (
        decision_id TEXT PRIMARY KEY, work_item_id TEXT NOT NULL REFERENCES work_item(work_item_id),
        attempt_id TEXT NOT NULL REFERENCES attempt(attempt_id),
        kind TEXT NOT NULL CHECK(kind IN ('known_response_resolution','retry_decision')),
        idempotency_key TEXT NOT NULL,
        document_json TEXT NOT NULL CHECK(json_valid(document_json)), document_sha256 TEXT NOT NULL,
        decided_at REAL NOT NULL, UNIQUE(work_item_id,idempotency_key))""",
    """CREATE TRIGGER quick_scan_owner_work_decision_no_update
       BEFORE UPDATE ON quick_scan_owner_work_decision
       BEGIN SELECT RAISE(ABORT,'owner work decision is immutable'); END""",
    """CREATE TRIGGER quick_scan_owner_work_decision_no_delete
       BEFORE DELETE ON quick_scan_owner_work_decision
       BEGIN SELECT RAISE(ABORT,'owner work decision is immutable'); END""",
)

DDL_V18_ADDITIONS = (
    """CREATE TRIGGER quick_scan_work_event_no_update BEFORE UPDATE ON work_event
        BEGIN SELECT RAISE(ABORT,'work events are immutable'); END""",
    """CREATE TRIGGER quick_scan_work_event_no_delete BEFORE DELETE ON work_event
        BEGIN SELECT RAISE(ABORT,'work events are immutable'); END""",
)

# An application may have opened this ledger before another process tightened
# its budget. Protect the actual spending limits at their common write boundary.
_BUDGET_TERMS = (
    "policy_version",
    "currency",
    "pricing_basis",
    "pricing_ref",
    "max_cost_micros",
    "max_requests",
    "max_cost_per_attempt_micros",
    "max_in_flight_total",
    "quota_group_limits_json",
    "route_limits_json",
    "policy_snapshot_sha256",
)


def _budget_terms(row: str) -> str:
    return ", ".join(f"{row}.{name}" for name in _BUDGET_TERMS)


DDL_V28_ADDITIONS = (
    "ALTER TABLE quick_scan_budget_policy ADD COLUMN policy_revision INTEGER "
    "NOT NULL DEFAULT 0 CHECK(policy_revision >= 0)",
    f"""CREATE TRIGGER quick_scan_budget_policy_revision BEFORE UPDATE ON quick_scan_budget_policy
        WHEN ({_budget_terms("NEW")}) IS NOT ({_budget_terms("OLD")})
        AND NEW.policy_revision != OLD.policy_revision + 1
        BEGIN SELECT RAISE(ABORT,'budget policy revision is stale'); END""",
)
