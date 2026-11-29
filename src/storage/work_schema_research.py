"""Frozen original research sessions, intent and visible-output tables."""

VISIBLE_OUTPUT_SCHEMA_VERSION = 23
VISIBLE_OUTPUT_RECOVERY_SCHEMA_VERSION = 27

DDL_V23_ADDITIONS: tuple[str, ...] = (
    """CREATE TABLE quick_scan_research_visible_output (
        attempt_id TEXT PRIMARY KEY REFERENCES quick_scan_attempt_response(attempt_id),
        schema_version INTEGER NOT NULL CHECK(schema_version=1),
        provider_attempt_id TEXT NOT NULL,
        receipt_sha256 TEXT NOT NULL,
        request_payload_sha256 TEXT NOT NULL,
        response_sha256 TEXT NOT NULL,
        actual_model TEXT NOT NULL,
        payload_json TEXT NOT NULL,
        payload_sha256 TEXT NOT NULL,
        recorded_at REAL NOT NULL)""",
    """CREATE TRIGGER quick_scan_research_visible_output_no_update BEFORE UPDATE ON quick_scan_research_visible_output
        BEGIN SELECT RAISE(ABORT,'research visible output is immutable'); END""",
    """CREATE TRIGGER quick_scan_research_visible_output_no_delete BEFORE DELETE ON quick_scan_research_visible_output
        BEGIN SELECT RAISE(ABORT,'research visible output is immutable'); END""",
)

DDL_V27_ADDITIONS: tuple[str, ...] = (
    """CREATE TABLE quick_scan_research_visible_output_recovery (
        attempt_id TEXT PRIMARY KEY REFERENCES quick_scan_attempt_response(attempt_id),
        schema_version INTEGER NOT NULL CHECK(schema_version=1),
        receipt_sha256 TEXT NOT NULL CHECK(length(receipt_sha256)=64),
        response_sha256 TEXT NOT NULL CHECK(length(response_sha256)=64),
        payload_json TEXT NOT NULL,
        payload_sha256 TEXT NOT NULL CHECK(length(payload_sha256)=64),
        recorded_at REAL NOT NULL)""",
    """CREATE TRIGGER quick_scan_research_output_recovery_insert_guard
        BEFORE INSERT ON quick_scan_research_visible_output_recovery
        BEGIN SELECT RAISE(ABORT,'research output recovery is not bound to its receipt')
        WHERE NOT EXISTS (
            SELECT 1 FROM quick_scan_attempt_response r
            WHERE r.attempt_id=NEW.attempt_id
            AND r.receipt_sha256=NEW.receipt_sha256
            AND r.response_sha256=NEW.response_sha256); END""",
    """CREATE TRIGGER quick_scan_research_output_recovery_no_update
        BEFORE UPDATE ON quick_scan_research_visible_output_recovery
        BEGIN SELECT RAISE(ABORT,'research output recovery is immutable'); END""",
    """CREATE TRIGGER quick_scan_research_output_recovery_no_delete
        BEFORE DELETE ON quick_scan_research_visible_output_recovery
        BEGIN SELECT RAISE(ABORT,'research output recovery is immutable'); END""",
)

DDL_RESEARCH_SESSION = (
    """CREATE TABLE quick_scan_research_session (
        session_id TEXT PRIMARY KEY,
        work_item_id TEXT NOT NULL REFERENCES work_item(work_item_id),
        lease_epoch INTEGER NOT NULL,
        lease_token TEXT NOT NULL,
        registration_json TEXT NOT NULL,
        registration_sha256 TEXT NOT NULL,
        created_at REAL NOT NULL,
        UNIQUE(work_item_id,lease_epoch))""",
    """CREATE TABLE quick_scan_research_turn (
        session_id TEXT NOT NULL REFERENCES quick_scan_research_session(session_id),
        turn_index INTEGER NOT NULL CHECK(turn_index>=1),
        attempt_id TEXT NOT NULL UNIQUE REFERENCES attempt(attempt_id),
        request_cache_key TEXT NOT NULL,
        intent_sha256 TEXT NOT NULL,
        PRIMARY KEY(session_id,turn_index),
        UNIQUE(session_id,intent_sha256),
        UNIQUE(session_id,request_cache_key))""",
    """CREATE TRIGGER quick_scan_research_session_no_update BEFORE UPDATE ON quick_scan_research_session
        BEGIN SELECT RAISE(ABORT,'research session is immutable'); END""",
    """CREATE TRIGGER quick_scan_research_session_no_delete BEFORE DELETE ON quick_scan_research_session
        BEGIN SELECT RAISE(ABORT,'research session is immutable'); END""",
    """CREATE TRIGGER quick_scan_research_turn_no_update BEFORE UPDATE ON quick_scan_research_turn
        BEGIN SELECT RAISE(ABORT,'research turn is immutable'); END""",
    """CREATE TRIGGER quick_scan_research_turn_no_delete BEFORE DELETE ON quick_scan_research_turn
        BEGIN SELECT RAISE(ABORT,'research turn is immutable'); END""",
)

RESEARCH_INTENT_SCHEMA = (
    """CREATE TABLE quick_scan_research_intent (
        task_sha256 TEXT NOT NULL,
        intent_sha256 TEXT NOT NULL,
        native_attempt_id TEXT NOT NULL REFERENCES quick_scan_budget_attempt(budget_attempt_id),
        request_payload_sha256 TEXT NOT NULL,
        work_item_ids_json TEXT NOT NULL,
        binding_sha256 TEXT NOT NULL,
        PRIMARY KEY(task_sha256,intent_sha256),
        UNIQUE(native_attempt_id))""",
    """CREATE TRIGGER quick_scan_research_intent_no_update BEFORE UPDATE ON quick_scan_research_intent
        BEGIN SELECT RAISE(ABORT,'research intent is immutable'); END""",
    """CREATE TRIGGER quick_scan_research_intent_no_delete BEFORE DELETE ON quick_scan_research_intent
        BEGIN SELECT RAISE(ABORT,'research intent is immutable'); END""",
)

DDL_V23_ADDITIONS += DDL_RESEARCH_SESSION + RESEARCH_INTENT_SCHEMA
