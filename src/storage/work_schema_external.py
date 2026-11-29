"""Frozen external request, transport, quota and continuation schema fragments."""

# Preserve the historical receipt hash recipe. Native event metadata has its
# own immutable binding to the actual HTTP response, never fabricated at resume.
DDL_V12_ADDITIONS = (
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

DDL_V9_ADDITIONS = (
    """CREATE TABLE quick_scan_external_operation (
        operation_id TEXT PRIMARY KEY,
        cache_key TEXT NOT NULL UNIQUE CHECK(length(cache_key)=64),
        corpus_key TEXT NOT NULL CHECK(length(corpus_key)=64),
        work_item_id TEXT NOT NULL REFERENCES work_item(work_item_id),
        budget_attempt_id TEXT NOT NULL UNIQUE REFERENCES quick_scan_budget_attempt(budget_attempt_id),
        lease_epoch INTEGER NOT NULL CHECK(lease_epoch>=1),
        lease_token TEXT NOT NULL,
        context_json TEXT NOT NULL,
        context_sha256 TEXT NOT NULL CHECK(length(context_sha256)=64),
        created_at REAL NOT NULL
    )""",
    """CREATE TRIGGER quick_scan_external_operation_insert_guard
        BEFORE INSERT ON quick_scan_external_operation BEGIN
        SELECT RAISE(ABORT,'invalid external search intent') WHERE NOT EXISTS (
            SELECT 1 FROM work_item w,quick_scan_budget_attempt b
            WHERE w.work_item_id=NEW.work_item_id AND w.status='leased'
            AND w.lease_epoch=NEW.lease_epoch AND w.lease_token=NEW.lease_token
            AND w.lease_expires_at>NEW.created_at
            AND b.budget_attempt_id=NEW.budget_attempt_id AND b.work_attempt_id IS NULL
            AND b.model_requested='external_retrieval_v1' AND b.status='in_flight'); END""",
    """CREATE TRIGGER quick_scan_external_operation_no_update BEFORE UPDATE ON quick_scan_external_operation
        BEGIN SELECT RAISE(ABORT,'external operations are immutable'); END""",
    """CREATE TRIGGER quick_scan_external_operation_no_delete BEFORE DELETE ON quick_scan_external_operation
        BEGIN SELECT RAISE(ABORT,'external operations are immutable'); END""",
    """CREATE TABLE quick_scan_external_dispatch (
        operation_id TEXT PRIMARY KEY REFERENCES quick_scan_external_operation(operation_id),
        sent_at REAL NOT NULL
    )""",
    """CREATE TRIGGER quick_scan_external_dispatch_insert_guard BEFORE INSERT ON quick_scan_external_dispatch
        BEGIN SELECT RAISE(ABORT,'invalid external search dispatch') WHERE NOT EXISTS (
            SELECT 1 FROM quick_scan_external_operation o
            JOIN work_item w USING(work_item_id)
            JOIN quick_scan_budget_attempt b USING(budget_attempt_id)
            WHERE o.operation_id=NEW.operation_id AND w.status='leased'
            AND w.lease_epoch=o.lease_epoch AND w.lease_token=o.lease_token
            AND w.lease_expires_at>NEW.sent_at AND b.status='in_flight'); END""",
    """CREATE TRIGGER quick_scan_external_dispatch_no_update BEFORE UPDATE ON quick_scan_external_dispatch
        BEGIN SELECT RAISE(ABORT,'external dispatches are immutable'); END""",
    """CREATE TRIGGER quick_scan_external_dispatch_no_delete BEFORE DELETE ON quick_scan_external_dispatch
        BEGIN SELECT RAISE(ABORT,'external dispatches are immutable'); END""",
    """CREATE TABLE quick_scan_external_result (
        operation_id TEXT PRIMARY KEY REFERENCES quick_scan_external_operation(operation_id),
        receipt_json TEXT NOT NULL,
        receipt_sha256 TEXT NOT NULL CHECK(length(receipt_sha256)=64),
        input_receipt_sha256 TEXT NOT NULL CHECK(length(input_receipt_sha256)=64),
        charge_json TEXT NOT NULL,
        retained_entry_chars INTEGER NOT NULL CHECK(retained_entry_chars>=0),
        entries_retention_truncated INTEGER NOT NULL CHECK(entries_retention_truncated IN (0,1)),
        recorded_at REAL NOT NULL,
        late INTEGER NOT NULL CHECK(late IN (0,1))
    )""",
    """CREATE TRIGGER quick_scan_external_result_insert_guard BEFORE INSERT ON quick_scan_external_result
        BEGIN SELECT RAISE(ABORT,'external result without dispatch and outcome') WHERE NOT EXISTS (
            SELECT 1 FROM quick_scan_external_operation o
            JOIN quick_scan_external_dispatch d USING(operation_id)
            JOIN quick_scan_budget_attempt b USING(budget_attempt_id)
            WHERE o.operation_id=NEW.operation_id AND b.status!='in_flight'); END""",
    """CREATE TRIGGER quick_scan_external_result_no_update BEFORE UPDATE ON quick_scan_external_result
        BEGIN SELECT RAISE(ABORT,'external results are immutable'); END""",
    """CREATE TRIGGER quick_scan_external_result_no_delete BEFORE DELETE ON quick_scan_external_result
        BEGIN SELECT RAISE(ABORT,'external results are immutable'); END""",
)

DDL_V10_ADDITIONS = (
    """CREATE TABLE quick_scan_external_use_intent (
        attempt_id TEXT PRIMARY KEY REFERENCES attempt(attempt_id),
        work_item_id TEXT NOT NULL REFERENCES work_item(work_item_id),
        use_id TEXT NOT NULL UNIQUE,
        metadata_json TEXT NOT NULL CHECK(length(metadata_json)<=30000),
        metadata_sha256 TEXT NOT NULL CHECK(length(metadata_sha256)=64),
        created_at REAL NOT NULL
    )""",
    """CREATE TRIGGER quick_scan_external_use_insert_guard BEFORE INSERT ON quick_scan_external_use_intent
        BEGIN SELECT RAISE(ABORT,'invalid external context use intent') WHERE NOT EXISTS (
            SELECT 1 FROM attempt a JOIN work_item w USING(work_item_id)
            WHERE a.attempt_id=NEW.attempt_id AND a.work_item_id=NEW.work_item_id
            AND a.phase='prepared' AND w.status='leased' AND w.lease_expires_at>NEW.created_at
            AND w.lease_epoch=json_extract(NEW.metadata_json,'$.lease_epoch')
            AND w.lease_token=json_extract(NEW.metadata_json,'$.lease_token')
            AND a.prompt_sha256=json_extract(NEW.metadata_json,'$.prompt_sha256'));
        END""",
    """CREATE TRIGGER quick_scan_external_use_no_update BEFORE UPDATE ON quick_scan_external_use_intent
        BEGIN SELECT RAISE(ABORT,'external context use intents are immutable'); END""",
    """CREATE TRIGGER quick_scan_external_use_no_delete BEFORE DELETE ON quick_scan_external_use_intent
        BEGIN SELECT RAISE(ABORT,'external context use intents are immutable'); END""",
)

DDL_V13_ADDITIONS = (
    """CREATE TABLE quick_scan_mcp_stage (
        stage_id TEXT PRIMARY KEY,
        sequence_key TEXT NOT NULL CHECK(length(sequence_key)=64),
        stage TEXT NOT NULL CHECK(stage IN ('initialize','initialized','discovery')),
        work_item_id TEXT NOT NULL REFERENCES work_item(work_item_id),
        budget_attempt_id TEXT NOT NULL UNIQUE REFERENCES quick_scan_budget_attempt(budget_attempt_id),
        lease_epoch INTEGER NOT NULL CHECK(lease_epoch>=1),
        lease_token TEXT NOT NULL,
        metadata_json TEXT NOT NULL CHECK(length(metadata_json)<=30000),
        metadata_sha256 TEXT NOT NULL CHECK(length(metadata_sha256)=64),
        created_at REAL NOT NULL,
        UNIQUE(sequence_key,stage)
    )""",
    """CREATE TRIGGER quick_scan_mcp_stage_insert_guard BEFORE INSERT ON quick_scan_mcp_stage
        BEGIN SELECT RAISE(ABORT,'invalid MCP control intent') WHERE NOT EXISTS (
            SELECT 1 FROM work_item w,quick_scan_budget_attempt b
            WHERE w.work_item_id=NEW.work_item_id AND w.status='leased'
            AND w.lease_epoch=NEW.lease_epoch AND w.lease_token=NEW.lease_token
            AND w.lease_expires_at>NEW.created_at
            AND b.budget_attempt_id=NEW.budget_attempt_id AND b.work_attempt_id IS NULL
            AND b.model_requested='external_retrieval_v1' AND b.status='in_flight'); END""",
    """CREATE TRIGGER quick_scan_mcp_stage_no_update BEFORE UPDATE ON quick_scan_mcp_stage
        BEGIN SELECT RAISE(ABORT,'MCP stages are immutable'); END""",
    """CREATE TRIGGER quick_scan_mcp_stage_no_delete BEFORE DELETE ON quick_scan_mcp_stage
        BEGIN SELECT RAISE(ABORT,'MCP stages are immutable'); END""",
    """CREATE TABLE quick_scan_mcp_dispatch (
        stage_id TEXT PRIMARY KEY REFERENCES quick_scan_mcp_stage(stage_id),
        sent_at REAL NOT NULL
    )""",
    """CREATE TRIGGER quick_scan_mcp_dispatch_insert_guard BEFORE INSERT ON quick_scan_mcp_dispatch
        BEGIN SELECT RAISE(ABORT,'invalid MCP control dispatch') WHERE NOT EXISTS (
            SELECT 1 FROM quick_scan_mcp_stage s JOIN work_item w USING(work_item_id)
            JOIN quick_scan_budget_attempt b USING(budget_attempt_id)
            WHERE s.stage_id=NEW.stage_id AND w.status='leased'
            AND w.lease_epoch=s.lease_epoch AND w.lease_token=s.lease_token
            AND w.lease_expires_at>NEW.sent_at AND b.status='in_flight'); END""",
    """CREATE TRIGGER quick_scan_mcp_dispatch_no_update BEFORE UPDATE ON quick_scan_mcp_dispatch
        BEGIN SELECT RAISE(ABORT,'MCP dispatches are immutable'); END""",
    """CREATE TRIGGER quick_scan_mcp_dispatch_no_delete BEFORE DELETE ON quick_scan_mcp_dispatch
        BEGIN SELECT RAISE(ABORT,'MCP dispatches are immutable'); END""",
    """CREATE TABLE quick_scan_mcp_result (
        stage_id TEXT PRIMARY KEY REFERENCES quick_scan_mcp_stage(stage_id),
        receipt_json TEXT NOT NULL CHECK(length(receipt_json)<=60000),
        receipt_sha256 TEXT NOT NULL CHECK(length(receipt_sha256)=64),
        control_json TEXT NOT NULL CHECK(length(control_json)<=2500),
        control_sha256 TEXT NOT NULL CHECK(length(control_sha256)=64),
        charge_json TEXT NOT NULL,
        recorded_at REAL NOT NULL,
        late INTEGER NOT NULL CHECK(late IN (0,1))
    )""",
    """CREATE TRIGGER quick_scan_mcp_result_insert_guard BEFORE INSERT ON quick_scan_mcp_result
        BEGIN SELECT RAISE(ABORT,'MCP result without dispatch and outcome') WHERE NOT EXISTS (
            SELECT 1 FROM quick_scan_mcp_stage s JOIN quick_scan_mcp_dispatch d USING(stage_id)
            JOIN quick_scan_budget_attempt b USING(budget_attempt_id)
            WHERE s.stage_id=NEW.stage_id AND b.status!='in_flight'); END""",
    """CREATE TRIGGER quick_scan_mcp_result_no_update BEFORE UPDATE ON quick_scan_mcp_result
        BEGIN SELECT RAISE(ABORT,'MCP results are immutable'); END""",
    """CREATE TRIGGER quick_scan_mcp_result_no_delete BEFORE DELETE ON quick_scan_mcp_result
        BEGIN SELECT RAISE(ABORT,'MCP results are immutable'); END""",
    """CREATE TABLE quick_scan_mcp_search_binding (
        operation_id TEXT PRIMARY KEY REFERENCES quick_scan_external_operation(operation_id),
        sequence_key TEXT NOT NULL CHECK(length(sequence_key)=64),
        metadata_json TEXT NOT NULL CHECK(length(metadata_json)<=2000),
        metadata_sha256 TEXT NOT NULL CHECK(length(metadata_sha256)=64),
        created_at REAL NOT NULL
    )""",
    """CREATE TRIGGER quick_scan_mcp_search_insert_guard BEFORE INSERT ON quick_scan_mcp_search_binding
        BEGIN SELECT RAISE(ABORT,'invalid MCP search binding') WHERE NOT EXISTS (
            SELECT 1 FROM quick_scan_external_operation o JOIN quick_scan_budget_attempt b USING(budget_attempt_id)
            WHERE o.operation_id=NEW.operation_id AND o.cache_key=NEW.sequence_key AND b.status='in_flight'
            AND NOT EXISTS(SELECT 1 FROM quick_scan_external_dispatch WHERE operation_id=NEW.operation_id))
            OR (SELECT COUNT(*) FROM quick_scan_mcp_stage s JOIN quick_scan_mcp_result r USING(stage_id)
                JOIN quick_scan_budget_attempt b USING(budget_attempt_id) WHERE s.sequence_key=NEW.sequence_key
                AND b.status='settled' AND r.late=0 AND json_extract(r.receipt_json,'$.parse_status')='ok'
                AND json_extract(r.receipt_json,'$.outcome')='response_available')!=3; END""",
    """CREATE TRIGGER quick_scan_mcp_search_no_update BEFORE UPDATE ON quick_scan_mcp_search_binding
        BEGIN SELECT RAISE(ABORT,'MCP search bindings are immutable'); END""",
    """CREATE TRIGGER quick_scan_mcp_search_no_delete BEFORE DELETE ON quick_scan_mcp_search_binding
        BEGIN SELECT RAISE(ABORT,'MCP search bindings are immutable'); END""",
)

DDL_V21_ADDITIONS: tuple[str, ...] = (
    """CREATE TABLE quick_scan_quota_account (
      account_group TEXT PRIMARY KEY, config_json TEXT NOT NULL, credential_env TEXT NOT NULL UNIQUE,
      max_quota_micros INTEGER NOT NULL CHECK(max_quota_micros>0))""",
    """CREATE TABLE quick_scan_quota_route (
      policy_id TEXT NOT NULL REFERENCES quick_scan_budget_policy(policy_id),
      policy_version TEXT NOT NULL, route_id TEXT NOT NULL, quota_group TEXT NOT NULL,
      account_group TEXT NOT NULL REFERENCES quick_scan_quota_account(account_group),
      search_policy_sha256 TEXT NOT NULL CHECK(length(search_policy_sha256)=64),
      PRIMARY KEY(policy_id,policy_version,route_id,search_policy_sha256))""",
    """CREATE TABLE quick_scan_quota_reservation (
      budget_attempt_id TEXT PRIMARY KEY REFERENCES quick_scan_budget_attempt(budget_attempt_id),
      account_group TEXT NOT NULL REFERENCES quick_scan_quota_account(account_group),
      category TEXT NOT NULL CHECK(category IN ('search_tool','protocol_control')),
      reserved_quota_micros INTEGER NOT NULL CHECK(reserved_quota_micros>=0))""",
    """CREATE TABLE quick_scan_quota_proof (
      budget_attempt_id TEXT PRIMARY KEY REFERENCES quick_scan_quota_reservation(budget_attempt_id),
      receipt_sha256 TEXT NOT NULL CHECK(length(receipt_sha256)=64),
      actual_quota_micros INTEGER NOT NULL CHECK(actual_quota_micros>=0),
      recorded_at REAL NOT NULL)""",
)
DDL_V21_ADDITIONS += tuple(
    f"CREATE TRIGGER {table}_no_{action.lower()} BEFORE {action} ON {table} "
    "BEGIN SELECT RAISE(ABORT,'quota components are immutable'); END"
    for table in (
        "quick_scan_quota_account",
        "quick_scan_quota_route",
        "quick_scan_quota_reservation",
        "quick_scan_quota_proof",
    )
    for action in ("UPDATE", "DELETE")
)
DDL_V21_ADDITIONS += (
    """CREATE TRIGGER quick_scan_quota_reservation_insert_guard BEFORE INSERT ON quick_scan_quota_reservation
    BEGIN SELECT RAISE(ABORT,'invalid native quota reservation') WHERE NOT EXISTS (
      SELECT 1 FROM quick_scan_budget_attempt b JOIN quick_scan_quota_route r
      ON b.policy_id=r.policy_id AND b.policy_version=r.policy_version AND b.route_id=r.route_id
      WHERE b.budget_attempt_id=NEW.budget_attempt_id AND b.status='in_flight'
      AND b.work_attempt_id IS NULL AND b.model_requested='external_retrieval_v1'
      AND b.provider='zai_mcp_streamable' AND b.quota_group=r.quota_group
      AND r.account_group=NEW.account_group)
      OR (NEW.category='protocol_control' AND NEW.reserved_quota_micros!=0)
      OR (NEW.category='search_tool' AND NEW.reserved_quota_micros!=1200000); END""",
    """CREATE TRIGGER quick_scan_quota_proof_insert_guard BEFORE INSERT ON quick_scan_quota_proof
    BEGIN SELECT RAISE(ABORT,'invalid native quota proof') WHERE NOT EXISTS (
      SELECT 1 FROM quick_scan_quota_reservation q JOIN quick_scan_budget_attempt b USING(budget_attempt_id)
      WHERE q.budget_attempt_id=NEW.budget_attempt_id AND b.status='response_unpriced'
      AND b.actual_cost_micros IS NULL AND b.in_flight=0 AND b.http_status_code BETWEEN 200 AND 299
      AND NEW.actual_quota_micros=q.reserved_quota_micros AND (
        (q.category='protocol_control' AND EXISTS (
          SELECT 1 FROM quick_scan_mcp_stage s JOIN quick_scan_mcp_dispatch d USING(stage_id)
          JOIN quick_scan_mcp_result r USING(stage_id) WHERE s.budget_attempt_id=b.budget_attempt_id
          AND r.receipt_sha256=NEW.receipt_sha256 AND json_extract(r.receipt_json,'$.parse_status')='ok'))
        OR (q.category='search_tool' AND EXISTS (
          SELECT 1 FROM quick_scan_external_operation o JOIN quick_scan_external_dispatch d USING(operation_id)
          JOIN quick_scan_external_result r USING(operation_id) JOIN quick_scan_mcp_search_binding m USING(operation_id)
          WHERE o.budget_attempt_id=b.budget_attempt_id AND r.receipt_sha256=NEW.receipt_sha256
          AND json_extract(r.receipt_json,'$.parse_status') IN ('ok','empty'))))); END""",
)

DDL_V22_ADDITIONS = (
    """CREATE TABLE quick_scan_external_research_admission (
        policy_id TEXT NOT NULL,task_id TEXT NOT NULL,task_sha256 TEXT NOT NULL,
        registration_json TEXT NOT NULL,registration_sha256 TEXT NOT NULL,
        created_at REAL NOT NULL,PRIMARY KEY(policy_id,task_id),
        FOREIGN KEY(policy_id,task_id) REFERENCES quick_scan_research_task(policy_id,task_id))""",
    """CREATE TRIGGER quick_scan_external_research_admission_no_update BEFORE UPDATE ON quick_scan_external_research_admission
        BEGIN SELECT RAISE(ABORT,'external research admission is immutable'); END""",
    """CREATE TRIGGER quick_scan_external_research_admission_no_delete BEFORE DELETE ON quick_scan_external_research_admission
        BEGIN SELECT RAISE(ABORT,'external research admission is immutable'); END""",
)

DDL_V24_ADDITIONS = (
    (
        """CREATE TABLE quick_scan_owner_continuation_cell (
        policy_id TEXT NOT NULL REFERENCES quick_scan_budget_policy(policy_id),
        acceptance_ref TEXT NOT NULL, cell_key TEXT NOT NULL,
        confirmation_id TEXT NOT NULL REFERENCES quick_scan_refresh_admission(confirmation_id),
        owner_policy_sha256 TEXT NOT NULL,
        work_item_ids_json TEXT NOT NULL CHECK(json_valid(work_item_ids_json)),
        cell_json TEXT NOT NULL CHECK(json_valid(cell_json)),
        control_json TEXT NOT NULL CHECK(json_valid(control_json)),
        PRIMARY KEY(policy_id,acceptance_ref,cell_key), UNIQUE(policy_id,cell_key))""",
    )
    + tuple(
        f"CREATE TRIGGER quick_scan_owner_continuation_cell_no_{action} BEFORE {action.upper()} ON quick_scan_owner_continuation_cell "
        "BEGIN SELECT RAISE(ABORT,'owner continuation cells are immutable'); END"
        for action in ("update", "delete")
    )
)
