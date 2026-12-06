"""Feedback storage boundary gates (B-01) and in-memory port fakes (B-02).

B-01 proves, in a fresh subprocess, that the feedback upper layer runs with
every SQL-bearing module blocked: ``sqlite3`` is replaced by a poisoned stub
whose attribute access raises, and every ``src.storage`` module except the
pure durable-file writer ``atomic_output`` (the shared JSONL sidecar writer,
not a SQL surface) refuses to import. The owner CLI must reach ``src.storage``
exclusively through ``src.storage.feedback_repo``.

B-02 exercises the same upper-layer business rules against pure in-memory
replacements of the consumer-side storage Protocols; no fake inherits from
any storage or runtime class.
"""

from __future__ import annotations

import ast
import hashlib
import json
import os
import sqlite3
import subprocess
import sys
from contextlib import nullcontext
from pathlib import Path

import pytest

from src.storage.feedback_repo import feedback_repository
from src.utils.execution_feedback import OWNER
from src.utils.quick_scan_feedback_observation import (
    FAILED_SETTLED,
    read_feedback_attempt,
)
from src.utils.quick_scan_feedback_owner import (
    SettlementRef,
    _lookup,
    _submit,
)
from src.utils.quick_scan_feedback_registry import (
    bind_feedback_ledger,
    feedback_ledger,
    separate_feedback_state,
)

ROOT = Path(__file__).resolve().parents[2]

_B01_PROGRAM = """
import importlib
import sys
import types
from pathlib import Path


class PoisonedSQLite(types.ModuleType):
    \"\"\"Attribute use of the SQL driver explodes loudly in this process.\"\"\"

    def __getattr__(self, name):
        raise RuntimeError("SQL driver use in the feedback layer: sqlite3." + name)


sys.modules["sqlite3"] = PoisonedSQLite("sqlite3")


class RejectSQLStorage:
    \"\"\"Block every src.storage SQL module; the shared pure file writer stays.\"\"\"

    def find_spec(self, fullname, path=None, target=None):
        allowed = {"src.storage", "src.storage.atomic_output"}
        if fullname.startswith("src.storage") and fullname not in allowed:
            raise RuntimeError("feedback storage boundary crossed: " + fullname)


sys.meta_path.insert(0, RejectSQLStorage())

registry = importlib.import_module("src.utils.quick_scan_feedback_registry")
observation = importlib.import_module("src.utils.quick_scan_feedback_observation")

# Business rule: feedback state may never alias the paid work ledger.
try:
    registry.separate_feedback_state(Path("state.sqlite"), Path("state.sqlite"))
except ValueError as error:
    assert "feedback state must differ from work ledger" in str(error)
else:
    raise SystemExit("identical feedback state paths were accepted")

# Business rule: a settled refusal without an answer is reported against the
# projected retry, entirely without any SQL capability in the process.
fact = {
    "entity_id": "ENT_test",
    "question_id": "q1",
    "projected": True,
    "reprojected": None,
    "work_item_id": "W1",
    "generation": 3,
    "status": "failed",
    "projected_status": "failed",
    "highest_generation": 3,
    "newer_unresolved_generation": False,
    "attempts": 1,
    "attempt_id": "A1",
    "attempt_is_latest": True,
    "attempt_ordinal": 1,
    "phase": "confirmed_failure",
    "has_response": False,
    "receipt_readable": False,
    "receipt_sha256": None,
    "late_receipt": False,
    "unrecognized_label": False,
    "checkpoint": "absent",
    "settled_reason": None,
    "visible_output": "absent",
    "budget_status": None,
    "terminal_outcome": None,
    "actual_cost_micros": None,
    "cost_source_ref": None,
    "delivery_state": None,
}
rows = observation.observe(
    {"protocol": "stockqa.refresh_inspection/1.0.0", "request_sha256": "x"}, {"q1": fact}
)
settled = {row["check_id"]: row for row in rows}["settled-disposition"]
assert settled["expected"] == "refused_settled", settled
assert settled["disposition"] == "expected", settled
print("b01-ok")
"""

_B01_OWNER_PROGRAM = """
import hashlib
import importlib
import json
import sys
import tempfile
import types
from pathlib import Path


class PoisonedSQLite(types.ModuleType):
    \"\"\"Attribute use of the SQL driver explodes loudly in this process.\"\"\"

    def __getattr__(self, name):
        raise RuntimeError("SQL driver use in the feedback owner: sqlite3." + name)


sys.modules["sqlite3"] = PoisonedSQLite("sqlite3")


class RejectSQLStorage:
    def find_spec(self, fullname, path=None, target=None):
        allowed = {"src.storage", "src.storage.atomic_output"}
        if fullname.startswith("src.storage") and fullname not in allowed:
            raise RuntimeError("feedback storage boundary crossed: " + fullname)


# Inject a pure in-memory stub for the single declared storage port so the
# entire owner module executes to completion without ever importing any real
# src.storage SQL repository or using sqlite3.
stub = types.ModuleType("src.storage.feedback_repo")
stub.feedback_repository = lambda: None
sys.modules["src.storage.feedback_repo"] = stub
sys.meta_path.insert(0, RejectSQLStorage())

owner = importlib.import_module("src.utils.quick_scan_feedback_owner")
assert isinstance(sys.modules["sqlite3"], PoisonedSQLite)

ref = owner.SettlementRef.from_refs("qa:W1/g3", "A1")
assert ref is not None and ref.issue == "qa-settlement/1/qa:W1/g3/A1"
assert owner._case({
    "owner": "stockqa",
    "issue_key": "settled-answer-replayed",
    "check_id": "settled-disposition",
    "disposition": "deviation",
    "expected": "settled_no_answer",
    "actual": "retry_scheduled",
    "evidence_ref": "qa:W1/g3",
    "details_ref": "qa-attempt/1/A1",
}) == ref

class _View:
    def replay_action_rows(self, occurrence):
        return []

class _Port:
    def __init__(self):
        self.rows = {}
    def is_storage_error(self, error):
        return False
    def bind_ledger_rows(self, state, bindings, observed):
        pass
    def ledger_binding_paths(self, state, evidence, attempt_key):
        return []
    def observed_ledger_rows(self, state, evidence, attempt_key):
        return []
    def ledger_user_version(self, connection):
        return 23
    def fetch_work_item_row(self, connection, work_item_id):
        return None
    def fetch_attempts_ordered(self, connection, work_item_id):
        return []
    def fetch_highest_generation(self, connection, entity_id, question_id, scope, scope_id):
        return None
    def exists_newer_unresolved_generation(self, connection, entity_id, question_id, scope, scope_id, generation):
        return False
    def fetch_attempt_response_row(self, connection, attempt_id):
        return None
    def fetch_settled_event_row(self, connection, work_item_id, attempt_id):
        return None
    def fetch_budget_state_row(self, connection, attempt_id):
        return None
    def fetch_checkpoint_join_row(self, connection, work_item_id):
        return None
    def load_owner_action(self, state, key):
        return self.rows.get(key)
    def submit_owner_action(self, state, *, key, kind, occurrence, raw_request, produce_result):
        result, encoded = produce_result(_View())
        self.rows[key] = (raw_request, encoded)
        return result

payload = {"origin_owner": "stockqa", "verdict": "verified", "occurrence_id": "occ-1"}
key = "a" * 64
wire = json.dumps(["stockqa", "report", key, payload], ensure_ascii=True, sort_keys=True, separators=(",", ":"), allow_nan=False)
request = {
    "schema_version": "feedback-action/1",
    "owner": "stockqa",
    "kind": "report",
    "method": "submit",
    "action_id": key,
    "payload": payload,
    "request_digest": hashlib.sha256(wire.encode("ascii")).hexdigest(),
}
port = _Port()
owner._validate(request, "report")
assert owner._report(_View(), payload) == {"recorded": False}
with tempfile.TemporaryDirectory() as tmp:
    state_path = Path(tmp) / "state.sqlite"
    assert owner._submit(None, state_path, "report", request, repo=port) == {"recorded": False}
    assert owner._lookup(state_path, key, repo=port) == {}
assert isinstance(sys.modules["sqlite3"], PoisonedSQLite)
print("b01-owner-ok")
"""


def _run_isolated(program: str) -> subprocess.CompletedProcess:
    env = dict(os.environ)
    env["PYTHONPATH"] = str(ROOT)
    return subprocess.run(
        [sys.executable, "-B", "-c", program],
        env=env,
        capture_output=True,
        stdin=subprocess.DEVNULL,
        creationflags=getattr(subprocess, "CREATE_NO_WINDOW", 0),
        timeout=60,
        check=False,
    )


_FEEDBACK_MODULES = (
    ROOT / "src/utils/quick_scan_feedback_registry.py",
    ROOT / "src/utils/quick_scan_feedback_observation.py",
    ROOT / "src/utils/quick_scan_feedback_owner.py",
)


def test_b01_feedback_upper_layer_runs_without_sqlite3_or_storage_owners():
    result = _run_isolated(_B01_PROGRAM)
    assert result.returncode == 0, result.stderr.decode(errors="replace")
    assert "b01-ok" in result.stdout.decode()


def test_b01_owner_cli_reaches_storage_only_through_feedback_repo():
    result = _run_isolated(_B01_OWNER_PROGRAM)
    assert result.returncode == 0, result.stderr.decode(errors="replace")
    assert "b01-owner-ok" in result.stdout.decode()


def test_b01_feedback_modules_never_import_the_sql_driver():
    for path in _FEEDBACK_MODULES:
        tree = ast.parse(path.read_text(encoding="utf-8"), filename=str(path))
        for node in ast.walk(tree):
            if isinstance(node, ast.Import):
                assert all(alias.name != "sqlite3" for alias in node.names), path
            elif isinstance(node, ast.ImportFrom):
                assert node.module != "sqlite3", path


# ---------------------------------------------------------------------------
# B-02: pure in-memory, non-inheriting Protocol replacements
# ---------------------------------------------------------------------------


class MemoryBindingRepo:
    """Structural fake of ``FeedbackBindingRepo`` without any inheritance."""

    def __init__(self):
        self.bound = []
        self.paths = {}
        self.observed = {}

    def is_storage_error(self, error):
        return isinstance(error, sqlite3.Error)

    def bind_ledger_rows(self, state, bindings, observed):
        self.bound.append((state, list(bindings), list(observed)))

    def ledger_binding_paths(self, state, evidence, attempt_key):
        return list(self.paths.get((evidence, attempt_key), ()))

    def observed_ledger_rows(self, state, evidence, attempt_key):
        return list(self.observed.get((evidence, attempt_key), ()))


class MemoryLedgerQueries:
    """Structural fake of ``FeedbackLedgerQueries`` without any inheritance."""

    def __init__(self, *, user_version=23, work_item, attempts, response, settled, budget):
        self.user_version = user_version
        self.work_item = work_item
        self.attempts = attempts
        self.response = response
        self.settled = settled
        self.budget = budget

    def ledger_user_version(self, connection):
        return self.user_version

    def fetch_work_item_row(self, connection, work_item_id):
        return self.work_item

    def fetch_attempts_ordered(self, connection, work_item_id):
        return list(self.attempts)

    def fetch_highest_generation(self, connection, entity_id, question_id, scope, scope_id):
        return self.work_item["generation"]

    def exists_newer_unresolved_generation(
        self, connection, entity_id, question_id, scope, scope_id, generation
    ):
        return False

    def fetch_attempt_response_row(self, connection, attempt_id):
        return self.response

    def fetch_settled_event_row(self, connection, work_item_id, attempt_id):
        return self.settled

    def fetch_budget_state_row(self, connection, attempt_id):
        return self.budget

    def fetch_checkpoint_join_row(self, connection, work_item_id):
        return None


class MemoryWorkView:
    """Structural fake of the owner read view used by the feedback projection."""

    def __init__(self, item, receipt=None, delivery=None, visible=None):
        self.item = item
        self.receipt = receipt
        self.delivery = delivery
        self.visible = visible

    def inspection_transaction(self):
        return nullcontext(object())

    def item_in_transaction(self, connection, work_item_id):
        return self.item

    def response_record(self, connection, row):
        return {"receipt": self.receipt}

    def checkpoint_record(self, connection, row):
        raise AssertionError("no checkpoint row is supplied by this fake")

    def get_result_delivery(self, work_item_id):
        return self.delivery

    def get_research_visible_output(self, attempt_id):
        return self.visible


class MemoryActionWriteView:
    """Structural fake of the owner-action write transaction view."""

    def __init__(self, replay_rows):
        self.replay_rows = replay_rows

    def replay_action_rows(self, occurrence):
        return list(self.replay_rows)


class MemoryActionRepo:
    """Structural fake of ``FeedbackActionRepo`` without any inheritance."""

    def __init__(self, replay_rows=()):
        self.rows = {}
        self.replay_rows = list(replay_rows)
        self.produce_calls = 0

    def load_owner_action(self, state, key):
        return self.rows.get(key)

    def submit_owner_action(self, state, *, key, kind, occurrence, raw_request, produce_result):
        if key in self.rows:
            stored_request, stored_result = self.rows[key]
            if stored_request != raw_request:
                raise ValueError("action request changed")
            return json.loads(stored_result)
        self.produce_calls += 1
        result, encoded = produce_result(MemoryActionWriteView(self.replay_rows))
        self.rows[key] = (raw_request, encoded)
        return result


class MemoryOwnerRepo(MemoryActionRepo, MemoryBindingRepo):
    """Structural fake of ``FeedbackOwnerRepo`` without inheriting the SQL repo."""

    def __init__(self, replay_rows=(), *, read_error=None):
        MemoryActionRepo.__init__(self, replay_rows=replay_rows)
        MemoryBindingRepo.__init__(self)
        self.read_error = read_error

    def ledger_user_version(self, connection):
        if self.read_error is not None:
            raise self.read_error
        return 23

    def fetch_work_item_row(self, connection, work_item_id):
        return None

    def fetch_attempts_ordered(self, connection, work_item_id):
        return []

    def fetch_highest_generation(self, connection, entity_id, question_id, scope, scope_id):
        return None

    def exists_newer_unresolved_generation(
        self, connection, entity_id, question_id, scope, scope_id, generation
    ):
        return False

    def fetch_attempt_response_row(self, connection, attempt_id):
        return None

    def fetch_settled_event_row(self, connection, work_item_id, attempt_id):
        return None

    def fetch_budget_state_row(self, connection, attempt_id):
        return None

    def fetch_checkpoint_join_row(self, connection, work_item_id):
        return None


def _settled_fact_item():
    return {
        "work_item_id": "W1",
        "generation": 3,
        "status": "failed",
        "entity_id": "ENT_test",
        "question_id": "q1",
        "scope": "entity",
        "scope_id": "ENT_test",
    }


def test_b02_read_feedback_attempt_proves_settled_no_answer_without_sqlite():
    item = _settled_fact_item()
    attempts = [
        {
            "attempt_id": "A1",
            "ordinal": 1,
            "phase": "confirmed_failure",
            "receipt_sha256": "c" * 64,
            "late_receipt_sha256": None,
        }
    ]
    repo = MemoryLedgerQueries(
        user_version=23,
        work_item=item,
        attempts=attempts,
        response={"attempt_id": "A1"},
        settled=("received_without_answer:missing_question",),
        budget={
            "status": "settled",
            "actual_cost_micros": 0,
            "cost_source_ref": "cost-ref",
            "terminal_outcome": "confirmed_failure",
        },
    )
    view = MemoryWorkView(
        item,
        receipt={"response_status": "completed", "search_status": "executed"},
    )
    proof = read_feedback_attempt(view, "W1", 3, "A1", repo=repo)
    assert proof is not None
    assert proof["status"] == FAILED_SETTLED
    assert proof["receipt_sha256"] == "c" * 64
    assert proof["settled_reason"] == "missing_question"
    assert proof["job_status"] == "failed"
    assert proof["cost_state"] == "known"


def test_b02_bind_and_lookup_business_filtering_on_memory_ports(tmp_path):
    state = tmp_path / "state.sqlite"
    ledger = tmp_path / "ledger.sqlite"
    state.write_bytes(b"")
    repo = MemoryBindingRepo()
    observation = {
        "evidence_ref": "qa:W1/g3",
        "details_ref": "qa-attempt/1/A1",
        "run_id": "run-1",
        "attempt_id": "outer-1",
    }
    bind_feedback_ledger(state, ledger, [observation], repo=repo)
    assert len(repo.bound) == 1
    _, bindings, observed = repo.bound[0]
    assert bindings == [("qa:W1/g3", "qa-attempt/1/A1", str(ledger.resolve()))]
    assert observed[0][3:] == ("run-1", "outer-1")

    # A row without a details ref never creates a binding.
    bind_feedback_ledger(state, ledger, [{"evidence_ref": "qa:W2/g1"}], repo=repo)
    assert len(repo.bound) == 1

    separate_feedback_state(state, ledger)

    repo.paths[("qa:W1/g3", "qa-attempt/1/A1")] = [str(ledger)]
    assert feedback_ledger(state, "qa:W1/g3", "A1", repo=repo) == ledger
    repo.observed[("qa:W1/g3", "qa-attempt/1/A1")] = [(str(ledger), "run-1", "outer-1")]
    ref = SettlementRef.from_refs("qa:W1/g3", "A1")
    assert ref is not None
    assert (
        feedback_ledger(state, "qa:W1/g3", "A1", origin=("run-1", "outer-1"), repo=repo) == ledger
    )
    # A mismatched observed origin never resolves a ledger.
    assert feedback_ledger(state, "qa:W1/g3", "A1", origin=("run-1", "outer-2"), repo=repo) is None


class _FailingBindingRepo(MemoryBindingRepo):
    """Structural fake that reproduces a native SQLite write failure."""

    def __init__(self, error):
        super().__init__()
        self.error = error

    def bind_ledger_rows(self, state, bindings, observed):
        raise self.error


class _FailingBindingReadRepo(MemoryBindingRepo):
    """Structural fake that reproduces a native SQLite read failure."""

    def __init__(self, error):
        super().__init__()
        self.error = error

    def ledger_binding_paths(self, state, evidence, attempt_key):
        raise self.error


def test_b02_bind_feedback_ledger_preserves_native_sqlite_error_type(tmp_path):
    error = sqlite3.OperationalError("database is locked")
    repo = _FailingBindingRepo(error)
    observation = {
        "evidence_ref": "qa:W1/g3",
        "details_ref": "qa-attempt/1/A1",
        "run_id": "run-1",
        "attempt_id": "outer-1",
    }
    with pytest.raises(sqlite3.OperationalError) as caught:
        bind_feedback_ledger(
            tmp_path / "state.sqlite", tmp_path / "ledger.sqlite", [observation], repo=repo
        )
    assert caught.value is error


def test_b02_feedback_ledger_swallows_only_classified_storage_errors(tmp_path):
    state = tmp_path / "state.sqlite"
    state.write_bytes(b"")
    storage_error = sqlite3.OperationalError("database is locked")
    assert (
        feedback_ledger(
            state,
            "qa:W1/g3",
            "A1",
            repo=_FailingBindingReadRepo(storage_error),
        )
        is None
    )
    programming_error = RuntimeError("unexpected programming failure")
    with pytest.raises(RuntimeError) as caught:
        feedback_ledger(
            state,
            "qa:W1/g3",
            "A1",
            repo=_FailingBindingReadRepo(programming_error),
        )
    assert caught.value is programming_error


def test_b02_real_repository_classifies_only_native_sqlite_errors():
    repo = feedback_repository()
    assert repo.is_storage_error(sqlite3.OperationalError("database is locked"))
    assert not repo.is_storage_error(ValueError("not a storage failure"))


def _owner_report_request(payload, key):
    request = {
        "schema_version": "feedback-action/1",
        "owner": OWNER,
        "kind": "report",
        "method": "submit",
        "action_id": key,
        "payload": payload,
    }
    wire = json.dumps(
        [OWNER, "report", key, payload],
        ensure_ascii=True,
        sort_keys=True,
        separators=(",", ":"),
        allow_nan=False,
    )
    request["request_digest"] = hashlib.sha256(wire.encode("ascii")).hexdigest()
    return request


def test_b02_owner_action_submit_is_idempotent_on_memory_ports(tmp_path):
    payload = {
        "origin_owner": OWNER,
        "verdict": "verified",
        "occurrence_id": "occ-1",
        "fixed_version": "stockqa:settlement/1/" + "b" * 64,
        "evidence_ref": "stockqa:settlement/1/" + "b" * 64,
        "issue_ref": "qa-settlement/1/qa:W1/g3/A1",
        "original_occurrence_id": "occ-0",
    }
    request = _owner_report_request(payload, "a" * 64)
    repo = MemoryOwnerRepo()
    result = _submit(None, tmp_path / "state.sqlite", "report", request, repo=repo)
    assert result == {"recorded": False}
    assert repo.produce_calls == 1

    # The identical request replays the stored receipt without recomputing.
    replayed = _submit(None, tmp_path / "state.sqlite", "report", request, repo=repo)
    assert replayed == result
    assert repo.produce_calls == 1

    changed = _owner_report_request({**payload, "evidence_ref": "other"}, "a" * 64)
    with pytest.raises(ValueError, match="action request changed"):
        _submit(None, tmp_path / "state.sqlite", "report", changed, repo=repo)


def test_b02_owner_read_classifies_only_storage_errors(tmp_path, monkeypatch):
    from src.utils import quick_scan_feedback_owner as owner_mod

    ref = SettlementRef.from_refs("qa:W1/g3", "A1")
    assert ref is not None
    ledger = tmp_path / "ledger.sqlite"
    ledger.write_bytes(b"")

    def fake_read(view, work_item_id, generation, attempt_id, *, repo):
        return repo.ledger_user_version(None)

    monkeypatch.setattr(owner_mod, "read_feedback_attempt", fake_read)
    assert (
        owner_mod._read(
            ledger, ref, repo=MemoryOwnerRepo(read_error=sqlite3.OperationalError("locked"))
        )
        is None
    )
    boom = RuntimeError("programming bug")
    with pytest.raises(RuntimeError) as caught:
        owner_mod._read(ledger, ref, repo=MemoryOwnerRepo(read_error=boom))
    assert caught.value is boom


def test_b02_owner_action_lookup_reads_memory_rows(tmp_path):
    state = tmp_path / "state.sqlite"
    state.write_bytes(b"")
    repo = MemoryActionRepo()
    repo.rows["a" * 64] = (
        json.dumps({"payload": {"kind": "report"}}).encode("ascii"),
        json.dumps({"recorded": True}).encode("ascii"),
    )
    receipt = _lookup(state, "a" * 64, repo=repo)
    assert receipt == {
        "receipt": {"request": {"payload": {"kind": "report"}}, "result": {"recorded": True}}
    }
    assert _lookup(state, "b" * 64, repo=repo) == {}


def test_b02_real_repository_satisfies_the_consumer_ports_structurally():
    repo = feedback_repository()
    for port in (
        "bind_ledger_rows",
        "ledger_binding_paths",
        "observed_ledger_rows",
        "ledger_user_version",
        "fetch_work_item_row",
        "fetch_attempts_ordered",
        "fetch_highest_generation",
        "exists_newer_unresolved_generation",
        "fetch_attempt_response_row",
        "fetch_settled_event_row",
        "fetch_budget_state_row",
        "fetch_checkpoint_join_row",
        "load_owner_action",
        "submit_owner_action",
    ):
        assert callable(getattr(repo, port)), port
