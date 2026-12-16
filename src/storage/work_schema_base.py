"""Canonical early SQL schema and version identifiers for the original work ledger."""

SCHEMA_VERSION = 31
READ_ONLY_SCHEMA_VERSIONS = frozenset({18, 22, 23, 24, 25, 27, 28, 29, 30, SCHEMA_VERSION})


DDL_V1 = (
    """CREATE TABLE work_item (
        work_item_id TEXT PRIMARY KEY,
        entity_id TEXT NOT NULL,
        question_id TEXT NOT NULL,
        generation INTEGER NOT NULL CHECK (generation >= 1),
        scope TEXT NOT NULL CHECK (scope IN ('entity','security','segment')),
        scope_id TEXT NOT NULL,
        identity_revision INTEGER NOT NULL CHECK (identity_revision >= 1),
        source_binding_version INTEGER NOT NULL CHECK (source_binding_version >= 1),
        identity_state TEXT NOT NULL CHECK (identity_state IN ('provisional','verified')),
        source_binding_ref TEXT NOT NULL,
        source_binding_refs_json TEXT NOT NULL,
        identity_snapshot_sha256 TEXT NOT NULL,
        question_fingerprint TEXT NOT NULL,
        routing_fingerprint TEXT NOT NULL,
        status TEXT NOT NULL CHECK (status IN
            ('pending','leased','uncertain','result_ready','delivered','failed','cancelled')),
        lease_epoch INTEGER NOT NULL DEFAULT 0 CHECK (lease_epoch >= 0),
        lease_token TEXT,
        lease_expires_at REAL,
        uncertain_attempt_id TEXT,
        created_at REAL NOT NULL,
        updated_at REAL NOT NULL,
        UNIQUE (entity_id,question_id,generation,scope,scope_id,
            identity_revision,source_binding_version,identity_state,source_binding_refs_json),
        CHECK ((status='leased' AND lease_token IS NOT NULL AND lease_expires_at IS NOT NULL)
            OR (status!='leased' AND lease_token IS NULL AND lease_expires_at IS NULL))
    )""",
    """CREATE TABLE work_run_ref (
        work_item_id TEXT NOT NULL REFERENCES work_item(work_item_id),
        run_id TEXT NOT NULL,
        scan_id TEXT NOT NULL,
        attached_at REAL NOT NULL,
        PRIMARY KEY (work_item_id,run_id,scan_id)
    )""",
    """CREATE TABLE attempt (
        attempt_id TEXT PRIMARY KEY,
        work_item_id TEXT NOT NULL REFERENCES work_item(work_item_id),
        lease_epoch INTEGER NOT NULL CHECK (lease_epoch >= 1),
        lease_token TEXT NOT NULL,
        ordinal INTEGER NOT NULL CHECK (ordinal >= 1),
        route_id TEXT NOT NULL,
        provider TEXT NOT NULL,
        model_requested TEXT NOT NULL,
        request_cache_key TEXT NOT NULL,
        prompt_sha256 TEXT NOT NULL,
        phase TEXT NOT NULL CHECK (phase IN
            ('prepared','abandoned_unsent','send_intent','confirmed_failure',
             'response_available','uncertain')),
        prepared_at REAL NOT NULL,
        send_intent_at REAL,
        completed_at REAL,
        http_status_code INTEGER,
        request_id TEXT,
        receipt_sha256 TEXT,
        failure_category TEXT,
        provider_error_code TEXT,
        late_receipt_sha256 TEXT,
        UNIQUE (work_item_id,ordinal)
    )""",
    """CREATE TABLE work_event (
        event_id INTEGER PRIMARY KEY AUTOINCREMENT,
        work_item_id TEXT NOT NULL REFERENCES work_item(work_item_id),
        attempt_id TEXT REFERENCES attempt(attempt_id),
        event_type TEXT NOT NULL,
        from_status TEXT,
        to_status TEXT,
        lease_epoch INTEGER NOT NULL,
        occurred_at REAL NOT NULL
    )""",
    "CREATE INDEX work_item_status_expiry_idx ON work_item(status,lease_expires_at)",
    "CREATE INDEX attempt_work_phase_idx ON attempt(work_item_id,phase)",
    "CREATE INDEX attempt_request_cache_key_idx ON attempt(request_cache_key)",
)

DDL_V2_ADDITIONS = (
    """CREATE TABLE answer_checkpoint (
        checkpoint_id TEXT PRIMARY KEY,
        work_item_id TEXT NOT NULL UNIQUE REFERENCES work_item(work_item_id),
        attempt_id TEXT NOT NULL UNIQUE REFERENCES attempt(attempt_id),
        checkpoint_schema_version INTEGER NOT NULL CHECK (checkpoint_schema_version = 1),
        payload_json TEXT NOT NULL,
        payload_sha256 TEXT NOT NULL CHECK (length(payload_sha256) = 64),
        checkpointed_at REAL NOT NULL
    )""",
    """CREATE TRIGGER answer_checkpoint_no_update
        BEFORE UPDATE ON answer_checkpoint
        BEGIN SELECT RAISE(ABORT,'answer checkpoints are immutable'); END""",
    """CREATE TRIGGER answer_checkpoint_no_delete
        BEFORE DELETE ON answer_checkpoint
        BEGIN SELECT RAISE(ABORT,'answer checkpoints are immutable'); END""",
)

DDL_V3_ADDITIONS = (
    """CREATE TABLE quick_scan_budget_policy (
        policy_id TEXT PRIMARY KEY,
        policy_version TEXT NOT NULL,
        currency TEXT NOT NULL CHECK (length(currency) = 3),
        pricing_basis TEXT NOT NULL CHECK (pricing_basis IN ('verified_rate_card','user_cap')),
        pricing_ref TEXT,
        max_cost_micros INTEGER NOT NULL CHECK (max_cost_micros > 0),
        max_requests INTEGER NOT NULL CHECK (max_requests > 0),
        max_cost_per_attempt_micros INTEGER NOT NULL
            CHECK (max_cost_per_attempt_micros > 0),
        max_in_flight_total INTEGER NOT NULL CHECK (max_in_flight_total BETWEEN 1 AND 32),
        quota_group_limits_json TEXT NOT NULL,
        route_limits_json TEXT NOT NULL,
        policy_snapshot_sha256 TEXT NOT NULL CHECK (length(policy_snapshot_sha256) = 64),
        updated_at REAL NOT NULL
    )""",
    """CREATE TABLE quick_scan_budget_attempt (
        budget_attempt_id TEXT PRIMARY KEY,
        work_attempt_id TEXT UNIQUE REFERENCES attempt(attempt_id),
        policy_id TEXT NOT NULL REFERENCES quick_scan_budget_policy(policy_id),
        policy_version TEXT NOT NULL,
        route_id TEXT NOT NULL,
        provider TEXT NOT NULL,
        model_requested TEXT NOT NULL,
        quota_group TEXT NOT NULL,
        currency TEXT NOT NULL CHECK (length(currency) = 3),
        pricing_basis TEXT NOT NULL CHECK (pricing_basis IN ('verified_rate_card','user_cap')),
        pricing_ref TEXT,
        reserved_cost_micros INTEGER NOT NULL CHECK (reserved_cost_micros > 0),
        actual_cost_micros INTEGER CHECK (actual_cost_micros >= 0),
        request_counted INTEGER NOT NULL CHECK (request_counted IN (0,1)),
        in_flight INTEGER NOT NULL CHECK (in_flight IN (0,1)),
        cost_source_ref TEXT,
        status TEXT NOT NULL CHECK (status IN
            ('in_flight','response_unpriced','failure_unpriced','outcome_uncertain','settled')),
        http_status_code INTEGER CHECK (http_status_code BETWEEN 100 AND 599),
        created_at REAL NOT NULL,
        send_intent_at REAL NOT NULL,
        completed_at REAL,
        reconciled_at REAL,
        CHECK ((status='settled' AND actual_cost_micros IS NOT NULL
                AND in_flight=0 AND reconciled_at IS NOT NULL)
            OR (status!='settled' AND actual_cost_micros IS NULL
                AND reconciled_at IS NULL))
    )""",
    "CREATE INDEX quick_scan_budget_attempt_policy_idx "
    "ON quick_scan_budget_attempt(policy_id,status,actual_cost_micros)",
    "CREATE INDEX quick_scan_budget_attempt_slots_idx "
    "ON quick_scan_budget_attempt(policy_id,in_flight,quota_group,route_id)",
)

DDL_V4_ADDITIONS = (
    """CREATE TABLE quick_scan_budget_terminal (
        budget_attempt_id TEXT PRIMARY KEY
            REFERENCES quick_scan_budget_attempt(budget_attempt_id),
        terminal_outcome TEXT NOT NULL CHECK (terminal_outcome IN
            ('completed','confirmed_failure','confirmed_not_sent','unknown','legacy_unverified')),
        settled_at REAL NOT NULL
    )""",
    """CREATE TRIGGER quick_scan_budget_terminal_no_update
        BEFORE UPDATE ON quick_scan_budget_terminal
        BEGIN SELECT RAISE(ABORT,'budget terminal outcomes are immutable'); END""",
    """CREATE TRIGGER quick_scan_budget_terminal_no_delete
        BEFORE DELETE ON quick_scan_budget_terminal
        BEGIN SELECT RAISE(ABORT,'budget terminal outcomes are immutable'); END""",
)

DDL_V5_ADDITIONS = (
    """CREATE TABLE quick_scan_result_delivery (
        delivery_id TEXT PRIMARY KEY,
        work_item_id TEXT NOT NULL UNIQUE REFERENCES work_item(work_item_id),
        state TEXT NOT NULL CHECK (state IN
            ('blocked','ready','send_uncertain','delivered','rejected','conflict')),
        block_code TEXT,
        package_json TEXT,
        package_sha256 TEXT,
        package_bytes_sha256 TEXT,
        package_id TEXT,
        item_id TEXT,
        observation_id TEXT,
        payload_sha256 TEXT,
        delivery_key TEXT,
        ack_json TEXT,
        ack_sha256 TEXT,
        consumer_store_id TEXT,
        created_at REAL NOT NULL,
        updated_at REAL NOT NULL,
        CHECK (
            (state='blocked' AND block_code IS NOT NULL AND package_json IS NULL
                AND package_sha256 IS NULL AND package_bytes_sha256 IS NULL
                AND package_id IS NULL AND item_id IS NULL
                AND observation_id IS NULL AND payload_sha256 IS NULL AND delivery_key IS NULL
                AND ack_json IS NULL AND ack_sha256 IS NULL AND consumer_store_id IS NULL)
            OR
            (state!='blocked' AND block_code IS NULL AND package_json IS NOT NULL
                AND package_sha256 IS NOT NULL AND length(package_bytes_sha256)=64
                AND package_id IS NOT NULL AND item_id IS NOT NULL
                AND observation_id IS NOT NULL AND payload_sha256 IS NOT NULL
                AND length(delivery_key)=64
                AND ((state IN ('ready','send_uncertain') AND ack_json IS NULL
                        AND ack_sha256 IS NULL AND consumer_store_id IS NULL)
                    OR (state IN ('delivered','rejected','conflict') AND ack_json IS NOT NULL
                        AND length(ack_sha256)=64 AND consumer_store_id IS NOT NULL)))
        )
    )""",
    "CREATE INDEX quick_scan_delivery_state_idx "
    "ON quick_scan_result_delivery(state,updated_at,delivery_id)",
    """CREATE TABLE quick_scan_result_delivery_event (
        event_id INTEGER PRIMARY KEY AUTOINCREMENT,
        delivery_id TEXT NOT NULL REFERENCES quick_scan_result_delivery(delivery_id),
        event_type TEXT NOT NULL CHECK (event_type IN
            ('blocked','package_prepared','send_intent','confirmed_not_sent',
             'accepted','already_present','rejected','conflict')),
        from_state TEXT,
        to_state TEXT NOT NULL CHECK (to_state IN
            ('blocked','ready','send_uncertain','delivered','rejected','conflict')),
        reason_code TEXT,
        ack_sha256 TEXT,
        occurred_at REAL NOT NULL
    )""",
    """CREATE TRIGGER quick_scan_delivery_package_immutable
        BEFORE UPDATE ON quick_scan_result_delivery
        WHEN OLD.package_json IS NOT NULL AND (
            NEW.package_json IS NOT OLD.package_json
            OR NEW.package_sha256 IS NOT OLD.package_sha256
            OR NEW.package_bytes_sha256 IS NOT OLD.package_bytes_sha256
            OR NEW.package_id IS NOT OLD.package_id
            OR NEW.item_id IS NOT OLD.item_id
            OR NEW.observation_id IS NOT OLD.observation_id
            OR NEW.payload_sha256 IS NOT OLD.payload_sha256
            OR NEW.delivery_key IS NOT OLD.delivery_key)
        BEGIN SELECT RAISE(ABORT,'quick-scan delivery package is immutable'); END""",
    """CREATE TRIGGER quick_scan_delivery_state_transition
        BEFORE UPDATE OF state ON quick_scan_result_delivery
        WHEN NOT (
                (OLD.state='blocked' AND NEW.state IN ('blocked','ready'))
                OR (OLD.state='ready' AND NEW.state IN
                    ('send_uncertain','delivered','rejected','conflict'))
                OR (OLD.state='send_uncertain' AND NEW.state IN
                    ('ready','delivered','rejected','conflict')))
            OR (NEW.state IN ('delivered','rejected','conflict') AND NOT COALESCE(
                CASE WHEN json_valid(NEW.ack_json) THEN
                    json_extract(NEW.ack_json,'$.schema_version')='1.0.0'
                    AND json_extract(NEW.ack_json,'$.package_id')=NEW.package_id
                    AND json_extract(NEW.ack_json,'$.item_id')=NEW.item_id
                    AND json_extract(NEW.ack_json,'$.observation_id')=NEW.observation_id
                    AND json_extract(NEW.ack_json,'$.payload_sha256')=NEW.payload_sha256
                    AND json_extract(NEW.ack_json,'$.consumer.component')='StockWiki'
                    AND json_extract(NEW.ack_json,'$.consumer.namespace')='quick_scan'
                    AND json_extract(NEW.ack_json,'$.consumer.store_id')=NEW.consumer_store_id
                    AND (
                        (NEW.state='delivered'
                            AND json_extract(NEW.ack_json,'$.status')
                                IN ('accepted','already_present')
                            AND json_type(NEW.ack_json,'$.error_code')='null')
                        OR (NEW.state='conflict'
                            AND json_extract(NEW.ack_json,'$.status')='conflict'
                            AND json_extract(NEW.ack_json,'$.error_code')
                                ='immutable_key_hash_conflict')
                        OR (NEW.state='rejected'
                            AND json_extract(NEW.ack_json,'$.status')='rejected'
                            AND json_extract(NEW.ack_json,'$.error_code') IN
                                ('unsupported_schema','missing_entity','unknown_question',
                                 'invalid_payload','lineage_violation'))
                    )
                ELSE 0 END,0))
        BEGIN SELECT RAISE(ABORT,'invalid quick-scan delivery state transition'); END""",
    """CREATE TRIGGER quick_scan_delivery_no_delete
        BEFORE DELETE ON quick_scan_result_delivery
        BEGIN SELECT RAISE(ABORT,'quick-scan delivery ledger is immutable'); END""",
    """CREATE TRIGGER quick_scan_delivery_event_no_update
        BEFORE UPDATE ON quick_scan_result_delivery_event
        BEGIN SELECT RAISE(ABORT,'quick-scan delivery events are immutable'); END""",
    """CREATE TRIGGER quick_scan_delivery_event_no_delete
        BEFORE DELETE ON quick_scan_result_delivery_event
        BEGIN SELECT RAISE(ABORT,'quick-scan delivery events are immutable'); END""",
    """CREATE TRIGGER quick_scan_delivery_ack_immutable
        BEFORE UPDATE OF ack_json,ack_sha256,consumer_store_id ON quick_scan_result_delivery
        WHEN OLD.ack_json IS NOT NULL AND (
            NEW.ack_json IS NOT OLD.ack_json
            OR NEW.ack_sha256 IS NOT OLD.ack_sha256
            OR NEW.consumer_store_id IS NOT OLD.consumer_store_id)
        BEGIN SELECT RAISE(ABORT,'quick-scan delivery ACK is immutable'); END""",
)

DDL_V6_ADDITIONS = (
    # The v5 guard allowed NO package change. v6 keeps the same abort for
    # every rewrite except a deliberate supersede whose new package is already
    # recorded as the head of the append-only revision chain.
    "DROP TRIGGER IF EXISTS quick_scan_delivery_package_immutable",
    """CREATE TRIGGER quick_scan_delivery_package_immutable
        BEFORE UPDATE ON quick_scan_result_delivery
        WHEN OLD.package_json IS NOT NULL AND (
            NEW.package_json IS NOT OLD.package_json
            OR NEW.package_sha256 IS NOT OLD.package_sha256
            OR NEW.package_bytes_sha256 IS NOT OLD.package_bytes_sha256
            OR NEW.package_id IS NOT OLD.package_id
            OR NEW.item_id IS NOT OLD.item_id
            OR NEW.observation_id IS NOT OLD.observation_id
            OR NEW.payload_sha256 IS NOT OLD.payload_sha256
            OR NEW.delivery_key IS NOT OLD.delivery_key)
        BEGIN
            SELECT RAISE(ABORT,'quick-scan delivery package is immutable')
            WHERE NOT EXISTS (
                SELECT 1 FROM quick_scan_delivery_revision r
                WHERE r.work_item_id = OLD.work_item_id
                  AND r.revision = (
                      SELECT MAX(revision) FROM quick_scan_delivery_revision
                      WHERE work_item_id = OLD.work_item_id)
                  AND r.package_sha256 IS NOT OLD.package_sha256
                  AND r.package_json = NEW.package_json
                  AND r.package_sha256 = NEW.package_sha256
                  AND r.package_bytes_sha256 = NEW.package_bytes_sha256
                  AND r.package_id = NEW.package_id
                  AND r.item_id = NEW.item_id
                  AND r.observation_id = NEW.observation_id
                  AND r.payload_sha256 = NEW.payload_sha256
                  AND r.delivery_key = NEW.delivery_key
            );
        END""",
    """CREATE TABLE quick_scan_observation_context (
        context_sha256 TEXT PRIMARY KEY CHECK (length(context_sha256) = 64),
        context_json TEXT NOT NULL,
        created_at REAL NOT NULL
    )""",
    """CREATE TABLE quick_scan_work_context (
        work_item_id TEXT PRIMARY KEY REFERENCES work_item(work_item_id),
        context_sha256 TEXT NOT NULL
            REFERENCES quick_scan_observation_context(context_sha256),
        created_at REAL NOT NULL
    )""",
    """CREATE TABLE quick_scan_standard_answer (
        work_item_id TEXT PRIMARY KEY REFERENCES work_item(work_item_id),
        answer_sha256 TEXT NOT NULL CHECK (length(answer_sha256) = 64),
        answer_json TEXT NOT NULL,
        created_at REAL NOT NULL
    )""",
    """CREATE TABLE quick_scan_delivery_revision (
        revision_id TEXT PRIMARY KEY,
        work_item_id TEXT NOT NULL REFERENCES work_item(work_item_id),
        revision INTEGER NOT NULL CHECK (revision >= 1),
        package_json TEXT NOT NULL,
        package_sha256 TEXT NOT NULL CHECK (length(package_sha256) = 64),
        package_bytes_sha256 TEXT NOT NULL CHECK (length(package_bytes_sha256) = 64),
        package_id TEXT NOT NULL,
        item_id TEXT NOT NULL,
        observation_id TEXT NOT NULL,
        payload_sha256 TEXT NOT NULL,
        delivery_key TEXT NOT NULL,
        supersedes_revision INTEGER,
        supersedes_package_id TEXT,
        created_at REAL NOT NULL,
        UNIQUE (work_item_id, revision),
        UNIQUE (work_item_id, package_id),
        CHECK ((supersedes_revision IS NULL AND supersedes_package_id IS NULL)
            OR (supersedes_revision >= 1 AND supersedes_package_id IS NOT NULL))
    )""",
    "CREATE INDEX quick_scan_delivery_revision_head_idx "
    "ON quick_scan_delivery_revision(work_item_id,revision)",
    """CREATE TRIGGER quick_scan_observation_context_no_update
        BEFORE UPDATE ON quick_scan_observation_context
        BEGIN SELECT RAISE(ABORT,'observation contexts are immutable'); END""",
    """CREATE TRIGGER quick_scan_observation_context_no_delete
        BEFORE DELETE ON quick_scan_observation_context
        BEGIN SELECT RAISE(ABORT,'observation contexts are immutable'); END""",
    """CREATE TRIGGER quick_scan_work_context_no_update
        BEFORE UPDATE ON quick_scan_work_context
        BEGIN SELECT RAISE(ABORT,'work observation context binding is immutable'); END""",
    """CREATE TRIGGER quick_scan_work_context_no_delete
        BEFORE DELETE ON quick_scan_work_context
        BEGIN SELECT RAISE(ABORT,'work observation context binding is immutable'); END""",
    """CREATE TRIGGER quick_scan_standard_answer_no_update
        BEFORE UPDATE ON quick_scan_standard_answer
        BEGIN SELECT RAISE(ABORT,'standard answers are immutable'); END""",
    """CREATE TRIGGER quick_scan_standard_answer_no_delete
        BEFORE DELETE ON quick_scan_standard_answer
        BEGIN SELECT RAISE(ABORT,'standard answers are immutable'); END""",
    """CREATE TRIGGER quick_scan_delivery_revision_no_update
        BEFORE UPDATE ON quick_scan_delivery_revision
        BEGIN SELECT RAISE(ABORT,'delivery revisions are immutable'); END""",
    """CREATE TRIGGER quick_scan_delivery_revision_no_delete
        BEFORE DELETE ON quick_scan_delivery_revision
        BEGIN SELECT RAISE(ABORT,'delivery revisions are immutable'); END""",
)

DDL_V7_ADDITIONS = (
    # Expected targets are independent of the historical ACK.consumer_store_id.
    # Each immutable revision needs its own explicit, trusted pre-send binding.
    """CREATE TABLE quick_scan_delivery_consumer_binding (
        delivery_id TEXT NOT NULL REFERENCES quick_scan_result_delivery(delivery_id),
        work_item_id TEXT NOT NULL REFERENCES work_item(work_item_id),
        revision_id TEXT NOT NULL UNIQUE REFERENCES quick_scan_delivery_revision(revision_id),
        revision INTEGER NOT NULL CHECK (revision >= 1),
        package_id TEXT NOT NULL,
        component TEXT NOT NULL CHECK (component='StockWiki'),
        namespace TEXT NOT NULL CHECK (namespace='quick_scan'),
        store_id TEXT NOT NULL CHECK (length(store_id) BETWEEN 1 AND 160),
        source_ref TEXT NOT NULL CHECK (length(source_ref) BETWEEN 1 AND 1000),
        binding_json TEXT NOT NULL CHECK (json_valid(binding_json)),
        binding_sha256 TEXT NOT NULL CHECK (length(binding_sha256)=64),
        bound_at REAL NOT NULL,
        PRIMARY KEY (delivery_id,revision)
    )""",
    """CREATE TRIGGER quick_scan_consumer_binding_insert_guard
        BEFORE INSERT ON quick_scan_delivery_consumer_binding
        BEGIN
            SELECT RAISE(ABORT,'invalid quick-scan consumer binding')
            WHERE NOT EXISTS (
                SELECT 1 FROM quick_scan_result_delivery d
                JOIN quick_scan_delivery_revision r USING (work_item_id)
                WHERE d.delivery_id=NEW.delivery_id
                  AND d.work_item_id=NEW.work_item_id AND d.state='ready'
                  AND r.revision_id=NEW.revision_id AND r.revision=NEW.revision
                  AND r.revision=(SELECT MAX(revision) FROM quick_scan_delivery_revision
                      WHERE work_item_id=d.work_item_id)
                  AND r.package_id=d.package_id AND r.package_id=NEW.package_id
                  AND json_extract(NEW.binding_json,'$.schema')='quick-scan-delivery-consumer-binding'
                  AND json_extract(NEW.binding_json,'$.schema_version')=1
                  AND (SELECT COUNT(*) FROM json_each(NEW.binding_json))=16
                  AND (SELECT COUNT(*) FROM json_each(NEW.binding_json,'$.consumer'))=3
                  AND json_extract(NEW.binding_json,'$.delivery_id')=NEW.delivery_id
                  AND json_extract(NEW.binding_json,'$.work_item_id')=NEW.work_item_id
                  AND json_extract(NEW.binding_json,'$.revision_id')=NEW.revision_id
                  AND json_extract(NEW.binding_json,'$.revision')=NEW.revision
                  AND json_extract(NEW.binding_json,'$.package_id')=r.package_id
                  AND json_extract(NEW.binding_json,'$.package_sha256')=r.package_sha256
                  AND json_extract(NEW.binding_json,'$.package_bytes_sha256')=r.package_bytes_sha256
                  AND json_extract(NEW.binding_json,'$.item_id')=r.item_id
                  AND json_extract(NEW.binding_json,'$.observation_id')=r.observation_id
                  AND json_extract(NEW.binding_json,'$.payload_sha256')=r.payload_sha256
                  AND json_extract(NEW.binding_json,'$.delivery_key')=r.delivery_key
                  AND json_extract(NEW.binding_json,'$.consumer.component')=NEW.component
                  AND json_extract(NEW.binding_json,'$.consumer.namespace')=NEW.namespace
                  AND json_extract(NEW.binding_json,'$.consumer.store_id')=NEW.store_id
                  AND json_extract(NEW.binding_json,'$.source_ref')=NEW.source_ref
                  AND json_extract(NEW.binding_json,'$.bound_at')=NEW.bound_at
                  AND NOT EXISTS (
                      SELECT 1 FROM quick_scan_result_delivery_event e
                      WHERE e.delivery_id=d.delivery_id AND e.event_type='send_intent'
                        AND e.event_id>COALESCE((
                            SELECT MAX(event_id) FROM quick_scan_result_delivery_event
                            WHERE delivery_id=d.delivery_id AND event_type='package_prepared'),0))
            );
        END""",
    """CREATE TRIGGER quick_scan_consumer_binding_no_update
        BEFORE UPDATE ON quick_scan_delivery_consumer_binding
        BEGIN SELECT RAISE(ABORT,'quick-scan consumer bindings are immutable'); END""",
    """CREATE TRIGGER quick_scan_consumer_binding_no_delete
        BEFORE DELETE ON quick_scan_delivery_consumer_binding
        BEGIN SELECT RAISE(ABORT,'quick-scan consumer bindings are immutable'); END""",
    """CREATE TRIGGER quick_scan_delivery_consumer_guard
        BEFORE UPDATE OF state,ack_json,consumer_store_id ON quick_scan_result_delivery
        WHEN OLD.state NOT IN ('delivered','rejected','conflict')
          AND NEW.state IN ('send_uncertain','delivered','rejected','conflict')
        BEGIN
            SELECT RAISE(ABORT,'invalid quick-scan consumer binding: missing or mismatched')
            WHERE NOT EXISTS (
                SELECT 1 FROM quick_scan_delivery_consumer_binding b
                JOIN quick_scan_delivery_revision r ON r.revision_id=b.revision_id
                WHERE b.delivery_id=NEW.delivery_id AND b.work_item_id=NEW.work_item_id
                  AND b.revision=r.revision AND b.package_id=NEW.package_id
                  AND r.package_id=NEW.package_id AND r.package_sha256=NEW.package_sha256
                  AND r.package_bytes_sha256=NEW.package_bytes_sha256
                  AND r.revision=(SELECT MAX(revision) FROM quick_scan_delivery_revision
                      WHERE work_item_id=NEW.work_item_id)
                  AND (NEW.state='send_uncertain' OR (
                      json_extract(NEW.ack_json,'$.consumer.component')=b.component
                      AND json_extract(NEW.ack_json,'$.consumer.namespace')=b.namespace
                      AND json_extract(NEW.ack_json,'$.consumer.store_id')=b.store_id
                      AND NEW.consumer_store_id=b.store_id))
            );
        END""",
)

DDL_V8_ADDITIONS = (
    """CREATE TABLE quick_scan_attempt_resolution (
        attempt_id TEXT PRIMARY KEY,
        work_attempt_id TEXT UNIQUE REFERENCES attempt(attempt_id),
        budget_attempt_id TEXT UNIQUE REFERENCES quick_scan_budget_attempt(budget_attempt_id),
        model_requested TEXT NOT NULL,
        policy_json TEXT NOT NULL,
        policy_sha256 TEXT NOT NULL CHECK(length(policy_sha256)=64),
        prepared_at REAL NOT NULL,
        CHECK ((work_attempt_id IS NOT NULL AND budget_attempt_id IS NULL)
            OR (work_attempt_id IS NULL AND budget_attempt_id IS NOT NULL))
    )""",
    """CREATE TRIGGER quick_scan_resolution_insert_guard
        BEFORE INSERT ON quick_scan_attempt_resolution
        BEGIN
            SELECT RAISE(ABORT,'invalid frozen model resolution') WHERE NOT (
                (NEW.work_attempt_id=NEW.attempt_id AND EXISTS (
                    SELECT 1 FROM attempt WHERE attempt_id=NEW.work_attempt_id
                    AND model_requested=NEW.model_requested AND phase='prepared'))
                OR (NEW.budget_attempt_id=NEW.attempt_id AND EXISTS (
                    SELECT 1 FROM quick_scan_budget_attempt WHERE budget_attempt_id=NEW.budget_attempt_id
                    AND model_requested=NEW.model_requested AND work_attempt_id IS NULL
                    AND status='in_flight')));
        END""",
    """CREATE TRIGGER quick_scan_resolution_no_update BEFORE UPDATE ON quick_scan_attempt_resolution
        BEGIN SELECT RAISE(ABORT,'model resolutions are immutable'); END""",
    """CREATE TRIGGER quick_scan_resolution_no_delete BEFORE DELETE ON quick_scan_attempt_resolution
        BEGIN SELECT RAISE(ABORT,'model resolutions are immutable'); END""",
    """CREATE TABLE quick_scan_attempt_response (
        attempt_id TEXT PRIMARY KEY REFERENCES quick_scan_attempt_resolution(attempt_id),
        receipt_json TEXT NOT NULL,
        receipt_sha256 TEXT NOT NULL CHECK(length(receipt_sha256)=64),
        response_sha256 TEXT NOT NULL CHECK(length(response_sha256)=64),
        provider TEXT NOT NULL,
        protocol TEXT NOT NULL,
        model_requested TEXT NOT NULL,
        model_resolved TEXT,
        response_id TEXT,
        provider_attempt_id TEXT NOT NULL,
        recorded_at REAL NOT NULL
    )""",
    """CREATE TRIGGER quick_scan_response_insert_guard BEFORE INSERT ON quick_scan_attempt_response
        BEGIN SELECT RAISE(ABORT,'invalid durable model response') WHERE NOT EXISTS (
            SELECT 1 FROM quick_scan_attempt_resolution r
            WHERE r.attempt_id=NEW.attempt_id AND r.model_requested=NEW.model_requested
            AND ((r.work_attempt_id IS NOT NULL AND EXISTS (
                SELECT 1 FROM attempt a WHERE a.attempt_id=r.work_attempt_id
                AND (a.phase='send_intent' OR (a.phase='uncertain' AND a.late_receipt_sha256=NEW.receipt_sha256))))
                OR (r.budget_attempt_id IS NOT NULL AND EXISTS (
                SELECT 1 FROM quick_scan_budget_attempt b WHERE b.budget_attempt_id=r.budget_attempt_id
                AND b.status='in_flight')))); END""",
    """CREATE TRIGGER quick_scan_response_no_update BEFORE UPDATE ON quick_scan_attempt_response
        BEGIN SELECT RAISE(ABORT,'model responses are immutable'); END""",
    """CREATE TRIGGER quick_scan_response_no_delete BEFORE DELETE ON quick_scan_attempt_response
        BEGIN SELECT RAISE(ABORT,'model responses are immutable'); END""",
)
