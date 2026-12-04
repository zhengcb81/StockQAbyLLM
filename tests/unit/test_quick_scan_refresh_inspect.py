"""Preview reads the original ledger without creating, upgrading or reserving."""

import hashlib
import sqlite3
from contextlib import closing

import pytest

from src.utils.quick_scan_refresh_inspect import ReadOnlyWorkView, inspect_refresh
from src.utils.quick_scan_work_store import QuickScanWorkStore
from tests.unit.test_quick_scan_budget import _policy, _reserve
from tests.unit.test_quick_scan_work_store import _created


def setup(tmp_path):
    ledger = QuickScanWorkStore(tmp_path / "ledger.sqlite")
    policy = _policy()
    normalized = ledger.configure_quick_scan_budget(policy)
    item = _created(ledger)
    route = policy["routes"][0]
    request = dict(
        entity_id="ENT_BYD",
        question_ids=["IQS_05"],
        scope_bindings={"IQS_05": dict(scope="entity", scope_id="ENT_BYD")},
        policy_id=normalized["policy_id"],
        route_id=route["id"],
        provider_config_ref=route["provider_config_ref"],
        model=route["model"],
    )
    return ledger, request, item, policy


def test_inspection_uses_original_pending_work_and_durable_budget_without_writes(tmp_path):
    ledger, request, item, policy = setup(tmp_path)
    before = ledger.path.read_bytes()
    result = inspect_refresh(ledger.path, request, policy=policy)
    assert result["work_items"]["IQS_05"]["work_item_id"] == item["work_item_id"]
    assert result["work_items"]["IQS_05"]["status"] == "pending"
    assert result["quote"]["max_http_requests"] > 0
    assert result["quote"]["budget_available"] is True
    assert result["API_requests"] == 0
    assert ledger.path.read_bytes() == before


@pytest.mark.parametrize(
    "fault",
    [
        "missing",
        "unknown-schema",
        "schema-tamper",
        "wrong-model",
        "wrong-scope",
        "unknown-policy",
        "unexpected-key",
    ],
)
def test_unknown_or_changed_state_is_refused_without_initialization(tmp_path, fault):
    ledger, request, item, policy = setup(tmp_path)
    if fault == "missing":
        ledger.path.unlink()
    elif fault in {"unknown-schema", "schema-tamper"}:
        with closing(sqlite3.connect(ledger.path)) as con:
            if fault == "unknown-schema":
                con.execute("PRAGMA user_version=999")
            else:
                con.execute("DROP TRIGGER answer_checkpoint_no_update")
            con.commit()
    elif fault == "wrong-model":
        request["model"] = "other-model"
    elif fault == "wrong-scope":
        request["scope_bindings"]["IQS_05"]["scope_id"] = "ENT_OTHER"
    elif fault == "unknown-policy":
        request["policy_id"] = "unknown"
    else:
        request["confirmed"] = True
    before = ledger.path.read_bytes() if ledger.path.exists() else None
    with pytest.raises((ValueError, KeyError)):
        inspect_refresh(ledger.path, request, policy=policy)
    assert (ledger.path.read_bytes() if ledger.path.exists() else None) == before


def test_read_only_connection_refuses_actual_sql_update(tmp_path):
    ledger, request, item, policy = setup(tmp_path)
    view = ReadOnlyWorkView(ledger.path)
    with closing(view.connect()) as con:
        with pytest.raises(sqlite3.OperationalError):
            con.execute("DELETE FROM work_item")


def test_borrowed_transaction_connection_is_read_only_and_does_not_leak_raw_handle(tmp_path):
    ledger, request, item, policy = setup(tmp_path)
    before = ledger.path.read_bytes()
    connection = sqlite3.connect(ledger.path)
    connection.execute("BEGIN")
    view = ReadOnlyWorkView.from_transaction(ledger.path, connection)
    borrowed = view.connect()
    try:
        assert borrowed.execute("SELECT count(*) FROM work_item").fetchone()[0] == 1
        assert not hasattr(borrowed, "connection")
        assert not hasattr(borrowed, "commit")
        assert connection.execute("PRAGMA query_only").fetchone()[0] == 1
        with pytest.raises(sqlite3.OperationalError, match="read.?only"):
            borrowed.execute("CREATE TABLE should_not_exist(id INTEGER)")
    finally:
        borrowed.close()
        assert connection.execute("PRAGMA query_only").fetchone()[0] == 0
        connection.rollback()
        connection.close()
    assert ledger.path.read_bytes() == before


def test_borrowed_transaction_cannot_disable_read_only_mode_or_mutate_with_cte(tmp_path):
    ledger, request, item, policy = setup(tmp_path)
    before = ledger.path.read_bytes()
    connection = sqlite3.connect(ledger.path)
    connection.execute("BEGIN")
    view = ReadOnlyWorkView.from_transaction(ledger.path, connection)
    borrowed = view.connect()
    try:
        with pytest.raises(sqlite3.OperationalError, match="read-only view"):
            borrowed.execute("PRAGMA query_only=OFF")
        with pytest.raises(sqlite3.OperationalError, match="readonly|read.only"):
            borrowed.execute(
                "WITH target AS (SELECT work_item_id FROM work_item) "
                "UPDATE work_item SET question_id='MUTATED' "
                "WHERE work_item_id IN (SELECT work_item_id FROM target)"
            )
    finally:
        borrowed.close()
        connection.rollback()
        connection.close()
    assert ledger.path.read_bytes() == before


def test_owned_read_only_connection_exposes_no_raw_connection_or_write_methods(tmp_path):
    ledger, request, item, policy = setup(tmp_path)
    before = ledger.path.read_bytes()
    view = ReadOnlyWorkView(ledger.path)
    connection = view.connect()
    try:
        assert connection.execute("SELECT count(*) FROM work_item").fetchone()[0] == 1
        connection.execute("BEGIN")
        assert connection.in_transaction
        assert not hasattr(connection, "connection")
        assert not hasattr(connection, "commit")
        with pytest.raises(sqlite3.OperationalError, match="read-only view"):
            connection.execute("BEGIN IMMEDIATE")
        with pytest.raises(sqlite3.OperationalError, match="read-only view"):
            connection.execute("PRAGMA query_only=OFF")
        with pytest.raises(sqlite3.OperationalError):
            connection.execute("DELETE FROM work_item")
    finally:
        connection.close()
    assert ledger.path.read_bytes() == before


def test_inspection_reader_has_no_writer_surface_and_reads_durable_budget(tmp_path):
    ledger, request, item, policy = setup(tmp_path)
    before = ledger.path.read_bytes()
    view = ReadOnlyWorkView(ledger.path)

    assert view.get_item(item["work_item_id"]) == ledger.get_item(item["work_item_id"])
    assert view.get_quick_scan_budget_status(request["policy_id"]) == (
        ledger.get_quick_scan_budget_status(request["policy_id"])
    )
    with closing(view.connect()) as connection:
        assert connection.execute("PRAGMA query_only").fetchone()[0] == 1
        with pytest.raises(sqlite3.OperationalError, match="readonly|read.only"):
            connection.execute(
                "WITH target AS (SELECT work_item_id FROM work_item) "
                "DELETE FROM work_item WHERE work_item_id IN (SELECT work_item_id FROM target)"
            )

    assert ledger.path.read_bytes() == before
    assert not isinstance(view, QuickScanWorkStore)
    for method in (
        "claim",
        "create_or_attach",
        "record_event",
        "transaction",
        "for_existing_ledger",
    ):
        assert method not in dir(view)
        assert not hasattr(view, method)


def test_inspection_borrows_exact_uncommitted_row_without_seizing_writer(tmp_path):
    ledger, request, item, policy = setup(tmp_path)
    work_id = item["work_item_id"]
    before = ledger.path.read_bytes()
    with closing(ledger.connect()) as connection:
        connection.execute("BEGIN IMMEDIATE")
        connection.execute(
            "UPDATE work_item SET status='uncertain' WHERE work_item_id=?", (work_id,)
        )
        try:
            view = ReadOnlyWorkView.from_transaction(ledger.path, connection)
            assert view.get_item(work_id)["status"] == "uncertain"
            assert ReadOnlyWorkView(ledger.path).get_item(work_id)["status"] == "pending"
            assert connection.in_transaction
            assert connection.execute("PRAGMA query_only").fetchone()[0] == 0
            connection.execute(
                "UPDATE work_item SET status='pending' WHERE work_item_id=?", (work_id,)
            )
        finally:
            connection.rollback()
    assert ledger.path.read_bytes() == before


@pytest.mark.parametrize("sql", ["COMMIT", "ROLLBACK", "END"])
def test_inspection_cannot_finish_the_original_writers_transaction(tmp_path, sql):
    ledger, _, item, _ = setup(tmp_path)
    work_id = item["work_item_id"]
    before = ledger.path.read_bytes()
    with closing(ledger.connect()) as write_owner:
        write_owner.execute("BEGIN IMMEDIATE")
        write_owner.execute(
            "UPDATE work_item SET status='uncertain' WHERE work_item_id=?", (work_id,)
        )
        try:
            reader = ReadOnlyWorkView.from_transaction(ledger.path, write_owner)
            with closing(reader.connect()) as connection:
                with pytest.raises(sqlite3.OperationalError, match="read-only view"):
                    connection.execute(sql)
                with closing(connection.cursor()) as cursor:
                    with pytest.raises(sqlite3.OperationalError, match="read-only view"):
                        cursor.execute(sql)
            assert write_owner.in_transaction
            assert reader.get_item(work_id)["status"] == "uncertain"
        finally:
            write_owner.rollback()
    assert ledger.path.read_bytes() == before


def test_closed_loan_cursor_and_overlapping_loan_cannot_write(tmp_path):
    ledger, _, item, _ = setup(tmp_path)
    before = ledger.path.read_bytes()
    with closing(ledger.connect()) as write_owner:
        write_owner.execute("BEGIN IMMEDIATE")
        with closing(
            ReadOnlyWorkView.from_transaction(ledger.path, write_owner).connect()
        ) as first:
            with closing(first.cursor()) as stale:
                with closing(
                    ReadOnlyWorkView.from_transaction(ledger.path, write_owner).connect()
                ) as second:
                    first.close()
                    with pytest.raises(sqlite3.ProgrammingError, match="closed"):
                        stale.execute("SELECT * FROM work_item")
                    with pytest.raises(sqlite3.OperationalError, match="readonly|read.only"):
                        second.execute(
                            "WITH target AS (SELECT work_item_id FROM work_item) "
                            "DELETE FROM work_item WHERE work_item_id IN (SELECT work_item_id FROM target)"
                        )
                    assert second.execute("SELECT work_item_id FROM work_item").fetchone()[0] == (
                        item["work_item_id"]
                    )
        assert write_owner.execute("PRAGMA query_only").fetchone()[0] == 0
        assert write_owner.in_transaction
        write_owner.rollback()
    assert ledger.path.read_bytes() == before


def test_read_connection_does_not_export_raw_owner_handle(tmp_path):
    ledger, _, _, _ = setup(tmp_path)
    with closing(ledger.connect()) as write_owner:
        write_owner.execute("BEGIN IMMEDIATE")
        with closing(ReadOnlyWorkView.from_transaction(ledger.path, write_owner).connect()) as port:
            assert not hasattr(port, "_read_owner_connection")
            assert not hasattr(port.cursor(), "connection")
        assert write_owner.in_transaction
        write_owner.rollback()


def test_nested_read_loan_cannot_outlive_parent_or_close_real_write_owner(tmp_path):
    ledger, _, item, _ = setup(tmp_path)
    work_id = item["work_item_id"]
    before = ledger.path.read_bytes()
    with closing(ledger.connect()) as write_owner:
        write_owner.execute("BEGIN IMMEDIATE")
        write_owner.execute(
            "UPDATE work_item SET status='uncertain' WHERE work_item_id=?", (work_id,)
        )
        with closing(
            ReadOnlyWorkView.from_transaction(ledger.path, write_owner).connect()
        ) as parent:
            view = ReadOnlyWorkView.from_transaction(ledger.path, parent)
            with closing(view.connect()) as child:
                assert view.get_item(work_id)["status"] == "uncertain"
            assert parent.in_transaction

            with closing(view.connect()) as child:
                assert child.execute("SELECT status FROM work_item").fetchone()[0] == "uncertain"
                parent.close()
                with pytest.raises(sqlite3.ProgrammingError, match="closed"):
                    child.execute("SELECT status FROM work_item")
                with pytest.raises(sqlite3.ProgrammingError, match="closed"):
                    view.get_item(work_id)
        assert write_owner.in_transaction
        assert write_owner.execute("PRAGMA query_only").fetchone()[0] == 0
        write_owner.execute(
            "UPDATE work_item SET status='pending' WHERE work_item_id=?", (work_id,)
        )
        write_owner.rollback()
    assert ledger.path.read_bytes() == before


@pytest.mark.parametrize(
    "operation",
    [
        pytest.param(lambda c: c.fetchone(), id="fetchone"),
        pytest.param(lambda c: c.fetchmany(), id="fetchmany"),
        pytest.param(lambda c: c.fetchmany(1), id="fetchmany-explicit-size"),
        pytest.param(lambda c: c.fetchall(), id="fetchall"),
        pytest.param(iter, id="iter"),
        pytest.param(next, id="next"),
        pytest.param(lambda c: c.description, id="description"),
        pytest.param(lambda c: c.rowcount, id="rowcount"),
        pytest.param(lambda c: c.lastrowid, id="lastrowid"),
    ],
)
def test_cursor_cannot_read_after_loan_closes_even_while_write_owner_lives(tmp_path, operation):
    ledger, _, _, _ = setup(tmp_path)
    with closing(ledger.connect()) as write_owner:
        write_owner.execute("BEGIN IMMEDIATE")
        with closing(ReadOnlyWorkView.from_transaction(ledger.path, write_owner).connect()) as port:
            with closing(port.execute("SELECT status FROM work_item")) as cursor:
                port.close()
                with pytest.raises(sqlite3.ProgrammingError, match="closed"):
                    operation(cursor)
        assert write_owner.in_transaction
        write_owner.rollback()


def test_read_only_view_exposes_queries_and_no_writer_factory_methods(tmp_path):
    ledger, request, item, policy = setup(tmp_path)
    view = ReadOnlyWorkView(ledger.path)
    assert callable(view.response_for_checkpoint)
    assert callable(view.response_record)
    assert callable(view.checkpoint_record)
    for name in ("claim", "create_or_attach", "record_event", "transaction", "for_existing_ledger"):
        with pytest.raises(AttributeError, match=name):
            getattr(view, name)


def test_readonly_inspection_does_not_rescan_unrelated_record_tables(tmp_path, monkeypatch):
    ledger, request, item, policy = setup(tmp_path)
    statements = []
    original = sqlite3.connect

    def traced(*args, **kwargs):
        connection = original(*args, **kwargs)
        connection.set_trace_callback(statements.append)
        return connection

    monkeypatch.setattr(sqlite3, "connect", traced)
    before = ledger.path.read_bytes()
    result = inspect_refresh(ledger.path, request, policy=policy)
    assert result["work_items"]["IQS_05"]["work_item_id"] == item["work_item_id"]
    normalized = [" ".join(sql.upper().split()) for sql in statements]
    assert not any(
        "PRAGMA QUICK_CHECK" in sql or "PRAGMA FOREIGN_KEY_CHECK" in sql for sql in normalized
    )
    assert not any(
        "FROM QUICK_SCAN_RESULT_DELIVERY" in sql
        or "FROM QUICK_SCAN_STANDARD_ANSWER" in sql
        or "FROM QUICK_SCAN_OBSERVATION_CONTEXT" in sql
        for sql in normalized
    )
    assert any("SQLITE_MASTER" in sql for sql in normalized)
    assert any("QUICK_SCAN_BUDGET_POLICY WHERE POLICY_ID" in sql for sql in normalized)
    assert ledger.path.read_bytes() == before


def test_unrelated_bad_history_is_for_deep_audit_not_every_preview(tmp_path):
    ledger, request, item, policy = setup(tmp_path)
    # Only this disposable database is corrupted. SQL layout is untouched and
    # the unrelated orphan context is not used by the requested pending item.
    with closing(sqlite3.connect(ledger.path)) as connection:
        connection.execute(
            "INSERT INTO quick_scan_observation_context VALUES (?,?,?)", ("e" * 64, "{broken", 1.0)
        )
        connection.commit()
    before = ledger.path.read_bytes()
    result = inspect_refresh(ledger.path, request, policy=policy)
    assert result["work_items"]["IQS_05"]["work_item_id"] == item["work_item_id"]
    # The default writer/explicit audit entry retains the complete historical
    # record validation and still reports the corruption.
    with closing(sqlite3.connect(ledger.path)) as connection:
        connection.row_factory = sqlite3.Row
        with pytest.raises(ValueError, match="stored context is not valid JSON"):
            QuickScanWorkStore._validate_schema(connection)
    assert ledger.path.read_bytes() == before


def test_preview_reloads_current_reservation_instead_of_caching_budget(tmp_path):
    ledger, request, item, policy = setup(tmp_path)
    before = inspect_refresh(ledger.path, request, policy=policy)
    _reserve(ledger, policy, "fixture-reservation-after-first-preview")
    recorded = ledger.path.read_bytes()
    after = inspect_refresh(ledger.path, request, policy=policy)
    assert after["quote"]["max_cost_micros"] < before["quote"]["max_cost_micros"]
    assert (
        before["quote"]["budget_available"] is True and after["quote"]["budget_available"] is False
    )
    assert after["quote"]["budget_state_sha256"] != before["quote"]["budget_state_sha256"]
    assert ledger.path.read_bytes() == recorded


def test_public_continuation_snapshot_is_atomic_readonly_and_detached(tmp_path, monkeypatch):
    ledger, request, item, policy = setup(tmp_path)
    with closing(sqlite3.connect(ledger.path)) as writer:
        writer.execute("PRAGMA journal_mode=WAL")
    original = ReadOnlyWorkView.get_owner_refresh_binding
    observed = []
    read_views = []

    def concurrent_change(view, work_id):
        read_views.append(view)
        # A separate committed writer changes the row between the two reads.
        with closing(sqlite3.connect(ledger.path)) as writer:
            writer.execute("UPDATE work_item SET status='failed' WHERE work_item_id=?", (work_id,))
            writer.commit()
        with closing(view.connect()) as reader:
            observed.append(
                reader.execute(
                    "SELECT status FROM work_item WHERE work_item_id=?", (work_id,)
                ).fetchone()[0]
            )
            assert reader.in_transaction
            with pytest.raises(sqlite3.OperationalError):
                reader.execute("DELETE FROM work_item")
        return original(view, work_id)

    monkeypatch.setattr(ReadOnlyWorkView, "get_owner_refresh_binding", concurrent_change)
    view = ReadOnlyWorkView(ledger.path)
    rows = view.continuation_binding_snapshot(
        entity_id=request["entity_id"],
        question_ids=request["question_ids"],
        scope_bindings=request["scope_bindings"],
    )
    assert rows["IQS_05"]["work"]["status"] == "pending"
    assert rows["IQS_05"]["binding_record"] is None
    assert observed == ["pending"]
    with closing(read_views[0].connect()) as connection:
        assert not connection.in_transaction
    # Once the snapshot closes, the committed finished row is naturally skipped.
    assert (
        view.continuation_binding_snapshot(
            entity_id=request["entity_id"],
            question_ids=request["question_ids"],
            scope_bindings=request["scope_bindings"],
        )
        == {}
    )


def test_public_snapshot_failure_closes_original_transaction(tmp_path, monkeypatch):
    ledger, request, item, policy = setup(tmp_path)
    view = ReadOnlyWorkView(ledger.path)
    before = ledger.path.read_bytes()

    read_views = []

    def broken(snapshot, work_id):
        read_views.append(snapshot)
        raise ValueError("binding corruption")

    with monkeypatch.context() as patch:
        patch.setattr(ReadOnlyWorkView, "get_owner_refresh_binding", broken)
        with pytest.raises(ValueError, match="binding corruption"):
            view.continuation_binding_snapshot(
                entity_id=request["entity_id"],
                question_ids=request["question_ids"],
                scope_bindings=request["scope_bindings"],
            )
    with closing(read_views[0].connect()) as connection:
        assert not connection.in_transaction
    assert ledger.path.read_bytes() == before
    assert (
        view.continuation_binding_snapshot(
            entity_id=request["entity_id"],
            question_ids=request["question_ids"],
            scope_bindings=request["scope_bindings"],
        )["IQS_05"]["work"]["status"]
        == "pending"
    )


def test_public_original_action_reader_uses_native_journal_without_writes(tmp_path):
    # Original synthetic journal metadata, not a new owner/consent positive.
    from src.utils.quick_scan_refresh_admission_journal import read_record
    from tests.unit.test_quick_scan_refresh_admission_journal import action, register

    ledger = QuickScanWorkStore(tmp_path / "original-action.sqlite")
    registered = register(ledger)
    confirmation_id = action()["confirmation_id"]
    with closing(sqlite3.connect(ledger.path)) as connection:
        connection.row_factory = sqlite3.Row
        expected = read_record(connection, confirmation_id)
    before = ledger.path.read_bytes()
    files = sorted(p.name for p in tmp_path.iterdir())
    view = ReadOnlyWorkView(ledger.path)
    observed = view.get_registered_refresh_action(confirmation_id)
    assert observed == expected and observed["receipt"] == registered
    assert view.get_registered_refresh_action("rc1_" + "0" * 64) is None
    observed["receipt"]["items"].clear()
    assert view.get_registered_refresh_action(confirmation_id) == expected
    assert ledger.path.read_bytes() == before
    assert sorted(p.name for p in tmp_path.iterdir()) == files


def test_cold_refresh_and_owner_controls_restore_paid_original_without_workstore(tmp_path):
    import json
    import subprocess
    import sys

    from tests.unit.test_quick_scan_known_outcome import immutable
    from tests.unit.test_unusable_checkpoint_retry import controlled_successor_fixture

    ledger, _, old, decision, _, _, policy = controlled_successor_fixture(tmp_path)
    qid = old["question_id"]
    query = {
        "entity_id": old["entity_id"],
        "question_ids": [qid],
        "scope_bindings": {qid: {"scope": old["scope"], "scope_id": old["scope_id"]}},
    }
    route = policy["routes"][0]
    request = dict(
        query,
        policy_id=policy["policy_id"],
        route_id=route["id"],
        provider_config_ref=route["provider_config_ref"],
        model=route["model"],
    )
    query_file = tmp_path / "query.json"
    query_file.write_text(json.dumps(query), encoding="utf-8")
    policy_file = tmp_path / "policy.json"
    policy_file.write_text(json.dumps(policy), encoding="utf-8")

    physical_before = immutable(ledger)
    budget_before = ledger.get_quick_scan_budget_status(policy["policy_id"])
    database_before = ledger.path.read_bytes()
    assert (
        budget_before["spent_micros"]
        == decision["request"]["physical"]["actual_cost_micros"]
        == 20000
    )
    assert budget_before["requests"] == 1

    command = """
import importlib.abc
import json
import socket
import sqlite3
import sys

class BlockWriteOwners(importlib.abc.MetaPathFinder):
    def find_spec(self, fullname, path=None, target=None):
        if fullname == 'src.utils.quick_scan_work_store' or fullname.startswith('src.providers'):
            raise AssertionError('refresh loaded a write-side dependency: ' + fullname)

connect = sqlite3.connect
def read_only(database, *args, **kwargs):
    if database != ':memory:':
        assert kwargs.get('uri') and str(database).endswith('?mode=ro'), database
    return connect(database, *args, **kwargs)

def no_writer(*args, **kwargs):
    raise AssertionError('inspection attempted to construct a writer or open a socket')

sys.meta_path.insert(0, BlockWriteOwners())
sqlite3.connect = read_only
socket.create_connection = no_writer
from src.storage.sqlite_engine import WriteSQLiteEngine
WriteSQLiteEngine.__init__ = no_writer

from src.utils.quick_scan_refresh_inspect import inspect_refresh
from src.utils.quick_scan_work_decision_inspect_cli import main as owner_controls

fixture = json.load(sys.stdin)
quote = inspect_refresh(fixture['path'], fixture['request'], policy=fixture['policy'], schema_version='1.1.0')
print(json.dumps(quote))
raise SystemExit(owner_controls([
    '--ledger', fixture['path'], '--policy', fixture['policy_file'],
    '--owner-controls', fixture['query_file'],
]))
"""
    result = subprocess.run(
        [sys.executable, "-B", "-c", command],
        input=json.dumps(
            dict(
                path=str(ledger.path),
                request=request,
                policy=policy,
                query_file=str(query_file),
                policy_file=str(policy_file),
            )
        ),
        capture_output=True,
        text=True,
        check=False,
        timeout=30,
        creationflags=getattr(subprocess, "CREATE_NO_WINDOW", 0),
    )
    assert result.returncode == 0, result.stderr
    quote, controls = map(json.loads, result.stdout.splitlines())
    assert quote["work_items"][qid]["work_item_id"] == old["work_item_id"]
    assert quote["quote"]["max_http_requests"] == budget_before["max_requests"] - 1
    assert quote["quote"]["max_cost_micros"] == (
        budget_before["max_cost_micros"] - budget_before["spent_micros"]
    )
    assert controls["rows"][qid]["retry_decision_id"] == decision["decision_id"]
    assert controls["rows"][qid]["target_generation"] == 2
    assert quote["API_requests"] == controls["API_requests"] == controls["database_writes"] == 0
    assert quote["reservation_created"] is False
    assert "physical" not in result.stdout and "description" not in result.stdout
    assert ledger.path.read_bytes() == database_before
    assert immutable(ledger) == physical_before
    assert ledger.get_quick_scan_budget_status(policy["policy_id"]) == budget_before


def test_preview_uses_current_cash_and_slots_with_an_unpriced_previous_answer(tmp_path):
    ledger, request, item, original = setup(tmp_path)
    _reserve(ledger, original, "original-unpriced")
    ledger.record_budget_outcome(
        "original-unpriced", outcome="response_available", http_status_code=200
    )
    revision = _policy(
        policy_version="owner-revised", max_cost=8, max_requests=2, max_cost_per_attempt=2
    )
    ledger.configure_quick_scan_budget(revision)
    before = ledger.path.read_bytes()
    preview = inspect_refresh(ledger.path, request, policy=original)
    assert ledger.path.read_bytes() == before
    assert preview["quote"]["budget_available"] is True
    assert (
        preview["quote"]["max_cost_micros"] == preview["max_cost_per_attempt_micros"] == 2_000_000
    )
    assert preview["quote"]["max_http_requests"] == 1
    _reserve(ledger, original, "other-physical-request")
    final = inspect_refresh(ledger.path, request, policy=original)
    assert final["quote"]["budget_available"] is False
    assert final["quote"]["max_http_requests"] == final["quote"]["max_cost_micros"] == 0
