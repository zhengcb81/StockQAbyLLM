"""D3: force-kill mid-flight, cold recovery, and zero duplicate paid dispatch.

The provider accepts the first POST over a real socket and then deliberately
never answers. A real operating-system kill terminates the child while that
request is in flight, after which a second, independent process resumes the
same run root. The assertions are the money ones: exactly one paid attempt is
recorded, it stays in an unknown-but-durable phase, and no later process may
dispatch it again.
"""

from __future__ import annotations

import sqlite3
import subprocess
import sys
import threading
import time
from pathlib import Path

import pytest

from src.utils.quick_scan_work_store import QuickScanWorkStore
from tests.integration.e2e_offline.harness import (
    ENTITY_ID,
    POLICY_ID,
    QUESTIONS,
    ChildWorkspace,
    default_responder,
    machine_json_lines,
    receipt_plan,
    serving,
)

pytestmark = pytest.mark.e2e_offline

KILL_TIMEOUT_SECONDS = 180.0
ANSWER_TIMEOUT_SECONDS = 240.0
#: Durable phases that mean "a paid request may already have left this host".
UNKNOWN_PHASES = frozenset({"send_intent", "uncertain"})


def _question_ids() -> list[str]:
    return [item["question_id"] for item in QUESTIONS]


def _work_id(store: QuickScanWorkStore, question_id: str) -> str:
    found = store.find_work_items(entity_id=ENTITY_ID, question_ids=[question_id])
    items = found[question_id]
    assert items, f"no work item recorded for {question_id}"
    return str(items[0]["work_item_id"])


def _attempt_phases(store: QuickScanWorkStore, question_id: str) -> list[str]:
    return [str(attempt["phase"]) for attempt in store.list_attempts(_work_id(store, question_id))]


def _phases_if_registered(store: QuickScanWorkStore, question_id: str) -> list[str]:
    """Work items are created lazily, so an unregistered question has no attempts."""
    if not store.find_work_items(entity_id=ENTITY_ID, question_ids=[question_id])[question_id]:
        return []
    return _attempt_phases(store, question_id)


def _budget(database: Path) -> dict:
    return QuickScanWorkStore(database).get_quick_scan_budget_status(POLICY_ID)


def _integrity(database: Path) -> str:
    with sqlite3.connect(database) as connection:
        return str(connection.execute("PRAGMA integrity_check").fetchone()[0])


def _wait_for(predicate, *, timeout: float, interval: float = 0.05) -> bool:
    deadline = time.monotonic() + timeout
    while time.monotonic() < deadline:
        if predicate():
            return True
        time.sleep(interval)
    return False


def _terminate(process: subprocess.Popen) -> int:
    """Terminate the real child exactly as an operator kill would."""
    assert process.poll() is None, "the child had already exited before the kill"
    process.kill()
    try:
        process.communicate(timeout=60)
    except subprocess.TimeoutExpired:
        process.kill()
        process.communicate(timeout=60)
    assert process.returncode is not None
    return int(process.returncode)


def _first_responder(release: threading.Event):
    def responder(request):
        if request.sequence == 1:
            # Hold the socket open: the child has already sent a paid request.
            release.wait(timeout=KILL_TIMEOUT_SECONDS)
        return receipt_plan(request.question_id or QUESTIONS[0]["question_id"])

    return responder


def _await_send_intent(workspace: ChildWorkspace) -> None:
    """Wait until the child has a durably recorded paid dispatch for question one."""
    first = _question_ids()[0]

    def recorded() -> bool:
        if not workspace.database.exists():
            return False
        phases = _phases_if_registered(QuickScanWorkStore(workspace.database), first)
        return bool(phases) and set(phases) <= (UNKNOWN_PHASES | {"prepared"})

    assert _wait_for(
        recorded, timeout=KILL_TIMEOUT_SECONDS
    ), "the send intent was not durably recorded before the response"


def test_force_kill_during_in_flight_request_leaves_one_unknown_paid_attempt(tmp_path):
    release = threading.Event()
    workspace = ChildWorkspace(tmp_path, base_url="https://127.0.0.1:0")
    with serving(_first_responder(release)) as endpoint:
        workspace.base_url = endpoint.base_url
        workspace.materialize()
        workspace.install_guard(allow_port=endpoint.port)

        process = workspace.start()
        try:
            assert (
                endpoint.wait_for_first_request(timeout=KILL_TIMEOUT_SECONDS) is not None
            ), "the child never reached the provider"
            assert endpoint.request_count == 1
            _await_send_intent(workspace)
            returncode = _terminate(process)
        finally:
            release.set()
            if process.poll() is None:
                process.kill()
                process.communicate(timeout=60)

        assert returncode != 0, "a force-killed child must not report success"
        assert endpoint.request_count == 1, "the kill must not trigger a retry"

        store = QuickScanWorkStore(workspace.database)
        first, second = _question_ids()
        phases = _attempt_phases(store, first)
        assert len(phases) == 1 and phases[0] in (UNKNOWN_PHASES | {"prepared"}), phases
        assert store.get_answer_checkpoint(_work_id(store, first)) is None
        assert _phases_if_registered(store, second) == []

        status = _budget(workspace.database)
        assert status["requests"] == 1
        # The single paid dispatch stays an unresolved reservation: it is either
        # still in flight or already classified as an unreconciled outcome.
        assert status["in_flight"] + status["unreconciled_attempts"] == 1
        assert status["spent_micros"] == 0
        assert status["reserved_micros"] > 0
        assert status["max_requests"] == 100

        # The half-written database must still be a consistent database.
        assert _integrity(workspace.database) == "ok"
        assert not workspace.output_path.exists()

        # No grandchild process survived the kill, and nothing escaped the root.
        assert workspace.child_spawns == []
        assert workspace.network_attempts == []
        assert workspace.real_home_accesses == []


def test_cold_recovery_never_replays_the_unknown_request(tmp_path):
    release = threading.Event()
    workspace = ChildWorkspace(tmp_path, base_url="https://127.0.0.1:0")
    with serving(_first_responder(release)) as endpoint:
        workspace.base_url = endpoint.base_url
        workspace.materialize()
        workspace.install_guard(allow_port=endpoint.port)

        process = workspace.start()
        try:
            assert endpoint.wait_for_first_request(timeout=KILL_TIMEOUT_SECONDS) is not None
            _await_send_intent(workspace)
            _terminate(process)
        finally:
            release.set()
            if process.poll() is None:
                process.kill()
                process.communicate(timeout=60)

        first, second = _question_ids()
        store = QuickScanWorkStore(workspace.database)
        killed_attempts = store.list_attempts(_work_id(store, first))
        requests_after_kill = endpoint.request_count
        assert requests_after_kill == 1
        assert len(killed_attempts) == 1
        assert killed_attempts[0]["phase"] in (UNKNOWN_PHASES | {"prepared"})

        # A brand new process resumes the very same run root.
        recovered = workspace.run(timeout=ANSWER_TIMEOUT_SECONDS)

        store = QuickScanWorkStore(workspace.database)
        # The unknown paid attempt is preserved verbatim and never re-sent.
        assert store.list_attempts(_work_id(store, first)) == killed_attempts
        assert store.get_answer_checkpoint(_work_id(store, first)) is None
        assert [record.question_id for record in endpoint.requests].count(first) == 1
        # The card's money rule: with an unresolved paid dispatch on record, the
        # resumed run must add ZERO external requests (total stays at one).
        assert endpoint.request_count == requests_after_kill
        assert [record.question_id for record in endpoint.requests].count(first) == 1
        assert _phases_if_registered(store, second) == ["abandoned_unsent"]
        assert store.get_answer_checkpoint(_work_id(store, second)) is None
        assert recovered.returncode != 0, "an unresolved payment must not be reported as success"
        assert _integrity(workspace.database) == "ok"
        assert workspace.network_attempts == []
        assert workspace.real_home_accesses == []


def test_recovery_only_entry_reports_the_unknown_without_dispatching(tmp_path):
    release = threading.Event()
    workspace = ChildWorkspace(tmp_path, base_url="https://127.0.0.1:0")
    with serving(_first_responder(release)) as endpoint:
        workspace.base_url = endpoint.base_url
        workspace.materialize()
        workspace.install_guard(allow_port=endpoint.port)

        process = workspace.start()
        try:
            assert endpoint.wait_for_first_request(timeout=KILL_TIMEOUT_SECONDS) is not None
            _await_send_intent(workspace)
            _terminate(process)
        finally:
            release.set()
            if process.poll() is None:
                process.kill()
                process.communicate(timeout=60)

        first = _question_ids()[0]
        store = QuickScanWorkStore(workspace.database)
        before = store.list_attempts(_work_id(store, first))
        requests_before = endpoint.request_count

        recovered = workspace.run(
            "--recover-checkpoints", "--seal-deliveries", timeout=ANSWER_TIMEOUT_SECONDS
        )
        assert (
            endpoint.request_count == requests_before
        ), "recovery-only must not dispatch any paid request"
        assert recovered.returncode in {0, 1}, recovered.stdout[-4000:] + recovered.stderr[-4000:]

        store = QuickScanWorkStore(workspace.database)
        assert store.list_attempts(_work_id(store, first)) == before
        status = _budget(workspace.database)
        assert status["in_flight"] + status["unreconciled_attempts"] == 1
        assert status["reserved_micros"] > 0
        combined = recovered.stdout + recovered.stderr
        reports = [
            document
            for document in machine_json_lines(recovered.stdout)
            if isinstance(document, dict) and "API_requests" in document
        ]
        assert reports, combined[-3000:]
        report = reports[-1]
        assert report["API_requests"] == 0
        assert report["model_calls"] == 0
        assert report["dispatch_started"] is False
        assert _integrity(workspace.database) == "ok"


def test_killed_child_leaves_no_live_process_behind(tmp_path):
    """The killed tree is really gone before the next process touches the state."""
    release = threading.Event()
    workspace = ChildWorkspace(tmp_path, base_url="https://127.0.0.1:0")
    with serving(_first_responder(release)) as endpoint:
        workspace.base_url = endpoint.base_url
        workspace.materialize()
        workspace.install_guard(allow_port=endpoint.port)
        process = workspace.start()
        try:
            assert endpoint.wait_for_first_request(timeout=KILL_TIMEOUT_SECONDS) is not None
            child_pid = process.pid
            _terminate(process)
        finally:
            release.set()
            if process.poll() is None:
                process.kill()
                process.communicate(timeout=60)

        assert process.poll() is not None
        # The app never spawns a helper of its own, so no grandchild can linger.
        assert workspace.child_spawns == []
        # A fresh interpreter proves the pid is gone on this platform.
        probe = subprocess.run(
            [
                sys.executable,
                "-B",
                "-c",
                (
                    "import os, sys\n"
                    "pid = int(sys.argv[1])\n"
                    "try:\n"
                    "    os.kill(pid, 0)\n"
                    "except OSError:\n"
                    "    print('gone')\n"
                    "else:\n"
                    "    print('alive')\n"
                ),
                str(child_pid),
            ],
            capture_output=True,
            text=True,
            encoding="utf-8",
            timeout=60,
            creationflags=getattr(subprocess, "CREATE_NO_WINDOW", 0),
        )
        assert probe.returncode == 0, probe.stderr
        assert "gone" in probe.stdout, f"killed child {child_pid} is still alive"


def test_kill_before_dispatch_spends_nothing_and_leaves_no_attempt(tmp_path):
    """The other half of the money rule: a kill before the POST costs zero requests."""
    workspace = ChildWorkspace(tmp_path, base_url="https://127.0.0.1:0")
    with serving(default_responder) as endpoint:
        workspace.base_url = endpoint.base_url
        workspace.materialize()
        workspace.install_guard(allow_port=endpoint.port)

        process = workspace.start()
        try:
            # Terminate immediately: the interpreter has barely started, so no
            # paid request can have been dispatched yet.
            killed_before_dispatch = process.pid
            _terminate(process)
        finally:
            if process.poll() is None:
                process.kill()
                process.communicate(timeout=60)

        assert killed_before_dispatch > 0
        assert endpoint.request_count == 0, "a pre-dispatch kill must spend nothing"
        assert endpoint.requests == []
        # No paid attempt, no reservation and no checkpoint may exist yet.
        if workspace.database.exists():
            assert _budget(workspace.database)["requests"] == 0
            assert _budget(workspace.database)["reserved_micros"] == 0
            assert _integrity(workspace.database) == "ok"
            for question_id in _question_ids():
                store = QuickScanWorkStore(workspace.database)
                assert _phases_if_registered(store, question_id) in (
                    [],
                    ["prepared"],
                    ["abandoned_unsent"],
                )
        assert not workspace.output_path.exists()
        assert workspace.child_spawns == []

        # Nothing was spent, so a later cold run must still be able to finish.
        recovered = workspace.run(timeout=ANSWER_TIMEOUT_SECONDS)
        assert recovered.returncode == 0, recovered.stdout[-4000:] + recovered.stderr[-4000:]
        assert endpoint.request_count == len(QUESTIONS)
        store = QuickScanWorkStore(workspace.database)
        for question_id in _question_ids():
            assert _phases_if_registered(store, question_id) == ["response_available"]
        status = _budget(workspace.database)
        assert status["requests"] == len(QUESTIONS)
        assert status["unreconciled_attempts"] == 0
        assert status["spent_micros"] > 0
