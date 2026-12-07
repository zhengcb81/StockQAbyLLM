"""Slice B3 storage isolation gates (B-01) and pure memory Protocol doubles (B-02).

B-01 runs in a fresh subprocess where ``sqlite3`` is replaced by a poisoned
stub whose attribute access raises, and every ``src.storage`` module is
replaced by an inert substitute so no real SQLite engine or repository can
load or run behind the newly extracted B3 upper modules.

B-02 exercises upper-layer business rules across refresh admission/batch,
question-pack journaling, and owner work-decision expiry replay against pure
in-memory, non-inheriting structural implementations of the storage Protocols.
"""

from __future__ import annotations

import ast
import copy
import os
import subprocess
import sys
from contextlib import contextmanager
from pathlib import Path
from typing import Any

import pytest

from src.interfaces.quick_scan_work_values import Lease, WorkConflictError
from src.storage.question_pack_repo import (
    QuestionPackStoragePort,
    canonical_pack,
    pack_member_fingerprint,
    question_pack_storage,
)
from src.storage.refresh_admission_repo import (
    RefreshAdmissionRowPort,
    refresh_admission_repository,
)
from src.storage.work_decision_evidence_repo import (
    SQLiteWorkDecisionAppliedRepository,
    WorkDecisionAppliedPort,
)
from src.utils import quick_scan_question_pack_journal as pack_journal
from src.utils import quick_scan_refresh_admission_journal as admission_journal
from src.utils import quick_scan_refresh_batch as refresh_batch
from src.utils.quick_scan_refresh_consent import OwnerConsentEndpoint
from src.utils.quick_scan_result_outbox import canonical_bytes, canonical_sha256
from src.utils.quick_scan_work_decision_authority import StockWikiWorkDecisionAuthority

ROOT = Path(__file__).resolve().parents[2]

B3_UPPER_MODULES = (
    ROOT / "src/utils/quick_scan_owner_budget_continuation.py",
    ROOT / "src/utils/quick_scan_owner_research.py",
    ROOT / "src/utils/quick_scan_question_pack_journal.py",
    ROOT / "src/utils/quick_scan_refresh_admission.py",
    ROOT / "src/utils/quick_scan_refresh_admission_journal.py",
    ROOT / "src/utils/quick_scan_refresh_batch.py",
    ROOT / "src/utils/quick_scan_refresh_execution.py",
    ROOT / "src/utils/quick_scan_research_session.py",
    ROOT / "src/utils/quick_scan_saved_research_publication.py",
    ROOT / "src/utils/quick_scan_work_decision_authority.py",
    ROOT / "src/utils/quick_scan_work_store.py",
)

_B01_PROGRAM = """
import importlib
import importlib.abc
import importlib.util
import sys
import types
from pathlib import Path


class PoisonedSQLite(types.ModuleType):
    \"\"\"Any runtime attribute access on sqlite3 fails loudly.\"\"\"

    def __getattr__(self, name):
        raise RuntimeError("SQL driver use in B3 upper layer: sqlite3." + name)


sys.modules["sqlite3"] = PoisonedSQLite("sqlite3")


class SubstitutedModule(types.ModuleType):
    def __getattr__(self, name):
        if name.startswith("__") or self.__name__ == "src.storage":
            raise AttributeError(name)
        mod_name = self.__name__
        if name[0].isupper() and not name.isupper():
            class _InertType:
                def __init__(self, *args, **kwargs):
                    raise AssertionError("storage call in the upper layer: " + mod_name + "." + name)

                def __call__(self, *args, **kwargs):
                    raise AssertionError("storage call in the upper layer: " + mod_name + "." + name)

            _InertType.__name__ = name
            return _InertType

        def substituted(*args, **kwargs):
            raise AssertionError("storage call in the upper layer: " + mod_name + "." + name)

        return substituted


class RejectSQLStorage(importlib.abc.MetaPathFinder, importlib.abc.Loader):
    def find_spec(self, fullname, path=None, target=None):
        if fullname == "src.storage":
            return importlib.util.spec_from_loader(fullname, self, is_package=True)
        if fullname.startswith("src.storage."):
            return importlib.util.spec_from_loader(fullname, self, is_package=False)
        return None

    def create_module(self, spec):
        module = SubstitutedModule(spec.name)
        module.__path__ = []
        if spec.name.startswith("src.storage."):
            pkg = sys.modules.get("src.storage")
            if pkg is not None:
                setattr(pkg, spec.name.split(".", 2)[2], module)
        return module

    def exec_module(self, module):
        return None


sys.meta_path.insert(0, RejectSQLStorage())

imported = {}
for module_name in (
    "src.utils.quick_scan_owner_budget_continuation",
    "src.utils.quick_scan_owner_research",
    "src.utils.quick_scan_question_pack_journal",
    "src.utils.quick_scan_refresh_admission",
    "src.utils.quick_scan_refresh_admission_journal",
    "src.utils.quick_scan_refresh_batch",
    "src.utils.quick_scan_refresh_execution",
    "src.utils.quick_scan_research_session",
    "src.utils.quick_scan_saved_research_publication",
    "src.utils.quick_scan_work_decision_authority",
    "src.utils.quick_scan_work_store",
):
    imported[module_name] = importlib.import_module(module_name)

assert isinstance(sys.modules["sqlite3"], PoisonedSQLite)
storage_loaded = [
    name for name in sys.modules if name == "src.storage" or name.startswith("src.storage.")
]
assert storage_loaded, "expected substituted storage imports"
for name in storage_loaded:
    assert isinstance(sys.modules[name], SubstitutedModule), name

# 1. Inert storage guard: default storage calls explode instead of opening SQLite.
batch = imported["src.utils.quick_scan_refresh_batch"]
pack = imported["src.utils.quick_scan_question_pack_journal"]
session = imported["src.utils.quick_scan_research_session"]
admission = imported["src.utils.quick_scan_refresh_admission"]
authority_mod = imported["src.utils.quick_scan_work_decision_authority"]

try:
    pack.get(None, "PACK_1")
except AssertionError as error:
    assert "storage call in the upper layer" in str(error)
else:
    raise SystemExit("question pack storage was not inert")

# 2. Business rule: refresh batch validates specifications and recheck before storage.
try:
    batch.attach_owner_refresh_batch(None, [], run_id="run1", scan_id="scan1", recheck=None)
except ValueError as error:
    assert str(error) == "refresh_batch_invalid"
else:
    raise SystemExit("non-callable recheck was accepted")

try:
    batch._validated_specs([{"not": "valid"}])
except ValueError as error:
    assert str(error) == "refresh_batch_spec_invalid"
else:
    raise SystemExit("invalid batch spec was accepted")

# 3. Business rule: question pack guard rejects individual sends for pack members.
class _GuardRepo:
    def find_pack_id_for_attempt(self, connection, attempt_id):
        return "PACK_abc" if attempt_id == "ATT_1" else None

class _StoreScope:
    current_question_pack_id = None

try:
    pack.guard_individual(None, _StoreScope(), "ATT_1", repo=_GuardRepo())
except Exception as error:
    assert "atomic question pack operation" in str(error)
else:
    raise SystemExit("individual send on pack member was accepted")

_StoreScope.current_question_pack_id = "PACK_abc"
pack.guard_individual(None, _StoreScope(), "ATT_1", repo=_GuardRepo())

# 4. Business rule: research session binding enforces single-active-work scope.
intent_hash = "a" * 64
lease = imported["src.utils.quick_scan_work_store"].Lease("tok-1", 1)
store_sentinel = object()
with session.bind(store_sentinel, "WORK_1", lease, "RSESSION_1", intent_sha256=intent_hash):
    assert session.active_id(store_sentinel, "WORK_1", lease) == "RSESSION_1"
    assert session.active_intent_sha256() == intent_hash
    try:
        with session.bind(store_sentinel, "WORK_1", lease, "RSESSION_2", intent_sha256=intent_hash):
            pass
    except AssertionError as error:
        assert "src.storage.research_session_repo.reject_session" in str(error)
    else:
        raise SystemExit("nested research session binding was accepted")
assert session.active_id(store_sentinel, "WORK_1", lease) is None

# 5. Business rule: admission path layout is pure deterministic hashing.
paths = admission.execution_input_paths(Path("inputs"), {"entity_id": "ENT_1"})
assert paths["manifest"].name == "manifest.json"
assert paths["identity_snapshot"].parent.name.startswith("subject_")

# 6. Business rule: work decision authority validates UTC/hash rules and
# rejects untrusted deployment configuration without touching SQLite.
assert authority_mod._hash("a" * 64) is True
assert authority_mod._hash("short") is False
try:
    authority_mod._utc("2026-12-01T00:00:00")
except ValueError as error:
    assert str(error) == "owner_work_UTC_required"
else:
    raise SystemExit("non-UTC timestamp was accepted")

try:
    authority_mod.StockWikiWorkDecisionAuthority(
        object(),
        work_store=Path("work.sqlite"),
        budget_policy_file=Path("policy.json"),
        consumer_id="consumer-1",
        confirmation_id="bad_id",
    )
except AssertionError as error:
    assert "OwnerRefreshRejected" in str(error)
else:
    raise SystemExit("untrusted work decision authority config was accepted")

assert isinstance(sys.modules["sqlite3"], PoisonedSQLite)
print("b01-b3-ok")
"""


def _run_isolated(program: str) -> subprocess.CompletedProcess[bytes]:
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


def test_b01_upper_b3_modules_run_with_poisoned_sqlite_and_blocked_storage():
    result = _run_isolated(_B01_PROGRAM)
    assert result.returncode == 0, result.stderr.decode(errors="replace")
    assert "b01-b3-ok" in result.stdout.decode()


def test_b01_all_b3_upper_layers_hold_no_runtime_sqlite_literal_sql_or_raw_store_handles():
    for path in B3_UPPER_MODULES:
        tree = ast.parse(path.read_text(encoding="utf-8"), filename=str(path))
        typed_only: set[int] = set()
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
                assert node.attr not in {"execute", "executemany", "executescript"}, (
                    path,
                    node.attr,
                )
                assert node.attr not in {"connect", "transaction", "_connect"}, (
                    path,
                    node.attr,
                )


# ---------------------------------------------------------------------------
# B-02: pure in-memory, non-inheriting Protocol doubles
# ---------------------------------------------------------------------------


def _sample_action(confirmation_id: str | None = None) -> dict[str, Any]:
    return {
        "confirmation_id": confirmation_id or ("rc2_" + "a" * 64),
        "confirmation_sha256": "b" * 64,
        "preview_id": "rv1_" + "c" * 64,
        "scope_sha256": "d" * 64,
        "policy_sha256": "e" * 64,
        "execution_inputs_sha256": "f" * 64,
    }


def _sample_spec(question_id: str = "q1") -> dict[str, Any]:
    return {
        "entity_id": "ENT_demo",
        "question_id": question_id,
        "generation": 1,
        "scope": "entity",
        "scope_id": "ENT_demo",
        "identity_revision": 1,
        "source_binding_version": 1,
        "identity_state": "verified",
        "source_binding_ref": "BIND_demo",
        "source_binding_refs": ["BIND_demo"],
        "identity_snapshot_sha256": "1" * 64,
        "question_fingerprint": "2" * 64,
        "routing_fingerprint": "3" * 64,
        "owner_refresh_binding": {
            "protocol": "stockqa.owner_refresh_binding/5.0.0",
            "subject_context_schema": "stockqa.quick_scan_observation_context/2.0.0",
            "manifest_raw_sha256": "4" * 64,
        },
    }


class MemoryRefreshAdmissionRepo:
    """Pure in-memory structural fake of ``RefreshAdmissionRowPort`` (no inheritance)."""

    def __init__(self) -> None:
        self.admissions: dict[str, dict[str, Any]] = {}
        self.work_items: dict[str, dict[str, Any]] = {}
        self.bindings: dict[str, dict[str, Any]] = {}
        self.run_refs: set[tuple[str, str, str]] = set()

    def admission_row(self, connection: Any, confirmation_id: str) -> dict[str, Any] | None:
        return self.admissions.get(confirmation_id)

    def work_item_row(self, connection: Any, work_item_id: str) -> dict[str, Any] | None:
        return self.work_items.get(work_item_id)

    def binding_record(self, connection: Any, work_item_id: str) -> dict[str, Any] | None:
        return self.bindings.get(work_item_id)

    def has_run_ref(self, connection: Any, work_item_id: str, run_id: str, scan_id: str) -> bool:
        return (work_item_id, run_id, scan_id) in self.run_refs

    def insert_admission(
        self,
        connection: Any,
        *,
        confirmation_id: str,
        input_sha256: str,
        input_json: str,
        receipt_sha256: str,
        receipt_json: str,
        registered_at: float,
    ) -> None:
        if confirmation_id in self.admissions:
            raise ValueError("duplicate_confirmation_id")
        self.admissions[confirmation_id] = {
            "confirmation_id": confirmation_id,
            "input_sha256": input_sha256,
            "input_json": input_json,
            "receipt_sha256": receipt_sha256,
            "receipt_json": receipt_json,
            "registered_at": registered_at,
        }

    def list_confirmation_ids(self, connection: Any) -> list[str]:
        return list(self.admissions)


class MemoryBatchWorkStore:
    """Pure in-memory work-item attachment fake (no SQLite, no inheritance)."""

    def __init__(self, repo: MemoryRefreshAdmissionRepo, *, now: float = 1700000000.0) -> None:
        self.repo = repo
        self._now = now
        self.attached_calls = 0

    def now(self) -> float:
        return self._now

    def create_or_attach(self, **spec: Any) -> dict[str, Any]:
        self.attached_calls += 1
        run_id = spec["run_id"]
        scan_id = spec["scan_id"]
        work_item_id = f"WORK_{spec['question_id']}_{self.attached_calls}"
        row = {
            "work_item_id": work_item_id,
            "entity_id": spec["entity_id"],
            "question_id": spec["question_id"],
            "generation": spec["generation"],
            "scope": spec["scope"],
            "scope_id": spec["scope_id"],
            "identity_revision": spec["identity_revision"],
            "source_binding_version": spec["source_binding_version"],
            "identity_state": spec["identity_state"],
            "source_binding_ref": spec["source_binding_ref"],
            "source_binding_refs_json": canonical_bytes(
                sorted(spec["source_binding_refs"])
            ).decode(),
            "identity_snapshot_sha256": spec["identity_snapshot_sha256"],
            "question_fingerprint": spec["question_fingerprint"],
            "routing_fingerprint": spec["routing_fingerprint"],
        }
        self.repo.work_items[work_item_id] = row
        self.repo.bindings[work_item_id] = {"binding": copy.deepcopy(spec["owner_refresh_binding"])}
        self.repo.run_refs.add((work_item_id, run_id, scan_id))
        return row


def test_b02_refresh_admission_and_batch_enforce_idempotency_and_integrity_without_sqlite():
    repo = MemoryRefreshAdmissionRepo()
    store = MemoryBatchWorkStore(repo)
    action = _sample_action()
    specs = [_sample_spec("q1")]
    rechecks: list[str] = []

    def memory_tx(store_arg: Any, *, schema_error: str, body: Any) -> Any:
        return body(None)

    # Fresh registration checks fresh_registration before attach and current_permissions after.
    receipt = refresh_batch.register_refresh_action(
        store,
        specs,
        action=action,
        run_id="run-1",
        scan_id="scan-1",
        recheck=rechecks.append,
        tx_runner=memory_tx,
        journal_repo=repo,
    )
    assert rechecks == ["fresh_registration", "current_permissions"]
    assert store.attached_calls == 1
    assert receipt["dispatch_started"] is False
    assert receipt["API_requests"] == 0
    admission_journal.validate_tables(None, repo=repo)

    # Identical replay returns stored receipt without creating another work item.
    rechecks.clear()
    replayed = refresh_batch.register_refresh_action(
        store,
        specs,
        action=action,
        run_id="run-1",
        scan_id="scan-1",
        recheck=rechecks.append,
        tx_runner=memory_tx,
        journal_repo=repo,
    )
    assert replayed == receipt
    assert rechecks == ["current_permissions"]
    assert store.attached_calls == 1

    # Conflicting input under the same confirmation_id is rejected.
    with pytest.raises(ValueError, match="refresh_admission_idempotency_conflict"):
        refresh_batch.register_refresh_action(
            store,
            [_sample_spec("q2")],
            action=action,
            run_id="run-1",
            scan_id="scan-1",
            recheck=rechecks.append,
            tx_runner=memory_tx,
            journal_repo=repo,
        )

    # Tampered binding or missing run ref is rejected by read_record without SQLite.
    work_id = receipt["items"][0]["work_item_id"]
    repo.bindings[work_id]["binding"]["manifest_raw_sha256"] = "9" * 64
    with pytest.raises(ValueError, match="refresh_admission_binding_mismatch"):
        admission_journal.read_record(None, action["confirmation_id"], repo=repo)

    repo.bindings[work_id]["binding"]["manifest_raw_sha256"] = "4" * 64
    repo.run_refs.clear()
    with pytest.raises(ValueError, match="refresh_admission_run_ref_missing"):
        admission_journal.read_record(None, action["confirmation_id"], repo=repo)


class MemoryQuestionPackStorage:
    """Pure in-memory structural fake of ``QuestionPackStoragePort`` (no inheritance)."""

    def __init__(self) -> None:
        self.attempt_to_pack: dict[str, str] = {}
        self.attempts: dict[str, dict[str, Any]] = {}
        self.checkpoints: set[str] = set()
        self.subject_receipts: dict[str, str] = {}
        self.execution_ids: set[str] = set()
        self.packs: dict[str, dict[str, Any]] = {}
        self.sends: dict[str, tuple[str, float]] = {}
        self.outcomes: dict[str, dict[str, Any]] = {}

    def find_pack_id_for_attempt(self, connection: Any, attempt_id: str) -> str | None:
        return self.attempt_to_pack.get(attempt_id)

    def read_pack_member_attempt(self, connection: Any, attempt_id: str) -> dict[str, Any] | None:
        return self.attempts.get(attempt_id)

    def has_answer_checkpoint(self, connection: Any, work_item_id: str) -> bool:
        return work_item_id in self.checkpoints

    def read_subject_send_receipt_json(self, connection: Any, attempt_id: str) -> str | None:
        return self.subject_receipts.get(attempt_id)

    def execution_attempt_exists(self, connection: Any, execution_attempt_id: str) -> bool:
        return execution_attempt_id in self.execution_ids

    def insert_question_pack(
        self,
        connection: Any,
        *,
        header_values: tuple[Any, ...],
        member_rows: Any,
    ) -> None:
        pack_id = header_values[0]
        self.execution_ids.add(header_values[1])
        members = [dict(row) for row in member_rows]
        for row in members:
            self.attempt_to_pack[row["attempt_id"]] = pack_id
        self.packs[pack_id] = {
            "pack_id": pack_id,
            "execution_attempt_id": header_values[1],
            "route_id": header_values[2],
            "provider": header_values[3],
            "model_requested": header_values[4],
            "prompt_sha256": header_values[5],
            "provider_prompt_sha256": header_values[6],
            "request_payload_sha256": header_values[7],
            "members": members,
            "phase": "prepared",
        }

    def insert_question_pack_send(
        self, connection: Any, pack_id: str, budget_attempt_id: str, now: float
    ) -> None:
        self.sends[pack_id] = (budget_attempt_id, now)
        self.packs[pack_id]["phase"] = "send_intent"

    def insert_question_pack_outcome(
        self,
        connection: Any,
        *,
        pack_id: str,
        outcome: str,
        members_uncertain: bool,
        receipt_json: str,
        receipt_sha256: str,
        now: float,
    ) -> None:
        self.outcomes[pack_id] = {
            "outcome": outcome,
            "members_uncertain": members_uncertain,
            "receipt_json": receipt_json,
            "receipt_sha256": receipt_sha256,
            "now": now,
        }
        self.packs[pack_id]["phase"] = "uncertain" if members_uncertain else outcome

    def read_pack(self, connection: Any, pack_id: str) -> dict[str, Any] | None:
        pack = self.packs.get(pack_id)
        return None if pack is None else copy.deepcopy(pack)

    def run_read_transaction(self, store: Any, body: Any) -> Any:
        return body(None)


class MemoryPackStoreHandle:
    """Pure in-memory store handle for question-pack journal tests (no SQLite)."""

    def __init__(
        self, items: dict[str, dict[str, Any]], storage: MemoryQuestionPackStorage
    ) -> None:
        self.items = items
        self.storage = storage
        self.current_question_pack_id: str | None = None
        self._attempt_seq = 0

    def now(self) -> float:
        return 100.0

    @contextmanager
    def question_pack_operation(self, pack_id: str, *, capability: object = None):
        assert pack_journal.api_question_pack_journal_validates_operation_capability(capability)
        prev = self.current_question_pack_id
        self.current_question_pack_id = pack_id
        try:
            yield None
        finally:
            self.current_question_pack_id = prev

    def item_in_transaction(self, connection: Any, work_item_id: str) -> dict[str, Any]:
        return self.items[work_item_id]

    def assert_lease(self, item: dict[str, Any], lease: Lease, now: float) -> None:
        if item["lease_token"] != lease.lease_token or item["lease_epoch"] != lease.lease_epoch:
            raise WorkConflictError("stale lease")

    def prepare_attempt(
        self,
        work_item_id: str,
        lease: Lease,
        *,
        route_id: str,
        provider: str,
        model_requested: str,
        request_cache_key: str,
        prompt_sha256: str,
        model_resolution: Any = None,
    ) -> dict[str, Any]:
        self._attempt_seq += 1
        attempt_id = f"ATTEMPT_{self._attempt_seq}"
        row = {
            "attempt_id": attempt_id,
            "work_item_id": work_item_id,
            "lease_epoch": lease.lease_epoch,
            "lease_token": lease.lease_token,
            "route_id": route_id,
            "provider": provider,
            "model_requested": model_requested,
            "prompt_sha256": prompt_sha256,
            "request_cache_key": request_cache_key,
            "phase": "prepared",
        }
        self.storage.attempts[attempt_id] = row
        return row


def _pack_work_item(work_item_id: str, question_id: str, lease: Lease) -> dict[str, Any]:
    return {
        "work_item_id": work_item_id,
        "entity_id": "ENT_demo",
        "question_id": question_id,
        "generation": 1,
        "scope": "entity",
        "scope_id": "ENT_demo",
        "identity_revision": 1,
        "source_binding_version": 1,
        "identity_state": "verified",
        "source_binding_ref": "BIND_demo",
        "source_binding_refs_json": '["BIND_demo"]',
        "identity_snapshot_sha256": "1" * 64,
        "question_fingerprint": "2" * 64,
        "routing_fingerprint": "3" * 64,
        "lease_token": lease.lease_token,
        "lease_epoch": lease.lease_epoch,
    }


def test_b02_question_pack_journal_enforces_pack_invariants_without_sqlite():
    lease1 = Lease("tok-1", 1)
    lease2 = Lease("tok-2", 1)
    items = {
        "WORK_1": _pack_work_item("WORK_1", "q1", lease1),
        "WORK_2": _pack_work_item("WORK_2", "q2", lease2),
    }
    storage = MemoryQuestionPackStorage()
    store = MemoryPackStoreHandle(items, storage)

    pack = pack_journal.prepare(
        store,
        [{"work_item_id": "WORK_1", "lease": lease1}, {"work_item_id": "WORK_2", "lease": lease2}],
        route_id="route-a",
        provider="openai",
        model_requested="gpt-5",
        execution_attempt_id="EXEC_1",
        prompt_sha256="a" * 64,
        provider_prompt_sha256="b" * 64,
        request_payload_sha256="c" * 64,
        repo=storage,
    )
    assert pack["phase"] == "prepared"
    assert len(pack["members"]) == 2
    assert pack["members"][0]["fingerprint_json"] == canonical_pack(
        pack_member_fingerprint(items["WORK_1"])
    )
    assert pack_journal.get(store, pack["pack_id"], repo=storage) == pack

    # Individual send outside the pack operation is blocked.
    with pytest.raises(WorkConflictError, match="atomic question pack operation"):
        pack_journal.guard_individual(None, store, pack["members"][0]["attempt_id"], repo=storage)

    # Duplicate physical execution_attempt_id is blocked.
    with pytest.raises(WorkConflictError, match="already prepared"):
        pack_journal.prepare(
            store,
            [{"work_item_id": "WORK_1", "lease": lease1}],
            route_id="route-a",
            provider="openai",
            model_requested="gpt-5",
            execution_attempt_id="EXEC_1",
            prompt_sha256="a" * 64,
            provider_prompt_sha256="b" * 64,
            request_payload_sha256="c" * 64,
            repo=storage,
        )

    # Existing checkpoint on a member blocks preparation.
    storage.checkpoints.add("WORK_1")
    with pytest.raises(WorkConflictError, match="already has an answer checkpoint"):
        pack_journal.prepare(
            store,
            [{"work_item_id": "WORK_1", "lease": lease1}],
            route_id="route-a",
            provider="openai",
            model_requested="gpt-5",
            execution_attempt_id="EXEC_2",
            prompt_sha256="a" * 64,
            provider_prompt_sha256="b" * 64,
            request_payload_sha256="c" * 64,
            repo=storage,
        )

    # validate_for_post refuses a pack that has not reached send_intent.
    with pytest.raises(WorkConflictError, match="no unresolved send intent"):
        pack_journal.validate_for_post(store, pack["pack_id"], repo=storage)


class MemoryAppliedDecisionRepo:
    """Pure in-memory structural fake of ``WorkDecisionAppliedPort`` (no inheritance)."""

    def __init__(self, *, applied: dict[tuple[str, str], dict[str, Any]] | None = None) -> None:
        self.applied = applied or {}
        self.calls: list[dict[str, Any]] = []

    def has_applied_owner_work_decision(
        self,
        path: Path,
        *,
        request: dict,
        confirmation_id: str,
        expected_grant: dict | None = None,
        build_expected_grant: Any = None,
    ) -> bool:
        self.calls.append(
            {"path": path, "kind": request["kind"], "confirmation_id": confirmation_id}
        )
        key = (request["work_item_id"], request["idempotency_key"])
        stored = self.applied.get(key)
        if stored is None:
            return False
        grant = (
            build_expected_grant()
            if expected_grant is None and build_expected_grant is not None
            else expected_grant
        )
        if stored["request"] != request or stored["grant"] != grant:
            raise ValueError("owner_work_existing_action_conflict")
        return True


def _authority_fixture(tmp_path: Path, applied_port: MemoryAppliedDecisionRepo):
    roots = {}
    for key in (
        "stockwiki_code_root",
        "stockwiki_workspace_root",
        "iqs_code_root",
        "iqs_release_root",
    ):
        directory = tmp_path / key
        directory.mkdir(parents=True, exist_ok=True)
        roots[key] = str(directory)
    endpoint = OwnerConsentEndpoint(roots)
    work_store = tmp_path / "work.sqlite"
    budget_file = tmp_path / "policy.json"
    return StockWikiWorkDecisionAuthority(
        endpoint,
        work_store=work_store,
        budget_policy_file=budget_file,
        consumer_id="consumer-1",
        confirmation_id="rc1_" + "a" * 64,
        applied_port=applied_port,
    )


def test_b02_work_decision_authority_uses_applied_port_without_sqlite(tmp_path, monkeypatch):
    request = {
        "kind": "known_response_resolution",
        "work_item_id": "WORK_1",
        "idempotency_key": "idem-1",
    }
    confirmation = {
        "owner_store_id": "STORE_1",
        "owner_principal": "owner-1",
        "confirmation_id": "rc1_" + "a" * 64,
        "action_id": "idem-1",
        "request_sha256": canonical_sha256(request),
        "confirmed_at": "2026-12-01T00:00:00Z",
    }
    expected_grant = {
        "owner_store_id": "STORE_1",
        "principal_id": "owner-1",
        "confirmation_id": "rc1_" + "a" * 64,
        "action_id": "idem-1",
        "request_sha256": canonical_sha256(request),
        "confirmed_at": "2026-12-01T00:00:00Z",
    }
    value = {
        "request": {"decision_request": request},
        "confirmation": confirmation,
        "owner_policy": {"protocol": "stockwiki.refresh_owner_policy/1.2.0"},
        "admission_mode": "current_permissions",
    }

    # Case 1: Already applied in local journal -> permits replay without fresh_registration.
    repo = MemoryAppliedDecisionRepo(
        applied={("WORK_1", "idem-1"): {"request": request, "grant": expected_grant}}
    )
    authority = _authority_fixture(tmp_path, repo)
    modes: list[str] = []

    def fake_read(mode: str) -> dict[str, Any]:
        modes.append(mode)
        return {**value, "admission_mode": mode}

    monkeypatch.setattr(authority, "_read_native_inspection", fake_read)
    assert authority.inspect_confirmation()["admission_mode"] == "current_permissions"
    assert modes == ["current_permissions"]
    assert len(repo.calls) == 1

    # Case 2: Mismatched grant fails with existing action conflict.
    forged = copy.deepcopy(value)
    forged["confirmation"]["action_id"] = "tampered"
    with pytest.raises(ValueError, match="owner_work_existing_action_conflict"):
        authority._existing_applied(forged)

    # Case 3: Not yet applied -> must run fresh_registration and verify stability.
    empty_repo = MemoryAppliedDecisionRepo()
    fresh_authority = _authority_fixture(tmp_path, empty_repo)
    modes.clear()
    monkeypatch.setattr(fresh_authority, "_read_native_inspection", fake_read)
    assert fresh_authority.inspect_confirmation()["admission_mode"] == "fresh_registration"
    assert modes == ["current_permissions", "fresh_registration"]


def test_b02_real_b3_repositories_satisfy_their_protocol_ports_structurally():
    admission_repo: RefreshAdmissionRowPort = refresh_admission_repository()
    for method in (
        "admission_row",
        "work_item_row",
        "binding_record",
        "has_run_ref",
        "insert_admission",
        "list_confirmation_ids",
    ):
        assert callable(getattr(admission_repo, method)), method

    pack_repo: QuestionPackStoragePort = question_pack_storage()
    for method in (
        "find_pack_id_for_attempt",
        "read_pack_member_attempt",
        "has_answer_checkpoint",
        "read_subject_send_receipt_json",
        "execution_attempt_exists",
        "insert_question_pack",
        "insert_question_pack_send",
        "insert_question_pack_outcome",
        "read_pack",
        "run_read_transaction",
    ):
        assert callable(getattr(pack_repo, method)), method

    applied_repo: WorkDecisionAppliedPort = SQLiteWorkDecisionAppliedRepository()
    assert callable(applied_repo.has_applied_owner_work_decision)
