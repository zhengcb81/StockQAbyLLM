"""Q06 stage-one durable work semantics; every database lives under tmp_path."""

import copy
import hashlib
import json
import os
import sqlite3
import subprocess
import sys
import time
from contextlib import closing, contextmanager
from pathlib import Path

import pytest

from src.interfaces.model_resolution import (
    model_resolution_sha256,
    normalize_model_resolution,
)
from src.storage.delivery_outbox_repo import append_delivery_event
from src.utils.quick_scan_result_outbox import canonical_bytes, canonical_sha256
from src.utils.quick_scan_work_store import (
    SCHEMA_VERSION,
    LeaseFencedError,
    QuickScanWorkStore,
    WorkConflictError,
    quick_scan_receipt_sha256,
)

REPO_ROOT = Path(__file__).resolve().parents[2]


def _store(tmp_path, clock):
    return QuickScanWorkStore(tmp_path / "quick_scan_work.sqlite", clock=lambda: clock[0])


@contextmanager
def _deny_migration_action(monkeypatch, action, object_name):
    """Make the original workspace's real SQLite writer reject one migration action."""
    original_connect = QuickScanWorkStore._connect
    denied = []

    def connect(store):
        connection = original_connect(store)

        def authorizer(op, first, second, database, source):
            if op == action and first == object_name:
                denied.append(first)
                return sqlite3.SQLITE_DENY
            return sqlite3.SQLITE_OK

        connection.set_authorizer(authorizer)
        return connection

    with monkeypatch.context() as patch:
        patch.setattr(QuickScanWorkStore, "_connect", connect)
        yield
    assert denied == [object_name]


def _install_v1_fixture(tmp_path):
    path = tmp_path / "quick_scan_work_v1.sqlite"
    fixture = Path(__file__).resolve().parents[1] / "fixtures" / "quick_scan_work_store_v1.sql"
    with closing(sqlite3.connect(path)) as connection, connection:
        connection.executescript(fixture.read_text(encoding="utf-8"))
    return path


def _spec(**overrides):
    values = {
        "entity_id": "ENT_BYD",
        "question_id": "IQS_05",
        "generation": 1,
        "scope": "entity",
        "scope_id": "ENT_BYD",
        "identity_revision": 2,
        "source_binding_version": 3,
        "identity_state": "verified",
        "source_binding_ref": "BND_CN_002594",
        "source_binding_refs": ("BND_CN_002594",),
        "identity_snapshot_sha256": "a" * 64,
        "question_fingerprint": "b" * 64,
        "routing_fingerprint": "c" * 64,
    }
    values.update(overrides)
    return values


def _created(store, *, run_id="RUN_1", scan_id="SCAN_1", **changes):
    return store.create_or_attach(**_spec(**changes), run_id=run_id, scan_id=scan_id)


def _prepared(
    store,
    item_id,
    lease,
    *,
    provider="mimo",
    model="mimo-v2.6-flash",
    route_id="route-1",
    request_cache_key=None,
    prompt_sha256="e" * 64,
    allow_format_repair=False,
    model_resolution=None,
):
    if request_cache_key is None:
        request_cache_key = (
            "REQ_" + hashlib.sha256(f"{item_id}:{model}".encode("utf-8")).hexdigest()
        )
    return store.prepare_attempt(
        item_id,
        lease,
        route_id=route_id,
        provider=provider,
        model_requested=model,
        request_cache_key=request_cache_key,
        prompt_sha256=prompt_sha256,
        allow_format_repair=allow_format_repair,
        model_resolution=model_resolution,
    )


def test_native_work_owner_owns_creation_recovery_and_lease_fencing(tmp_path):
    from functools import partial

    from src.storage.sqlite_engine import WriteSQLiteEngine
    from src.storage.work_item_repo import (
        WorkItemRepository,
        assert_work_lease,
        claim_pending,
    )
    from src.utils.quick_scan_owner_refresh_journal import (
        api_owner_refresh_journal_bind,
    )

    clock = [1_800_000_000.0]
    store = _store(tmp_path, clock)
    engine = WriteSQLiteEngine(store.path, create=False)
    owner = WorkItemRepository(
        partial(engine.transaction, engine.connect),
        lambda: clock[0],
        api_owner_refresh_journal_bind,
    )
    created = owner.create_or_attach(**_spec(), run_id="RUN_1", scan_id="SCAN_1")
    attached = owner.create_or_attach(**_spec(), run_id="RUN_2", scan_id="SCAN_2")
    work_id = created["work_item_id"]
    assert attached["work_item_id"] == work_id
    assert len(store.list_run_refs(work_id)) == 2

    with closing(engine.connect()) as raw:
        with pytest.raises(RuntimeError, match="requires the owner transaction"):
            claim_pending(raw, work_id, 2, clock[0])
    assert store.get_item(work_id)["status"] == "pending"

    first_lease = owner.claim(work_id, lease_seconds=2)
    assert first_lease is not None
    assert owner.claim(work_id, lease_seconds=2) is None
    with pytest.raises(WorkConflictError, match="only pending work"):
        owner.cancel_pending(work_id)
    clock[0] += 2
    assert owner.recover_expired(work_id) == "pending"
    next_lease = owner.claim(work_id, lease_seconds=2)
    assert next_lease is not None
    assert next_lease.lease_epoch == first_lease.lease_epoch + 1
    with pytest.raises(LeaseFencedError):
        assert_work_lease(store.get_item(work_id), first_lease, clock[0])
    assert_work_lease(store.get_item(work_id), next_lease, clock[0])

    prepared = _prepared(store, work_id, next_lease)
    store.mark_send_intent(work_id, next_lease, prepared["attempt_id"])
    clock[0] += 2
    assert owner.recover_expired(work_id) == "uncertain"
    assert owner.claim(work_id, lease_seconds=2) is None
    assert store.get_item(work_id)["uncertain_attempt_id"] == prepared["attempt_id"]
    assert store.list_attempts(work_id)[0]["phase"] == "send_intent"

    other = owner.create_or_attach(**_spec(generation=2), run_id="RUN_1", scan_id="SCAN_1")
    other_id = other["work_item_id"]
    assert owner.cancel_pending(other_id) == "cancelled"
    assert owner.cancel_pending(other_id) == "cancelled"
    assert owner.claim(other_id, lease_seconds=2) is None
    assert [event["event_type"] for event in store.list_events(other_id)] == [
        "created",
        "attached_run",
        "cancelled",
    ]


def test_native_work_owner_rolls_back_failed_refresh_binding_with_item_and_events(tmp_path):
    from functools import partial

    from src.storage.sqlite_engine import WriteSQLiteEngine
    from src.storage.work_item_repo import WorkItemRepository

    clock = [1_800_000_000.0]
    store = _store(tmp_path, clock)
    engine = WriteSQLiteEngine(store.path, create=False)
    transaction = partial(engine.transaction, engine.connect)
    seen_work_items = []

    def reject_binding(connection, item, binding, *, new_item, now):
        assert connection.in_transaction
        assert new_item
        assert now == clock[0]
        assert binding == {"approval": "test"}
        seen_work_items.append(item["work_item_id"])
        raise WorkConflictError("invalid original refresh binding")

    owner = WorkItemRepository(transaction, lambda: clock[0], reject_binding)
    with pytest.raises(WorkConflictError, match="invalid original refresh binding"):
        owner.create_or_attach(
            **_spec(),
            run_id="RUN_1",
            scan_id="SCAN_1",
            owner_refresh_binding={"approval": "test"},
        )
    rolled_back = seen_work_items[0]
    with pytest.raises(KeyError, match="unknown work item"):
        store.get_item(rolled_back)
    attached = owner.create_or_attach(**_spec(), run_id="RUN_1", scan_id="SCAN_1")
    assert attached["work_item_id"] != rolled_back
    assert [event["event_type"] for event in store.list_events(attached["work_item_id"])] == [
        "created",
        "attached_run",
    ]


def test_same_logical_item_attaches_two_runs_without_model_in_primary_key(tmp_path):
    clock = [1_800_000_000.0]
    store = _store(tmp_path, clock)
    first = _created(store)
    second = _created(store, run_id="RUN_2", scan_id="SCAN_2")
    duplicate = _created(store, run_id="RUN_2", scan_id="SCAN_2")
    assert first["work_item_id"] == second["work_item_id"] == duplicate["work_item_id"]
    assert len(store.list_run_refs(first["work_item_id"])) == 2
    assert len(store.list_events(first["work_item_id"])) == 3  # create + two distinct refs
    assert _created(store, generation=2)["work_item_id"] != first["work_item_id"]
    security = _created(store, scope="security", scope_id="SEC_BYD_A")
    assert security["work_item_id"] != first["work_item_id"]


def test_v2_identity_change_creates_new_work_without_rebinding_old_attempt(tmp_path):
    clock = [1_800_000_000.0]
    store = _store(tmp_path, clock)
    old = _created(store)
    lease = store.claim(old["work_item_id"], lease_seconds=60)
    attempt = _prepared(store, old["work_item_id"], lease)
    store.mark_send_intent(old["work_item_id"], lease, attempt["attempt_id"])
    revised = _created(store, run_id="RUN_2", identity_revision=3)
    rebound = _created(store, run_id="RUN_3", source_binding_version=4)
    assert len({old["work_item_id"], revised["work_item_id"], rebound["work_item_id"]}) == 3
    assert store.list_attempts(old["work_item_id"])[0]["phase"] == "send_intent"
    assert store.get_item(old["work_item_id"])["identity_revision"] == 2
    assert store.get_item(revised["work_item_id"])["identity_revision"] == 3
    assert store.get_item(rebound["work_item_id"])["source_binding_version"] == 4
    clock[0] += 60
    assert store.recover_expired(old["work_item_id"]) == "uncertain"
    assert store.get_item(revised["work_item_id"])["status"] == "pending"


def test_frozen_identity_and_question_metadata_cannot_be_silently_rebound(tmp_path):
    store = _store(tmp_path, [1_800_000_000.0])
    first = _created(store)
    for change in (
        {"identity_snapshot_sha256": "0" * 64},
        {"question_fingerprint": "0" * 64},
        {"routing_fingerprint": "0" * 64},
    ):
        with pytest.raises(WorkConflictError):
            _created(store, run_id="RUN_2", scan_id="SCAN_2", **change)
    assert len(store.list_run_refs(first["work_item_id"])) == 1
    assert store.get_item(first["work_item_id"])["identity_revision"] == 2


def test_verified_dual_listing_freezes_complete_binding_set_not_just_prompt_anchor(
    tmp_path,
):
    store = _store(tmp_path, [1_800_000_000.0])
    refs = ("BND_CN_002594", "BND_HK_01211")
    first = _created(store, source_binding_refs=refs)
    reversed_refs = _created(
        store,
        run_id="RUN_2",
        scan_id="SCAN_2",
        source_binding_refs=tuple(reversed(refs)),
    )
    assert reversed_refs["work_item_id"] == first["work_item_id"]
    assert first["source_binding_refs_json"] == '["BND_CN_002594","BND_HK_01211"]'
    with pytest.raises(WorkConflictError):
        _created(
            store,
            run_id="RUN_3",
            scan_id="SCAN_3",
            source_binding_refs=refs,
            identity_snapshot_sha256="0" * 64,
        )
    another_anchor = _created(
        store,
        run_id="RUN_4",
        scan_id="SCAN_4",
        source_binding_ref="BND_HK_01211",
        source_binding_refs=refs,
    )
    assert another_anchor["work_item_id"] == first["work_item_id"]
    assert another_anchor["source_binding_ref"] == "BND_CN_002594"
    changed_set = _created(
        store,
        run_id="RUN_5",
        scan_id="SCAN_5",
        source_binding_refs=("BND_CN_002594",),
    )
    assert changed_set["work_item_id"] != first["work_item_id"]
    with pytest.raises(ValueError, match="unique"):
        _created(store, source_binding_refs=("BND_CN_002594", "BND_CN_002594"))
    with pytest.raises(ValueError, match="anchor"):
        _created(store, source_binding_refs=("BND_HK_01211",))
    assert len(store.list_run_refs(first["work_item_id"])) == 3


def test_identity_state_and_binding_version_are_required_and_frozen(tmp_path):
    store = _store(tmp_path, [1_800_000_000.0])
    first = _created(store)
    for change in (
        {"source_binding_version": 0},
        {"source_binding_version": None},
        {"identity_state": "legacy_unreviewed"},
        {"identity_state": None},
        {"identity_state": []},
        {
            "identity_state": "provisional",
            "source_binding_refs": ("BND_CN_002594", "BND_HK_01211"),
        },
    ):
        with pytest.raises(ValueError):
            _created(store, **change)
    promoted = _created(store, run_id="RUN_2", identity_state="provisional")
    assert promoted["work_item_id"] != first["work_item_id"]
    assert promoted["identity_state"] == "provisional"


def test_migration_plan_produces_verified_historical_layouts_without_a_second_catalog():
    from src.storage.work_schema_migrations import (
        WorkSchemaLayout,
        WorkSchemaPlan,
        initialize_work_ledger,
    )

    original = ("CREATE TABLE original (ref TEXT NOT NULL)",)
    latest = (
        "CREATE TABLE original (ref TEXT NOT NULL, note TEXT)",
        "CREATE INDEX original_note ON original (note)",
    )

    def upgrade(connection):
        connection.execute("ALTER TABLE original ADD COLUMN note TEXT")
        connection.execute(latest[1])

    plan = WorkSchemaPlan(
        version=2, original_schema=original, fresh_schema=latest, steps={2: upgrade}
    )
    layouts = WorkSchemaLayout(plan)

    def validate(connection, *, schema_version, audit_records=True):
        layouts.verify(connection, schema_version=schema_version)

    with closing(sqlite3.connect(":memory:", isolation_level=None)) as connection:
        connection.row_factory = sqlite3.Row
        connection.execute(original[0])
        connection.execute("PRAGMA user_version=1")
        connection.execute("INSERT INTO original (ref) VALUES ('retained')")
        layouts.verify(connection, schema_version=1)
        initialize_work_ledger(connection, plan, validate)
        assert connection.execute("PRAGMA user_version").fetchone()[0] == 2
        assert tuple(connection.execute("SELECT ref,note FROM original").fetchone()) == (
            "retained",
            None,
        )
        layouts.verify(connection, schema_version=2)
        connection.execute("DROP INDEX original_note")
        with pytest.raises(ValueError, match="database schema mismatch"):
            layouts.verify(connection, schema_version=2)


def test_schema_is_versioned_full_and_rejects_fake_or_extra_tables(tmp_path):
    fake = tmp_path / "fake.sqlite"
    with closing(sqlite3.connect(fake)) as connection, connection:
        connection.execute("CREATE TABLE work_item(work_item_id TEXT PRIMARY KEY)")
        connection.execute("PRAGMA user_version=1")
    before = fake.read_bytes()
    with pytest.raises(ValueError, match="schema"):
        QuickScanWorkStore(fake)
    assert fake.read_bytes() == before

    clock = [1_800_000_000.0]
    store = _store(tmp_path, clock)
    with closing(store._connect()) as connection, connection:
        assert connection.execute("PRAGMA synchronous").fetchone()[0] == 2  # FULL
        assert connection.execute("PRAGMA foreign_keys").fetchone()[0] == 1
        assert connection.execute("PRAGMA user_version").fetchone()[0] == SCHEMA_VERSION
    with closing(sqlite3.connect(store.path)) as connection, connection:
        connection.execute("CREATE TABLE unrecognized(data TEXT)")
    with pytest.raises(ValueError, match="schema"):
        _store(tmp_path, clock)


def test_schema_v26_adds_paid_output_recovery_table_without_changing_work_rows(tmp_path):
    import re

    from src.utils.quick_scan_research_output import api_research_output_ddl_v27

    clock = [1_800_000_000.0]
    store = _store(tmp_path, clock)
    item = _created(store)
    before = store.get_item(item["work_item_id"])
    with closing(store._connect()) as connection, connection:
        for statement in reversed(api_research_output_ddl_v27):
            kind, name = re.match(r"CREATE (TABLE|TRIGGER) ([A-Za-z_]+)", statement).groups()
            connection.execute("DROP " + kind + " IF EXISTS " + name)
        connection.execute("PRAGMA user_version=26")

    reopened = QuickScanWorkStore(store.path, clock=lambda: clock[0])
    assert reopened.get_item(item["work_item_id"]) == before
    with closing(reopened._connect()) as connection:
        assert connection.execute("PRAGMA user_version").fetchone()[0] == SCHEMA_VERSION == 27
        assert (
            connection.execute(
                "SELECT name FROM sqlite_master WHERE type='table' "
                "AND name='quick_scan_research_visible_output_recovery'"
            ).fetchone()[0]
            == "quick_scan_research_visible_output_recovery"
        )


def _claim_process(db_path, work_id, ready_path, start_path, result_path):
    program = (
        "import pathlib,time,sys; "
        "from src.utils.quick_scan_work_store import QuickScanWorkStore; "
        "p=pathlib.Path; db,work,ready,start,out=map(p,sys.argv[1:]); "
        "s=QuickScanWorkStore(db,clock=lambda:1800000000.0); ready.write_text('ready'); "
        "deadline=time.time()+15; "
        "exec('while not start.exists() and time.time()<deadline: time.sleep(0.01)\\n'); "
        "lease=s.claim(str(work),lease_seconds=60); "
        "out.write_text('won' if lease else 'lost')"
    )
    return subprocess.Popen(
        [
            sys.executable,
            "-B",
            "-c",
            program,
            db_path,
            work_id,
            ready_path,
            start_path,
            result_path,
        ],
        cwd=Path(db_path).parent,
        env={
            **os.environ,
            "PYTHONPATH": str(REPO_ROOT),
            "PYTHONDONTWRITEBYTECODE": "1",
        },
        stdout=subprocess.PIPE,
        stderr=subprocess.PIPE,
        text=True,
    )


def test_two_processes_race_on_one_lease_and_stale_epoch_is_fenced(tmp_path):
    clock = [1_800_000_000.0]
    store = _store(tmp_path, clock)
    item = _created(store)
    work_id = item["work_item_id"]
    start = tmp_path / "start"
    processes = [
        _claim_process(
            str(store.path),
            work_id,
            str(tmp_path / f"ready-{i}"),
            str(start),
            str(tmp_path / f"result-{i}"),
        )
        for i in range(2)
    ]
    try:
        deadline = time.monotonic() + 15
        while not all((tmp_path / f"ready-{i}").exists() for i in range(2)):
            assert time.monotonic() < deadline, "child workers did not reach the barrier"
            time.sleep(0.01)
        start.write_text("go", encoding="ascii")
        for process in processes:
            _, stderr = process.communicate(timeout=15)
            assert process.returncode == 0, stderr
        assert sorted((tmp_path / f"result-{i}").read_text() for i in range(2)) == [
            "lost",
            "won",
        ]
    finally:
        for process in processes:
            if process.poll() is None:
                process.kill()
                process.communicate(timeout=5)
    first = store.get_item(work_id)
    assert first["status"] == "leased" and first["lease_epoch"] == 1
    clock[0] += 60
    assert store.recover_expired(work_id) == "pending"
    second = store.claim(work_id, lease_seconds=60)
    assert second is not None and second.lease_epoch == 2
    with pytest.raises(LeaseFencedError):
        _prepared(store, work_id, type(second)(first["lease_token"], 1))
    assert any(e["event_type"] == "lease_expired_unsent" for e in store.list_events(work_id))


def test_prepared_crash_recovers_as_unsent_but_send_intent_crash_is_uncertain(tmp_path):
    clock = [1_800_000_000.0]
    store = _store(tmp_path, clock)
    item = _created(store)
    work_id = item["work_item_id"]
    lease = store.claim(work_id, lease_seconds=10)
    attempt = _prepared(store, work_id, lease)
    assert attempt["phase"] == "prepared"
    clock[0] += 10
    assert _store(tmp_path, clock).recover_expired(work_id) == "pending"
    next_lease = _store(tmp_path, clock).claim(work_id, lease_seconds=10)
    assert next_lease.lease_epoch == 2
    assert store.list_attempts(work_id)[0]["phase"] == "abandoned_unsent"
    next_attempt = _prepared(store, work_id, next_lease)
    assert next_attempt["attempt_id"] != attempt["attempt_id"]
    assert (
        store.mark_send_intent(work_id, next_lease, next_attempt["attempt_id"]).attempt_id
        == next_attempt["attempt_id"]
    )

    other = _created(store, question_id="IQS_06")
    other_id = other["work_item_id"]
    second_lease = store.claim(other_id, lease_seconds=10)
    second_attempt = _prepared(store, other_id, second_lease)
    permit = store.mark_send_intent(other_id, second_lease, second_attempt["attempt_id"])
    assert permit.attempt_id == second_attempt["attempt_id"]
    assert permit.committed_at == clock[0]
    clock[0] += 10
    restarted = _store(tmp_path, clock)
    assert restarted.recover_expired(other_id) == "uncertain"
    assert restarted.get_item(other_id)["uncertain_attempt_id"] == permit.attempt_id
    assert restarted.claim(other_id, lease_seconds=10) is None


def test_send_intent_survives_immediate_process_exit_before_any_http(tmp_path):
    clock = [1_800_000_000.0]
    store = _store(tmp_path, clock)
    work_id = _created(store)["work_item_id"]
    lease = store.claim(work_id, lease_seconds=10)
    attempt = _prepared(store, work_id, lease)
    program = (
        "import os,sys; from pathlib import Path; "
        "from src.utils.quick_scan_work_store import QuickScanWorkStore,Lease; "
        "s=QuickScanWorkStore(Path(sys.argv[1]),clock=lambda:1800000000.0); "
        "s.mark_send_intent(sys.argv[2],Lease(sys.argv[3],int(sys.argv[4])),sys.argv[5]); "
        "os._exit(0)"
    )
    child = subprocess.run(
        [
            sys.executable,
            "-B",
            "-c",
            program,
            str(store.path),
            work_id,
            lease.lease_token,
            str(lease.lease_epoch),
            attempt["attempt_id"],
        ],
        cwd=tmp_path,
        env={
            **os.environ,
            "PYTHONPATH": str(REPO_ROOT),
            "PYTHONDONTWRITEBYTECODE": "1",
        },
        capture_output=True,
        text=True,
        timeout=15,
        check=False,
    )
    assert child.returncode == 0, child.stderr
    assert _store(tmp_path, clock).list_attempts(work_id)[0]["phase"] == "send_intent"
    clock[0] += 10
    assert _store(tmp_path, clock).recover_expired(work_id) == "uncertain"


def test_send_intent_commit_failure_never_returns_post_permit(tmp_path):
    store = _store(tmp_path, [1_800_000_000.0])
    item = _created(store)
    lease = store.claim(item["work_item_id"], lease_seconds=60)
    attempt = _prepared(store, item["work_item_id"], lease)
    with closing(sqlite3.connect(store.path)) as connection, connection:
        connection.execute(
            "CREATE TRIGGER reject_send BEFORE UPDATE OF phase ON attempt "
            "WHEN NEW.phase='send_intent' BEGIN SELECT RAISE(ABORT,'injected'); END"
        )
    with pytest.raises(sqlite3.DatabaseError, match="injected"):
        store.mark_send_intent(item["work_item_id"], lease, attempt["attempt_id"])
    assert store.list_attempts(item["work_item_id"])[0]["phase"] == "prepared"
    assert not any(
        e["event_type"] == "send_intent" for e in store.list_events(item["work_item_id"])
    )


def test_fallback_attempts_share_work_and_response_needs_future_checkpoint(tmp_path):
    store = _store(tmp_path, [1_800_000_000.0])
    work_id = _created(store)["work_item_id"]
    lease = store.claim(work_id, lease_seconds=60)
    first = _prepared(store, work_id, lease)
    store.mark_send_intent(work_id, lease, first["attempt_id"])
    store.record_attempt_outcome(
        work_id,
        lease,
        first["attempt_id"],
        outcome="confirmed_failure",
        http_status_code=429,
        receipt_sha256="f" * 64,
        failure_category="rate_limited",
        provider_error_code="rate_limit_exceeded",
    )
    second = _prepared(store, work_id, lease, provider="minimax", model="MiniMax-M3.1-Flash")
    assert second["attempt_id"] != first["attempt_id"]
    store.mark_send_intent(work_id, lease, second["attempt_id"])
    store.record_attempt_outcome(
        work_id,
        lease,
        second["attempt_id"],
        outcome="response_available",
        http_status_code=200,
        receipt_sha256="1" * 64,
    )
    assert (
        store.get_item(work_id)["status"] == "leased"
    )  # HTTP success alone is not an answer checkpoint.
    assert store.get_answer_checkpoint(work_id) is None
    assert store.claim(work_id, lease_seconds=60) is None
    assert len(store.list_attempts(work_id)) == 2
    with pytest.raises(WorkConflictError):
        _prepared(store, work_id, lease, provider="openai", model="gpt-4.1-mini")
    assert len(store.list_run_refs(work_id)) == 1


def _synthetic_search_receipt(
    *,
    provider="mimo",
    model="mimo-v2.6-flash",
    actual_model=None,
    model_resolution=None,
    source_urls=None,
    response_id="resp_fixture_01",
    request_id="req_fixture_01",
    provider_attempt_id="provider_transport_attempt_01",
):
    """Explicit synthetic HTTP JSON evidence; this is not a live provider receipt."""
    resolved = model if actual_model is None else actual_model
    synthetic_http_json = json.dumps(
        {"fixture": "synthetic-http-json", "id": response_id, "model": resolved},
        sort_keys=True,
        separators=(",", ":"),
        ensure_ascii=False,
        allow_nan=False,
    )
    return {
        "provider": provider,
        "request_id": request_id,
        "response_id": response_id,
        "actual_model": resolved,
        "requested_model": model,
        "search_protocol": {
            "openai": "responses",
            "minimax": "responses",
            "mimo": "mimo_chat_completions",
        }[provider],
        "response_sha256": hashlib.sha256(synthetic_http_json.encode("utf-8")).hexdigest(),
        "response_json_basis": "strict_http_json",
        "model_resolution_sha256": model_resolution_sha256(model_resolution),
        "search_status": "executed",
        "response_status": "completed",
        "http_status_code": 200,
        "attempt_id": provider_attempt_id,
        "prompt_sha256": hashlib.sha256(b"provider prompt only").hexdigest(),
        "search_receipt_id": "search_call_01",
        "completed_at": "2026-09-27T12:00:00Z",
        "source_urls": (
            source_urls if source_urls is not None else ["https://example.com/company-source"]
        ),
    }


def _successful_search_attempt(
    store,
    work_id,
    *,
    provider="mimo",
    model="mimo-v2.6-flash",
    source_urls=None,
    actual_model=None,
    model_resolution=None,
    durable=True,
):
    lease = store.claim(work_id, lease_seconds=60)
    attempt = _prepared(
        store,
        work_id,
        lease,
        provider=provider,
        model=model,
        model_resolution=model_resolution,
    )
    store.mark_send_intent(work_id, lease, attempt["attempt_id"])
    receipt = _synthetic_search_receipt(
        provider=provider,
        model=model,
        actual_model=actual_model,
        model_resolution=model_resolution,
        source_urls=source_urls,
    )
    store.record_attempt_outcome(
        work_id,
        lease,
        attempt["attempt_id"],
        outcome="response_available",
        http_status_code=200,
        receipt_sha256=quick_scan_receipt_sha256(receipt),
        request_id=receipt["request_id"],
        execution_receipt=receipt if durable else None,
    )
    return lease, attempt, receipt


def _answer_for(item, *, score=8, status="scored", description="具备稳定竞争优势。"):
    return {
        "entity_id": item["entity_id"],
        "question_id": item["question_id"],
        "status": status,
        "score": score,
        "description": description,
    }


def _q10_alias_policy(requested="model-a", resolved="model-b"):
    return {
        "schema_version": "1.0.0",
        "aliases": [
            {
                "provider": "mimo",
                "protocol": "mimo_chat_completions",
                "requested_model": requested,
                "resolved_model": resolved,
            }
        ],
    }


def _q10_reconstruct_old_schema(connection, version):
    """Build only this test's synthetic old contract; never backfill resolution.

    Historical checkpoint actual_model is retained from its explicit HTTP
    fixture. The new receipt fields/binding marker are removed before storing
    the old receipt hash, then v8 side tables are removed. No old actual_model
    is derived from attempt.model_requested.
    """
    # Remove schema18 event guards only in this explicit mutable legacy
    # fixture, before lowering its version. Production history is untouched.
    connection.execute("DROP TRIGGER quick_scan_work_event_no_update")
    connection.execute("DROP TRIGGER quick_scan_work_event_no_delete")
    guard = connection.execute(
        "SELECT sql FROM sqlite_master WHERE name='answer_checkpoint_no_update'"
    ).fetchone()[0]
    connection.execute("DROP TRIGGER answer_checkpoint_no_update")
    hashes = {}
    for row in connection.execute("SELECT * FROM answer_checkpoint").fetchall():
        payload = json.loads(row["payload_json"])
        provenance = payload["provenance"]
        response = connection.execute(
            "SELECT receipt_json FROM quick_scan_attempt_response WHERE attempt_id=?",
            (row["attempt_id"],),
        ).fetchone()
        if response is not None:
            legacy_receipt = json.loads(response["receipt_json"])
            for field in (
                "requested_model",
                "search_protocol",
                "response_sha256",
                "response_json_basis",
                "model_resolution_sha256",
            ):
                legacy_receipt.pop(field, None)
            legacy_hash = quick_scan_receipt_sha256(legacy_receipt)
            provenance["receipt_sha256"] = legacy_hash
            connection.execute(
                "UPDATE attempt SET receipt_sha256=? WHERE attempt_id=?",
                (legacy_hash, row["attempt_id"]),
            )
        provenance.pop("model_resolution_binding", None)
        provenance.pop("response_sha256", None)
        encoded = json.dumps(payload, sort_keys=True, separators=(",", ":"), ensure_ascii=True)
        digest = hashlib.sha256(encoded.encode("utf-8")).hexdigest()
        connection.execute(
            "UPDATE answer_checkpoint SET payload_json=?,payload_sha256=? WHERE checkpoint_id=?",
            (encoded, digest, row["checkpoint_id"]),
        )
        hashes[row["work_item_id"]] = digest
    connection.execute(guard)
    # Reconstruct an actual old schema, including removal of later empty
    # retrieval tables. Keeping them while lowering user_version is not v7.
    for table in (
        "quick_scan_owner_continuation_cell",  # schema24; synthetic legacy fixture only
        "quick_scan_research_intent",
        "quick_scan_research_turn",  # schema23 children before registration
        "quick_scan_research_session",
        "quick_scan_research_visible_output_recovery",  # schema27
        "quick_scan_research_visible_output",  # schema23, synthetic rows only
        "quick_scan_external_research_admission",  # schema22
        "quick_scan_quota_proof",  # schema21, child tables first
        "quick_scan_quota_reservation",
        "quick_scan_quota_route",
        "quick_scan_quota_account",
        "quick_scan_research_budget_amendment",  # schema20, synthetic rows only
        "quick_scan_uncertain_seal",
        "quick_scan_research_attempt",
        "quick_scan_research_task",
        "quick_scan_owner_work_decision",  # schema19, not an old queue
        "quick_scan_question_pack_outcome",  # schema17, child tables first
        "quick_scan_question_pack_send",
        "quick_scan_question_pack_member",
        "quick_scan_question_pack",  # DROP also removes pack triggers/indexes
        "quick_scan_refresh_admission",  # schema16 control metadata, not an old queue
        "quick_scan_subject_send_receipt",  # schema15; also removes its triggers
        "quick_scan_owner_refresh_binding",
        "quick_scan_mcp_search_binding",
        "quick_scan_mcp_result",
        "quick_scan_mcp_dispatch",
        "quick_scan_mcp_stage",
        "quick_scan_native_search_events",
        "quick_scan_external_use_intent",
        "quick_scan_external_result",
        "quick_scan_external_dispatch",
        "quick_scan_external_operation",
    ):
        connection.execute(f"DROP TABLE {table}")
    connection.execute("DROP TABLE quick_scan_attempt_response")
    connection.execute("DROP TABLE quick_scan_attempt_resolution")
    _q11_reconstruct_legacy_checkpoint_table(connection)
    connection.execute(f"PRAGMA user_version={version}")
    return hashes


def _q11_reconstruct_legacy_checkpoint_table(connection):
    """Older schemas contain the original version=1 CHECK, not the v11 DDL."""
    from src.utils.quick_scan_work_store import _DDL_V2_ADDITIONS

    connection.execute(
        "CREATE TEMP TABLE checkpoint_legacy_rows AS SELECT * FROM answer_checkpoint"
    )
    connection.execute("DROP TABLE answer_checkpoint")
    for statement in _DDL_V2_ADDITIONS:
        connection.execute(statement)
    connection.execute("INSERT INTO answer_checkpoint SELECT * FROM checkpoint_legacy_rows")
    connection.execute("DROP TABLE checkpoint_legacy_rows")


def test_q10_bare_old_response_available_cannot_create_new_checkpoint(tmp_path):
    store = _store(tmp_path, [1_800_000_000.0])
    item = _created(store)
    lease, attempt, receipt = _successful_search_attempt(store, item["work_item_id"], durable=False)
    with pytest.raises(WorkConflictError, match="durable response"):
        store.save_answer_checkpoint(
            item["work_item_id"],
            lease,
            attempt["attempt_id"],
            answer=_answer_for(item),
            execution_receipt=receipt,
        )
    assert store.get_answer_checkpoint(item["work_item_id"]) is None
    assert store.get_item(item["work_item_id"])["status"] == "leased"


def test_q10_registered_alias_binds_durable_response_and_survives_restart(tmp_path):
    store = _store(tmp_path, [1_800_000_000.0])
    item = _created(store)
    policy = _q10_alias_policy()
    lease, attempt, receipt = _successful_search_attempt(
        store,
        item["work_item_id"],
        model="model-a",
        actual_model="model-b",
        model_resolution=policy,
    )
    durable = store.get_attempt_response(attempt["attempt_id"])
    assert durable["model_requested"] == "model-a"
    assert durable["model_resolved"] == "model-b"
    assert durable["receipt"] == receipt
    assert durable["model_resolution"] == normalize_model_resolution(policy)
    policy["aliases"][0]["resolved_model"] = "changed-after-dispatch"
    checkpoint = store.save_answer_checkpoint(
        item["work_item_id"],
        lease,
        attempt["attempt_id"],
        answer=_answer_for(item),
        execution_receipt=receipt,
    )
    assert checkpoint["payload"]["provenance"]["model_requested"] == "model-a"
    assert checkpoint["payload"]["provenance"]["actual_model"] == "model-b"
    restarted = _store(tmp_path, [1_800_000_000.0])
    assert restarted.get_answer_checkpoint(item["work_item_id"]) == checkpoint
    assert (
        restarted.get_attempt_response(attempt["attempt_id"])["model_resolution"]
        == _q10_alias_policy()
    )


@pytest.mark.parametrize("actual_model", ["model-b", "unrelated-model"])
def test_q10_unregistered_durable_actual_is_preserved_but_cannot_checkpoint(tmp_path, actual_model):
    store = _store(tmp_path, [1_800_000_000.0])
    item = _created(store)
    lease, attempt, receipt = _successful_search_attempt(
        store,
        item["work_item_id"],
        model="model-a",
        actual_model=actual_model,
    )
    assert store.get_attempt_response(attempt["attempt_id"])["model_resolved"] == actual_model
    with pytest.raises(WorkConflictError, match="model binding"):
        store.save_answer_checkpoint(
            item["work_item_id"],
            lease,
            attempt["attempt_id"],
            answer=_answer_for(item),
            execution_receipt=receipt,
        )
    assert store.get_answer_checkpoint(item["work_item_id"]) is None
    assert store.get_item(item["work_item_id"])["status"] == "leased"


@pytest.mark.parametrize(
    "field,value",
    [
        ("actual_model", "unregistered"),
        ("response_id", "forged-response"),
        ("request_id", "forged-request-id"),
        ("requested_model", "forged-request"),
        ("attempt_id", "forged-provider-attempt"),
        ("response_sha256", "0" * 64),
        ("model_resolution_sha256", "0" * 64),
    ],
)
def test_q10_changed_checkpoint_receipt_rolls_back_without_partial_answer(tmp_path, field, value):
    store = _store(tmp_path, [1_800_000_000.0])
    item = _created(store)
    lease, attempt, receipt = _successful_search_attempt(store, item["work_item_id"])
    original = copy.deepcopy(receipt)
    with closing(store._connect()) as connection:
        before = tuple(connection.iterdump())
    receipt[field] = value
    with pytest.raises(WorkConflictError):
        store.save_answer_checkpoint(
            item["work_item_id"],
            lease,
            attempt["attempt_id"],
            answer=_answer_for(item),
            execution_receipt=receipt,
        )
    with closing(store._connect()) as connection:
        assert tuple(connection.iterdump()) == before
    assert store.get_attempt_response(attempt["attempt_id"])["receipt"] == original
    assert store.get_answer_checkpoint(item["work_item_id"]) is None


@pytest.mark.parametrize(
    "column,value",
    [
        ("model_resolved", "summary-only-forgery"),
        ("receipt_sha256", "0" * 64),
        ("response_sha256", "0" * 64),
        ("response_id", "forged-response"),
    ],
)
def test_q10_durable_response_tamper_is_rejected_by_cold_read_and_audit(tmp_path, column, value):
    store = _store(tmp_path, [1_800_000_000.0])
    item = _created(store)
    _, attempt, _ = _successful_search_attempt(store, item["work_item_id"])
    with closing(store._connect()) as connection, connection:
        guard = connection.execute(
            "SELECT sql FROM sqlite_master WHERE name='quick_scan_response_no_update'"
        ).fetchone()[0]
        connection.execute("DROP TRIGGER quick_scan_response_no_update")
        connection.execute(
            f"UPDATE quick_scan_attempt_response SET {column}=? WHERE attempt_id=?",
            (value, attempt["attempt_id"]),
        )
        connection.execute(guard)
    reopened = _store(tmp_path, [1_800_000_000.0])
    with pytest.raises(ValueError, match="durable response"):
        reopened.get_attempt_response(attempt["attempt_id"])
    with closing(reopened.connect()) as connection:
        with pytest.raises(ValueError, match="durable response"):
            reopened.validate_schema(connection)


def test_q10_attempt_response_and_frozen_permission_are_sql_immutable(tmp_path):
    store = _store(tmp_path, [1_800_000_000.0])
    item = _created(store)
    _, attempt, _ = _successful_search_attempt(store, item["work_item_id"])
    with closing(store._connect()) as connection, connection:
        for table in ("quick_scan_attempt_resolution", "quick_scan_attempt_response"):
            with pytest.raises(sqlite3.DatabaseError, match="immutable"):
                connection.execute(
                    f"DELETE FROM {table} WHERE attempt_id=?", (attempt["attempt_id"],)
                )
        with pytest.raises(sqlite3.DatabaseError, match="immutable"):
            connection.execute("UPDATE quick_scan_attempt_resolution SET policy_json='{}'")
        with pytest.raises(sqlite3.DatabaseError, match="immutable"):
            connection.execute("UPDATE quick_scan_attempt_response SET model_resolved='forged'")


def test_q10_durable_response_stores_only_sanitized_receipt_and_http_json_digest(
    tmp_path,
):
    store = _store(tmp_path, [1_800_000_000.0])
    item = _created(store)
    lease = store.claim(item["work_item_id"], lease_seconds=60)
    attempt = _prepared(store, item["work_item_id"], lease)
    store.mark_send_intent(item["work_item_id"], lease, attempt["attempt_id"])
    receipt = _synthetic_search_receipt()
    original_digest = receipt["response_sha256"]
    receipt["raw_response"] = "synthetic-raw-body-must-not-be-saved"
    receipt["answer"] = {"actual_model": "answer-cannot-override-http"}
    store.record_attempt_outcome(
        item["work_item_id"],
        lease,
        attempt["attempt_id"],
        outcome="response_available",
        http_status_code=200,
        request_id=receipt["request_id"],
        receipt_sha256=quick_scan_receipt_sha256(receipt),
        execution_receipt=receipt,
    )
    response = store.get_attempt_response(attempt["attempt_id"])
    assert response["response_sha256"] == original_digest
    assert response["model_resolved"] == receipt["actual_model"]
    assert "raw_response" not in response["receipt"]
    assert "answer" not in response["receipt"]
    assert "synthetic-raw-body-must-not-be-saved" not in response["receipt_json"]


def test_q10_permission_changed_before_response_cannot_authorize_old_dispatch(tmp_path):
    store = _store(tmp_path, [1_800_000_000.0])
    item = _created(store)
    lease = store.claim(item["work_item_id"], lease_seconds=60)
    empty = normalize_model_resolution(None)
    attempt = _prepared(store, item["work_item_id"], lease, model="model-a", model_resolution=empty)
    store.mark_send_intent(item["work_item_id"], lease, attempt["attempt_id"])
    empty["aliases"] = _q10_alias_policy()["aliases"]
    receipt = _synthetic_search_receipt(
        model="model-a", actual_model="model-b", model_resolution=empty
    )
    with pytest.raises(WorkConflictError, match="frozen request"):
        store.record_attempt_outcome(
            item["work_item_id"],
            lease,
            attempt["attempt_id"],
            outcome="response_available",
            http_status_code=200,
            request_id=receipt["request_id"],
            receipt_sha256=quick_scan_receipt_sha256(receipt),
            execution_receipt=receipt,
        )
    assert store.get_attempt_response(attempt["attempt_id"]) is None
    assert store.list_attempts(item["work_item_id"])[0]["phase"] == "send_intent"
    assert store.get_answer_checkpoint(item["work_item_id"]) is None


def test_q10_response_insert_and_outcome_transition_are_one_transaction(tmp_path):
    store = _store(tmp_path, [1_800_000_000.0])
    item = _created(store)
    lease = store.claim(item["work_item_id"], lease_seconds=60)
    attempt = _prepared(store, item["work_item_id"], lease)
    store.mark_send_intent(item["work_item_id"], lease, attempt["attempt_id"])
    receipt = _synthetic_search_receipt()
    with closing(store._connect()) as connection, connection:
        connection.execute(
            "CREATE TRIGGER q10_reject_response_outcome BEFORE UPDATE OF phase ON attempt "
            "WHEN NEW.phase='response_available' BEGIN SELECT RAISE(ABORT,'synthetic outcome failure'); END"
        )
        before = tuple(connection.iterdump())
    with pytest.raises(sqlite3.DatabaseError, match="synthetic outcome failure"):
        store.record_attempt_outcome(
            item["work_item_id"],
            lease,
            attempt["attempt_id"],
            outcome="response_available",
            http_status_code=200,
            request_id=receipt["request_id"],
            receipt_sha256=quick_scan_receipt_sha256(receipt),
            execution_receipt=receipt,
        )
    assert store.get_attempt_response(attempt["attempt_id"]) is None
    assert store.list_attempts(item["work_item_id"])[0]["phase"] == "send_intent"
    with closing(store._connect()) as connection:
        assert tuple(connection.iterdump()) == before


def test_q10_same_request_key_cannot_change_frozen_permission(tmp_path):
    store = _store(tmp_path, [1_800_000_000.0])
    item = _created(store)
    lease = store.claim(item["work_item_id"], lease_seconds=60)
    first = _prepared(
        store,
        item["work_item_id"],
        lease,
        model="model-a",
        model_resolution=_q10_alias_policy(),
    )
    store.mark_send_intent(item["work_item_id"], lease, first["attempt_id"])
    store.record_attempt_outcome(
        item["work_item_id"],
        lease,
        first["attempt_id"],
        outcome="confirmed_failure",
        http_status_code=429,
        receipt_sha256="f" * 64,
        failure_category="rate_limited",
        provider_error_code="rate_limit_exceeded",
    )
    for changed in (None, _q10_alias_policy(resolved="model-c")):
        with pytest.raises(WorkConflictError, match="request key.*model resolution"):
            _prepared(
                store,
                item["work_item_id"],
                lease,
                model="model-a",
                request_cache_key=first["request_cache_key"],
                model_resolution=changed,
            )
    assert len(store.list_attempts(item["work_item_id"])) == 1


def test_q10_format_repair_cannot_change_frozen_permission(tmp_path):
    store = _store(tmp_path, [1_800_000_000.0])
    item = _created(store)
    lease, first, _ = _successful_search_attempt(store, item["work_item_id"])
    with pytest.raises(WorkConflictError, match="format repair.*model resolution"):
        _prepared(
            store,
            item["work_item_id"],
            lease,
            allow_format_repair=True,
            request_cache_key="REQ_" + "9" * 64,
            prompt_sha256="8" * 64,
            model_resolution=_q10_alias_policy(requested="mimo-v2.6-flash"),
        )
    assert len(store.list_attempts(item["work_item_id"])) == 1
    assert store.list_attempts(item["work_item_id"])[0]["attempt_id"] == first["attempt_id"]


def test_q10_new_exact_checkpoint_cannot_strip_durable_marker(tmp_path):
    store = _store(tmp_path, [1_800_000_000.0])
    item = _created(store)
    lease, attempt, receipt = _successful_search_attempt(store, item["work_item_id"])
    checkpoint = store.save_answer_checkpoint(
        item["work_item_id"],
        lease,
        attempt["attempt_id"],
        answer=_answer_for(item),
        execution_receipt=receipt,
    )
    forged = copy.deepcopy(checkpoint["payload"])
    forged["provenance"].pop("model_resolution_binding")
    forged["provenance"].pop("response_sha256")
    encoded = json.dumps(forged, sort_keys=True, separators=(",", ":"), ensure_ascii=True)
    with closing(store._connect()) as connection, connection:
        original_guard = connection.execute(
            "SELECT sql FROM sqlite_master WHERE name='answer_checkpoint_no_update'"
        ).fetchone()[0]
        connection.execute("DROP TRIGGER answer_checkpoint_no_update")
        connection.execute(
            "UPDATE answer_checkpoint SET payload_json=?,payload_sha256=?",
            (encoded, hashlib.sha256(encoded.encode("utf-8")).hexdigest()),
        )
        connection.execute(original_guard)
    with pytest.raises(ValueError, match="historical checkpoint"):
        store.get_answer_checkpoint(item["work_item_id"])
    reopened = _store(tmp_path, [1_800_000_000.0])
    with pytest.raises(ValueError, match="historical checkpoint"):
        reopened.get_answer_checkpoint(item["work_item_id"])
    with closing(reopened.connect()) as connection:
        with pytest.raises(ValueError, match="historical checkpoint"):
            reopened.validate_schema(connection)


def _q10_repair_attempt(store, item, lease, *, actual_model="mimo-v2.6-flash"):
    attempt = _prepared(
        store,
        item["work_item_id"],
        lease,
        allow_format_repair=True,
        request_cache_key="REQ_" + "9" * 64,
        prompt_sha256="8" * 64,
    )
    receipt = _synthetic_search_receipt(
        actual_model=actual_model,
        response_id="synthetic-repair-response",
        request_id="synthetic-repair-request",
        provider_attempt_id="synthetic-repair-attempt",
    )
    return attempt, receipt


def _q10_record_success(store, item, lease, attempt, receipt):
    store.record_attempt_outcome(
        item["work_item_id"],
        lease,
        attempt["attempt_id"],
        outcome="response_available",
        http_status_code=200,
        request_id=receipt["request_id"],
        receipt_sha256=quick_scan_receipt_sha256(receipt),
        execution_receipt=receipt,
    )


@pytest.mark.parametrize(
    "latest_phase",
    [
        "prepared",
        "send_intent",
        "response_available",
        "confirmed_failure",
        "unknown",
        "late_lease",
    ],
)
def test_q10_checkpoint_requires_final_attempt_without_downgrading_after_repair(
    tmp_path, latest_phase
):
    now = [1_800_000_000.0]
    store = _store(tmp_path, now)
    item = _created(store)
    work_id = item["work_item_id"]
    lease, first, first_receipt = _successful_search_attempt(store, work_id)
    second, second_receipt = _q10_repair_attempt(store, item, lease)
    if latest_phase != "prepared":
        store.mark_send_intent(work_id, lease, second["attempt_id"])
    if latest_phase == "response_available":
        _q10_record_success(store, item, lease, second, second_receipt)
    elif latest_phase == "confirmed_failure":
        failed = {
            **second_receipt,
            "http_status_code": 401,
            "search_status": "unverified",
            "response_status": None,
            "source_urls": [],
        }
        store.record_attempt_outcome(
            work_id,
            lease,
            second["attempt_id"],
            outcome="confirmed_failure",
            http_status_code=401,
            failure_category="authentication_rejected",
            request_id=failed["request_id"],
            receipt_sha256=quick_scan_receipt_sha256(failed),
            execution_receipt=failed,
        )
    elif latest_phase == "unknown":
        store.record_attempt_outcome(work_id, lease, second["attempt_id"], outcome="unknown")
    elif latest_phase == "late_lease":
        now[0] += 61
        assert store.recover_expired(work_id) == "uncertain"
        store.note_late_receipt(
            work_id,
            lease,
            second["attempt_id"],
            receipt_sha256=quick_scan_receipt_sha256(second_receipt),
            execution_receipt=second_receipt,
        )
    with closing(store._connect()) as connection:
        before = tuple(connection.iterdump())
    expected_error = (
        LeaseFencedError if latest_phase in {"unknown", "late_lease"} else WorkConflictError
    )
    with pytest.raises(expected_error):
        store.save_answer_checkpoint(
            work_id,
            lease,
            first["attempt_id"],
            answer=_answer_for(item),
            execution_receipt=first_receipt,
        )
    with closing(store._connect()) as connection:
        assert tuple(connection.iterdump()) == before
    assert store.get_answer_checkpoint(work_id) is None
    if latest_phase == "response_available":
        checkpoint = store.save_answer_checkpoint(
            work_id,
            lease,
            second["attempt_id"],
            answer=_answer_for(item),
            execution_receipt=second_receipt,
        )
        assert checkpoint["attempt_id"] == second["attempt_id"]
        assert checkpoint["payload"]["provenance"]["response_id"] == "synthetic-repair-response"
        assert _store(tmp_path, now).get_answer_checkpoint(work_id) == checkpoint
    elif latest_phase in {"unknown", "late_lease"}:
        assert store.get_item(work_id)["status"] == "uncertain"
        assert store.claim(work_id, lease_seconds=60) is None


def test_q10_latest_unregistered_response_cannot_downgrade_to_earlier_success(tmp_path):
    store = _store(tmp_path, [1_800_000_000.0])
    item = _created(store)
    lease, first, first_receipt = _successful_search_attempt(store, item["work_item_id"])
    second, second_receipt = _q10_repair_attempt(store, item, lease, actual_model="unregistered")
    store.mark_send_intent(item["work_item_id"], lease, second["attempt_id"])
    _q10_record_success(store, item, lease, second, second_receipt)
    with closing(store._connect()) as connection:
        before = tuple(connection.iterdump())
    for attempt, receipt in ((first, first_receipt), (second, second_receipt)):
        with pytest.raises(WorkConflictError):
            store.save_answer_checkpoint(
                item["work_item_id"],
                lease,
                attempt["attempt_id"],
                answer=_answer_for(item),
                execution_receipt=receipt,
            )
    with closing(store._connect()) as connection:
        assert tuple(connection.iterdump()) == before
    assert store.get_answer_checkpoint(item["work_item_id"]) is None


def test_q10_checkpoint_read_cannot_rebind_to_intermediate_attempt(tmp_path):
    store = _store(tmp_path, [1_800_000_000.0])
    item = _created(store)
    work_id = item["work_item_id"]
    lease, first, first_receipt = _successful_search_attempt(store, work_id)
    second, second_receipt = _q10_repair_attempt(store, item, lease)
    store.mark_send_intent(work_id, lease, second["attempt_id"])
    _q10_record_success(store, item, lease, second, second_receipt)
    checkpoint = store.save_answer_checkpoint(
        work_id,
        lease,
        second["attempt_id"],
        answer=_answer_for(item),
        execution_receipt=second_receipt,
    )
    payload = copy.deepcopy(checkpoint["payload"])
    payload["attempt_id"] = first["attempt_id"]
    payload["provenance"].update(
        work_prompt_sha256=first["prompt_sha256"],
        request_id=first_receipt["request_id"],
        response_id=first_receipt["response_id"],
        provider_attempt_id=first_receipt["attempt_id"],
        response_sha256=first_receipt["response_sha256"],
        receipt_sha256=quick_scan_receipt_sha256(first_receipt),
    )
    encoded = json.dumps(payload, sort_keys=True, separators=(",", ":"), ensure_ascii=True)
    with closing(store._connect()) as connection, connection:
        guard = connection.execute(
            "SELECT sql FROM sqlite_master WHERE name='answer_checkpoint_no_update'"
        ).fetchone()[0]
        connection.execute("DROP TRIGGER answer_checkpoint_no_update")
        connection.execute(
            "UPDATE answer_checkpoint SET attempt_id=?,payload_json=?,payload_sha256=?",
            (
                first["attempt_id"],
                encoded,
                hashlib.sha256(encoded.encode("utf-8")).hexdigest(),
            ),
        )
        connection.execute(guard)
    with pytest.raises((ValueError, WorkConflictError), match="final attempt"):
        store.get_answer_checkpoint(work_id)
    reopened = _store(tmp_path, [1_800_000_000.0])
    with pytest.raises((ValueError, WorkConflictError), match="final attempt"):
        reopened.get_answer_checkpoint(work_id)
    with closing(reopened.connect()) as connection:
        with pytest.raises((ValueError, WorkConflictError), match="final attempt"):
            reopened.validate_schema(connection)


def test_q10_latest_registered_repair_response_can_checkpoint(tmp_path):
    store = _store(tmp_path, [1_800_000_000.0])
    item = _created(store)
    policy = _q10_alias_policy(requested="model-a", resolved="model-b")
    lease, first, first_receipt = _successful_search_attempt(
        store,
        item["work_item_id"],
        model="model-a",
        model_resolution=policy,
    )
    second = _prepared(
        store,
        item["work_item_id"],
        lease,
        model="model-a",
        model_resolution=policy,
        allow_format_repair=True,
        request_cache_key="REQ_" + "9" * 64,
        prompt_sha256="8" * 64,
    )
    store.mark_send_intent(item["work_item_id"], lease, second["attempt_id"])
    second_receipt = _synthetic_search_receipt(
        model="model-a",
        actual_model="model-b",
        model_resolution=policy,
        response_id="synthetic-alias-repair",
        request_id="synthetic-alias-request",
        provider_attempt_id="synthetic-alias-attempt",
    )
    _q10_record_success(store, item, lease, second, second_receipt)
    with pytest.raises(WorkConflictError, match="final attempt"):
        store.save_answer_checkpoint(
            item["work_item_id"],
            lease,
            first["attempt_id"],
            answer=_answer_for(item),
            execution_receipt=first_receipt,
        )
    checkpoint = store.save_answer_checkpoint(
        item["work_item_id"],
        lease,
        second["attempt_id"],
        answer=_answer_for(item),
        execution_receipt=second_receipt,
    )
    assert checkpoint["payload"]["provenance"]["model_requested"] == "model-a"
    assert checkpoint["payload"]["provenance"]["actual_model"] == "model-b"
    assert checkpoint["attempt_id"] == second["attempt_id"]
    assert (
        _store(tmp_path, [1_800_000_000.0]).get_answer_checkpoint(item["work_item_id"])
        == checkpoint
    )


def test_q10_unsent_repair_after_prior_response_remains_uncertain_without_replay(
    tmp_path, monkeypatch
):
    from unittest.mock import Mock

    from src.providers.llm_client import LLMClient
    from src.utils.quick_scan_work_transport import (
        QuickScanWorkPersistenceError,
        bind_quick_scan_budget,
        bind_quick_scan_route,
        bind_quick_scan_work,
    )

    now = [1_800_000_000.0]
    store = _store(tmp_path, now)
    item = _created(store)
    work_id = item["work_item_id"]
    model = "mimo-v2.6-flash"
    policy = {
        "configured": True,
        "policy_id": "synthetic-repair-budget",
        "policy_version": "synthetic-repair-budget@v1",
        "budget": {
            "currency": "USD",
            "max_cost": 20,
            "max_requests": 5,
            "max_cost_per_attempt": 2,
        },
        "cost_policy": {
            "pricing_basis": "verified_rate_card",
            "pricing_ref": "synthetic-rates",
            "reserve_before_dispatch": True,
            "unknown_actual_cost_action": "retain_reservation_and_pause",
        },
        "dispatch": {"max_in_flight_total": 1},
        "quota_groups": [{"id": "synthetic-account", "max_in_flight": 1}],
        "routes": [
            {
                "id": "route-1",
                "provider_config_ref": "mimo",
                "model": model,
                "quota_group": "synthetic-account",
                "max_in_flight": 1,
                "eligible": True,
            }
        ],
    }
    store.configure_quick_scan_budget(policy)
    old_lease = store.claim(work_id, lease_seconds=60)
    assert old_lease is not None
    first = _prepared(store, work_id, old_lease)
    store.mark_send_intent(
        work_id,
        old_lease,
        first["attempt_id"],
        budget_policy=policy,
        budget_route={
            "route_id": "route-1",
            "provider": "mimo",
            "model_requested": model,
            "quota_group": "synthetic-account",
        },
    )
    first_receipt = _synthetic_search_receipt()
    _q10_record_success(store, item, old_lease, first, first_receipt)
    unsent, _ = _q10_repair_attempt(store, item, old_lease)
    original_response = store.get_attempt_response(first["attempt_id"])
    original_budget = store.get_quick_scan_budget_status(policy["policy_id"])
    assert original_budget["reserved_micros"] == 2_000_000
    assert original_budget["unreconciled_attempts"] == 1
    now[0] += 61
    assert store.recover_expired(work_id) == "uncertain"
    assert store.get_item(work_id)["status"] == "uncertain"
    assert store.get_item(work_id)["uncertain_attempt_id"] == first["attempt_id"]
    assert store.claim(work_id, lease_seconds=60) is None
    with pytest.raises(LeaseFencedError):
        store.save_answer_checkpoint(
            work_id,
            old_lease,
            first["attempt_id"],
            answer=_answer_for(item),
            execution_receipt=first_receipt,
        )
    session = Mock()
    monkeypatch.setattr(
        "src.providers.llm_client.http_client_manager.get_sync_session", lambda: session
    )
    client = LLMClient(
        "synthetic",
        model,
        "https://api.xiaomimimo.com/v1/chat/completions",
        provider_name="mimo",
    )
    with bind_quick_scan_work(store, work_id, old_lease), bind_quick_scan_budget(store, policy):
        with bind_quick_scan_route(
            route_id="route-1",
            provider="mimo",
            model_requested=model,
            quota_group="synthetic-account",
        ):
            with pytest.raises(QuickScanWorkPersistenceError):
                client.send_search_request("synthetic replay must not dispatch")
    session.post.assert_not_called()
    assert store.get_answer_checkpoint(work_id) is None
    assert [attempt["attempt_id"] for attempt in store.list_attempts(work_id)] == [
        first["attempt_id"],
        unsent["attempt_id"],
    ]
    assert [attempt["phase"] for attempt in store.list_attempts(work_id)] == [
        "response_available",
        "prepared",
    ]
    assert store.get_attempt_response(first["attempt_id"]) == original_response
    assert store.get_quick_scan_budget_status(policy["policy_id"]) == original_budget


def test_q10_v7_migration_adds_empty_tables_without_backfilling_bare_attempt(tmp_path):
    store = _store(tmp_path, [1_800_000_000.0])
    item = _created(store)
    lease, attempt, receipt = _successful_search_attempt(store, item["work_item_id"], durable=False)
    with closing(store._connect()) as connection, connection:
        _q10_reconstruct_old_schema(connection, 7)
        before = tuple(connection.execute("SELECT * FROM attempt").fetchone())
    migrated = _store(tmp_path, [1_800_000_000.0])
    with closing(migrated._connect()) as connection:
        assert connection.execute("PRAGMA user_version").fetchone()[0] == SCHEMA_VERSION
        for table in ("quick_scan_attempt_resolution", "quick_scan_attempt_response"):
            assert connection.execute(f"SELECT COUNT(*) FROM {table}").fetchone()[0] == 0
        assert tuple(connection.execute("SELECT * FROM attempt").fetchone()) == before
    assert migrated.get_attempt_response(attempt["attempt_id"]) is None
    with pytest.raises(WorkConflictError, match="durable response"):
        migrated.save_answer_checkpoint(
            item["work_item_id"],
            lease,
            attempt["attempt_id"],
            answer=_answer_for(item),
            execution_receipt=receipt,
        )
    assert migrated.get_answer_checkpoint(item["work_item_id"]) is None


def test_q10_v7_exact_checkpoint_remains_readable_without_new_response_rows(tmp_path):
    store = _store(tmp_path, [1_800_000_000.0])
    item = _created(store)
    lease, attempt, receipt = _successful_search_attempt(store, item["work_item_id"])
    store.save_answer_checkpoint(
        item["work_item_id"],
        lease,
        attempt["attempt_id"],
        answer=_answer_for(item),
        execution_receipt=receipt,
    )
    with closing(store._connect()) as connection, connection:
        legacy_hash = _q10_reconstruct_old_schema(connection, 7)[item["work_item_id"]]
    migrated = _store(tmp_path, [1_800_000_000.0])
    checkpoint = migrated.get_answer_checkpoint(item["work_item_id"])
    assert checkpoint["payload_sha256"] == legacy_hash
    assert checkpoint["payload"]["provenance"]["actual_model"] == receipt["actual_model"]
    assert "model_resolution_binding" not in checkpoint["payload"]["provenance"]
    assert migrated.get_attempt_response(attempt["attempt_id"]) is None


def test_q10_v7_old_request_cannot_be_authorized_by_new_alias_config(tmp_path):
    store = _store(tmp_path, [1_800_000_000.0])
    item = _created(store)
    lease = store.claim(item["work_item_id"], lease_seconds=60)
    first = _prepared(store, item["work_item_id"], lease, model="model-a")
    store.mark_send_intent(item["work_item_id"], lease, first["attempt_id"])
    store.record_attempt_outcome(
        item["work_item_id"],
        lease,
        first["attempt_id"],
        outcome="confirmed_failure",
        http_status_code=429,
        receipt_sha256="f" * 64,
        failure_category="rate_limited",
        provider_error_code="rate_limit_exceeded",
    )
    with closing(store._connect()) as connection, connection:
        _q10_reconstruct_old_schema(connection, 7)
    migrated = _store(tmp_path, [1_800_000_000.0])
    with pytest.raises(WorkConflictError, match="request key.*model resolution"):
        _prepared(
            migrated,
            item["work_item_id"],
            lease,
            model="model-a",
            request_cache_key=first["request_cache_key"],
            model_resolution=_q10_alias_policy(),
        )
    assert migrated.get_attempt_response(first["attempt_id"]) is None
    assert len(migrated.list_attempts(item["work_item_id"])) == 1


def test_q10_failed_v8_migration_rolls_back_original_v7_schema(tmp_path, monkeypatch):
    store = _store(tmp_path, [1_800_000_000.0])
    _created(store)
    with closing(store._connect()) as connection, connection:
        _q10_reconstruct_old_schema(connection, 7)
        before = tuple(connection.iterdump())
    with _deny_migration_action(
        monkeypatch, sqlite3.SQLITE_CREATE_TRIGGER, "quick_scan_response_no_delete"
    ):
        with pytest.raises(sqlite3.DatabaseError, match="not authorized"):
            _store(tmp_path, [1_800_000_000.0])
    with closing(sqlite3.connect(store.path)) as connection:
        assert connection.execute("PRAGMA user_version").fetchone()[0] == 7
        assert tuple(connection.iterdump()) == before


def test_checkpoint_is_atomic_immutable_and_idempotent_after_restart(tmp_path):
    clock = [1_800_000_000.0]
    store = _store(tmp_path, clock)
    item = _created(store)
    work_id = item["work_item_id"]
    lease, attempt, receipt = _successful_search_attempt(store, work_id)

    checkpoint = store.save_answer_checkpoint(
        work_id,
        lease,
        attempt["attempt_id"],
        answer=_answer_for(item),
        execution_receipt=receipt,
    )
    assert checkpoint["payload"]["answer"]["score"] == 8
    assert checkpoint["payload"]["work"]["question_fingerprint"] == item["question_fingerprint"]
    assert checkpoint["payload"]["provenance"]["actual_provider"] == "mimo"
    assert checkpoint["payload"]["provenance"]["actual_model"] == "mimo-v2.6-flash"
    assert (
        checkpoint["payload"]["provenance"]["provider_attempt_id"]
        == "provider_transport_attempt_01"
    )
    assert checkpoint["attempt_id"] == attempt["attempt_id"]
    assert checkpoint["payload"]["provenance"]["work_prompt_sha256"] == attempt["prompt_sha256"]
    assert checkpoint["payload"]["provenance"]["provider_prompt_sha256"] != attempt["prompt_sha256"]
    assert checkpoint["payload"]["provenance"]["source_urls"] == [
        "https://example.com/company-source"
    ]
    assert store.get_item(work_id)["status"] == "result_ready"

    restarted = _store(tmp_path, clock)
    repeated = restarted.save_answer_checkpoint(
        work_id,
        lease,
        attempt["attempt_id"],
        answer=_answer_for(item),
        execution_receipt=receipt,
    )
    assert repeated["checkpoint_id"] == checkpoint["checkpoint_id"]
    with pytest.raises(WorkConflictError, match="immutable"):
        restarted.save_answer_checkpoint(
            work_id,
            lease,
            attempt["attempt_id"],
            answer=_answer_for(item, score=9),
            execution_receipt=receipt,
        )
    assert [event["event_type"] for event in restarted.list_events(work_id)].count(
        "answer_checkpointed"
    ) == 1

    with closing(sqlite3.connect(restarted.path)) as connection, connection:
        with pytest.raises(sqlite3.DatabaseError, match="immutable"):
            connection.execute(
                "UPDATE answer_checkpoint SET payload_json='{}' WHERE work_item_id=?",
                (work_id,),
            )
        with pytest.raises(sqlite3.DatabaseError, match="immutable"):
            connection.execute("DELETE FROM answer_checkpoint WHERE work_item_id=?", (work_id,))
    assert (
        restarted.get_answer_checkpoint(work_id)["payload_sha256"] == checkpoint["payload_sha256"]
    )


@pytest.mark.parametrize(
    "answer_changes,receipt_changes,error_type",
    [
        ({"entity_id": "ENT_OTHER"}, {}, WorkConflictError),
        ({"question_id": "IQS_99"}, {}, WorkConflictError),
        ({"score": True}, {}, ValueError),
        ({"status": "insufficient_evidence", "score": 4}, {}, ValueError),
        ({"status": "error"}, {}, ValueError),
        ({}, {"search_status": "unverified"}, ValueError),
        ({}, {"source_urls": ["https://user:secret@example.com/private"]}, ValueError),
        ({}, {"completed_at": "2026-09-27T12:00:00"}, ValueError),
    ],
)
def test_checkpoint_rejects_unbound_or_unverified_answers(
    tmp_path, answer_changes, receipt_changes, error_type
):
    store = _store(tmp_path, [1_800_000_000.0])
    item = _created(store)
    work_id = item["work_item_id"]
    lease, attempt, receipt = _successful_search_attempt(store, work_id)
    answer = _answer_for(item)
    answer.update(answer_changes)
    receipt.update(receipt_changes)
    with pytest.raises(error_type):
        store.save_answer_checkpoint(
            work_id,
            lease,
            attempt["attempt_id"],
            answer=answer,
            execution_receipt=receipt,
        )
    assert store.get_item(work_id)["status"] == "leased"
    assert store.get_answer_checkpoint(work_id) is None


def test_checkpoint_receipt_hash_binds_source_and_completion_metadata_but_not_raw_body():
    base = {
        "provider": "mimo",
        "response_id": "resp_fixture_01",
        "actual_model": "mimo-v2.6-flash",
        "requested_model": "mimo-v2.6-flash",
        "search_protocol": "mimo_chat_completions",
        "response_sha256": hashlib.sha256(
            b'{"fixture":"synthetic-http-json","model":"mimo-v2.6-flash"}'
        ).hexdigest(),
        "response_json_basis": "strict_http_json",
        "model_resolution_sha256": model_resolution_sha256(None),
        "search_status": "executed",
        "response_status": "completed",
        "http_status_code": 200,
        "attempt_id": "ATTEMPT_fixture",
        "prompt_sha256": "e" * 64,
        "search_receipt_id": "search_call_01",
        "completed_at": "2026-09-27T12:00:00Z",
        "source_urls": ["https://example.com/a"],
        "usage": {
            "schema": "quick-scan-usage-v1",
            "input_tokens": 100,
            "cached_input_tokens": 10,
            "cache_creation_input_tokens": 0,
            "output_tokens": 25,
            "reasoning_output_tokens": 5,
            "search_tool_calls": 1,
        },
        "raw_response": "must never be persisted",
    }
    assert quick_scan_receipt_sha256(base) == quick_scan_receipt_sha256(
        {**base, "raw_response": "different private body"}
    )
    assert quick_scan_receipt_sha256(base) != quick_scan_receipt_sha256(
        {**base, "source_urls": ["https://example.com/b"]}
    )
    assert quick_scan_receipt_sha256(base) != quick_scan_receipt_sha256(
        {**base, "completed_at": "2026-09-27T12:01:00Z"}
    )
    for field in ("response_sha256", "model_resolution_sha256"):
        assert quick_scan_receipt_sha256(base) != quick_scan_receipt_sha256(
            {**base, field: "0" * 64}
        )
    assert quick_scan_receipt_sha256(base) != quick_scan_receipt_sha256(
        {**base, "usage": {**base["usage"], "output_tokens": 26}}
    )
    without_usage = {key: value for key, value in base.items() if key != "usage"}
    assert quick_scan_receipt_sha256(
        {**base, "usage": {**base["usage"], "provider_raw_payload": "must be dropped"}}
    ) == quick_scan_receipt_sha256(without_usage)
    assert quick_scan_receipt_sha256(
        {**base, "usage": {**base["usage"], "search_tool_calls": True}}
    ) == quick_scan_receipt_sha256(without_usage)


def test_checkpoint_payload_hash_corruption_fails_closed_on_read_and_explicit_audit(tmp_path):
    store = _store(tmp_path, [1_800_000_000.0])
    item = _created(store)
    work_id = item["work_item_id"]
    lease, attempt, receipt = _successful_search_attempt(store, work_id)
    store.save_answer_checkpoint(
        work_id,
        lease,
        attempt["attempt_id"],
        answer=_answer_for(item),
        execution_receipt=receipt,
    )
    with closing(sqlite3.connect(store.path)) as connection, connection:
        connection.execute("DROP TRIGGER answer_checkpoint_no_update")
        connection.execute(
            "UPDATE answer_checkpoint SET payload_json='{}' WHERE work_item_id=?",
            (work_id,),
        )
    with closing(sqlite3.connect(store.path)) as connection, connection:
        connection.execute(
            "CREATE TRIGGER answer_checkpoint_no_update BEFORE UPDATE ON answer_checkpoint "
            "BEGIN SELECT RAISE(ABORT,'answer checkpoints are immutable'); END"
        )
    reopened = _store(tmp_path, [1_800_000_000.0])
    with pytest.raises(ValueError, match="hash mismatch"):
        reopened.get_answer_checkpoint(work_id)
    with closing(reopened.connect()) as connection:
        with pytest.raises(ValueError, match="hash mismatch"):
            QuickScanWorkStore.validate_schema(connection)


def test_checkpoint_requires_verified_identity_and_current_lease(tmp_path):
    clock = [1_800_000_000.0]
    store = _store(tmp_path, clock)
    provisional = _created(
        store, identity_state="provisional", source_binding_refs=("BND_CN_002594",)
    )
    lease, attempt, receipt = _successful_search_attempt(store, provisional["work_item_id"])
    with pytest.raises(WorkConflictError, match="verified identity"):
        store.save_answer_checkpoint(
            provisional["work_item_id"],
            lease,
            attempt["attempt_id"],
            answer=_answer_for(provisional),
            execution_receipt=receipt,
        )

    verified = _created(store, question_id="IQS_06")
    expired_lease, expired_attempt, expired_receipt = _successful_search_attempt(
        store, verified["work_item_id"]
    )
    clock[0] += 61
    with pytest.raises(LeaseFencedError):
        store.save_answer_checkpoint(
            verified["work_item_id"],
            expired_lease,
            expired_attempt["attempt_id"],
            answer=_answer_for(verified),
            execution_receipt=expired_receipt,
        )


def test_checkpoint_database_failure_rolls_back_answer_status_and_event(tmp_path):
    store = _store(tmp_path, [1_800_000_000.0])
    item = _created(store)
    work_id = item["work_item_id"]
    lease, attempt, receipt = _successful_search_attempt(store, work_id)
    with closing(sqlite3.connect(store.path)) as connection, connection:
        connection.execute(
            "CREATE TRIGGER reject_result_ready BEFORE UPDATE OF status ON work_item "
            "WHEN NEW.status='result_ready' BEGIN SELECT RAISE(ABORT,'injected checkpoint failure'); END"
        )
    with pytest.raises(sqlite3.DatabaseError, match="injected checkpoint failure"):
        store.save_answer_checkpoint(
            work_id,
            lease,
            attempt["attempt_id"],
            answer=_answer_for(item),
            execution_receipt=receipt,
        )
    assert store.get_item(work_id)["status"] == "leased"
    assert store.get_answer_checkpoint(work_id) is None
    assert not any(
        event["event_type"] == "answer_checkpointed" for event in store.list_events(work_id)
    )


def test_restart_resumes_only_two_missing_questions_after_four_checkpoints(tmp_path):
    clock = [1_800_000_000.0]
    store = _store(tmp_path, clock)
    items = [
        _created(
            store,
            question_id=f"IQS_{index:02d}",
            run_id="RUN_PARTIAL",
            scan_id="SCAN_PARTIAL",
        )
        for index in range(1, 7)
    ]
    for item in items[:4]:
        work_id = item["work_item_id"]
        lease, attempt, receipt = _successful_search_attempt(store, work_id)
        store.save_answer_checkpoint(
            work_id,
            lease,
            attempt["attempt_id"],
            answer=_answer_for(item),
            execution_receipt=receipt,
        )

    restarted = _store(tmp_path, clock)
    resumed = restarted.list_run_items("RUN_PARTIAL", "SCAN_PARTIAL")
    assert len(resumed) == 6
    assert sum(row["checkpoint"] is not None for row in resumed) == 4
    assert [row["status"] for row in resumed] == [
        "result_ready",
        "result_ready",
        "result_ready",
        "result_ready",
        "pending",
        "pending",
    ]
    for row in resumed[:4]:
        assert restarted.claim(row["work_item_id"], lease_seconds=60) is None
    claimed = [restarted.claim(row["work_item_id"], lease_seconds=60) for row in resumed[4:]]
    assert all(claimed)


def test_v1_migration_preserves_work_rows_and_adds_empty_checkpoint_table(tmp_path):
    clock = [1_800_000_000.0]
    path = _install_v1_fixture(tmp_path)
    table_names = ("work_item", "work_run_ref", "attempt", "work_event")
    with closing(sqlite3.connect(path)) as connection, connection:
        before = {
            table: connection.execute(f"SELECT * FROM {table} ORDER BY rowid").fetchall()
            for table in table_names
        }

    migrated = QuickScanWorkStore(path, clock=lambda: clock[0])
    with closing(migrated._connect()) as connection, connection:
        assert connection.execute("PRAGMA user_version").fetchone()[0] == SCHEMA_VERSION
        assert connection.execute("SELECT COUNT(*) FROM answer_checkpoint").fetchone()[0] == 0
        for table in ("quick_scan_attempt_resolution", "quick_scan_attempt_response"):
            assert connection.execute(f"SELECT COUNT(*) FROM {table}").fetchone()[0] == 0
        after = {
            table: [
                tuple(row)
                for row in connection.execute(f"SELECT * FROM {table} ORDER BY rowid").fetchall()
            ]
            for table in table_names
        }
    assert after == before
    assert migrated.get_item("WK_V1_FIXTURE")["status"] == "pending"
    assert migrated.get_answer_checkpoint("WK_V1_FIXTURE") is None


def test_v1_migration_rejects_completed_work_without_checkpoint(tmp_path):
    path = _install_v1_fixture(tmp_path)
    with closing(sqlite3.connect(path)) as connection, connection:
        connection.execute(
            "UPDATE work_item SET status='result_ready' WHERE work_item_id='WK_V1_FIXTURE'"
        )
    with pytest.raises(ValueError, match="without answer checkpoints"):
        QuickScanWorkStore(path, clock=lambda: 1_800_000_000.0)
    with closing(sqlite3.connect(path)) as connection, connection:
        assert connection.execute("PRAGMA user_version").fetchone()[0] == 1
        assert (
            connection.execute(
                "SELECT COUNT(*) FROM sqlite_master WHERE name='answer_checkpoint'"
            ).fetchone()[0]
            == 0
        )


def test_fixed_v2_migration_preserves_existing_rows_and_adds_budget_ledger(tmp_path):
    path = tmp_path / "quick-scan-v2.sqlite"
    fixture = Path(__file__).parents[1] / "fixtures" / "quick_scan_work_store_v2.sql"
    with closing(sqlite3.connect(path)) as connection, connection:
        connection.executescript(fixture.read_text(encoding="utf-8"))
    before = {}
    with closing(sqlite3.connect(path)) as connection:
        for table in (
            "work_item",
            "work_run_ref",
            "attempt",
            "work_event",
            "answer_checkpoint",
        ):
            before[table] = connection.execute(f"SELECT * FROM {table} ORDER BY rowid").fetchall()

    migrated = QuickScanWorkStore(path, clock=lambda: 1_800_000_000.0)

    with closing(migrated._connect()) as connection:
        assert connection.execute("PRAGMA user_version").fetchone()[0] == SCHEMA_VERSION
        assert (
            connection.execute("SELECT COUNT(*) FROM quick_scan_budget_policy").fetchone()[0] == 0
        )
        assert (
            connection.execute("SELECT COUNT(*) FROM quick_scan_budget_attempt").fetchone()[0] == 0
        )
    with closing(sqlite3.connect(path)) as connection:
        after = {
            table: connection.execute(f"SELECT * FROM {table} ORDER BY rowid").fetchall()
            for table in before
        }
    assert after == before
    assert migrated.get_item("WK_V1_FIXTURE")["status"] == "pending"


def test_checkpoint_redacts_secret_query_parameters_from_source_urls(tmp_path):
    store = _store(tmp_path, [1_800_000_000.0])
    item = _created(store)
    raw_url = (
        "https://example.com/company?region=us&access_token=private-token&"
        "key=private-key&X-Amz-Signature=private-signature&page=2#summary"
    )
    lease, attempt, receipt = _successful_search_attempt(
        store, item["work_item_id"], source_urls=[raw_url]
    )

    checkpoint = store.save_answer_checkpoint(
        item["work_item_id"],
        lease,
        attempt["attempt_id"],
        answer=_answer_for(item),
        execution_receipt=receipt,
    )

    sanitized_url = checkpoint["payload"]["provenance"]["source_urls"][0]
    assert sanitized_url == "https://example.com/company?region=us&page=2"
    assert all(
        secret not in sanitized_url
        for secret in ("private-token", "private-key", "private-signature")
    )
    saved_attempt = store.list_attempts(item["work_item_id"])[0]
    assert saved_attempt["receipt_sha256"] == quick_scan_receipt_sha256(receipt)


def test_response_available_without_checkpoint_is_uncertain_after_crash(tmp_path):
    clock = [1_800_000_000.0]
    store = _store(tmp_path, clock)
    work_id = _created(store)["work_item_id"]
    lease, attempt, _receipt = _successful_search_attempt(store, work_id)
    assert store.get_answer_checkpoint(work_id) is None

    restarted = _store(tmp_path, clock)
    assert restarted.get_item(work_id)["status"] == "leased"
    clock[0] += 61
    assert restarted.recover_expired(work_id) == "uncertain"
    assert restarted.claim(work_id, lease_seconds=60) is None
    assert restarted.list_attempts(work_id)[0]["attempt_id"] == attempt["attempt_id"]
    assert restarted.get_answer_checkpoint(work_id) is None


def test_pending_cancel_is_idempotent_and_never_cancels_inflight_work(tmp_path):
    store = _store(tmp_path, [1_800_000_000.0])
    pending = _created(store)
    assert store.cancel_pending(pending["work_item_id"]) == "cancelled"
    assert store.cancel_pending(pending["work_item_id"]) == "cancelled"
    assert store.get_item(pending["work_item_id"])["status"] == "cancelled"
    assert [event["event_type"] for event in store.list_events(pending["work_item_id"])].count(
        "cancelled"
    ) == 1

    active = _created(store, question_id="IQS_06")
    lease = store.claim(active["work_item_id"], lease_seconds=60)
    with pytest.raises(WorkConflictError, match="only pending"):
        store.cancel_pending(active["work_item_id"])
    assert store.get_item(active["work_item_id"])["status"] == "leased"
    assert lease is not None


def test_same_request_key_cannot_change_model_or_prompt(tmp_path):
    store = _store(tmp_path, [1_800_000_000.0])
    work_id = _created(store)["work_item_id"]
    lease = store.claim(work_id, lease_seconds=60)
    first = _prepared(store, work_id, lease)
    store.mark_send_intent(work_id, lease, first["attempt_id"])
    store.record_attempt_outcome(
        work_id,
        lease,
        first["attempt_id"],
        outcome="confirmed_failure",
        http_status_code=429,
        receipt_sha256="f" * 64,
        failure_category="quota_exhausted",
        provider_error_code="insufficient_quota",
    )
    with pytest.raises(WorkConflictError, match="request key"):
        store.prepare_attempt(
            work_id,
            lease,
            route_id="route-1",
            provider="minimax",
            model_requested="MiniMax-M3.1-Flash",
            request_cache_key=first["request_cache_key"],
            prompt_sha256="e" * 64,
        )
    with pytest.raises(WorkConflictError, match="request key"):
        store.prepare_attempt(
            work_id,
            lease,
            route_id="route-1",
            provider="mimo",
            model_requested="mimo-v2.6-flash",
            request_cache_key=first["request_cache_key"],
            prompt_sha256="0" * 64,
        )
    assert len(store.list_attempts(work_id)) == 1


def test_budgeted_format_repair_allows_only_same_route_with_a_changed_prompt(tmp_path):
    store = _store(tmp_path, [1_800_000_000.0])
    work_id = _created(store)["work_item_id"]
    lease = store.claim(work_id, lease_seconds=60)
    initial = _prepared(store, work_id, lease)
    store.mark_send_intent(work_id, lease, initial["attempt_id"])
    store.record_attempt_outcome(
        work_id,
        lease,
        initial["attempt_id"],
        outcome="response_available",
        http_status_code=200,
        receipt_sha256="a" * 64,
    )

    repair = _prepared(
        store,
        work_id,
        lease,
        request_cache_key="REQ_" + hashlib.sha256(b"format-repair").hexdigest(),
        prompt_sha256="f" * 64,
        allow_format_repair=True,
    )
    assert repair["ordinal"] == 2
    assert repair["route_id"] == initial["route_id"]
    assert repair["provider"] == initial["provider"]
    assert repair["model_requested"] == initial["model_requested"]
    store.mark_send_intent(work_id, lease, repair["attempt_id"])
    store.record_attempt_outcome(
        work_id,
        lease,
        repair["attempt_id"],
        outcome="response_available",
        http_status_code=200,
        receipt_sha256="b" * 64,
    )
    with pytest.raises(WorkConflictError, match="previous attempt is unresolved"):
        _prepared(
            store,
            work_id,
            lease,
            request_cache_key="REQ_" + hashlib.sha256(b"second-format-repair").hexdigest(),
            prompt_sha256="d" * 64,
            allow_format_repair=True,
        )


@pytest.mark.parametrize(
    "changes,allow_format_repair",
    [
        ({}, False),
        ({"prompt_sha256": "e" * 64}, True),
        ({"route_id": "route-2"}, True),
        ({"provider": "backup"}, True),
        ({"model": "mimo-v2.6"}, True),
    ],
)
def test_format_repair_cannot_repeat_prompt_or_change_route(tmp_path, changes, allow_format_repair):
    store = _store(tmp_path, [1_800_000_000.0])
    work_id = _created(store)["work_item_id"]
    lease = store.claim(work_id, lease_seconds=60)
    initial = _prepared(store, work_id, lease)
    store.mark_send_intent(work_id, lease, initial["attempt_id"])
    store.record_attempt_outcome(
        work_id,
        lease,
        initial["attempt_id"],
        outcome="response_available",
        http_status_code=200,
        receipt_sha256="a" * 64,
    )
    proposed = {
        "request_cache_key": "REQ_" + hashlib.sha256(b"invalid-repair").hexdigest(),
        "prompt_sha256": "f" * 64,
        "allow_format_repair": allow_format_repair,
    }
    proposed.update(changes)
    with pytest.raises(WorkConflictError, match="previous attempt is unresolved"):
        _prepared(store, work_id, lease, **proposed)


def test_request_key_cannot_cross_identity_revision_even_same_generation(tmp_path):
    store = _store(tmp_path, [1_800_000_000.0])
    old = _created(store)
    new = _created(store, run_id="RUN_2", identity_revision=3)
    old_lease = store.claim(old["work_item_id"], lease_seconds=60)
    old_attempt = _prepared(store, old["work_item_id"], old_lease)
    new_lease = store.claim(new["work_item_id"], lease_seconds=60)
    with pytest.raises(WorkConflictError, match="request key"):
        store.prepare_attempt(
            new["work_item_id"],
            new_lease,
            route_id="route-1",
            provider="mimo",
            model_requested="mimo-v2.6-flash",
            request_cache_key=old_attempt["request_cache_key"],
            prompt_sha256="e" * 64,
        )
    assert store.list_attempts(new["work_item_id"]) == []


@pytest.mark.parametrize("status_code", [408, 500, 503])
def test_http_error_may_have_executed_and_keeps_status_for_reconciliation(tmp_path, status_code):
    store = _store(tmp_path, [1_800_000_000.0])
    work_id = _created(store)["work_item_id"]
    lease = store.claim(work_id, lease_seconds=60)
    attempt = _prepared(store, work_id, lease)
    store.mark_send_intent(work_id, lease, attempt["attempt_id"])
    with pytest.raises(ValueError, match="confirmed refusal"):
        store.record_attempt_outcome(
            work_id,
            lease,
            attempt["attempt_id"],
            outcome="confirmed_failure",
            http_status_code=status_code,
            receipt_sha256="f" * 64,
            failure_category="provider_server_error",
        )
    assert store.list_attempts(work_id)[0]["phase"] == "send_intent"
    store.record_attempt_outcome(
        work_id,
        lease,
        attempt["attempt_id"],
        outcome="unknown",
        http_status_code=status_code,
        receipt_sha256="f" * 64,
        failure_category="provider_server_error",
        provider_error_code="internal_error",
        request_id="provider_request_123",
    )
    persisted = store.list_attempts(work_id)[0]
    assert persisted["phase"] == "uncertain"
    assert persisted["http_status_code"] == status_code
    assert persisted["receipt_sha256"] == "f" * 64
    assert persisted["provider_error_code"] == "internal_error"
    assert persisted["request_id"] == "provider_request_123"
    assert store.get_item(work_id)["status"] == "uncertain"
    assert store.claim(work_id, lease_seconds=60) is None


def test_confirmed_429_requires_specific_refusal_evidence(tmp_path):
    store = _store(tmp_path, [1_800_000_000.0])
    work_id = _created(store)["work_item_id"]
    lease = store.claim(work_id, lease_seconds=60)
    attempt = _prepared(store, work_id, lease)
    store.mark_send_intent(work_id, lease, attempt["attempt_id"])
    with pytest.raises(ValueError, match="confirmed refusal"):
        store.record_attempt_outcome(
            work_id,
            lease,
            attempt["attempt_id"],
            outcome="confirmed_failure",
            http_status_code=429,
            receipt_sha256="f" * 64,
            failure_category="quota_exhausted",
            provider_error_code="unrelated_error",
        )
    store.record_attempt_outcome(
        work_id,
        lease,
        attempt["attempt_id"],
        outcome="confirmed_failure",
        http_status_code=429,
        receipt_sha256="f" * 64,
        failure_category="quota_exhausted",
        provider_error_code="insufficient_quota",
    )
    assert store.list_attempts(work_id)[0]["phase"] == "confirmed_failure"
    assert store.get_item(work_id)["status"] == "leased"


def test_confirmed_auth_and_model_refusals_allow_ordered_fallback(tmp_path):
    for status_code, category in (
        (401, "authentication_rejected"),
        (403, "authentication_rejected"),
        (404, "model_or_endpoint_unavailable"),
    ):
        store = _store(tmp_path / str(status_code), [1_800_000_000.0])
        work_id = _created(store)["work_item_id"]
        lease = store.claim(work_id, lease_seconds=60)
        attempt = _prepared(store, work_id, lease)
        store.mark_send_intent(work_id, lease, attempt["attempt_id"])
        store.record_attempt_outcome(
            work_id,
            lease,
            attempt["attempt_id"],
            outcome="confirmed_failure",
            http_status_code=status_code,
            receipt_sha256="a" * 64,
            failure_category=category,
        )
        assert store.list_attempts(work_id)[0]["phase"] == "confirmed_failure"
        next_attempt = store.prepare_attempt(
            work_id,
            lease,
            route_id="route_fallback",
            provider="fallback",
            model_requested="fallback-model",
            request_cache_key="REQ_" + str(status_code).zfill(64),
            prompt_sha256="b" * 64,
        )
        assert next_attempt["ordinal"] == 2


def test_unknown_attempt_never_releases_for_fallback_or_new_claim(tmp_path):
    store = _store(tmp_path, [1_800_000_000.0])
    work_id = _created(store)["work_item_id"]
    lease = store.claim(work_id, lease_seconds=60)
    attempt = _prepared(store, work_id, lease)
    store.mark_send_intent(work_id, lease, attempt["attempt_id"])
    store.record_attempt_outcome(work_id, lease, attempt["attempt_id"], outcome="unknown")
    assert store.get_item(work_id)["status"] == "uncertain"
    assert store.claim(work_id, lease_seconds=60) is None
    with pytest.raises(LeaseFencedError):
        _prepared(store, work_id, lease, provider="minimax", model="MiniMax-M3.1-Flash")


def test_late_old_lease_receipt_is_retained_without_state_overwrite(tmp_path):
    clock = [1_800_000_000.0]
    store = _store(tmp_path, clock)
    work_id = _created(store)["work_item_id"]
    lease = store.claim(work_id, lease_seconds=10)
    attempt = _prepared(store, work_id, lease)
    store.mark_send_intent(work_id, lease, attempt["attempt_id"])
    clock[0] += 10
    assert store.recover_expired(work_id) == "uncertain"
    with pytest.raises(LeaseFencedError):
        store.record_attempt_outcome(
            work_id,
            lease,
            attempt["attempt_id"],
            outcome="response_available",
            http_status_code=200,
            receipt_sha256="1" * 64,
        )
    store.note_late_receipt(work_id, lease, attempt["attempt_id"], receipt_sha256="1" * 64)
    store.note_late_receipt(work_id, lease, attempt["attempt_id"], receipt_sha256="1" * 64)
    with pytest.raises(WorkConflictError, match="late receipt hash"):
        store.note_late_receipt(work_id, lease, attempt["attempt_id"], receipt_sha256="2" * 64)
    assert store.get_item(work_id)["status"] == "uncertain"
    assert store.list_attempts(work_id)[0]["late_receipt_sha256"] == "1" * 64
    assert any(e["event_type"] == "late_receipt" for e in store.list_events(work_id))


def test_no_prompt_credentials_urls_or_company_name_are_stored(tmp_path):
    store = _store(tmp_path, [1_800_000_000.0])
    item = _created(store)
    lease = store.claim(item["work_item_id"], lease_seconds=60)
    attempt = _prepared(store, item["work_item_id"], lease)
    store.mark_send_intent(item["work_item_id"], lease, attempt["attempt_id"])
    raw = store.path.read_bytes()
    for forbidden in (
        b"Bearer",
        b"api_key",
        b"https://",
        b"BYD Company",
        b"question body",
    ):
        assert forbidden not in raw
    with pytest.raises(ValueError):
        store.prepare_attempt(
            item["work_item_id"],
            lease,
            route_id="https://provider/api_key=secret",
            provider="mimo",
            model_requested="mimo-v2.6-flash",
            request_cache_key="REQ_" + "d" * 64,
            prompt_sha256="e" * 64,
        )


def _c06_package_for_checkpoint(checkpoint, *, observation_changes=None):
    payload = checkpoint["payload"]
    work = payload["work"]
    answer = payload["answer"]
    provenance = payload["provenance"]
    question_id = work["question_id"]
    scope = work["scope"]
    # Historical COMPACT observation shape (exactly the eight fields the real
    # build_c06_package emits): these ACK/dispatch/immutability fixtures
    # exercise the delivery machinery, never a NEW durable complete write —
    # complete-form writes and their durable-input requirement are covered by
    # test_quick_scan_c06_complete_seal.py and
    # test_qa_c06_02_remaining_boundaries.py.
    observation = {
        "entity_id": answer["entity_id"],
        "security_id": work["scope_id"] if scope == "security" else None,
        "segment_id": work["scope_id"] if scope == "segment" else None,
        "question_id": question_id,
        "scope": scope,
        "execution": {
            "provider": provenance["actual_provider"],
            "model_requested": provenance["model_requested"],
            "model_resolved": provenance["actual_model"],
            "model_revision": "fixture-model-revision",
            "request_id": provenance["request_id"],
            "attempt_id": provenance["provider_attempt_id"],
            "started_at": "2026-09-27T11:59:00Z",
            "answered_at": provenance["response_completed_at"],
            "search_status": provenance["search_status"],
            "search_receipt_id": provenance["search_receipt_id"],
            "prompt_sha256": provenance["provider_prompt_sha256"],
        },
        "answer": {
            "question_id": question_id,
            "response_kind": "score",
            "status": {
                "scored": "scored",
                "insufficient_evidence": "insufficient_evidence",
                "not_applicable": "not_applicable",
            }.get(answer["status"], "unknown"),
            "score": answer["score"],
            "summary": answer["description"],
            "information_as_of": "2026-09-27",
            "period_start": None,
            "period_end": None,
            "basis": "current",
            "trend": "uncertain",
            "confidence": "medium",
            "metrics": [],
            "items": [],
            "evidence": [
                {
                    "id": "e1",
                    "title": "Offline test fixture",
                    "url": provenance["source_urls"][0],
                    "published_at": "2026-09-27",
                    "claim": "Synthetic evidence used only by an offline test.",
                }
            ],
            "counterevidence": "No independent counterevidence in this synthetic fixture.",
            "watch_triggers": [],
            "missing_fields": [],
            "coverage": {"status": "partial", "reason": "Synthetic offline fixture."},
        },
    }
    if observation_changes:
        observation.update(observation_changes)
    observation_id = (
        "obs_"
        + hashlib.sha256(
            canonical_bytes(
                {
                    "entity_id": observation["entity_id"],
                    "question_id": observation["question_id"],
                    "fixture": True,
                }
            )
        ).hexdigest()
    )
    observation["observation_id"] = observation_id
    payload_sha256 = canonical_sha256(observation)
    item_id = "itm_" + canonical_sha256(
        {"observation_id": observation_id, "payload_sha256": payload_sha256}
    )
    package = {
        "schema_version": "1.0.0",
        "producer": {
            "component": "StockQAbyLLM",
            "component_version": "fixture-1.0",
            "build_id": "OFFLINE_FIXTURE_1",
        },
        "consumer": {
            "component": "StockWiki",
            "namespace": "quick_scan",
            "minimum_schema_version": "1.0.0",
        },
        "created_at": "2026-09-27T12:01:00Z",
        "data_class": "lightweight_screening",
        "required_capabilities": [
            "entity_security_identity_v1",
            "standard_observation_v1",
            "score_v1",
        ],
        "contract_versions": {
            "identity_schema": "1.0.0",
            "answer_schema": "standard-1",
            "observation_schema": "1.0.0",
            "question_catalog": "3.0.0",
            "model_policy_schema": "2.0.0",
        },
        "document_payloads_included": False,
        "items": [
            {
                "item_id": item_id,
                "observation_id": observation_id,
                "payload_sha256": payload_sha256,
                "observation": observation,
            }
        ],
        "extensions": [],
    }
    package["package_sha256"] = canonical_sha256(package)
    package["package_id"] = "pkg_" + package["package_sha256"]
    return package


def _readdress_c06_package(package):
    item = package["items"][0]
    observation = item["observation"]
    payload_sha256 = canonical_sha256(observation)
    item["payload_sha256"] = payload_sha256
    item["item_id"] = "itm_" + canonical_sha256(
        {"observation_id": item["observation_id"], "payload_sha256": payload_sha256}
    )
    package_body = {
        key: value for key, value in package.items() if key not in {"package_id", "package_sha256"}
    }
    package["package_sha256"] = canonical_sha256(package_body)
    package["package_id"] = "pkg_" + package["package_sha256"]


def _ack_for_package(package, *, status="accepted", error_code=None, **changes):
    item = package["items"][0]
    ack = {
        "schema_version": "1.0.0",
        "ack_id": "ack_12345678",
        "package_id": package["package_id"],
        "item_id": item["item_id"],
        "observation_id": item["observation_id"],
        "payload_sha256": item["payload_sha256"],
        "status": status,
        "error_code": error_code,
        "received_at": "2026-09-27T12:02:00Z",
        "consumer": {
            "component": "StockWiki",
            "namespace": "quick_scan",
            "store_id": "stockwiki-test-store",
        },
    }
    ack.update(changes)
    return ack


def _bind_synthetic_delivery_target(store, work_id):
    # Independent operator-configured synthetic input, never learned from an ACK.
    return store.bind_result_delivery_consumer(
        work_id,
        {
            "component": "StockWiki",
            "namespace": "quick_scan",
            "store_id": "stockwiki-test-store",
        },
        source_ref="operator-config:offline-work-store/stockwiki-test-store",
    )


def _checkpointed_work_item(tmp_path):
    clock = [1_800_000_000.0]
    store = _store(tmp_path, clock)
    item = _created(store)
    lease, attempt, receipt = _successful_search_attempt(store, item["work_item_id"])
    checkpoint = store.save_answer_checkpoint(
        item["work_item_id"],
        lease,
        attempt["attempt_id"],
        answer=_answer_for(item),
        execution_receipt=receipt,
    )
    return store, item, checkpoint, clock


def test_result_delivery_outbox_restarts_replays_exact_ack_and_never_reasks(tmp_path):
    store, item, checkpoint, clock = _checkpointed_work_item(tmp_path)
    work_id = item["work_item_id"]
    assert len(store.list_attempts(work_id)) == 1
    assert store.list_result_ready_without_delivery() == [work_id]

    blocked = store.mark_result_delivery_blocked(work_id, "exchange_package_incomplete")
    assert blocked["state"] == "blocked"
    assert blocked["block_code"] == "exchange_package_incomplete"
    assert store.list_result_ready_without_delivery() == []

    package = _c06_package_for_checkpoint(checkpoint)
    ready = store.prepare_result_delivery(work_id, package)
    _bind_synthetic_delivery_target(store, work_id)
    restarted = _store(tmp_path, clock)
    repeated = restarted.prepare_result_delivery(work_id, package)
    assert repeated["delivery_id"] == ready["delivery_id"]
    assert repeated["state"] == "ready"
    assert repeated["package_bytes"] == canonical_bytes(package)

    dispatch = restarted.begin_result_delivery(work_id)
    assert dispatch["state"] == "send_uncertain"
    assert dispatch["request_bytes"] == canonical_bytes(package)
    assert dispatch["idempotency_key"] == ready["delivery_key"]
    with pytest.raises(WorkConflictError, match="dispatchable"):
        _store(tmp_path, clock).begin_result_delivery(work_id)
    assert _store(tmp_path, clock).get_result_delivery(work_id)["state"] == "send_uncertain"

    ack = _ack_for_package(package)
    delivered = _store(tmp_path, clock).apply_result_delivery_ack(work_id, ack)
    assert delivered["state"] == "delivered"
    assert delivered["ack"] == ack
    assert _store(tmp_path, clock).get_item(work_id)["status"] == "delivered"
    assert _store(tmp_path, clock).apply_result_delivery_ack(work_id, ack)["state"] == "delivered"
    assert len(_store(tmp_path, clock).list_attempts(work_id)) == 1
    assert [
        event["event_type"]
        for event in _store(tmp_path, clock).list_result_delivery_events(work_id)
    ] == [
        "blocked",
        "package_prepared",
        "send_intent",
        "accepted",
    ]


def test_result_delivery_confirmed_not_sent_retries_identical_bytes_only(tmp_path):
    store, item, checkpoint, _ = _checkpointed_work_item(tmp_path)
    work_id = item["work_item_id"]
    package = _c06_package_for_checkpoint(checkpoint)
    prepared = store.prepare_result_delivery(work_id, package)
    _bind_synthetic_delivery_target(store, work_id)
    first = store.begin_result_delivery(work_id)
    rearmed = store.confirm_result_delivery_not_sent(work_id, "connection_refused_before_write")
    assert rearmed["state"] == "ready"
    second = store.begin_result_delivery(work_id)
    assert second["request_bytes"] == first["request_bytes"]
    assert second["idempotency_key"] == first["idempotency_key"] == prepared["delivery_key"]
    assert (
        store.apply_result_delivery_ack(
            work_id, _ack_for_package(package, status="already_present")
        )["state"]
        == "delivered"
    )
    assert len(store.list_attempts(work_id)) == 1


def test_result_delivery_rejects_wrong_ack_without_mutating_uncertain_delivery(
    tmp_path,
):
    store, item, checkpoint, _ = _checkpointed_work_item(tmp_path)
    work_id = item["work_item_id"]
    package = _c06_package_for_checkpoint(checkpoint)
    store.prepare_result_delivery(work_id, package)
    _bind_synthetic_delivery_target(store, work_id)
    store.begin_result_delivery(work_id)
    with pytest.raises(ValueError, match="does not match"):
        store.apply_result_delivery_ack(work_id, _ack_for_package(package, payload_sha256="0" * 64))
    assert store.get_result_delivery(work_id)["state"] == "send_uncertain"
    assert store.get_item(work_id)["status"] == "result_ready"
    assert store.get_result_delivery(work_id)["ack"] is None


@pytest.mark.parametrize(
    "status,error_code,expected_state",
    [
        ("rejected", "invalid_payload", "rejected"),
        ("conflict", "immutable_key_hash_conflict", "conflict"),
    ],
)
def test_result_delivery_rejection_is_terminal_and_does_not_mark_work_delivered(
    tmp_path, status, error_code, expected_state
):
    store, item, checkpoint, _ = _checkpointed_work_item(tmp_path)
    work_id = item["work_item_id"]
    package = _c06_package_for_checkpoint(checkpoint)
    store.prepare_result_delivery(work_id, package)
    _bind_synthetic_delivery_target(store, work_id)
    store.begin_result_delivery(work_id)
    result = store.apply_result_delivery_ack(
        work_id, _ack_for_package(package, status=status, error_code=error_code)
    )
    assert result["state"] == expected_state
    assert store.get_item(work_id)["status"] == "result_ready"
    with pytest.raises(WorkConflictError):
        store.begin_result_delivery(work_id)
    with pytest.raises(WorkConflictError, match="terminal"):
        store.apply_result_delivery_ack(work_id, _ack_for_package(package))


def test_result_delivery_rejects_checkpoint_mismatch_and_keeps_block_reason(tmp_path):
    store, item, checkpoint, _ = _checkpointed_work_item(tmp_path)
    work_id = item["work_item_id"]
    store.mark_result_delivery_blocked(work_id, "adapter_unavailable")
    package = _c06_package_for_checkpoint(
        checkpoint, observation_changes={"entity_id": "ENT_OTHER"}
    )
    with pytest.raises(ValueError, match="does not match checkpoint"):
        store.prepare_result_delivery(work_id, package)
    persisted = store.get_result_delivery(work_id)
    assert persisted["state"] == "blocked"
    assert persisted["block_code"] == "adapter_unavailable"
    assert store.get_item(work_id)["status"] == "result_ready"


def test_result_delivery_rejects_evidence_url_not_in_checkpoint_sources(tmp_path):
    store, item, checkpoint, _ = _checkpointed_work_item(tmp_path)
    work_id = item["work_item_id"]
    store.mark_result_delivery_blocked(work_id, "adapter_unavailable")
    package = _c06_package_for_checkpoint(checkpoint)
    package["items"][0]["observation"]["answer"]["evidence"][0][
        "url"
    ] = "https://example.invalid/unrelated-source"
    _readdress_c06_package(package)

    with pytest.raises(ValueError, match="evidence URL is not bound to checkpoint"):
        store.prepare_result_delivery(work_id, package)
    persisted = store.get_result_delivery(work_id)
    assert persisted["state"] == "blocked"
    assert persisted["block_code"] == "adapter_unavailable"
    assert store.get_item(work_id)["status"] == "result_ready"


def test_result_delivery_rejects_scored_answer_without_evidence(tmp_path):
    store, item, checkpoint, _ = _checkpointed_work_item(tmp_path)
    work_id = item["work_item_id"]
    store.mark_result_delivery_blocked(work_id, "adapter_unavailable")
    package = _c06_package_for_checkpoint(checkpoint)
    package["items"][0]["observation"]["answer"]["evidence"] = []
    _readdress_c06_package(package)

    with pytest.raises(ValueError, match="scored exchange answer requires evidence"):
        store.prepare_result_delivery(work_id, package)
    persisted = store.get_result_delivery(work_id)
    assert persisted["state"] == "blocked"
    assert persisted["block_code"] == "adapter_unavailable"
    assert store.get_item(work_id)["status"] == "result_ready"


def test_result_delivery_package_and_event_ledger_are_database_immutable(tmp_path):
    store, item, checkpoint, _ = _checkpointed_work_item(tmp_path)
    work_id = item["work_item_id"]
    package = _c06_package_for_checkpoint(checkpoint)
    delivery = store.prepare_result_delivery(work_id, package)
    _bind_synthetic_delivery_target(store, work_id)
    with closing(store._connect()) as connection, connection:
        with pytest.raises(sqlite3.DatabaseError, match="immutable"):
            connection.execute(
                "UPDATE quick_scan_result_delivery SET package_json='{}' WHERE delivery_id=?",
                (delivery["delivery_id"],),
            )
        with pytest.raises(sqlite3.DatabaseError, match="invalid quick-scan"):
            connection.execute(
                "UPDATE quick_scan_result_delivery SET state='delivered',ack_json='{}',"
                "ack_sha256=?,consumer_store_id='test-store' WHERE delivery_id=?",
                ("a" * 64, delivery["delivery_id"]),
            )
        with pytest.raises(sqlite3.DatabaseError, match="immutable"):
            connection.execute(
                "DELETE FROM quick_scan_result_delivery WHERE delivery_id=?",
                (delivery["delivery_id"],),
            )
        with pytest.raises(sqlite3.DatabaseError, match="immutable"):
            connection.execute(
                "UPDATE quick_scan_result_delivery_event SET event_type='blocked' "
                "WHERE delivery_id=?",
                (delivery["delivery_id"],),
            )
    store.apply_result_delivery_ack(work_id, _ack_for_package(package))
    with closing(store._connect()) as connection, connection:
        with pytest.raises(sqlite3.DatabaseError, match="ACK is immutable"):
            connection.execute(
                "UPDATE quick_scan_result_delivery SET ack_json='{}' WHERE delivery_id=?",
                (delivery["delivery_id"],),
            )


def test_schema_v4_upgrade_preserves_checkpoint_and_creates_delivery_ledger(tmp_path):
    store, item, checkpoint, clock = _checkpointed_work_item(tmp_path)
    with closing(store._connect()) as connection, connection:
        legacy_checkpoint_hash = _q10_reconstruct_old_schema(connection, 4)[item["work_item_id"]]
        connection.execute("DROP TABLE quick_scan_delivery_consumer_binding")
        connection.execute("DROP TABLE quick_scan_result_delivery_event")
        connection.execute("DROP TABLE quick_scan_result_delivery")
        # strip the v5/v6 objects too: this fixture must be a real v4 database
        for table in (
            "quick_scan_work_context",
            "quick_scan_standard_answer",
            "quick_scan_delivery_revision",
            "quick_scan_observation_context",
        ):
            connection.execute(f"DROP TABLE {table}")
        connection.execute("PRAGMA user_version=4")
    migrated = _store(tmp_path, clock)
    assert migrated.get_item(item["work_item_id"])["status"] == "result_ready"
    assert (
        migrated.get_answer_checkpoint(item["work_item_id"])["payload_sha256"]
        == legacy_checkpoint_hash
    )
    with closing(migrated._connect()) as connection:
        assert connection.execute("PRAGMA user_version").fetchone()[0] == SCHEMA_VERSION
        assert (
            connection.execute("SELECT COUNT(*) FROM quick_scan_result_delivery").fetchone()[0] == 0
        )


def _jr2_legacy_v6_delivery(tmp_path, state):
    """An explicit old-schema fixture; no historical ACK is target evidence."""
    store, item, checkpoint, clock = _checkpointed_work_item(tmp_path)
    wid = item["work_item_id"]
    package = _c06_package_for_checkpoint(checkpoint)
    ready = store.prepare_result_delivery(wid, package)
    ack = _ack_for_package(package)
    if state in {"rejected", "conflict"}:
        ack["status"] = state
        ack["error_code"] = (
            "missing_entity" if state == "rejected" else "immutable_key_hash_conflict"
        )
    with closing(store._connect()) as connection, connection:
        # Remove Q10 additions too so the JR2 fixture remains a real v6 schema.
        _q10_reconstruct_old_schema(connection, 6)
        for name in (
            "quick_scan_consumer_binding_insert_guard",
            "quick_scan_consumer_binding_no_update",
            "quick_scan_consumer_binding_no_delete",
            "quick_scan_delivery_consumer_guard",
        ):
            connection.execute(f"DROP TRIGGER IF EXISTS {name}")
        connection.execute("DROP TABLE IF EXISTS quick_scan_delivery_consumer_binding")
        connection.execute("PRAGMA user_version=6")
        if state == "send_uncertain":
            connection.execute(
                "UPDATE quick_scan_result_delivery SET state='send_uncertain' WHERE work_item_id=?",
                (wid,),
            )
            append_delivery_event(
                connection,
                ready["delivery_id"],
                "send_intent",
                old="ready",
                new="send_uncertain",
                now=clock[0],
            )
        elif state in {"delivered", "rejected", "conflict"}:
            connection.execute(
                "UPDATE quick_scan_result_delivery SET state=?,ack_json=?,ack_sha256=?,consumer_store_id=? WHERE work_item_id=?",
                (
                    state,
                    canonical_bytes(ack).decode("utf-8"),
                    canonical_sha256(ack),
                    ack["consumer"]["store_id"],
                    wid,
                ),
            )
            if state == "delivered":
                connection.execute(
                    "UPDATE work_item SET status='delivered' WHERE work_item_id=?",
                    (wid,),
                )
    return store, wid, ack, clock


@pytest.mark.parametrize("state", ["ready", "send_uncertain", "delivered", "rejected", "conflict"])
def test_jr2_v6_migration_never_learns_target_from_old_ack(tmp_path, state):
    store, wid, ack, clock = _jr2_legacy_v6_delivery(tmp_path, state)
    with closing(store._connect()) as connection:
        before = dict(
            connection.execute(
                "SELECT * FROM quick_scan_result_delivery WHERE work_item_id=?", (wid,)
            ).fetchone()
        )
    migrated = _store(tmp_path, clock)
    result = migrated.get_result_delivery(wid)
    assert result["consumer_binding"] is None
    for key in (
        "package_json",
        "package_sha256",
        "package_bytes_sha256",
        "delivery_key",
        "ack_json",
        "ack_sha256",
        "consumer_store_id",
        "state",
    ):
        assert result[key] == before[key]
    if state in {"delivered", "rejected", "conflict"}:
        assert migrated.apply_result_delivery_ack(wid, ack)["ack_json"] == before["ack_json"]
        with pytest.raises(ValueError, match="ready|terminal|binding"):
            migrated.bind_result_delivery_consumer(
                wid, ack["consumer"], source_ref="operator-config:synthetic-legacy"
            )
    else:
        with pytest.raises(ValueError, match="binding"):
            migrated.apply_result_delivery_ack(wid, ack)
        with pytest.raises(ValueError):
            migrated.begin_result_delivery(wid)
        assert migrated.get_result_delivery(wid)["state"] == state
        if state == "send_uncertain":
            with pytest.raises(ValueError, match="ready|send|binding"):
                migrated.bind_result_delivery_consumer(
                    wid, ack["consumer"], source_ref="operator-config:synthetic-legacy"
                )


@pytest.mark.parametrize("field", ["delivery_id", "revision_id", "revision", "package_id"])
def test_jr2_target_direct_insert_must_match_current_head_atomically(tmp_path, field):
    store, item, checkpoint, _ = _checkpointed_work_item(tmp_path)
    wid = item["work_item_id"]
    package = _c06_package_for_checkpoint(checkpoint)
    ready = store.prepare_result_delivery(wid, package)
    target = {
        "component": "StockWiki",
        "namespace": "quick_scan",
        "store_id": "stockwiki-test-store",
    }
    binding = store.bind_result_delivery_consumer(
        wid, target, source_ref="operator-config:synthetic-insert-guard"
    )
    with closing(store._connect()) as connection:
        original = dict(
            connection.execute("SELECT * FROM quick_scan_delivery_consumer_binding").fetchone()
        )
    package["producer"]["build_id"] = "synthetic-new-head-insert-guard"
    _readdress_c06_package(package)
    new_head = store.supersede_result_delivery(wid, package)
    with closing(store._connect()) as connection, connection:
        before = tuple(connection.iterdump())
        candidate = dict(original)
        if field == "delivery_id":
            candidate[field] = "DELIVERY_unrelated"
        elif field == "revision_id":
            candidate[field] = "REVISION_unrelated"
        elif field == "revision":
            candidate[field] = 2
        else:
            candidate[field] = new_head["package_id"]
        body = {key: value for key, value in binding.items() if key != "binding_sha256"}
        body[field] = candidate[field]
        candidate["binding_json"] = canonical_bytes(body).decode("utf-8")
        candidate["binding_sha256"] = canonical_sha256(body)
        columns = ",".join(candidate)
        placeholders = ",".join("?" for _ in candidate)
        with pytest.raises(sqlite3.DatabaseError, match="consumer binding"):
            connection.execute(
                f"INSERT INTO quick_scan_delivery_consumer_binding ({columns}) VALUES ({placeholders})",
                tuple(candidate.values()),
            )
        assert tuple(connection.iterdump()) == before
        assert (
            dict(
                connection.execute("SELECT * FROM quick_scan_delivery_consumer_binding").fetchone()
            )
            == original
        )
    assert store.get_result_delivery(wid)["consumer_binding"] is None


def test_jr2_target_binding_has_durable_database_tamper_guards(tmp_path):
    store, item, checkpoint, _ = _checkpointed_work_item(tmp_path)
    wid = item["work_item_id"]
    package = _c06_package_for_checkpoint(checkpoint)
    store.prepare_result_delivery(wid, package)
    target = {
        "component": "StockWiki",
        "namespace": "quick_scan",
        "store_id": "stockwiki-test-store",
    }
    binding = store.bind_result_delivery_consumer(
        wid, target, source_ref="operator-config:synthetic-test"
    )
    with closing(store._connect()) as connection, connection:
        with pytest.raises(sqlite3.DatabaseError, match="immutable"):
            connection.execute("UPDATE quick_scan_delivery_consumer_binding SET binding_json='{}'")
        with pytest.raises(sqlite3.DatabaseError, match="immutable"):
            connection.execute("DELETE FROM quick_scan_delivery_consumer_binding")
        forged = _ack_for_package(package, consumer=dict(target, store_id="qsobs_unrelated_target"))
        with pytest.raises(sqlite3.DatabaseError, match="consumer.*binding"):
            connection.execute(
                "UPDATE quick_scan_result_delivery SET state='delivered',ack_json=?,ack_sha256=?,consumer_store_id=? WHERE work_item_id=?",
                (
                    canonical_bytes(forged).decode("utf-8"),
                    canonical_sha256(forged),
                    forged["consumer"]["store_id"],
                    wid,
                ),
            )
    assert store.get_result_delivery(wid)["state"] == "ready"
    assert (
        _store(tmp_path, [1_800_000_000.0]).get_result_delivery(wid)["consumer_binding"] == binding
    )


def test_upgrade_publishes_schema_only_after_the_ordered_steps(tmp_path, monkeypatch):
    from src.storage.sqlite_engine import WriteSQLiteEngine
    from src.utils.quick_scan_work_store import SCHEMA_VERSION

    store, work_item_id, _, clock = _jr2_legacy_v6_delivery(tmp_path, "ready")
    original_connect = WriteSQLiteEngine.connect
    trace = []

    def traced_connect(engine):
        connection = original_connect(engine)
        connection.set_trace_callback(trace.append)
        return connection

    monkeypatch.setattr(WriteSQLiteEngine, "connect", traced_connect)
    migrated = _store(tmp_path, clock)
    statements = [statement.strip().upper() for statement in trace]
    version_assignments = [
        (index, statement)
        for index, statement in enumerate(statements)
        if statement.startswith("PRAGMA USER_VERSION=")
    ]
    assert len(version_assignments) == 1
    index, value = version_assignments[0]
    assert value == f"PRAGMA USER_VERSION={SCHEMA_VERSION}"
    assert statements[:index].count("BEGIN IMMEDIATE") == 1
    assert "COMMIT" in statements[index + 1 :]
    assert not any(
        statement.startswith(("ALTER ", "CREATE ", "DROP "))
        for statement in statements[index + 1 :]
    )
    assert migrated.path == store.path
    assert migrated.get_result_delivery(work_item_id)["state"] == "ready"


def test_jr2_failed_v7_migration_rolls_back_original_v6_schema(tmp_path, monkeypatch):
    store, wid, _, clock = _jr2_legacy_v6_delivery(tmp_path, "ready")
    with closing(store._connect()) as connection:
        before = tuple(connection.iterdump())
    with _deny_migration_action(
        monkeypatch, sqlite3.SQLITE_CREATE_TRIGGER, "quick_scan_delivery_consumer_guard"
    ):
        with pytest.raises(ValueError, match="consumer binding migration"):
            _store(tmp_path, clock)
    with closing(store._connect()) as connection:
        assert connection.execute("PRAGMA user_version").fetchone()[0] == 6
        assert tuple(connection.iterdump()) == before


# Canonical BIND UUID4 examples observed in the original StockWiki export.
# These are synthetic software-contract DTOs, not authenticated owner authority.
_CANONICAL_OWNER_BIND_REFS = (
    "BIND_e1eaa3ea-bf67-4732-b336-a96cdb4fbb81",
    "BIND_ac70739c-f427-4994-9736-c371bea886e7",
)


def _owner_uuid_identity_fixture(tmp_path):
    from src.runners.llm_runner import load_identity_snapshot

    path = tmp_path / "synthetic-stockwiki-identity.json"
    dto = {
        "object_type": "entity",
        "schema_version": "2.2.0",
        "payload": {
            "entity_id": "ENT_CANONICAL_BIND_SOFTWARE_FIXTURE",
            "identity_revision": 2,
            "identity_state": "verified",
            "listings": [{"source_binding_ref": ref} for ref in _CANONICAL_OWNER_BIND_REFS],
        },
    }
    path.write_text(json.dumps(dto, sort_keys=True), encoding="utf-8")
    return load_identity_snapshot(str(path), expected_entity_id=dto["payload"]["entity_id"])


def test_stockwiki_canonical_binding_snapshot_can_create_claim_without_rebinding(
    tmp_path,
):
    identity = _owner_uuid_identity_fixture(tmp_path)
    store = _store(tmp_path, [1_800_000_000.0])
    original = _created(store, **identity, scope_id=identity["entity_id"])
    lease = store.claim(original["work_item_id"], lease_seconds=60)
    assert lease is not None
    assert store.get_item(original["work_item_id"])["source_binding_refs_json"] == json.dumps(
        sorted(_CANONICAL_OWNER_BIND_REFS), separators=(",", ":")
    )
    reversed_anchor = _created(
        store,
        run_id="RUN_CANONICAL_SECOND",
        **{
            **identity,
            "source_binding_refs": list(reversed(identity["source_binding_refs"])),
            "source_binding_ref": identity["source_binding_refs"][1],
        },
        scope_id=identity["entity_id"],
    )
    assert reversed_anchor["work_item_id"] == original["work_item_id"]
    assert reversed_anchor["source_binding_ref"] == identity["source_binding_ref"]
    with pytest.raises(WorkConflictError):
        _created(
            store,
            **{**identity, "identity_snapshot_sha256": "0" * 64},
            scope_id=identity["entity_id"],
        )
    old = store.get_item(original["work_item_id"])
    assert old["status"] == "leased"
    assert old["lease_token"] == lease.lease_token
    assert old["identity_snapshot_sha256"] == identity["identity_snapshot_sha256"]
    changed_set = _created(
        store,
        **{**identity, "source_binding_refs": identity["source_binding_refs"][:1]},
        scope_id=identity["entity_id"],
    )
    assert changed_set["work_item_id"] != original["work_item_id"]
    assert store.get_item(original["work_item_id"])["status"] == "leased"


def test_stockwiki_canonical_binding_keeps_membership_duplicates_and_provisional_guards(
    tmp_path,
):
    refs = _CANONICAL_OWNER_BIND_REFS
    store = _store(tmp_path, [1_800_000_000.0])
    with pytest.raises(ValueError, match="unique"):
        _created(store, source_binding_ref=refs[0], source_binding_refs=(refs[0], refs[0]))
    with pytest.raises(ValueError, match="anchor"):
        _created(store, source_binding_ref=refs[0], source_binding_refs=(refs[1],))
    with pytest.raises(ValueError, match="provisional"):
        _created(
            store,
            identity_state="provisional",
            source_binding_ref=refs[0],
            source_binding_refs=refs,
        )
    mixed = _created(store, source_binding_refs=("BND_CN_002594", refs[0]))
    assert json.loads(mixed["source_binding_refs_json"]) == sorted(("BND_CN_002594", refs[0]))


@pytest.mark.parametrize(
    "ref",
    [
        "BIND_",
        "BIND_CN_002594",
        "BIND_route_ref",
        "BND_has-hyphens",
        "BIND_E1EAA3EA-BF67-4732-B336-A96CDB4FBB81",
        "BIND_e1eaa3eabf674732b336a96cdb4fbb8z",
        "BIND_e1eaa3ea-bf67-1732-b336-a96cdb4fbb81",
        "BIND_e1eaa3ea-bf67-5732-b336-a96cdb4fbb81",
        "BIND_e1eaa3ea-bf67-4732-7336-a96cdb4fbb81",
        "BIND_e1eaa3ea-bf67-4732-c336-a96cdb4fbb81",
        "BIND_e1eaa3ea-bf67-4732-b336-a96cdb4fbb8z",
        "BIND_e1eaa3ea-bf67-4732-b336-a96cdb4fbb81suffix",
        "BIND_e1eaa3ea-bf67-4732-b336-a96cdb4fbb81\n",
        " BIND_e1eaa3ea-bf67-4732-b336-a96cdb4fbb81",
    ],
)
def test_stockwiki_canonical_binding_rejects_nonproducer_spellings(tmp_path, ref):
    store = _store(tmp_path, [1_800_000_000.0])
    with pytest.raises(ValueError, match="source_binding_ref"):
        _created(store, source_binding_ref=ref, source_binding_refs=(ref,))


@pytest.mark.parametrize("bad_ref", ["BIND_not_uuid", "BIND_e1eaa3ea-bf67-4732-c336-a96cdb4fbb81"])
def test_stockwiki_canonical_binding_rejects_malformed_nonanchor_member(tmp_path, bad_ref):
    store = _store(tmp_path, [1_800_000_000.0])
    with pytest.raises(ValueError, match="source_binding_refs"):
        _created(store, source_binding_refs=("BND_CN_002594", bad_ref))


# Compact BIND hashes observed in real StockWiki G2b exports (Microsoft and
# Tencent). Only their ID spelling is reused in synthetic, isolated work tests;
# these tests never manufacture owner identity or financial authority.
_COMPACT_OWNER_BIND_REFS = (
    "BIND_bdcbad655ea67df3f9ded4c9b1bf836a",
    "BIND_a694d89adb8b4f1880b5cab2f56b3f6d",
)


@pytest.mark.parametrize("ref", _COMPACT_OWNER_BIND_REFS)
def test_stockwiki_compact_binding_creates_and_replays_without_id_rewriting(tmp_path, ref):
    store = _store(tmp_path, [1_800_000_000.0])
    first = _created(store, source_binding_ref=ref, source_binding_refs=(ref,))
    again = _created(
        store, run_id="RUN_COMPACT_REPLAY", source_binding_ref=ref, source_binding_refs=(ref,)
    )
    assert first["work_item_id"] == again["work_item_id"]
    assert first["source_binding_ref"] == ref
    assert first["source_binding_refs_json"] == json.dumps([ref], separators=(",", ":"))
    assert len(store.list_run_refs(first["work_item_id"])) == 2
    assert store.list_attempts(first["work_item_id"]) == []


def test_stockwiki_compact_binding_mixed_canonical_set_preserves_historical_spellings(tmp_path):
    store = _store(tmp_path, [1_800_000_000.0])
    refs = ("BND_CN_002594", _CANONICAL_OWNER_BIND_REFS[0], *_COMPACT_OWNER_BIND_REFS)
    first = _created(store, source_binding_refs=refs)
    reordered = _created(
        store,
        run_id="RUN_COMPACT_REORDER",
        source_binding_ref=refs[-1],
        source_binding_refs=tuple(reversed(refs)),
    )
    assert reordered["work_item_id"] == first["work_item_id"]
    assert reordered["source_binding_ref"] == "BND_CN_002594"
    assert json.loads(first["source_binding_refs_json"]) == sorted(refs)
    assert all(ref in first["source_binding_refs_json"] for ref in refs)


def test_stockwiki_compact_binding_keeps_different_entities_and_wrong_scope_distinct(tmp_path):
    store = _store(tmp_path, [1_800_000_000.0])
    rows = []
    for suffix, ref in zip(("FIRST", "SECOND"), _COMPACT_OWNER_BIND_REFS):
        entity = "ENT_COMPACT_" + suffix
        rows.append(
            _created(
                store,
                entity_id=entity,
                scope_id=entity,
                source_binding_ref=ref,
                source_binding_refs=(ref,),
            )
        )
    assert rows[0]["work_item_id"] != rows[1]["work_item_id"]
    assert {row["entity_id"] for row in rows} == {"ENT_COMPACT_FIRST", "ENT_COMPACT_SECOND"}
    before = store.path.read_bytes()
    with pytest.raises(ValueError, match="scope_id must equal"):
        _created(
            store,
            entity_id="ENT_COMPACT_FIRST",
            scope_id="ENT_COMPACT_SECOND",
            source_binding_ref=_COMPACT_OWNER_BIND_REFS[0],
            source_binding_refs=(_COMPACT_OWNER_BIND_REFS[0],),
        )
    with pytest.raises(ValueError, match="entity_id"):
        _created(
            store,
            entity_id="../../issuer",
            source_binding_ref=_COMPACT_OWNER_BIND_REFS[0],
            source_binding_refs=(_COMPACT_OWNER_BIND_REFS[0],),
        )
    assert store.path.read_bytes() == before


@pytest.mark.parametrize(
    "bad_ref",
    [
        "BIND_" + "a" * 31,
        "BIND_" + "a" * 33,
        "BIND_" + "a" * 161,
        "BIND_" + "A" * 32,
        "BIND_" + "a" * 31 + "g",
        "BIND_../" + "a" * 32,
        "BIND_" + "a" * 16 + "/" + "a" * 15,
        "BIND_" + "a" * 16 + "\\" + "a" * 15,
        "BIND_" + "a" * 32 + "\n",
        " BIND_" + "a" * 32,
        "BIND_" + "a" * 32 + "suffix",
        "BIND_opaque_unregistered_text",
    ],
)
def test_stockwiki_compact_binding_rejects_malformed_anchor_and_nonanchor_without_write(
    tmp_path, bad_ref
):
    store = _store(tmp_path, [1_800_000_000.0])
    before = store.path.read_bytes()
    with pytest.raises(ValueError, match="source_binding_ref"):
        _created(store, source_binding_ref=bad_ref, source_binding_refs=(bad_ref,))
    with pytest.raises(ValueError, match="source_binding_refs"):
        _created(store, source_binding_refs=("BND_CN_002594", bad_ref))
    assert store.path.read_bytes() == before


def test_stockwiki_compact_binding_keeps_duplicate_foreign_anchor_and_provisional_guards(tmp_path):
    store = _store(tmp_path, [1_800_000_000.0])
    first, second = _COMPACT_OWNER_BIND_REFS
    before = store.path.read_bytes()
    with pytest.raises(ValueError, match="unique"):
        _created(store, source_binding_ref=first, source_binding_refs=(first, first))
    with pytest.raises(ValueError, match="anchor"):
        _created(store, source_binding_ref=first, source_binding_refs=(second,))
    with pytest.raises(ValueError, match="provisional"):
        _created(
            store,
            identity_state="provisional",
            source_binding_ref=first,
            source_binding_refs=(first, second),
        )
    assert store.path.read_bytes() == before


@pytest.mark.parametrize("prepare", [False, True])
def test_release_unsent_preserves_work_and_fences_original_worker(tmp_path, prepare):
    clock = [1_800_000_000.0]
    store = _store(tmp_path, clock)
    work_id = _created(store)["work_item_id"]
    lease = store.claim(work_id, lease_seconds=3600)
    old_attempt = _prepared(store, work_id, lease) if prepare else None
    refs = store.list_run_refs(work_id)
    assert store.release_unsent(work_id, lease) == "pending"
    item = store.get_item(work_id)
    assert item["lease_epoch"] == lease.lease_epoch
    assert item["lease_token"] is None and item["lease_expires_at"] is None
    assert store.list_run_refs(work_id) == refs
    if old_attempt:
        assert store.list_attempts(work_id)[0]["phase"] == "abandoned_unsent"
        with pytest.raises(LeaseFencedError):
            store.mark_send_intent(work_id, lease, old_attempt["attempt_id"])
    with pytest.raises(LeaseFencedError):
        store.release_unsent(work_id, lease)
    next_lease = store.claim(work_id, lease_seconds=3600)
    assert next_lease.lease_epoch == lease.lease_epoch + 1
    before = store.get_item(work_id)
    with pytest.raises(LeaseFencedError):
        store.release_unsent(work_id, lease)
    assert store.get_item(work_id) == before
    attempt = _prepared(store, work_id, next_lease)
    assert (
        store.mark_send_intent(work_id, next_lease, attempt["attempt_id"]).attempt_id
        == attempt["attempt_id"]
    )
    assert any(e["event_type"] == "lease_released_unsent" for e in store.list_events(work_id))


@pytest.mark.parametrize("wrong", ["token", "epoch", "expired"])
def test_release_unsent_requires_exact_live_original_lease(tmp_path, wrong):
    clock = [1_800_000_000.0]
    store = _store(tmp_path, clock)
    work_id = _created(store)["work_item_id"]
    lease = store.claim(work_id, lease_seconds=60)
    if wrong == "token":
        lease = type(lease)("not-the-original-token", lease.lease_epoch)
    elif wrong == "epoch":
        lease = type(lease)(lease.lease_token, lease.lease_epoch + 1)
    else:
        clock[0] += 60
    before = store.get_item(work_id), store.list_events(work_id)
    with pytest.raises(LeaseFencedError):
        store.release_unsent(work_id, lease)
    assert (store.get_item(work_id), store.list_events(work_id)) == before


@pytest.mark.parametrize(
    "outcome", ["send_intent", "response_available", "confirmed_failure", "unknown"]
)
def test_release_unsent_never_releases_a_started_current_attempt(tmp_path, outcome):
    store = _store(tmp_path, [1_800_000_000.0])
    work_id = _created(store)["work_item_id"]
    lease = store.claim(work_id, lease_seconds=60)
    attempt = _prepared(store, work_id, lease)
    store.mark_send_intent(work_id, lease, attempt["attempt_id"])
    if outcome != "send_intent":
        fields = dict(outcome=outcome)
        if outcome == "response_available":
            fields.update(http_status_code=200, receipt_sha256="f" * 64)
        elif outcome == "confirmed_failure":
            fields.update(
                http_status_code=401,
                receipt_sha256="f" * 64,
                failure_category="authentication_rejected",
            )
        store.record_attempt_outcome(work_id, lease, attempt["attempt_id"], **fields)
    before = store.get_item(work_id), store.list_attempts(work_id), store.list_events(work_id)
    with pytest.raises((LeaseFencedError, WorkConflictError)):
        store.release_unsent(work_id, lease)
    assert (
        store.get_item(work_id),
        store.list_attempts(work_id),
        store.list_events(work_id),
    ) == before


def test_release_unsent_allows_older_known_refusal_without_rewriting_it(tmp_path):
    clock = [1_800_000_000.0]
    store = _store(tmp_path, clock)
    work_id = _created(store)["work_item_id"]
    lease = store.claim(work_id, lease_seconds=60)
    attempt = _prepared(store, work_id, lease)
    store.mark_send_intent(work_id, lease, attempt["attempt_id"])
    store.record_attempt_outcome(
        work_id,
        lease,
        attempt["attempt_id"],
        outcome="confirmed_failure",
        http_status_code=401,
        receipt_sha256="f" * 64,
        failure_category="authentication_rejected",
    )
    old = store.list_attempts(work_id)[0]
    clock[0] += 60
    assert store.recover_expired(work_id) == "pending"
    new_lease = store.claim(work_id, lease_seconds=60)
    assert new_lease.lease_epoch == 2
    assert store.release_unsent(work_id, new_lease) == "pending"
    assert store.list_attempts(work_id)[0] == old
    third_lease = store.claim(work_id, lease_seconds=60)
    assert third_lease.lease_epoch == 3
    assert store.release_unsent(work_id, third_lease) == "pending"


def test_release_unsent_and_real_send_transition_are_atomically_exclusive(tmp_path):
    from concurrent.futures import ThreadPoolExecutor
    from threading import Barrier

    clock = [1_800_000_000.0]
    original = _store(tmp_path, clock)
    work_id = _created(original)["work_item_id"]
    lease = original.claim(work_id, lease_seconds=60)
    attempt = _prepared(original, work_id, lease)
    releasing, sending = _store(tmp_path, clock), _store(tmp_path, clock)
    barrier = Barrier(2)

    def act(store, operation):
        barrier.wait(timeout=5)
        try:
            if operation == "released":
                store.release_unsent(work_id, lease)
            else:
                store.mark_send_intent(work_id, lease, attempt["attempt_id"])
            return operation
        except (LeaseFencedError, WorkConflictError):
            return "blocked"

    with ThreadPoolExecutor(max_workers=2) as pool:
        futures = [pool.submit(act, releasing, "released"), pool.submit(act, sending, "sent")]
        outcomes = {future.result(timeout=15) for future in futures}
    item = original.get_item(work_id)
    physical = original.list_attempts(work_id)[0]
    if outcomes == {"released", "blocked"}:
        assert item["status"] == "pending" and physical["phase"] == "abandoned_unsent"
    else:
        assert outcomes == {"sent", "blocked"}
        assert item["status"] == "leased" and physical["phase"] == "send_intent"


@pytest.mark.parametrize("settled", [False, True])
def test_release_unsent_preserves_older_refusal_budget_and_blocks_unsettled(tmp_path, settled):
    clock = [1_800_000_000.0]
    store = _store(tmp_path, clock)
    work_id = _created(store)["work_item_id"]
    policy = {
        "configured": True,
        "policy_id": "unsent-test",
        "policy_version": "unsent-test@1",
        "budget": {"currency": "USD", "max_cost": 2, "max_requests": 2, "max_cost_per_attempt": 1},
        "cost_policy": {
            "pricing_basis": "user_cap",
            "pricing_ref": None,
            "reserve_before_dispatch": True,
            "unknown_actual_cost_action": "retain_reservation_and_pause",
        },
        "dispatch": {"max_in_flight_total": 1},
        "quota_groups": [{"id": "test", "max_in_flight": 1}],
        "routes": [
            {
                "id": "route-1",
                "provider_config_ref": "mimo",
                "model": "mimo-v2.6-flash",
                "quota_group": "test",
                "max_in_flight": 1,
                "eligible": True,
            }
        ],
    }
    store.configure_quick_scan_budget(policy)
    old_lease = store.claim(work_id, lease_seconds=60)
    attempt = _prepared(store, work_id, old_lease)
    store.mark_send_intent(
        work_id,
        old_lease,
        attempt["attempt_id"],
        budget_policy=policy,
        budget_route=dict(
            route_id="route-1",
            provider="mimo",
            model_requested="mimo-v2.6-flash",
            quota_group="test",
        ),
    )
    cost = dict(actual_cost=0, cost_source_ref="synthetic zero cost") if settled else {}
    store.record_attempt_outcome(
        work_id,
        old_lease,
        attempt["attempt_id"],
        outcome="confirmed_failure",
        http_status_code=401,
        receipt_sha256="f" * 64,
        failure_category="authentication_rejected",
        **cost,
    )
    clock[0] += 60
    assert store.recover_expired(work_id) == "pending"
    current = store.claim(work_id, lease_seconds=60)
    before = store.get_quick_scan_budget_status("unsent-test")
    if settled:
        assert store.release_unsent(work_id, current) == "pending"
    else:
        with pytest.raises(WorkConflictError, match="no sent or received"):
            store.release_unsent(work_id, current)
        assert store.get_item(work_id)["status"] == "leased"
    assert store.get_quick_scan_budget_status("unsent-test") == before


@pytest.mark.parametrize(
    "release,prepare", [(True, False), (True, True), (False, False), (False, True)]
)
def test_released_unsent_classification_reads_original_events_without_writes(
    tmp_path, release, prepare
):
    clock = [1_800_000_000.0]
    store = _store(tmp_path, clock)
    work_id = _created(store)["work_item_id"]
    assert store.is_released_unsent(work_id) is True  # Fresh epoch zero has no request.
    lease = store.claim(work_id, lease_seconds=60)
    if prepare:
        _prepared(store, work_id, lease)
    assert store.is_released_unsent(work_id) is False
    if release:
        store.release_unsent(work_id, lease)
    else:
        clock[0] += 60
        assert store.recover_expired(work_id) == "pending"
    before = store.path.read_bytes(), store.list_events(work_id), store.list_attempts(work_id)
    assert store.is_released_unsent(work_id) is True
    assert store.is_released_unsent(work_id) is True
    assert (
        store.path.read_bytes(),
        store.list_events(work_id),
        store.list_attempts(work_id),
    ) == before
    new_lease = store.claim(work_id, lease_seconds=60)
    assert new_lease.lease_epoch == lease.lease_epoch + 1
    assert store.is_released_unsent(work_id) is False


def test_released_unsent_missing_work_and_prior_sent_history_are_not_unsent(tmp_path):
    clock = [1_800_000_000.0]
    store = _store(tmp_path, clock)
    assert store.is_released_unsent("WORK_missing") is False
    work_id = _created(store)["work_item_id"]
    lease = store.claim(work_id, lease_seconds=60)
    attempt = _prepared(store, work_id, lease)
    store.mark_send_intent(work_id, lease, attempt["attempt_id"])
    store.record_attempt_outcome(
        work_id,
        lease,
        attempt["attempt_id"],
        outcome="confirmed_failure",
        http_status_code=401,
        receipt_sha256="f" * 64,
        failure_category="authentication_rejected",
    )
    clock[0] += 60
    assert store.recover_expired(work_id) == "pending"
    assert store.is_released_unsent(work_id) is False
    fresh = store.claim(work_id, lease_seconds=60)
    assert store.release_unsent(work_id, fresh) == "pending"
    assert store.is_released_unsent(work_id) is False


@pytest.mark.parametrize("outcome", ["send_intent", "response_available", "unknown"])
def test_released_unsent_old_release_does_not_override_actual_send(tmp_path, outcome):
    store = _store(tmp_path, [1_800_000_000.0])
    work_id = _created(store)["work_item_id"]
    old_lease = store.claim(work_id, lease_seconds=60)
    store.release_unsent(work_id, old_lease)
    assert store.is_released_unsent(work_id) is True
    lease = store.claim(work_id, lease_seconds=60)
    attempt = _prepared(store, work_id, lease)
    store.mark_send_intent(work_id, lease, attempt["attempt_id"])
    if outcome != "send_intent":
        fields = dict(outcome=outcome)
        if outcome == "response_available":
            fields.update(http_status_code=200, receipt_sha256="f" * 64)
        store.record_attempt_outcome(work_id, lease, attempt["attempt_id"], **fields)
    assert store.is_released_unsent(work_id) is False


def test_released_unsent_read_snapshot_does_not_authorize_a_later_claim(tmp_path, monkeypatch):
    from concurrent.futures import ThreadPoolExecutor
    from threading import Event

    clock = [1_800_000_000.0]
    store = _store(tmp_path, clock)
    with closing(sqlite3.connect(store.path)) as connection:
        assert connection.execute("PRAGMA journal_mode=WAL").fetchone()[0] == "wal"
    writer = _store(tmp_path, clock)
    work_id = _created(store)["work_item_id"]
    lease = store.claim(work_id, lease_seconds=60)
    store.release_unsent(work_id, lease)
    read_started, may_finish = Event(), Event()
    original = store._unsent_release_blocked

    def pause(connection, item, *, pure_history=False):
        read_started.set()
        assert may_finish.wait(5)
        return original(connection, item, pure_history=pure_history)

    monkeypatch.setattr(store, "_unsent_release_blocked", pause)
    with ThreadPoolExecutor(max_workers=1) as pool:
        reading = pool.submit(store.is_released_unsent, work_id)
        try:
            assert read_started.wait(5)
            newer = writer.claim(work_id, lease_seconds=60)
            assert newer is not None
        finally:
            may_finish.set()
        assert reading.result(timeout=10) is True
    assert store.get_item(work_id)["status"] == "leased"
    assert store.claim(work_id, lease_seconds=60) is None
    assert store.is_released_unsent(work_id) is False


def test_fresh_unclaimed_work_is_read_only_proven_unsent(tmp_path):
    store = _store(tmp_path, [1_800_000_000.0])
    work_id = _created(store)["work_item_id"]
    before = store.path.read_bytes(), store.list_events(work_id)
    assert store.get_item(work_id)["lease_epoch"] == 0
    assert store.list_attempts(work_id) == []
    assert store.is_released_unsent(work_id) is True
    assert (store.path.read_bytes(), store.list_events(work_id)) == before
    lease = store.claim(work_id, lease_seconds=60)
    assert store.is_released_unsent(work_id) is False
    assert lease.lease_epoch == 1


def test_long_visible_reason_is_preserved_through_original_checkpoint(tmp_path):
    from src.core.models import serialize_answer_for_exchange

    store = _store(tmp_path, [1_800_000_000.0])
    item = _created(store)
    lease, attempt, receipt = _successful_search_attempt(store, item["work_item_id"])
    reason = ("Full business analysis. " * 300).rstrip()
    answer = _answer_for(item, description=reason)
    assert serialize_answer_for_exchange(item["question_id"], answer)["description"] == reason
    checkpoint = store.save_answer_checkpoint(
        item["work_item_id"], lease, attempt["attempt_id"], answer=answer, execution_receipt=receipt
    )
    assert checkpoint["payload"]["answer"]["description"] == reason
    assert store.get_answer_checkpoint(item["work_item_id"]) == checkpoint
