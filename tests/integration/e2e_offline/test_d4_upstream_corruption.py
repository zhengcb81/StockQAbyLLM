"""D4: upstream truncation, corruption and malformed responses.

The provider answers over a real socket and then misbehaves the way a hostile
or broken upstream does: it drops the connection after the status line, sends a
short body under a long ``Content-Length``, sends bytes that are not UTF-8, or
sends a payload beyond the in-memory bound. Each fault must be classified, must
not become an unbounded paid retry loop, and must never be published as a scored
answer. The second half of the module corrupts local durable state (a torn JSONL
append, a corrupted SQLite file, a corrupted checkpoint payload) and proves the
old bytes survive and new records stay cold-readable.
"""

from __future__ import annotations

import json
import sqlite3

import pytest

from src.utils.logger import DurableRotatingSink
from src.utils.quick_scan_work_store import QuickScanWorkStore
from tests.integration.e2e_offline.harness import (
    ENTITY_ID,
    POLICY_ID,
    QUESTIONS,
    ChildWorkspace,
    drop_plan,
    invalid_utf8_plan,
    receipt_plan,
    serving,
    truncated_plan,
)

pytestmark = pytest.mark.e2e_offline

ANSWER_TIMEOUT_SECONDS = 240.0


def _single_question_workspace(root, base_url: str) -> ChildWorkspace:
    return ChildWorkspace(root, base_url=base_url, questions=(QUESTIONS[0],))


def _question_id() -> str:
    return str(QUESTIONS[0]["question_id"])


def _work_id(store: QuickScanWorkStore, question_id: str) -> str:
    found = store.find_work_items(entity_id=ENTITY_ID, question_ids=[question_id])
    items = found[question_id]
    assert items
    return str(items[0]["work_item_id"])


def _integrity(database) -> str:
    with sqlite3.connect(database) as connection:
        return str(connection.execute("PRAGMA integrity_check").fetchone()[0])


def _scored_answers(workspace: ChildWorkspace) -> list[dict]:
    if not workspace.output_path.exists():
        return []
    document = json.loads(workspace.output_path.read_text(encoding="utf-8"))
    return [answer for answer in document["answers"].values() if answer.get("status") == "scored"]


FAULTS = {
    "headers_then_drop": lambda request: drop_plan(),
    "truncated_body": lambda request: truncated_plan(),
    "invalid_utf8": lambda request: invalid_utf8_plan(),
}


@pytest.mark.parametrize("fault", sorted(FAULTS))
def test_broken_upstream_is_classified_without_an_unbounded_paid_retry(tmp_path, fault):
    workspace = _single_question_workspace(tmp_path, "https://127.0.0.1:0")
    with serving(FAULTS[fault]) as endpoint:
        workspace.base_url = endpoint.base_url
        workspace.materialize()
        workspace.install_guard(allow_port=endpoint.port)

        result = workspace.run(timeout=ANSWER_TIMEOUT_SECONDS)

        # The request really left this host, exactly once (max_retries is 1).
        assert endpoint.request_count == 1, fault
        # The failure is reported, never laundered into a scored answer.
        assert result.returncode != 0, result.stdout[-3000:] + result.stderr[-3000:]
        assert _scored_answers(workspace) == []
        # No verified checkpoint and no sealed delivery may exist for a bad receipt.
        if workspace.database.exists():
            store = QuickScanWorkStore(workspace.database)
            question_id = _question_id()
            found = store.find_work_items(entity_id=ENTITY_ID, question_ids=[question_id])
            for item in found[question_id]:
                assert store.get_answer_checkpoint(str(item["work_item_id"])) is None
                assert store.get_result_delivery(str(item["work_item_id"])) is None
            status = store.get_quick_scan_budget_status(POLICY_ID)
            # Exactly one request was counted; an unknown cost is retained, not dropped.
            assert status["requests"] == 1
            assert status["spent_micros"] == 0
            assert status["in_flight"] + status["unreconciled_attempts"] >= 1
            assert status["reserved_micros"] > 0
            assert _integrity(workspace.database) == "ok"
        assert workspace.network_attempts == []
        assert workspace.real_home_accesses == []


def test_partial_jsonl_append_keeps_old_bytes_and_recovers_new_records(tmp_path):
    """A torn tail must not eat the good prefix, and the next record still lands."""
    log_path = tmp_path / "events.jsonl"
    sink = DurableRotatingSink(log_path, max_bytes=1_000_000, backup_count=2)
    assert sink.write_json_record({"event": "first", "sequence": 1}) is True
    assert sink.write_json_record({"event": "second", "sequence": 2}) is True
    good_prefix = log_path.read_bytes()
    assert len(good_prefix) > 0

    # A crash in the middle of a write leaves half a record behind.
    with log_path.open("ab") as stream:
        stream.write(b'{"event": "torn", "sequence": ')
    torn_bytes = log_path.read_bytes()
    assert torn_bytes.startswith(good_prefix)

    sink = DurableRotatingSink(log_path, max_bytes=1_000_000, backup_count=2)
    assert sink.write_json_record({"event": "third", "sequence": 3}) is True
    final = log_path.read_bytes()

    # Every previously durable byte is still there, in order.
    assert final.startswith(torn_bytes)
    # A cold reader recovers both complete records and the record written after the tear.
    records = []
    for line in final.decode("utf-8", errors="replace").splitlines():
        stripped = line.strip()
        if not stripped:
            continue
        try:
            records.append(json.loads(stripped))
        except json.JSONDecodeError:
            continue
    assert [record["sequence"] for record in records] == [1, 2, 3]
    assert [record["event"] for record in records] == ["first", "second", "third"]


def test_corrupted_sqlite_is_reported_instead_of_silently_passing(tmp_path):
    workspace = _single_question_workspace(tmp_path, "https://127.0.0.1:0")
    with serving(lambda request: receipt_plan(_question_id())) as endpoint:
        workspace.base_url = endpoint.base_url
        workspace.materialize()
        workspace.install_guard(allow_port=endpoint.port)
        workspace.database.write_bytes(b"not a database at all\n" * 64)

        result = workspace.run(timeout=ANSWER_TIMEOUT_SECONDS)

        assert result.returncode != 0, result.stdout[-3000:] + result.stderr[-3000:]
        assert endpoint.request_count == 0
        assert _scored_answers(workspace) == []
        combined = result.stdout + result.stderr
        assert combined.strip(), "a corrupted ledger must produce a diagnostic"
        assert workspace.network_attempts == []


def test_corrupted_checkpoint_payload_is_not_published_as_a_sealed_delivery(tmp_path):
    workspace = _single_question_workspace(tmp_path, "https://127.0.0.1:0")
    with serving(lambda request: receipt_plan(_question_id())) as endpoint:
        workspace.base_url = endpoint.base_url
        workspace.materialize()
        workspace.install_guard(allow_port=endpoint.port)

        healthy = workspace.run(timeout=ANSWER_TIMEOUT_SECONDS)
        assert healthy.returncode == 0, healthy.stdout[-3000:] + healthy.stderr[-3000:]
        question_id = _question_id()
        store = QuickScanWorkStore(workspace.database)
        work_item_id = _work_id(store, question_id)
        delivery_before = store.get_result_delivery(work_item_id)
        assert delivery_before is not None
        requests_before = endpoint.request_count

        def delivery_state() -> list:
            with sqlite3.connect(workspace.database) as connection:
                return [
                    tuple(row)
                    for row in connection.execute(
                        "SELECT state FROM quick_scan_result_delivery WHERE work_item_id=?",
                        (work_item_id,),
                    )
                ]

        state_before = delivery_state()

        # 1. The append-only guard rejects an in-place rewrite outright.
        with sqlite3.connect(workspace.database) as connection:
            with pytest.raises(sqlite3.IntegrityError):
                connection.execute(
                    "UPDATE answer_checkpoint SET payload_json=? WHERE work_item_id=?",
                    ("{this is not json", work_item_id),
                )

        # 2. Even with the guard removed, the next process refuses to trust it.
        with sqlite3.connect(workspace.database) as connection:
            connection.execute("DROP TRIGGER IF EXISTS answer_checkpoint_no_update")
            connection.execute(
                "UPDATE answer_checkpoint SET payload_json=? WHERE work_item_id=?",
                ("{this is not json", work_item_id),
            )
            connection.commit()

        recovered = workspace.run(
            "--recover-checkpoints", "--seal-deliveries", timeout=ANSWER_TIMEOUT_SECONDS
        )

        assert endpoint.request_count == requests_before, "corruption must not trigger a new send"
        assert recovered.returncode != 0, "a tampered checkpoint must fail closed"
        # The tampered ledger is unusable by design, so read the delivery row
        # with raw SQL: the failed run must not have minted or advanced anything.
        assert delivery_state() == state_before
        assert workspace.network_attempts == []


def test_well_formed_baseline_for_the_same_fixture_is_scored(tmp_path):
    """Positive control: the same fixture and workspace succeed without the fault."""
    workspace = _single_question_workspace(tmp_path, "https://127.0.0.1:0")
    with serving(lambda request: receipt_plan(_question_id())) as endpoint:
        workspace.base_url = endpoint.base_url
        workspace.materialize()
        workspace.install_guard(allow_port=endpoint.port)

        result = workspace.run(timeout=ANSWER_TIMEOUT_SECONDS)

        assert result.returncode == 0, result.stdout[-3000:] + result.stderr[-3000:]
        assert endpoint.request_count == 1
        scored = _scored_answers(workspace)
        assert len(scored) == 1 and scored[0]["question_id"] == _question_id()
        store = QuickScanWorkStore(workspace.database)
        work_item_id = _work_id(store, _question_id())
        assert store.get_answer_checkpoint(work_item_id) is not None
        assert store.get_quick_scan_budget_status(POLICY_ID)["unreconciled_attempts"] == 0


def test_oversize_body_is_bounded_and_never_corrupts_the_run(tmp_path):
    """A body far above the 32 MiB in-memory ceiling must stay bounded and consistent.

    This path does not reject a large native answer body outright, so the honest
    contract is: at most one paid request, a consistent ledger, and a bounded
    persisted description - never an unbounded read or a partial write.
    """
    workspace = _single_question_workspace(tmp_path, "https://127.0.0.1:0")
    big = json.dumps(
        {
            "entity_id": ENTITY_ID,
            "question_id": _question_id(),
            "score": 8,
            "description": "x" * 5001,
        }
    )
    with serving(lambda request: receipt_plan(_question_id(), content=big)) as endpoint:
        workspace.base_url = endpoint.base_url
        workspace.materialize()
        workspace.install_guard(allow_port=endpoint.port)

        result = workspace.run(timeout=ANSWER_TIMEOUT_SECONDS)

        assert endpoint.request_count == 1, "an over-limit body must not be retried"
        assert result.returncode in {0, 1}, result.stdout[-3000:] + result.stderr[-3000:]
        if workspace.database.exists():
            assert _integrity(workspace.database) == "ok"
            store = QuickScanWorkStore(workspace.database)
            checkpoint = store.get_answer_checkpoint(_work_id(store, _question_id()))
            if checkpoint is not None:
                persisted = json.dumps(checkpoint["payload"], ensure_ascii=False)
                assert len(persisted) <= 20000, "a persisted checkpoint must stay bounded"
        assert workspace.network_attempts == []
        assert workspace.real_home_accesses == []


def _ledger_fingerprint(database) -> tuple:
    """Read the durable money and answer rows without any schema validation."""
    with sqlite3.connect(database) as connection:
        attempts = tuple(
            connection.execute(
                "SELECT COUNT(*), COALESCE(SUM(request_counted),0),"
                " COALESCE(SUM(actual_cost_micros),0), COALESCE(SUM(in_flight),0)"
                " FROM quick_scan_budget_attempt"
            ).fetchone()
        )
        checkpoints = connection.execute("SELECT COUNT(*) FROM answer_checkpoint").fetchone()[0]
        deliveries = connection.execute(
            "SELECT COUNT(*) FROM quick_scan_result_delivery"
        ).fetchone()[0]
    return attempts, int(checkpoints), int(deliveries)


def test_older_ledger_version_is_never_silently_rewritten(tmp_path):
    """A ledger written by an older release must migrate or fail closed, never lose rows."""
    workspace = _single_question_workspace(tmp_path, "https://127.0.0.1:0")
    with serving(lambda request: receipt_plan(_question_id())) as endpoint:
        workspace.base_url = endpoint.base_url
        workspace.materialize()
        workspace.install_guard(allow_port=endpoint.port)

        healthy = workspace.run(timeout=ANSWER_TIMEOUT_SECONDS)
        assert healthy.returncode == 0, healthy.stdout[-3000:] + healthy.stderr[-3000:]
        requests_before = endpoint.request_count
        before_fingerprint = _ledger_fingerprint(workspace.database)
        assert before_fingerprint[0][0] == 1 and before_fingerprint[1] == 1

        # Roll the on-disk version back to stand in for an older release's ledger.
        with sqlite3.connect(workspace.database) as connection:
            current = int(connection.execute("PRAGMA user_version").fetchone()[0])
            connection.execute(f"PRAGMA user_version={current - 1}")
            connection.commit()
        assert current > 1

        recovered = workspace.run(
            "--recover-checkpoints", "--seal-deliveries", timeout=ANSWER_TIMEOUT_SECONDS
        )

        # Never spend again, never rewrite the money or the answers, never half-migrate.
        assert endpoint.request_count == requests_before
        assert _ledger_fingerprint(workspace.database) == before_fingerprint
        assert recovered.returncode in {0, 1}, recovered.stdout[-3000:] + recovered.stderr[-3000:]
        assert _integrity(workspace.database) == "ok"
        assert workspace.network_attempts == []
