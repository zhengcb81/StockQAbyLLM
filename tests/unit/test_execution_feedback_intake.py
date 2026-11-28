"""Public offline StockQA failure intake and origin-preserving cold readback."""

import hashlib
import json
import os
import shutil
import subprocess
import sys
import time
from concurrent.futures import ThreadPoolExecutor
from pathlib import Path
from unittest.mock import Mock

import pytest

from src.utils import logger as diagnostics
from tests.unit.test_qa_question_pack import engine, q

ROOT = Path(__file__).resolve().parents[2]
PYTHON = [sys.executable, "-B", "-X", "utf8"]


def _cold_output(command, *, cwd, env, timeout, input=None):
    stdio = {"stdin": subprocess.DEVNULL} if input is None else {"input": input}
    completed = subprocess.run(
        command,
        cwd=cwd,
        env=env,
        timeout=timeout,
        capture_output=True,
        check=True,
        creationflags=getattr(subprocess, "CREATE_NO_WINDOW", 0),
        **stdio,
    )
    return completed.stdout


def _offline_env(root):
    env = {
        key: value
        for key, value in os.environ.items()
        if key.upper() in {"PATH", "PATHEXT", "COMSPEC", "SYSTEMROOT", "WINDIR", "SYSTEMDRIVE"}
    }
    env.update(
        {
            key: str(root)
            for key in (
                "HOME",
                "USERPROFILE",
                "TEMP",
                "TMP",
                "TMPDIR",
                "APPDATA",
                "LOCALAPPDATA",
                "XDG_STATE_HOME",
            )
        }
    )
    guard = root / "sitecustomize.py"
    guard.write_text(
        "import sys\ndef offline(event, args):\n"
        "    if event in ('socket.connect','socket.getaddrinfo','socket.sendto'):\n"
        "        raise RuntimeError('offline test')\nsys.addaudithook(offline)\n",
        encoding="ascii",
    )
    env.update(
        PYTHONPATH=os.pathsep.join([str(root), str(ROOT)]),
        PYTHONDONTWRITEBYTECODE="1",
        PYTHONUTF8="1",
    )
    return env


def _failure_owner_request(kind, event):
    payload = {"occurrence_id": "test-occurrence", "observation": event}
    action_id = hashlib.sha256(kind.encode()).hexdigest()
    wire = json.dumps(["stockqa", kind, action_id, payload], sort_keys=True, separators=(",", ":"))
    return {
        "schema_version": "feedback-action/1",
        "owner": "stockqa",
        "kind": kind,
        "method": "lookup" if kind == "reconcile" else "submit",
        "action_id": action_id,
        "payload": payload,
        "request_digest": hashlib.sha256(wire.encode()).hexdigest(),
    }


class OpaqueError(RuntimeError):
    def __getattribute__(self, name):
        if name in {"__dict__", "__cause__", "__context__", "__traceback__", "diagnostic"}:
            raise RuntimeError("private property")
        return super().__getattribute__(name)


@pytest.mark.parametrize("hosted", [False, True], ids=["standalone", "host"])
@pytest.mark.parametrize("blocked", ["none", "diagnostics", "all"])
def test_public_spend_preflight_is_cold_readable_by_the_original_identity(
    tmp_path, hosted, blocked
):
    env = _offline_env(tmp_path)
    source = tmp_path / "inbox"
    projection = tmp_path / "observations.jsonl"
    env.update(
        RESEARCH_FEEDBACK_DIR=str(source),
        RESEARCH_FEEDBACK_OUT=str(projection),
    )
    if hosted:
        env.update(
            RESEARCH_FEEDBACK_RUN_ID="host-run-a", RESEARCH_FEEDBACK_ATTEMPT_ID="host-attempt-1"
        )
    if blocked != "none":
        unavailable = tmp_path / "unavailable"
        unavailable.write_bytes(b"occupied")
        env.update(
            RESEARCH_FEEDBACK_DIR=str(unavailable),
            RESEARCH_FEEDBACK_OUT=str(unavailable / "out.jsonl"),
            TEST_OWNER_INBOX=str(unavailable / "native"),
        )
        with (tmp_path / "sitecustomize.py").open("a", encoding="ascii") as guard:
            guard.write(
                "import os\nfrom pathlib import Path\n"
                "from src.utils import execution_feedback\n"
                "execution_feedback.DEFAULT_INBOX=Path(os.environ['TEST_OWNER_INBOX'])\n"
            )
    if blocked == "all":
        (tmp_path / "logs").write_bytes(b"occupied")
    done = subprocess.run(
        [
            *PYTHON,
            str(ROOT / "main_with_llm.py"),
            "--company",
            "Synthetic",
            "--require-search",
            "--entity-id",
            "00000000-0000-4000-8000-000000000001",
            "--config",
            "missing.json",
            "--output",
            "result.json",
        ],
        cwd=tmp_path,
        env=env,
        capture_output=True,
        timeout=30,
        stdin=subprocess.DEVNULL,
        creationflags=getattr(subprocess, "CREATE_NO_WINDOW", 0),
    )
    assert done.returncode == 2
    machine = json.loads(done.stdout)
    assert machine["schema"] == "stockqa.spend_preflight/1.0.0"
    assert machine["status"] == "needs_configuration" and machine["blocked"]
    assert machine["reason"] == "spend_authorization_missing"
    if hosted:
        assert machine["run_id"] == "host-run-a"
        assert machine.get("attempt_id") == "host-attempt-1"
    if blocked == "none":
        (event,) = [json.loads(path.read_bytes()) for path in source.glob("*.jsonl")]
        assert event["run_id"] == machine["run_id"]
        assert event["attempt_id"] == machine["attempt_id"]
    else:
        assert machine["run_id"].encode() in done.stderr
        assert machine["attempt_id"].encode() in done.stderr
    assert not (tmp_path / "result.json").exists()
    assert not list(tmp_path.rglob("*.sqlite"))
    assert not list(tmp_path.rglob("*.sqlite3"))

    # A fresh reader uses only the public run/attempt and the original storage roots.
    reader = tmp_path / "cold"
    reader.mkdir()
    before = {path: path.read_bytes() for path in tmp_path.rglob("*") if path.is_file()}
    command = [
        *PYTHON,
        "-m",
        "src.utils.quick_scan_feedback_owner",
        "--observation-dir",
        env["RESEARCH_FEEDBACK_DIR"],
        "--log-dir",
        str(tmp_path / "logs"),
        "runtime-history",
        "--run-id",
        machine["run_id"],
        "--attempt-id",
        machine["attempt_id"],
    ]

    def cold_read():
        return json.loads(_cold_output(command, cwd=reader, env=env, timeout=30))

    history = cold_read()
    assert cold_read() == history
    assert {path: path.read_bytes() for path in tmp_path.rglob("*") if path.is_file()} == before
    assert (history["run_id"], history["attempt_id"]) == (machine["run_id"], machine["attempt_id"])
    if blocked == "all":
        assert history["status"] == "unavailable_or_absent"
        assert history["failures"] == []
    else:
        assert history["status"] == "available"
        (failure,) = history["failures"]
        assert failure["observation"]["refusal_code"] == machine["reason"]
        assert failure["diagnostic"]["outcome_source"] == "returned_status"
        assert failure["diagnostic"]["references"]["attempt_id"] == machine["attempt_id"]
        assert failure["cost_state"] == "not_applicable"


@pytest.mark.parametrize("stop_after_intent", [False, True])
def test_public_dispatch_can_be_cold_read_after_a_success_or_process_stop(
    tmp_path, stop_after_intent
):
    env = _offline_env(tmp_path)
    env.update(
        RESEARCH_FEEDBACK_DIR=str(tmp_path / "inbox"),
        RESEARCH_FEEDBACK_RUN_ID="original-cli",
        RESEARCH_FEEDBACK_ATTEMPT_ID="original-cli-attempt",
    )
    launcher = tmp_path / "launch.py"
    launcher.write_text(
        "import sys, threading\n"
        "from pathlib import Path\n"
        "from pytest import MonkeyPatch\n"
        "from tests.integration.test_quick_scan_cli import _invoke, _ordered_policy, "
        "_ordered_provider_configs, _response\n"
        "should_stop = sys.argv[1] == 'stop'\n"
        "def post(*args, **kw):\n"
        "    with Path('posts.txt').open('a', encoding='ascii') as fd:\n"
        "        fd.write('request\\n')\n"
        "    if should_stop:\n"
        "        threading.Event().wait(45)\n"
        "        raise RuntimeError('test transport timeout')\n"
        "    return _response()\n"
        "with MonkeyPatch.context() as patches:\n"
        "    code, _, _ = _invoke(patches, Path.cwd(), provider_name='primary', "
        "provider_configs=_ordered_provider_configs(), model_policy=_ordered_policy(), responses=post)\n"
        "sys.exit(code)\n",
        encoding="ascii",
    )
    worker = subprocess.Popen(
        [*PYTHON, str(launcher), "stop" if stop_after_intent else "complete"],
        cwd=tmp_path,
        env=env,
        stdout=subprocess.PIPE,
        stderr=subprocess.PIPE,
        stdin=subprocess.DEVNULL,
        creationflags=getattr(subprocess, "CREATE_NO_WINDOW", 0),
    )
    sent = tmp_path / "posts.txt"
    try:
        if stop_after_intent:
            until = time.monotonic() + 35
            while not sent.exists() and worker.poll() is None and time.monotonic() < until:
                time.sleep(0.025)
            assert sent.is_file() and worker.poll() is None
            worker.kill()
        stdout, stderr = worker.communicate(timeout=40)
        if not stop_after_intent:
            assert worker.returncode == 0, (stdout, stderr)
    finally:
        if worker.poll() is None:
            worker.kill()
            worker.communicate(timeout=10)
    assert sent.read_text(encoding="ascii").splitlines() == ["request"]
    assert (tmp_path / "result.json").exists() is not stop_after_intent

    ledger = tmp_path / "quick_scan_work.sqlite"
    before = ledger.read_bytes()
    reader = tmp_path / "new-process"
    reader.mkdir()
    cold = json.loads(
        _cold_output(
            [
                *PYTHON,
                "-m",
                "src.utils.quick_scan_feedback_owner",
                "--log-dir",
                str(tmp_path / "logs"),
                "runtime-history",
                "--run-id",
                "original-cli",
                "--attempt-id",
                "original-cli-attempt",
            ],
            cwd=reader,
            env=env,
            timeout=30,
        )
    )
    phases = cold["phases"]
    stages = [stage["stage"] for stage in phases]
    assert stages[:2] == ["cli.started", "transport.intent"]
    assert phases[0]["entry"] == "main_with_llm.py"
    assert phases[0]["options"] and phases[0]["version"]
    assert phases[1]["references"]["work_attempt_id"]
    if stop_after_intent:
        assert stages == ["cli.started", "transport.intent"]
        assert cold["invocation_status"] == "outcome_unknown"
        assert cold["cost_state"] == "unknown"
    else:
        assert stages == [
            "cli.started",
            "transport.intent",
            "transport.response_received",
            "transport.response_persisted",
            "cli.exited",
        ]
        assert phases[-1]["exit_code"] == 0
        assert cold["invocation_status"] == "completed"
    assert ledger.read_bytes() == before
    assert sent.read_text(encoding="ascii").splitlines() == ["request"]


def test_suppressed_original_and_unreadable_attributes_do_not_skip_failed_finalization(
    tmp_path, monkeypatch
):
    monkeypatch.setenv("RESEARCH_FEEDBACK_DIR", str(tmp_path / "inbox"))
    try:
        raise OpaqueError("private-sentinel")
    except OpaqueError:
        try:
            raise RuntimeError("private-sentinel") from None
        except RuntimeError as exc:
            error = exc
    e, provider, lifecycle = engine()
    provider.error = error
    batch = e.process_questions([q(1)], question_pack_size=2)
    trace = batch.results[0].metadata["failure_diagnostic"]
    assert [x["type"] for x in trace["chain"]] == ["RuntimeError", "OpaqueError"]
    assert len(lifecycle.failed) == 1 and len(provider.calls) == 1
    assert "private-sentinel" not in json.dumps(trace)


@pytest.mark.parametrize(
    ("ending", "terminal_stage"), [("return", "cli.return"), ("raise", "cli.run")]
)
def test_local_step_diagnostic_does_not_explain_independent_invocation_failure(
    tmp_path, monkeypatch, ending, terminal_stage
):
    outbox = tmp_path / "feedback"
    monkeypatch.setenv("RESEARCH_FEEDBACK_DIR", str(outbox))

    @diagnostics.observed_command
    def run():
        diagnostics.record_execution_failure(
            None,
            ValueError("synthetic private decode message"),
            stage="owner.local.received_checkpoint.member_decode",
            explains_invocation=False,
        )
        if ending == "raise":
            raise RuntimeError("synthetic independent exit message")
        return 7

    if ending == "raise":
        with pytest.raises(RuntimeError):
            run()
    else:
        assert run() == 7
    results = [json.loads(path.read_bytes()) for path in outbox.glob("feedback-*.cause.json")]
    assert {r["diagnostic"]["stage"] for r in results} == {
        "owner.local.received_checkpoint.member_decode",
        terminal_stage,
    }
    assert len({r["observation"]["run_id"] for r in results}) == 1
    assert len({r["observation"]["step_id"] for r in results}) == 2
    assert "synthetic private" not in json.dumps(results)


def test_diagnostic_constructor_failure_preserves_original_pack_cleanup(tmp_path, monkeypatch):
    monkeypatch.setenv("RESEARCH_FEEDBACK_DIR", str(tmp_path / "inbox"))
    monkeypatch.setattr(
        diagnostics, "build_failure_diagnostic", Mock(side_effect=OSError("unwritable"))
    )
    e, provider, lifecycle = engine()
    provider.error = OpaqueError("private-sentinel")
    batch = e.process_questions([q(1)], question_pack_size=2)
    assert batch.results[0].answer.status == "error"
    assert len(lifecycle.failed) == len(provider.calls) == 1


@pytest.mark.parametrize("mode", ["parse", "batch", "validation", "inspection"])
def test_ordinary_failure_reaches_outbox_and_cold_owner(mode, tmp_path):
    inbox = tmp_path / "inbox"
    state = tmp_path / "feedback.sqlite"
    env = {
        **_offline_env(tmp_path),
        "RESEARCH_FEEDBACK_DIR": str(inbox),
        "STOCKQA_FEEDBACK_STATE": str(state),
    }
    params = {
        "parse": ["--question-pack-size", "0"],
        "batch": ["--batch", "absent.txt"],
        "validation": ["--company", "Synthetic", "--require-search"],
        "inspection": [
            "--ledger",
            "absent.sqlite",
            "--policy",
            "absent.yaml",
            "--request",
            "absent.json",
        ],
    }[mode]
    program = (
        ["-m", "src.utils.quick_scan_refresh_inspect_cli"]
        if mode == "inspection"
        else [str(ROOT / "main_with_llm.py"), "--output", str(tmp_path / "result.json")]
    )
    done = subprocess.run(
        [*PYTHON, *program, *params],
        cwd=tmp_path,
        env=env,
        capture_output=True,
        timeout=30,
        stdin=subprocess.DEVNULL,
        creationflags=getattr(subprocess, "CREATE_NO_WINDOW", 0),
    )
    assert done.returncode != 0
    if mode == "inspection":
        assert json.loads(done.stdout)["error_code"] == "refresh_executor_inspection_rejected"
    (marker,) = inbox.glob("feedback-*.ready")
    (event,) = [json.loads(line) for line in marker.with_suffix(".jsonl").read_bytes().splitlines()]
    identity = json.loads(marker.read_bytes())
    assert all(identity[key] == event[key] for key in ("owner", "run_id", "attempt_id", "step_id"))
    assert event["disposition"] == "deviation" and event["check_id"] == "execution-outcome"
    for kind in ("triage", "reconcile"):
        action = _failure_owner_request(kind, event)
        receipt = _cold_output(
            [*PYTHON, "-m", "src.utils.quick_scan_feedback_owner", "--state", str(state), kind],
            input=json.dumps(action).encode(),
            cwd=tmp_path,
            env=env,
            timeout=30,
        )
        result = json.loads(receipt)["result"]
        assert result["evidence_ref"] == event["evidence_ref"]
        if kind == "triage":
            assert result["issue_ref"] and result["diagnostic"]["chain"]
            assert result["diagnostic"]["entry"]
            options = {item["option"]: item for item in result["diagnostic"]["options"]}
            if mode == "parse":
                assert options["--question-pack-size"]["number"] == "0"
            elif mode == "batch":
                assert options["--batch"]["input_ref"] == hashlib.sha256(b"absent.txt").hexdigest()
                assert result["diagnostic"]["root_type"] == "FileNotFoundError"
            elif mode == "validation":
                assert "--require-search" in options and "--entity-id" not in options
        else:
            assert result["job_status"] == "failed"
            assert result["cost_state"] == (
                "not_applicable" if mode in {"parse", "inspection"} else "unknown"
            )
    assert not (tmp_path / "absent.sqlite").exists()


def test_cold_owner_selects_original_observation_directory(tmp_path):
    old_inbox = tmp_path / "original"
    saved = tmp_path / "owner" / "observations"
    relocated = tmp_path / "other-code"
    relocated.mkdir()
    state = tmp_path / "owner" / "feedback.sqlite"
    env = _offline_env(tmp_path)

    failure = subprocess.run(
        [*PYTHON, str(ROOT / "main_with_llm.py"), "--question-pack-size", "0"],
        cwd=tmp_path,
        env={**env, "RESEARCH_FEEDBACK_DIR": str(old_inbox)},
        capture_output=True,
        timeout=30,
        stdin=subprocess.DEVNULL,
        creationflags=getattr(subprocess, "CREATE_NO_WINDOW", 0),
    )
    assert failure.returncode == 2
    shutil.copytree(old_inbox, saved)
    (observation,) = [json.loads(path.read_bytes()) for path in saved.glob("*.jsonl")]
    original_bytes = {path.name: path.read_bytes() for path in saved.iterdir()}
    decoy = tmp_path / "unrelated-inbox"
    request = json.dumps(_failure_owner_request("reconcile", observation)).encode()
    route = [*PYTHON, "-m", "src.utils.quick_scan_feedback_owner", "--state", str(state)]

    def cold(*args, locator):
        result = subprocess.run(
            [*route, *args, "reconcile"],
            input=request,
            cwd=relocated,
            env={**env, "RESEARCH_FEEDBACK_DIR": str(locator)},
            capture_output=True,
            timeout=30,
        )
        assert result.returncode == 0, result.stderr.decode(errors="replace")
        return json.loads(result.stdout)

    expected = {
        "state": "done",
        "result": {
            "status": "known",
            "job_status": "failed",
            "cost_state": "not_applicable",
            "evidence_ref": observation["evidence_ref"],
        },
    }
    assert cold(locator=saved) == expected
    for _ in range(2):
        assert cold("--observation-dir", str(saved), locator=decoy) == expected
    missing = cold("--observation-dir", str(decoy), locator=saved)
    assert missing["result"]["job_status"] == "unconfirmed"
    assert original_bytes == {path.name: path.read_bytes() for path in saved.iterdir()}
    assert not state.exists() and not decoy.exists()
    assert not list(relocated.iterdir())


@pytest.mark.parametrize(
    "endpoint",
    [
        "continuation_bank",
        "delivery_control",
        "delivery_scope",
        "execution_inspect",
        "model_policy",
        "refresh_admission",
        "registered_permissions",
        "work_decision_apply",
        "work_decision_inspect",
    ],
)
def test_owner_commands_record_early_refusal_without_control_or_network_work(tmp_path, endpoint):
    # No CLI here can reach owner registration or any model. An empty argument
    # list is rejected by the real parser while the canonical inputs are absent.
    inbox = tmp_path / "inbox"
    env = {**_offline_env(tmp_path), "RESEARCH_FEEDBACK_DIR": str(inbox)}
    result = subprocess.run(
        [*PYTHON, "-m", "src.utils.quick_scan_" + endpoint + "_cli"],
        env=env,
        cwd=tmp_path,
        input=b"{}",
        capture_output=True,
        timeout=30,
    )
    assert result.returncode == 2
    (ready,) = inbox.glob("feedback-*.ready")
    row = json.loads(ready.with_suffix(".jsonl").read_bytes())
    assert row["actual"] == "execution_failed" and row["refusal_code"] == "invalid_cli_arguments"
    assert not list(tmp_path.glob("*.sqlite"))


def test_public_engine_without_host_settings_persists_an_owner_observation(tmp_path, monkeypatch):
    from src.utils import execution_feedback

    inbox = tmp_path / "native"
    monkeypatch.setattr(execution_feedback, "DEFAULT_INBOX", inbox)
    monkeypatch.delenv("RESEARCH_FEEDBACK_DIR", raising=False)
    e, provider, lifecycle = engine()
    provider.error = RuntimeError("private-sentinel")
    batch = e.process_questions([q(1)], question_pack_size=2)
    assert batch.results[0].answer.status == "error"
    (marker,) = inbox.glob("feedback-*.ready")
    event = json.loads(marker.with_suffix(".jsonl").read_bytes())
    proof = execution_feedback.read_execution(event, {})
    assert proof["diagnostic"]["root_type"] == "RuntimeError"
    assert len(lifecycle.failed) == 1


def test_cold_failure_reader_needs_no_paid_client_or_ledger_writer(tmp_path):
    env = _offline_env(tmp_path)
    program = (
        "import sys; from src.utils import quick_scan_feedback_owner; "
        "from src.utils.quick_scan_result_outbox import strict_json_loads; "
        "assert strict_json_loads('{}') == {}; "
        "assert 'src.providers.llm_client' not in sys.modules; "
        "assert 'src.utils.quick_scan_work_store' not in sys.modules"
    )
    result = subprocess.run(
        [sys.executable, "-S", "-B", "-c", program],
        env=env,
        cwd=tmp_path,
        capture_output=True,
        timeout=30,
        stdin=subprocess.DEVNULL,
        creationflags=getattr(subprocess, "CREATE_NO_WINDOW", 0),
    )
    assert result.returncode == 0, result.stderr


@pytest.mark.parametrize("pack_size", [1, 2])
def test_returned_claim_refusal_is_visible_without_sending_or_fabricating_an_exception(
    tmp_path, monkeypatch, pack_size
):
    inbox = tmp_path / "outbox"
    monkeypatch.setenv("RESEARCH_FEEDBACK_DIR", str(inbox))
    e, provider, lifecycle = engine()
    lifecycle.refused.add("CORE_01")
    batch = e.process_questions([q(1)], question_pack_size=pack_size)
    assert not provider.calls and batch.results[0].answer.status == "error"
    (marker,) = inbox.glob("*.ready")
    row = json.loads(marker.with_suffix(".jsonl").read_bytes())
    proof = json.loads(marker.with_suffix(".cause.json").read_bytes())
    assert row["refusal_code"] and proof["diagnostic"]["outcome_source"] == "returned_status"
    assert proof["diagnostic"]["references"]["question_id"] == "CORE_01"


def test_single_primary_failure_survives_a_failure_in_its_lifecycle_callback(tmp_path, monkeypatch):
    from src.core.qa_engine import ProcessingError

    inbox = tmp_path / "outbox"
    monkeypatch.setenv("RESEARCH_FEEDBACK_DIR", str(inbox))
    e, provider, lifecycle = engine()
    primary = ProcessingError(message="private-original-sentinel")
    e.process_question = Mock(side_effect=primary)
    lifecycle.after_question_failed = Mock(side_effect=RuntimeError("private-callback-sentinel"))
    result = e.process_questions([q(1)]).results[0]
    assert result.metadata["failure_diagnostic"]["error_type"] == "ProcessingError"
    assert result.metadata["finalization_diagnostic"]["error_type"] == "RuntimeError"
    assert len(list(inbox.glob("*.ready"))) == 2 and not provider.calls
    assert "private-" not in json.dumps(result.metadata)
    assert lifecycle.after_question_failed.call_args.args[1] is primary


def test_basic_cli_unknown_error_preserves_original_exit_without_publishing_exception_text(
    tmp_path, monkeypatch, capsys
):
    import main as entry
    from src.runners.basic_runner import BasicRunner

    inbox = tmp_path / "inbox"
    monkeypatch.chdir(tmp_path)
    monkeypatch.setenv("RESEARCH_FEEDBACK_DIR", str(inbox))
    monkeypatch.setattr(sys, "argv", ["main.py"])
    monkeypatch.setattr(
        BasicRunner, "run", Mock(side_effect=RuntimeError("private-failure-sentinel"))
    )
    assert entry.main() == 1
    observed = capsys.readouterr()
    body = (
        observed.out
        + observed.err
        + "".join(p.read_text(encoding="utf8") for p in tmp_path.rglob("*.log"))
    )
    assert "private-failure-sentinel" not in body
    assert "RuntimeError" in body and len(list(inbox.glob("*.ready"))) == 1


def test_bad_operator_outbox_still_exposes_original_in_owner_inbox(tmp_path, monkeypatch):
    from src.utils import execution_feedback

    native = tmp_path / "owner-native"
    blocked = tmp_path / "unavailable"
    blocked.write_text("occupied")
    monkeypatch.setattr(execution_feedback, "DEFAULT_INBOX", native)
    monkeypatch.setenv("RESEARCH_FEEDBACK_DIR", str(blocked))
    e, provider, lifecycle = engine()
    provider.error = OSError("private-failure")
    result = e.process_questions([q(1)], question_pack_size=2).results[0]
    assert result.answer.status == "error" and len(lifecycle.failed) == 1
    (marker,) = native.glob("*.ready")
    row = json.loads(marker.with_suffix(".jsonl").read_bytes())
    assert (
        execution_feedback.read_execution(row, os.environ)["diagnostic"]["root_type"] == "OSError"
    )


def test_native_feedback_and_log_setup_never_write_stdout_when_stderr_is_absent(
    tmp_path, monkeypatch, capsys
):
    from src.utils import execution_feedback

    native = tmp_path / "owner-native"
    blocked = tmp_path / "blocked"
    blocked.write_bytes(b"unchanged")
    monkeypatch.setattr(execution_feedback, "DEFAULT_INBOX", native)
    monkeypatch.setattr(diagnostics, "LOG_DIR", blocked)
    error = diagnostics.build_failure_diagnostic(
        OSError("synthetic private"), stage="inspect.request"
    )

    with monkeypatch.context() as pythonw:
        pythonw.setattr(sys, "stderr", None)
        (event,) = execution_feedback.emit_execution_observation(
            error, environ={"RESEARCH_FEEDBACK_DIR": str(blocked)}
        )
        logger = diagnostics.get_logger("stockqa-test-pythonw-sink")
        try:
            logger.warning("local logging unavailable")
        finally:
            diagnostics.close_logger(logger)
        print('{"state":"failed"}')

    assert capsys.readouterr() == ('{"state":"failed"}\n', "")
    proof = execution_feedback.read_execution(event, {})
    assert proof["diagnostic"]["root_type"] == "OSError"
    assert blocked.read_bytes() == b"unchanged"


def test_native_log_rotation_preserves_business_and_both_writers(tmp_path):
    inbox = tmp_path / "inbox"
    env = {**_offline_env(tmp_path), "RESEARCH_FEEDBACK_DIR": str(inbox)}
    secret = "synthetic-log-value"
    command = [*PYTHON, str(ROOT / "main.py"), "--config", str(tmp_path / f"api_key={secret}")]

    def invoke():
        return subprocess.run(
            command,
            cwd=tmp_path,
            env=env,
            capture_output=True,
            timeout=30,
            stdin=subprocess.DEVNULL,
            creationflags=getattr(subprocess, "CREATE_NO_WINDOW", 0),
        )

    first = invoke()
    assert first.returncode == 1 and b"ProjectFileNotFoundError" in first.stderr
    (active,) = (tmp_path / "logs").glob("stock_qa_*.log")
    past = active.read_bytes() + b"x" * (2 * 1024 * 1024) + b"\n"
    active.write_bytes(past)

    with ThreadPoolExecutor(max_workers=2) as workers:
        concurrent = [workers.submit(invoke) for _ in range(2)]
        results = [future.result() for future in concurrent]
    assert all(
        (result.returncode, result.stdout, result.stderr)
        == (first.returncode, first.stdout, first.stderr)
        for result in results
    )
    archived = active.with_suffix(".log.1")
    assert archived.is_file(), f"active log grew to {active.stat().st_size} bytes"
    assert archived.read_bytes() == past
    body = active.read_text(encoding="utf-8")
    assert body.count("系统错误: ProjectFileNotFoundError") == 2
    assert secret not in body and secret.encode() not in past + first.stdout + first.stderr
    assert len(list(inbox.glob("*.ready"))) == 3
    assert all(
        json.loads(marker.with_suffix(".cause.json").read_bytes())["diagnostic"]["root_type"]
        == "ProjectFileNotFoundError"
        for marker in inbox.glob("*.ready")
    )


def test_log_rotation_keeps_open_reader_and_existing_history(tmp_path, monkeypatch):
    monkeypatch.setattr(diagnostics, "LOG_DIR", tmp_path)
    logger = diagnostics.get_logger("stockqa-test-held-log", log_to_console=False)
    try:
        (active,) = tmp_path.glob("stock_qa_*.log")
        archive = active.with_suffix(".log.1")
        older_record = b"previous archive\n"
        archive.write_bytes(older_record)
        current_record = b"last recording\n" + b"x" * (2 * 1024 * 1024) + b"\n"
        active.write_bytes(current_record)

        with active.open("rb") as outside_reader:
            logger.error("live message during open past file")
            assert outside_reader.read(len(current_record)) == current_record
            if os.name == "nt":
                assert archive.read_bytes() == older_record
                assert active.read_bytes().startswith(current_record)
            else:
                assert archive.read_bytes() == current_record
        assert active.read_bytes().count(b"live message during open past file") == 1

        logger.info("write after open reader closed")
        assert b"write after open reader closed" in active.read_bytes()
        if os.name == "nt":
            assert archive.read_bytes().startswith(current_record)
            assert b"live message during open past file" in archive.read_bytes()
    finally:
        diagnostics.close_logger(logger)


def test_runtime_log_sink_failure_is_safe_and_preserves_machine_stdout(
    tmp_path, monkeypatch, capsys
):
    monkeypatch.setattr(diagnostics, "LOG_DIR", tmp_path)
    logger = diagnostics.get_logger("stockqa-test-runtime-sink", log_to_console=False)
    try:
        (active,) = tmp_path.glob("stock_qa_*.log")
        active.unlink()
        active.mkdir()
        logger.error("api_key=%s", "synthetic-log-value")
        print('{"state":"done"}')
    finally:
        diagnostics.close_logger(logger)
    assert capsys.readouterr() == ('{"state":"done"}\n', "logging tracking incomplete\n")


def test_budget_owner_publishes_only_its_own_rule_code():
    from src.utils.quick_scan_work_store import BudgetAdmissionError

    for error, expected in [
        (BudgetAdmissionError.for_rule("budget_request_limit"), "budget_request_limit"),
        (BudgetAdmissionError("private_external_code"), None),
    ]:
        proof = diagnostics.build_failure_diagnostic(error, stage="question.prepare_intent")
        assert proof["chain"][0].get("code") == expected
        assert "private_external_code" not in json.dumps(proof)
