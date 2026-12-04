"""Synthetic original receipts; readonly owner inspection, never financial gold."""

import copy
from contextlib import closing

import pytest

from src.utils.quick_scan_known_outcome_journal import OwnerWorkDecisionAuthority
from src.utils.quick_scan_result_outbox import canonical_sha256
from src.utils.quick_scan_work_store import WorkConflictError
from tests.unit.test_quick_scan_known_outcome import (
    arguments,
    authority,
    fixture,
    resolve,
)


class Capture(OwnerWorkDecisionAuthority):
    def authorize(self, request):
        self.request = copy.deepcopy(request)
        raise PermissionError("synthetic capture, not an approval")


def source(tmp_path, **kwargs):
    store, clock, members, pack, receipt, policy, context = fixture(tmp_path, **kwargs)
    clock[0] += 121
    capture = Capture()
    with pytest.raises(PermissionError, match="synthetic capture"):
        store.resolve_known_response(
            members[0]["work_item_id"],
            **arguments(store, members, pack, receipt, owner_authority=capture),
        )
    return store, clock, members, pack, receipt, policy, capture.request


def test_readonly_exact_original_request_uses_same_preflight_and_changes_no_bytes(tmp_path):
    from src.utils.quick_scan_work_decision_inspect import inspect_work_decision

    store, clock, _, _, _, policy, request = source(tmp_path)
    before = store.path.read_bytes()
    out = inspect_work_decision(store.path, request, policy=policy, clock=lambda: clock[0])
    assert set(out) == {
        "protocol",
        "request",
        "request_sha256",
        "subject_dispatch_receipt",
        "observed_at",
        "API_requests",
        "database_writes",
    }
    assert out["protocol"] == "stockqa.work_decision_inspection/1.0.0"
    assert out["request"] == request
    assert out["request_sha256"] == canonical_sha256(request)
    assert (
        out["subject_dispatch_receipt"]["receipt_sha256"]
        == request["physical"]["subject_dispatch_receipt_sha256"]
    )
    assert out["API_requests"] == out["database_writes"] == 0
    assert store.path.read_bytes() == before
    with closing(store._connect()) as con:
        assert con.execute("SELECT count(*) FROM quick_scan_owner_work_decision").fetchone()[0] == 0


@pytest.mark.parametrize(
    "fault",
    [
        "receipt",
        "payload",
        "physical-cost",
        "lease",
        "subject",
        "attempt",
        "budget-id",
        "reason",
        "extra",
    ],
)
def test_foreign_or_changed_input_not_authenticated_by_matching_caller_hash(tmp_path, fault):
    from src.utils.quick_scan_work_decision_inspect import inspect_work_decision

    store, clock, _, _, _, policy, request = source(tmp_path)
    wrong = copy.deepcopy(request)
    if fault == "receipt":
        wrong["physical"]["receipt_sha256"] = "a" * 64
    if fault == "payload":
        wrong["physical"]["request_payload_sha256"] = "b" * 64
    if fault == "physical-cost":
        wrong["physical"]["actual_cost_micros"] = 1
    if fault == "lease":
        wrong["physical"]["lease_token"] = "wrong"
    if fault == "subject":
        wrong["physical"]["subject_binding"]["subject_ref"]["entity_id"] = "ENT_WRONG"
    if fault == "attempt":
        wrong["attempt_id"] = "wrong"
    if fault == "budget-id":
        wrong["physical"]["budget_policy_id"] = "wrong"
    if fault == "reason":
        wrong["reason"] = "provider_error"
    if fault == "extra":
        wrong["approved"] = True
    before = store.path.read_bytes()
    with pytest.raises((ValueError, RuntimeError, TypeError, KeyError)):
        inspect_work_decision(store.path, wrong, policy=policy, clock=lambda: clock[0])
    assert store.path.read_bytes() == before


def test_active_lease_refused_in_read_and_expired_intent_rederived_from_original_store(tmp_path):
    from src.utils.quick_scan_work_decision_inspect import (
        derive_work_decision,
        inspect_work_decision,
    )

    store, clock, _, _, _, policy, request = source(tmp_path)
    clock[0] -= 121
    with pytest.raises(RuntimeError, match="active_lease"):
        inspect_work_decision(store.path, request, policy=policy, clock=lambda: clock[0])
    clock[0] += 121
    intent = {
        k: request[k]
        for k in ("kind", "work_item_id", "attempt_id", "idempotency_key", "reason", "diagnostic")
    }
    before = store.path.read_bytes()
    derived = derive_work_decision(store.path, intent, policy=policy, clock=lambda: clock[0])
    assert derived["request"] == request
    assert store.path.read_bytes() == before


@pytest.mark.parametrize("fault", ["version", "route-model", "currency", "cap"])
def test_owner_deployment_policy_must_match_original_ledger_snapshot(tmp_path, fault):
    from src.utils.quick_scan_work_decision_inspect import inspect_work_decision

    store, clock, _, _, _, policy, request = source(tmp_path)
    wrong = copy.deepcopy(policy)
    if fault == "version":
        wrong["policy_version"] = 2
    if fault == "route-model":
        wrong["routes"][0]["model"] = "wrong"
    if fault == "currency":
        wrong["budget"]["currency"] = "USD"
    if fault == "cap":
        wrong["budget"]["max_requests"] += 1
    before = store.path.read_bytes()
    with pytest.raises((ValueError, RuntimeError, TypeError, KeyError)):
        inspect_work_decision(store.path, request, policy=wrong, clock=lambda: clock[0])
    assert store.path.read_bytes() == before


def test_retry_intent_reads_original_resolution_but_never_creates_new_generation(tmp_path):
    from src.utils.quick_scan_work_decision_inspect import derive_work_decision

    store, clock, members, pack, receipt, policy, request = source(tmp_path)
    resolve(store, members, pack, receipt)
    intent = dict(
        kind="retry_decision",
        work_item_id=members[0]["work_item_id"],
        idempotency_key="retry-from-real-read",
        purpose="retry_unusable_answer",
        retry_after_seconds=60,
        comparison_controls=None,
    )
    before = store.path.read_bytes()
    out = derive_work_decision(store.path, intent, policy=policy, clock=lambda: clock[0])
    assert out["request"]["target_generation"] == 2
    assert out["request"]["source_resolution_id"].startswith("owd1_")
    assert out["request"]["physical"] == request["physical"]
    assert store.path.read_bytes() == before


def test_unknown_physical_result_cannot_be_promoted_by_a_readonly_intent(tmp_path):
    from src.utils.quick_scan_work_decision_inspect import derive_work_decision

    store, clock, members, pack, receipt, policy, _ = fixture(tmp_path, outcome="unknown")
    clock[0] += 121
    before = store.path.read_bytes()
    intent = dict(
        kind="known_response_resolution",
        work_item_id=members[0]["work_item_id"],
        attempt_id=pack["members"][0]["attempt_id"],
        idempotency_key="unknown-control",
        reason="output_length",
        diagnostic=None,
    )
    with pytest.raises(WorkConflictError):
        derive_work_decision(store.path, intent, policy=policy, clock=lambda: clock[0])
    assert store.path.read_bytes() == before


def test_cold_public_decision_recovers_original_paid_attempt_without_write_owners(tmp_path):
    import json
    import subprocess
    import sys

    from tests.unit.test_quick_scan_known_outcome import immutable

    store, clock, members, pack, receipt, policy, request = source(tmp_path)
    resolution = resolve(store, members, pack, receipt)
    intent = dict(
        kind="retry_decision",
        work_item_id=request["work_item_id"],
        idempotency_key="retry-cold-original",
        purpose="retry_unusable_answer",
        retry_after_seconds=60,
        comparison_controls=None,
    )
    physical_before = immutable(store)
    budget_before = store.get_quick_scan_budget_status("pack-policy")
    database_before = store.path.read_bytes()
    assert budget_before["spent_micros"] == request["physical"]["actual_cost_micros"] == 20000
    assert budget_before["requests"] == 1

    command = """
import importlib.abc
import json
import socket
import sqlite3
import sys

class BlockWriteOwners(importlib.abc.MetaPathFinder):
    def find_spec(self, fullname, path=None, target=None):
        if fullname in {
            'src.utils.quick_scan_work_store',
            'src.utils.quick_scan_refresh_inspect',
        } or fullname.startswith('src.providers'):
            raise AssertionError('read loaded write-side dependency: ' + fullname)

connect = sqlite3.connect

def read_only(database, *args, **kwargs):
    # Native layout validation builds the expected schema in transient memory.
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
from src.utils.quick_scan_work_decision_inspect import derive_work_decision, inspect_work_decision

fixture = json.load(sys.stdin)
options = dict(policy=fixture['policy'], clock=lambda: fixture['now'])
checked = inspect_work_decision(fixture['path'], fixture['request'], **options)
retry = derive_work_decision(fixture['path'], fixture['intent'], **options)
print(json.dumps([checked, retry]))
"""
    result = subprocess.run(
        [sys.executable, "-B", "-c", command],
        input=json.dumps(
            dict(path=str(store.path), policy=policy, now=clock[0], request=request, intent=intent)
        ),
        capture_output=True,
        text=True,
        check=False,
        timeout=25,
        creationflags=getattr(subprocess, "CREATE_NO_WINDOW", 0),
    )
    assert result.returncode == 0, result.stderr
    checked, retry = json.loads(result.stdout)
    assert checked["request"] == request
    assert checked["request_sha256"] == canonical_sha256(request)
    assert retry["request"]["physical"] == request["physical"]
    assert retry["request"]["source_resolution_id"] == resolution["decision_id"]
    assert retry["request"]["target_generation"] == 2
    assert checked["subject_dispatch_receipt"] == retry["subject_dispatch_receipt"]
    assert (
        checked["subject_dispatch_receipt"]["receipt_sha256"]
        == request["physical"]["subject_dispatch_receipt_sha256"]
    )
    for proof in (checked, retry):
        assert proof["API_requests"] == proof["database_writes"] == 0
    assert store.path.read_bytes() == database_before
    assert immutable(store) == physical_before
    assert store.get_quick_scan_budget_status("pack-policy") == budget_before


def test_native_reconciliation_cold_recovers_paid_pack_and_records_rejected_proof(tmp_path):
    """Exercise the released inspection and F4 owner on the same settled state."""
    import json
    import subprocess
    import sys

    from tests.unit.test_execution_feedback_intake import (
        PYTHON,
        _cold_output,
        _failure_owner_request,
        _offline_env,
    )
    from tests.unit.test_quick_scan_known_outcome import immutable

    store, clock, members, pack, receipt, policy, original = source(tmp_path)
    resolved = resolve(store, members, pack, receipt)
    before = store.path.read_bytes()
    financial = store.get_quick_scan_budget_status("pack-policy")
    evidence = immutable(store)
    assert financial["requests"] == 1
    assert financial["spent_micros"] == 20_000

    inbox = tmp_path / "feedback"
    state = tmp_path / "f4.sqlite"
    env = {**_offline_env(tmp_path), "RESEARCH_FEEDBACK_DIR": str(inbox)}
    policy_file = tmp_path / "policy.json"
    policy_file.write_text(json.dumps(policy), encoding="utf8")
    intent_file = tmp_path / "intent.json"
    intent_file.write_text(
        json.dumps(
            dict(
                kind="retry_decision",
                work_item_id=original["work_item_id"],
                idempotency_key="cold-retry-keeps-original",
                purpose="retry_unusable_answer",
                retry_after_seconds=60,
                comparison_controls=None,
            )
        ),
        encoding="utf8",
    )
    changed = copy.deepcopy(original)
    changed["physical"]["receipt_sha256"] = "8" * 64
    request_file = tmp_path / "changed-request.json"
    request_file.write_text(json.dumps(changed), encoding="utf8")
    program = """
import importlib.abc
import sqlite3
import sys
import time

class NativeHistoryOnly(importlib.abc.MetaPathFinder):
    def find_spec(self, fullname, path=None, target=None):
        if fullname in {
            "src.utils.quick_scan_owner_refresh_journal",
            "src.utils.quick_scan_question_pack_journal",
            "src.utils.quick_scan_subject_journal",
            "src.utils.quick_scan_known_outcome_journal",
            "src.utils.quick_scan_work_store",
        } or fullname.startswith("src.providers"):
            raise AssertionError("cold reconciliation loaded a writer: " + fullname)

connect = sqlite3.connect

def readonly(database, *args, **kwargs):
    if database != ":memory:":
        assert kwargs.get("uri") and str(database).endswith("?mode=ro"), database
    return connect(database, *args, **kwargs)

sys.meta_path.insert(0, NativeHistoryOnly())
sqlite3.connect = readonly
clock = float(sys.argv[1])
time.time = lambda: clock
from src.utils.quick_scan_work_decision_inspect_cli import main, native_cli_exit
sys.argv = [sys.argv[0], *sys.argv[2:]]
raise SystemExit(native_cli_exit(main))
"""
    command = [
        sys.executable,
        "-B",
        "-c",
        program,
        str(clock[0]),
        "--ledger",
        str(store.path),
        "--policy",
        str(policy_file),
    ]
    results = []
    for option, input_path in [("--intent", intent_file), ("--request", request_file)]:
        results.append(
            subprocess.run(
                [*command, option, str(input_path)],
                cwd=tmp_path,
                env=env,
                capture_output=True,
                # The child writes UTF-8 even if the Windows parent uses a legacy code page.
                encoding="utf-8",
                check=False,
                timeout=30,
                creationflags=getattr(subprocess, "CREATE_NO_WINDOW", 0),
            )
        )
    restored, rejected = results
    assert restored.returncode == 0, restored.stderr
    body = json.loads(restored.stdout)
    assert body["request"]["physical"] == original["physical"]
    assert body["request"]["source_resolution_id"] == resolved["decision_id"]
    assert (
        body["subject_dispatch_receipt"]["receipt_sha256"]
        == original["physical"]["subject_dispatch_receipt_sha256"]
    )
    assert body["database_writes"] == body["API_requests"] == 0
    assert rejected.returncode == 2, rejected.stderr
    refusal = json.loads(rejected.stdout)
    assert refusal["error_code"] == "owner_work_read_inspection_rejected"
    assert refusal["database_writes"] == refusal["API_requests"] == 0
    (marker,) = inbox.glob("feedback-*.ready")
    (event,) = [json.loads(line) for line in marker.with_suffix(".jsonl").read_bytes().splitlines()]
    assert event["disposition"] == "deviation"
    for operation in ("triage", "reconcile"):
        observation = _failure_owner_request(operation, event)
        payload = _cold_output(
            [
                *PYTHON,
                "-m",
                "src.utils.quick_scan_feedback_owner",
                "--state",
                str(state),
                operation,
            ],
            input=json.dumps(observation).encode(),
            cwd=tmp_path,
            env=env,
            timeout=30,
        )
        result = json.loads(payload)["result"]
        assert result["evidence_ref"] == event["evidence_ref"]
        if operation == "triage":
            assert result["diagnostic"]["root_type"] == "ValueError"
            assert result["diagnostic"]["chain"] and result["issue_ref"]
        else:
            assert result["job_status"] == "failed"
    assert store.path.read_bytes() == before
    assert immutable(store) == evidence
    assert store.get_quick_scan_budget_status("pack-policy") == financial
