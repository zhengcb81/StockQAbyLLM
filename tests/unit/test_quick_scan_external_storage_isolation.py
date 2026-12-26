"""External search/continuation storage gates (B-01) and pure memory ports (B-02).

B-01 runs in a fresh subprocess where the SQL driver is poisoned and *every*
``src.storage`` module is replaced by an inert in-memory substitute, so no real
repository or connection can load or run behind the two upper layers. The
substitute makes every storage *call* fail; literal SQL and driver imports in
the upper layer are guarded separately by the AST test below.

B-02 exercises the same upper-layer rules against pure in-memory replacements
of the two storage Protocols. No double inherits from a storage or runtime
class, and no double opens a database.
"""

from __future__ import annotations

import ast
import json
import os
import subprocess
import sys
from pathlib import Path

import pytest

from src.config.quick_scan_external_values import (
    WORK_FINGERPRINT_KEYS,
    external_operation_cache_key,
)
from src.interfaces.json_fields import canonical_external_json, digest_external_json
from src.storage.external_continuation_repo import (
    ExternalContinuationPort,
    external_continuation_repository,
)
from src.storage.external_search_repo import (
    ExternalSearchPort,
    external_search_repository,
)
from src.utils import (
    quick_scan_external_continuation as continuation,
    quick_scan_external_journal as journal,
)

ROOT = Path(__file__).resolve().parents[2]

UPPER_LAYERS = (
    ROOT / "src/utils/quick_scan_external_journal.py",
    ROOT / "src/utils/quick_scan_external_continuation.py",
)

_B01_PROGRAM = """
import importlib
import importlib.abc
import importlib.util
import json
import sys
import types
from pathlib import Path


class PoisonedSQLite(types.ModuleType):
    def __getattr__(self, name):
        raise RuntimeError("SQL driver use in the external layer: sqlite3." + name)


sys.modules["sqlite3"] = PoisonedSQLite("sqlite3")


class SubstitutedModule(types.ModuleType):
    def __getattr__(self, name):
        if name.startswith("__"):
            raise AttributeError(name)

        def substituted(*args, **kwargs):
            raise AssertionError("storage call in the upper layer: " + self.__name__ + "." + name)

        return substituted


class SubstituteLoader(importlib.abc.Loader):
    def create_module(self, spec):
        module = SubstitutedModule(spec.name)
        module.__path__ = [str(Path("src/storage").resolve())] if spec.name == "src.storage" else []
        return module

    def exec_module(self, module):
        return None


class SubstituteFinder(importlib.abc.MetaPathFinder):
    def find_spec(self, fullname, path=None, target=None):
        if fullname == "src.storage.external_journal_read":
            return None
        if fullname == "src.storage":
            return importlib.util.spec_from_loader(fullname, SubstituteLoader(), is_package=True)
        if fullname.startswith("src.storage."):
            return importlib.util.spec_from_loader(fullname, SubstituteLoader(), is_package=False)
        return None


sys.meta_path.insert(0, SubstituteFinder())

journal = importlib.import_module("src.utils.quick_scan_external_journal")
continuation = importlib.import_module("src.utils.quick_scan_external_continuation")
assert isinstance(sys.modules["sqlite3"], PoisonedSQLite)
for module_name in (
    "src.storage.external_search_repo",
    "src.storage.external_continuation_repo",
    "src.storage.mcp_stage_repo",
    "src.storage.budget_journal",
):
    assert isinstance(sys.modules[module_name], SubstitutedModule), module_name
assert isinstance(sys.modules["src.storage"], SubstitutedModule)

canonical = journal.canonical_external_json
digest = journal.digest_external_json

work = {
    "entity_id": "ENT_test",
    "question_id": "q1",
    "generation": 1,
    "scope": "entity",
    "scope_id": "ENT_test",
    "identity_revision": 1,
    "source_binding_version": 1,
    "identity_state": "verified",
    "source_binding_ref": "ref",
    "source_binding_refs_json": "[]",
    "identity_snapshot_sha256": "a" * 64,
    "question_fingerprint": "b" * 64,
    "routing_fingerprint": "c" * 64,
}
plan = {
    "schema_version": "quick_scan_external_plan/1.1.0",
    "entity_id": "ENT_test",
    "identity_snapshot_sha256": "a" * 64,
    "question_manifest_sha256": "d" * 64,
    "question_ids": ["q1"],
    "query_id": "Q-1",
    "query": "example query",
    "information_as_of": "2026-12-01",
    "locale": "en-US",
    "ttl_seconds": 86400,
    "top_k": 5,
    "company_limit": 10,
    "snippet_limit": 10,
    "entity_domain_bindings": [],
}
context = {
    "work_item_id": "W1",
    "work_fingerprint": work,
    "plan": plan,
    "route": {
        "route_id": "r1",
        "provider": "deepseek_search",
        "quota_group": "g1",
        "adapter_version": "1.0",
        "endpoint": journal.ENDPOINTS["deepseek_search"],
    },
    "search_policy_sha256": "e" * 64,
    "budget": {"policy_id": "P1", "policy_version": 1, "policy_snapshot_sha256": "f" * 64},
}
stored = json.loads(canonical(context))
operation_id = "SEARCH_" + digest(stored)
row = {
    "operation_id": operation_id,
    "cache_key": journal.external_operation_cache_key(stored),
    "corpus_key": journal._corpus_key(stored),
    "work_item_id": "W1",
    "budget_attempt_id": "DISPATCH_" + digest({"external_operation": operation_id}),
    "lease_epoch": 1,
    "lease_token": "t1",
    "context_json": canonical(stored),
    "context_sha256": digest(stored),
    "created_at": 1.0,
}


class Rows:
    def work_item_row(self, connection, work_item_id):
        return None

    def budget_attempt_row(self, connection, budget_attempt_id):
        return None

    def result_row(self, connection, operation_id):
        return None

    def dispatch_row(self, connection, operation_id):
        return None

    def quota_projection(self, connection, budget_attempt_id):
        raise AssertionError("quota projection must not be reached without a budget row")


# A substituted storage port is genuinely inert: asking the journal for its
# default repository explodes instead of silently opening a database.
try:
    journal.get(Path("state.sqlite"), operation_id)
except AssertionError as error:
    assert "storage call in the upper layer" in str(error)
else:
    raise SystemExit("the substituted storage port was not inert")

# Business rule: a tampered context hash is rejected before any row is read.
tampered = dict(row)
tampered["context_json"] = canonical(stored).replace("example", "EXAMPLE")
try:
    journal.read_record(None, tampered, repo=Rows())
except ValueError as error:
    assert "external operation context hash mismatch" in str(error)
else:
    raise SystemExit("tampered context hash was accepted")

# Business rule: an operation whose work row is gone cannot be trusted.
try:
    journal.read_record(None, row, repo=Rows())
except ValueError as error:
    assert "external operation durable binding mismatch" in str(error)
else:
    raise SystemExit("missing work row was accepted")

# Business rule: a relabelled provenance never makes a spent slot new.
key = continuation.slot_key(
    {
        "work_fingerprint": work,
        "plan": {"query": "  Example   Query ", "locale": "en-US"},
        "route": {"provider": "deepseek_search"},
        "budget": {"policy_id": "P1"},
    }
)
relabelled = continuation.slot_key(
    {
        "work_fingerprint": {**work, "identity_revision": 7, "generation": 9},
        "plan": {"query": "example query", "locale": "en-US"},
        "route": {"provider": "deepseek_search"},
        "budget": {"policy_id": "P1"},
    }
)
assert key == relabelled
assert key != continuation.slot_key(
    {
        "work_fingerprint": work,
        "plan": {"query": "example query", "locale": "en-GB"},
        "route": {"provider": "deepseek_search"},
        "budget": {"policy_id": "P1"},
    }
)
assert isinstance(sys.modules["sqlite3"], PoisonedSQLite)
print("b01-ok")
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
        timeout=120,
        check=False,
    )


def test_b01_upper_layers_run_with_no_sql_driver_and_no_storage_owner():
    result = _run_isolated(_B01_PROGRAM)
    assert result.returncode == 0, result.stderr.decode(errors="replace")
    assert "b01-ok" in result.stdout.decode()


def test_b01_upper_layers_hold_no_sql_driver_import_or_raw_transaction():
    for path in UPPER_LAYERS:
        tree = ast.parse(path.read_text(encoding="utf-8"), filename=str(path))
        # ``if TYPE_CHECKING: import sqlite3`` is a type-only contract, not a
        # runtime driver dependency; every other import must be absent.
        typed_only = set()
        for node in ast.walk(tree):
            if isinstance(node, ast.If):
                test = node.test
                name = test.id if isinstance(test, ast.Name) else None
                if name == "TYPE_CHECKING":
                    typed_only.update(id(item) for item in ast.walk(node))
        for node in ast.walk(tree):
            if id(node) in typed_only:
                continue
            if isinstance(node, ast.Import):
                assert all(alias.name != "sqlite3" for alias in node.names), path
            elif isinstance(node, ast.ImportFrom):
                assert node.module != "sqlite3", path
            elif isinstance(node, ast.Attribute):
                # The journal reaches the owner transaction and connection
                # through its storage port, never through the store handle.
                assert node.attr not in {"transaction", "connect"}, (path, node.attr)
                if node.attr in {"execute", "executemany", "executescript"}:
                    raise AssertionError(f"literal SQL call in {path}: {node.attr}")


# ---------------------------------------------------------------------------
# B-02: pure in-memory, non-inheriting Protocol doubles
# ---------------------------------------------------------------------------


_MISSING = object()


def _work_row():
    return {name: value for name, value in _WORK_ITEMS.items()}


_WORK_ITEMS = {
    "entity_id": "ENT_test",
    "question_id": "q1",
    "generation": 1,
    "scope": "entity",
    "scope_id": "ENT_test",
    "identity_revision": 1,
    "source_binding_version": 1,
    "identity_state": "verified",
    "source_binding_ref": "ref",
    "source_binding_refs_json": "[]",
    "identity_snapshot_sha256": "a" * 64,
    "question_fingerprint": "b" * 64,
    "routing_fingerprint": "c" * 64,
}


def _plan(**overrides):
    plan = {
        "schema_version": "quick_scan_external_plan/1.1.0",
        "entity_id": "ENT_test",
        "identity_snapshot_sha256": "a" * 64,
        "question_manifest_sha256": "d" * 64,
        "question_ids": ["q1"],
        "query_id": "Q-1",
        "query": "example query",
        "information_as_of": "2026-12-01",
        "locale": "en-US",
        "ttl_seconds": 86400,
        "top_k": 5,
        "company_limit": 10,
        "snippet_limit": 10,
        "entity_domain_bindings": [],
    }
    plan.update(overrides)
    return plan


def _context(plan=None):
    return {
        "work_item_id": "W1",
        "work_fingerprint": _work_row(),
        "plan": _plan() if plan is None else plan,
        "route": {
            "route_id": "r1",
            "provider": "deepseek_search",
            "quota_group": "g1",
            "adapter_version": "1.0",
            "endpoint": journal.ENDPOINTS["deepseek_search"],
        },
        "search_policy_sha256": "e" * 64,
        "budget": {"policy_id": "P1", "policy_version": 1, "policy_snapshot_sha256": "f" * 64},
    }


def _operation_row(context, *, created_at=1.0):
    stored = canonical_external_json(context)
    parsed = journal.strict_search_json(stored)
    operation_id = "SEARCH_" + digest_external_json(parsed)
    return {
        "operation_id": operation_id,
        "cache_key": external_operation_cache_key(parsed),
        "corpus_key": journal._corpus_key(parsed),
        "work_item_id": context["work_item_id"],
        "budget_attempt_id": "DISPATCH_"
        + digest_external_json({"external_operation": operation_id}),
        "lease_epoch": 1,
        "lease_token": "t1",
        "context_json": stored,
        "context_sha256": digest_external_json(parsed),
        "created_at": created_at,
    }


def _budget_row(context):
    route = context["route"]
    return {
        "budget_attempt_id": "unused",
        "work_attempt_id": None,
        "model_requested": journal.MODEL_BUDGET_LABEL,
        "policy_id": context["budget"]["policy_id"],
        "policy_version": context["budget"]["policy_version"],
        "route_id": route["route_id"],
        "provider": route["provider"],
        "quota_group": route["quota_group"],
        "status": "in_flight",
        "actual_cost_micros": None,
        "cost_source_ref": None,
    }


class MemorySearchRepo:
    """Structural fake of ``ExternalSearchPort`` without any inheritance."""

    def __init__(
        self,
        *,
        work=_MISSING,
        budget=None,
        attempt=None,
        operations=(),
        results=None,
        dispatches=None,
    ):
        self.work = _work_row() if work is _MISSING else work
        self.budget = budget
        self.attempt = attempt
        self.operations = {row["operation_id"]: row for row in operations}
        self.results = results or {}
        self.dispatches = dispatches or {}
        self.projection_calls = []

    def owner_transaction(self, store):
        raise AssertionError("this fake never opens an owner transaction")

    def work_item_row(self, connection, work_item_id):
        return self.work

    def budget_attempt_row(self, connection, budget_attempt_id):
        return self.budget

    def quota_projection(self, connection, budget_attempt_id):
        self.projection_calls.append(budget_attempt_id)
        return {"reserved_cost_micros": 100, "recorded_cost_micros": 0}

    def result_row(self, connection, operation_id):
        return self.results.get(operation_id)

    def dispatch_row(self, connection, operation_id):
        return self.dispatches.get(operation_id)

    def operation_row(self, connection, operation_id):
        return self.operations.get(operation_id)

    def operation_row_by_cache_key(self, connection, cache_key):
        for row in self.operations.values():
            if row["cache_key"] == cache_key:
                return row
        return None

    def iter_operations(self, connection):
        return iter(self.operations.values())

    def iter_work_operations(self, connection, work_item_id):
        return iter(row for row in self.operations.values() if row["work_item_id"] == work_item_id)

    def iter_over_bound_operations(self, connection, policy_id, provider, quota_group):
        raise AssertionError("over-bound scan is not exercised by this fake")

    def attempt_row(self, connection, attempt_id):
        return self.attempt

    def attempt_response_row(self, connection, attempt_id):
        return None

    def response_record(self, connection, row):
        raise AssertionError("no response row is supplied by this fake")

    def use_intent_row(self, connection, attempt_id):
        return None

    def insert_operation(self, connection, **kwargs):
        raise AssertionError("this fake does not write")

    def insert_dispatch(self, connection, operation_id, sent_at):
        raise AssertionError("this fake never dispatches")

    def latest_dispatch_sent_at(self, connection, provider):
        raise AssertionError("this fake never sends")

    def insert_result(self, connection, **kwargs):
        raise AssertionError("this fake does not write")

    def insert_use_intent(self, connection, **kwargs):
        raise AssertionError("this fake does not write")

    def operation_by_id(self, path, operation_id, decode):
        row = self.operations[operation_id]
        return decode(None, row)

    def operation_for_request(self, path, *, build_context, verify_scope, decode):
        context = build_context(None)
        cache_key = external_operation_cache_key(context)
        for row in self.operations.values():
            if row["cache_key"] == cache_key:
                return decode(None, row)
        verify_scope(None, context)
        return None

    def use_by_attempt(self, path, attempt_id, decode):
        return None


class MemoryContinuationRepo:
    """Structural fake of ``ExternalContinuationPort`` without any inheritance."""

    def __init__(
        self, *, admission=None, registered=None, sealed=(), operations=(), status="settled"
    ):
        self.admission = admission
        self.registered = registered
        self.sealed = list(sealed)
        self.operations = list(operations)
        self.status = status
        self.inserted = []

    def owner_transaction(self, store):
        raise AssertionError("this fake never opens an owner transaction")

    def admission_row(self, connection, policy_id, task_id):
        return self.admission

    def registration_sha(self, connection, policy_id, task_id):
        if self.admission is None:
            return None
        # A native row is positionally indexable, so the double is too.
        return (self.admission["registration_sha256"],)

    def registered_task_row(self, connection, policy_id, task_id):
        if self.registered is None:
            return None
        return (self.registered["task_sha256"],)

    def policy_snapshot_sha(self, connection, policy_id):
        return None

    def sealed_rows(self, connection, policy_id, task_id, task_sha256):
        return iter(self.sealed)

    def operation_id_for_attempt(self, connection, budget_attempt_id):
        return {"operation_id": "SEARCH_" + "0" * 64}

    def iter_unsettled_attempts(self, connection, policy_id):
        return iter(())

    def iter_known_operations(self, connection, policy_id):
        return iter(())

    def budget_status_row(self, connection, budget_attempt_id):
        return (self.status,)

    def iter_operation_contexts(self, connection):
        return iter(self.operations)

    def iter_admissions(self, connection):
        return iter(())

    def insert_admission(self, connection, **kwargs):
        self.inserted.append(kwargs)


def test_b02_read_record_proves_the_durable_binding_on_memory_rows():
    context = _context()
    row = _operation_row(context)
    repo = MemorySearchRepo(budget=_budget_row(context), operations=[row])

    record = journal.read_record(None, row, repo=repo)

    assert record["context"] == journal.strict_search_json(row["context_json"])
    assert record["plan"] == record["context"]["plan"]
    assert record["budget"]["policy_id"] == "P1"
    assert record["result"] is None
    assert record["dispatch"] is None
    assert record["quota_accounting"] == {"reserved_cost_micros": 100, "recorded_cost_micros": 0}
    assert repo.projection_calls == [row["budget_attempt_id"]]


def test_b02_read_record_rejects_every_relabelled_binding_without_sqlite():
    context = _context()
    row = _operation_row(context)
    repo = MemorySearchRepo(budget=_budget_row(context), operations=[row])

    wrong_cache = {**row, "cache_key": "0" * 64}
    with pytest.raises(ValueError, match="external operation cache binding mismatch"):
        journal.read_record(None, wrong_cache, repo=repo)

    wrong_corpus = {**row, "corpus_key": "0" * 64}
    with pytest.raises(ValueError, match="external operation cache binding mismatch"):
        journal.read_record(None, wrong_corpus, repo=repo)

    wrong_identity = {**row, "operation_id": "SEARCH_" + "0" * 64}
    with pytest.raises(ValueError, match="external operation identity mismatch"):
        journal.read_record(None, wrong_identity, repo=repo)

    wrong_endpoint = json.loads(row["context_json"])
    wrong_endpoint["route"]["endpoint"] = "https://example.invalid/v1"
    tampered = {
        **row,
        "context_json": canonical_external_json(wrong_endpoint),
        "context_sha256": digest_external_json(wrong_endpoint),
    }
    with pytest.raises(ValueError, match="external operation endpoint mismatch"):
        journal.read_record(None, tampered, repo=repo)

    with pytest.raises(ValueError, match="external operation durable binding mismatch"):
        journal.read_record(
            None, row, repo=MemorySearchRepo(work=None, budget=_budget_row(context))
        )

    drifted_budget = {**_budget_row(context), "provider": "openai"}
    with pytest.raises(ValueError, match="external operation durable binding mismatch"):
        journal.read_record(
            None, row, repo=MemorySearchRepo(budget=drifted_budget, operations=[row])
        )


def test_b02_read_use_proves_the_intent_binding_without_sqlite():
    context = _context()
    operation = _operation_row(context)
    meta = _use_metadata(operation_id=operation["operation_id"], context=context)
    row = _use_row(meta)
    repo = MemorySearchRepo(attempt=_attempt_row(meta), operations=[operation])

    tampered = {**row, "metadata_json": row["metadata_json"].replace("q1", "q2")}
    with pytest.raises(ValueError, match="external context use intent hash/binding mismatch"):
        journal.read_use(None, tampered, repo=repo)

    renumbered = {**row, "use_id": "EXTUSE_" + "0" * 64}
    with pytest.raises(ValueError, match="external context use intent hash/binding mismatch"):
        journal.read_use(None, renumbered, repo=repo)

    # The work/prompt binding is proven from the attempt and work rows, never
    # from the caller's own claim.
    with pytest.raises(ValueError, match="external context use work/prompt binding mismatch"):
        journal.read_use(None, row, repo=MemorySearchRepo(attempt=None))
    drifted = {**repo.work, "entity_id": "ENT_other"}
    with pytest.raises(ValueError, match="external context use work/prompt binding mismatch"):
        journal.read_use(None, row, repo=MemorySearchRepo(work=drifted, attempt=_attempt_row(meta)))

    # A reference to an operation that is not in this ledger cannot be proof.
    with pytest.raises(ValueError, match="external context use retrieval missing"):
        journal.read_use(None, row, repo=MemorySearchRepo(attempt=_attempt_row(meta)))

    # A recorded operation without an actual response cannot be proof either.
    with pytest.raises(ValueError, match="external context use retrieval binding mismatch"):
        journal.read_use(
            None,
            row,
            repo=MemorySearchRepo(
                attempt=_attempt_row(meta), budget=_budget_row(context), operations=[operation]
            ),
        )


def _attempt_row(meta):
    return {
        "attempt_id": meta["attempt_id"],
        "work_item_id": meta["work_item_id"],
        "prompt_sha256": meta["prompt_sha256"],
        "phase": "response_available",
        "model_requested": "deepseek-chat",
    }


def _use_metadata(operation_id=None, context=None):
    context = _context() if context is None else context
    retrieval = {
        "operation_id": "SEARCH_" + "7" * 64 if operation_id is None else operation_id,
        "query_id": context["plan"]["query_id"],
        "route_id": context["route"]["route_id"],
        "route_kind": context["route"]["provider"],
        "receipt_sha256": "4" * 64,
        "retrieved_at": "2026-12-01T00:00:01Z",
    }
    return {
        "schema": "stockqa.external_context_use_intent/1.0.0",
        "attempt_id": "A1",
        "work_item_id": context["work_item_id"],
        "entity_id": context["plan"]["entity_id"],
        "question_id": context["plan"]["question_ids"][0],
        "identity_snapshot_sha256": context["plan"]["identity_snapshot_sha256"],
        "question_manifest_sha256": context["plan"]["question_manifest_sha256"],
        "search_policy_sha256": context["search_policy_sha256"],
        "context_sha256": "1" * 64,
        "answer_search_mode": "external_context_only",
        "prompt_sha256": "2" * 64,
        "prompt_text_sha256": "3" * 64,
        "retrievals": [retrieval],
        "lease_epoch": 1,
        "lease_token": "t1",
        "created_at": 5.0,
    }


def _use_row(meta):
    return {
        "attempt_id": meta["attempt_id"],
        "work_item_id": meta["work_item_id"],
        "use_id": "EXTUSE_" + digest_external_json(meta),
        "metadata_json": canonical_external_json(meta),
        "metadata_sha256": digest_external_json(meta),
        "created_at": meta["created_at"],
    }


def _registration(context, *, task_sha=None, allowed=None):
    """Build a self-consistent continuation registration for the given context."""
    plan = context["plan"]
    route = context["route"]
    request = {
        "plan": plan,
        "route_id": route["route_id"],
        "provider": route["provider"],
        "quota_group": route["quota_group"],
        "adapter_version": route["adapter_version"],
        "endpoint": route["endpoint"],
        "search_policy_sha256": context["search_policy_sha256"],
    }
    registration = {
        "schema": "stockqa.external_research_continuation/1.0.0",
        "operator_ref": "operator-reviewed",
        "production_owner_verified": False,
        "source_task": {"task_id": "T-source", "task_sha256": "9" * 64},
        "planned_slots": [
            {"work_item_id": context["work_item_id"], "dispatch_enabled": True, "request": request}
        ],
        "expected_allowed_slot_keys": [continuation.slot_key(context)],
        "original_matrix_proof": {
            "classification": "operator_reviewed_research_not_preexisting_native_matrix",
            "source_config_raw_sha256": "1" * 64,
            "source_sdk_lock_raw_sha256": "2" * 64,
            "research_binding_raw_sha256": "3" * 64,
            "source_task_input_sha256": "9" * 64,
        },
    }
    if allowed is not None:
        registration["expected_allowed_slot_keys"] = allowed
    sha = digest_external_json(registration) if task_sha is None else task_sha
    task = {"task_id": "T-continuation", "task_sha256": sha}
    return registration, task, sha


def _continuation_repo(registration, task, sha, *, operations=()):
    admission = {
        "policy_id": "P1",
        "task_id": task["task_id"],
        "task_sha256": task["task_sha256"],
        "registration_json": canonical_external_json(registration),
        "registration_sha256": sha,
    }
    return MemoryContinuationRepo(
        admission=admission,
        registered={"task_sha256": task["task_sha256"]},
        operations=operations,
    )


def test_b02_validate_context_admits_exactly_the_undispatched_difference():
    context = _context()
    registration, task, sha = _registration(context)
    repo = _continuation_repo(registration, task, sha)

    assert continuation.validate_context(None, context, task, repo=repo) == task


def test_b02_validate_context_rejects_outside_or_replayed_slots():
    context = _context()
    registration, task, sha = _registration(context, allowed=["0" * 64])
    repo = _continuation_repo(registration, task, sha)
    with pytest.raises(ValueError, match="slot is outside exact undispatched difference"):
        continuation.validate_context(None, context, task, repo=repo)

    changed = json.loads(canonical_external_json(context))
    changed["plan"]["query"] = "another query"
    registration, task, sha = _registration(_context())
    # A different physical query is a different slot, never the frozen one.
    with pytest.raises(ValueError, match="slot is outside exact undispatched difference"):
        continuation.validate_context(
            None, changed, task, repo=_continuation_repo(registration, task, sha)
        )

    drifted = json.loads(canonical_external_json(context))
    drifted["plan"]["top_k"] = 9
    with pytest.raises(ValueError, match="continuation request differs from frozen original slot"):
        continuation.validate_context(
            None, drifted, task, repo=_continuation_repo(registration, task, sha)
        )

    registration, task, sha = _registration(context)
    dispatched = {
        "operation_id": "SEARCH_" + "1" * 64,
        "context_json": canonical_external_json(context),
    }
    with pytest.raises(
        ValueError, match="physical search slot already has an operation; no replay"
    ):
        continuation.validate_context(
            None,
            context,
            task,
            repo=_continuation_repo(registration, task, sha, operations=[dispatched]),
        )


def test_b02_validate_context_rejects_mcp_and_fetch_routes():
    context = _context()
    mcp_context = json.loads(canonical_external_json(context))
    mcp_context["route"]["provider"] = "zai_mcp_streamable"
    mcp_context["route"]["endpoint"] = journal.ENDPOINTS["zai_mcp_streamable"]
    registration, task, sha = _registration(mcp_context)
    with pytest.raises(ValueError, match="continuation cannot bypass MCP or Fetch guards"):
        continuation.validate_context(
            None, mcp_context, task, repo=_continuation_repo(registration, task, sha)
        )


def test_b02_may_exclude_only_sealed_source_attempts():
    context = _context()
    registration, task, sha = _registration(context)
    context["research_task"] = task
    sealed_row = {
        "budget_attempt_id": "DISPATCH_sealed",
        "work_attempt_id": None,
        "status": "outcome_uncertain",
        "actual_cost_micros": None,
        "http_status_code": None,
        "reserved_cost_micros": 100,
        "audit_json": canonical_external_json(
            {
                "reserved_cost_micros": 100,
                "no_retry": True,
                "original_process_stopped": True,
            }
        ),
    }
    repo = _continuation_repo(registration, task, sha)
    repo.sealed = [sealed_row]
    assert continuation.may_exclude(None, context, "DISPATCH_sealed", repo=repo) is True
    assert continuation.may_exclude(None, context, "DISPATCH_other", repo=repo) is False
    assert (
        continuation.may_exclude(None, {"budget": context["budget"]}, "DISPATCH_sealed", repo=repo)
        is False
    )


def test_b02_register_rejects_unreviewed_registrations_before_storage():
    task = {"task_id": "T-continuation", "task_sha256": digest_external_json({})}
    with pytest.raises(ValueError, match="external research registration fields invalid"):
        continuation.register(None, policy={}, independent_task=task, registration={})

    good = _registration(_context())[0]
    with pytest.raises(ValueError, match="external continuation is research only"):
        continuation.register(
            None,
            policy={},
            independent_task=task,
            registration={**good, "production_owner_verified": True},
        )

    with pytest.raises(ValueError, match="explicit operator review required"):
        continuation.register(
            None, policy={}, independent_task=task, registration={**good, "operator_ref": ""}
        )

    with pytest.raises(
        ValueError, match="research matrix must not claim historical native registration"
    ):
        continuation.register(
            None,
            policy={},
            independent_task=task,
            registration={
                **good,
                "original_matrix_proof": {
                    **good["original_matrix_proof"],
                    "classification": "native_matrix",
                },
            },
        )

    with pytest.raises(ValueError, match="invalid original matrix proof hash"):
        continuation.register(
            None,
            policy={},
            independent_task=task,
            registration={
                **good,
                "original_matrix_proof": {
                    **good["original_matrix_proof"],
                    "source_config_raw_sha256": "not-a-hash",
                },
            },
        )

    with pytest.raises(ValueError, match="original task input proof mismatch"):
        continuation.register(
            None,
            policy={},
            independent_task=task,
            registration={
                **good,
                "original_matrix_proof": {
                    **good["original_matrix_proof"],
                    "source_task_input_sha256": "8" * 64,
                },
            },
        )

    empty_slots = {**good, "planned_slots": []}
    empty_task = {
        "task_id": "T-continuation",
        "task_sha256": digest_external_json(empty_slots),
    }
    with pytest.raises(ValueError, match="bounded original planned slots required"):
        continuation.register(
            None, policy={}, independent_task=empty_task, registration=empty_slots
        )


def test_b02_real_repositories_satisfy_the_consumer_ports_structurally():
    search = external_search_repository()
    cont = external_continuation_repository()
    assert isinstance(search, ExternalSearchPort)
    assert isinstance(cont, ExternalContinuationPort)
    assert isinstance(MemorySearchRepo(), ExternalSearchPort)
    assert isinstance(MemoryContinuationRepo(), ExternalContinuationPort)
    # The doubles carry no production base class.
    for double in (MemorySearchRepo, MemoryContinuationRepo):
        assert double.__mro__ == (double, object)


def test_b02_fixtures_match_the_production_plan_and_work_contracts():
    """Guard against a fixture drifting from the production contracts."""
    from src.config.quick_scan_external_values import validate_external_plan

    frozen = validate_external_plan(_plan())
    assert frozen["entity_id"] == _work_row()["entity_id"]
    assert frozen["identity_snapshot_sha256"] == _work_row()["identity_snapshot_sha256"]
    assert set(WORK_FINGERPRINT_KEYS) == set(_work_row())
    assert set(_context()["route"]) == {
        "route_id",
        "provider",
        "quota_group",
        "adapter_version",
        "endpoint",
    }
