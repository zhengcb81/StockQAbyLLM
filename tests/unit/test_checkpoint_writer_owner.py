"""The original ledger transaction owns both checkpoint proofs and writes."""

import sqlite3

import pytest

from tests.unit.test_quick_scan_work_store import (
    _answer_for,
    _created,
    _store,
    _successful_search_attempt,
)


def _native_response(tmp_path):
    store = _store(tmp_path, [1_800_000_000.0])
    item = _created(store)
    work_id = item["work_item_id"]
    lease, attempt, receipt = _successful_search_attempt(store, work_id)
    return store, work_id, lease, attempt["attempt_id"], receipt, _answer_for(item)


def test_checkpoint_does_not_recreate_original_ledger_and_can_resume_the_same_response(tmp_path):
    store, work_id, lease, attempt_id, receipt, answer = _native_response(tmp_path)
    response = store.get_attempt_response(attempt_id)
    assert response["receipt"] == receipt
    original = store.path.with_name("stored-original.sqlite")
    store.path.rename(original)
    frozen = original.read_bytes()

    def save():
        return store.save_answer_checkpoint(
            work_id, lease, attempt_id, answer=answer, execution_receipt=receipt
        )

    with pytest.raises(sqlite3.OperationalError):
        save()
    assert not store.path.exists()
    assert original.read_bytes() == frozen
    original.rename(store.path)
    checkpoint = save()
    after_write = store.path.read_bytes()
    repeated = save()
    assert repeated == checkpoint and store.path.read_bytes() == after_write
    assert store.get_attempt_response(attempt_id) == response
    assert len(store.list_attempts(work_id)) == 1
    assert (
        sum(event["event_type"] == "answer_checkpointed" for event in store.list_events(work_id))
        == 1
    )


def test_checkpoint_validates_its_original_inputs_within_the_one_writer_transaction(
    tmp_path, monkeypatch
):
    store, work_id, lease, attempt_id, receipt, answer = _native_response(tmp_path)
    real_connect = sqlite3.connect
    traces = []

    def tracked_connect(*args, **kwargs):
        connection = real_connect(*args, **kwargs)
        trace = []
        traces.append(trace)
        connection.set_trace_callback(trace.append)
        return connection

    with monkeypatch.context() as patch:
        patch.setattr(sqlite3, "connect", tracked_connect)
        result = store.save_answer_checkpoint(
            work_id,
            lease,
            attempt_id,
            answer=answer,
            execution_receipt=receipt,
        )
    assert result["attempt_id"] == attempt_id
    assert len(traces) == 1
    statements = traces[0]
    begin = statements.index("BEGIN IMMEDIATE")
    commit = statements.index("COMMIT")
    proof = [i for i, sql in enumerate(statements) if sql.startswith("SELECT")]
    assert proof and all(begin < i < commit for i in proof)
    assert any("FROM quick_scan_external_use_intent" in sql for sql in statements)
    assert any("INSERT INTO answer_checkpoint" in sql for sql in statements)
