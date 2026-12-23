"""QA-C06-02 remediation: REAL subprocess public-CLI E2E.

Every run here launches ``main_with_llm.py`` as its own operating-system
process. Only the HTTP boundary is stubbed (``requests.Session.post`` inside a
``sitecustomize`` guard the children inherit); the runner, work store, budget
reservation, authority loader, adapter and seal path are the real components.
The warm and seal processes run WITHOUT the HTTP stub — recovery must succeed
with the stub withdrawn, at zero HTTP, zero key-read surprises and zero budget
reservation for rejected authorities.

Every identity, prompt and answer in this file is SYNTHETIC and derived from
``tests/fixtures/quick_scan_c06_*`` — never an owner golden or a real
StockWiki consumer example.
"""

from __future__ import annotations

import hashlib
import json
import os
import subprocess
import sys
from pathlib import Path
from types import SimpleNamespace

import pytest

from src.utils.quick_scan_result_outbox import canonical_sha256
from src.utils.quick_scan_work_store import QuickScanWorkStore
from tests.integration import test_qa_c06_02_e2e as base

REPO_ROOT = Path(__file__).resolve().parents[2]
_CHILD_BOOTSTRAP = """
import runpy
import sys

guard = sys.modules.get("sitecustomize")
if not getattr(guard, "OFFLINE_GUARD_READY", False):
    raise SystemExit("StockQA offline fixture did not install")
del sys.argv[0]
runpy.run_path(sys.argv[0], run_name="__main__")
"""
_GUARD_READY = "\nOFFLINE_GUARD_READY = True\n"


def guarded_cli_args(argv):
    """Fail closed if Python could not install the synthetic boundary."""
    return [sys.executable, "-B", "-X", "utf8", "-c", _CHILD_BOOTSTRAP, str(MAIN), *argv]


MAIN = REPO_ROOT / "main_with_llm.py"
QUESTIONS = [question["id"] for question in base.MANIFEST_DOC["questions"]]
PLAN_PREFIX = '{"contract_id": "stockqa.consumes_iqs_question_manifest'

# The children inherit this guard through PYTHONPATH; it blocks every network
# audit event, records key-file reads, restricts writes to the owned root and
# (only when QA100_STUB_HTTP=1) stubs the HTTP boundary itself.
_GUARD = '''"""QA-C06-02 subprocess guard: synthetic only, no provider calls."""
import json
import os
import re
import subprocess
import sys
from pathlib import Path

OWNED = Path(os.environ["E97_OWNED_ROOT"]).resolve()
KEY_LEDGER = OWNED / "key-opens.jsonl"
NET_LEDGER = OWNED / "network-attempts.jsonl"
_pair_sockets = []
_fixture_port = int(os.environ.get("E97_FIXTURE_LOOPBACK_PORT", "0"))


def _inside(raw):
    if isinstance(raw, int):
        return True
    path = Path(os.fsdecode(raw)).resolve()
    if path == Path(os.devnull).resolve():
        return True
    return path.is_relative_to(OWNED)


def _append(ledger, payload):
    with Path(ledger).open("a", encoding="utf-8") as stream:
        stream.write(payload + "\\n")


def audit(event, args):
    if event in {"socket.connect", "socket.getaddrinfo", "socket.bind", "socket.sendto"}:
        fixture_address = ("127.0.0.1", _fixture_port)
        if _fixture_port and (
            (event == "socket.getaddrinfo" and args[:2] == fixture_address)
            or (event == "socket.connect" and args[1] == fixture_address)
        ):
            return
        # Windows asyncio's internal socketpair: the exact ephemeral loopback
        # bind (127.0.0.1 or ::1, port 0) and connects to exactly that socket.
        # No external address, listener or model/search HTTP is admitted, so
        # the pair never counts as a network attempt.
        if event == "socket.bind" and args[1] in {("127.0.0.1", 0), ("::1", 0)}:
            _pair_sockets.append(args[0])
            return
        if event == "socket.connect":
            for sock in _pair_sockets:
                try:
                    if sock.getsockname() == args[1]:
                        return
                except OSError:
                    pass
        _append(NET_LEDGER, event)
        raise PermissionError("network is forbidden in this test root")
    if event == "open":
        mode, flags = args[1], args[2]
        writing = (isinstance(mode, str) and any(ch in mode for ch in "wax+")) or (
            isinstance(flags, int)
            and flags
            & (os.O_WRONLY | os.O_RDWR | os.O_CREAT | os.O_TRUNC | os.O_APPEND)
        )
        if writing:
            if not _inside(args[0]):
                raise PermissionError("write outside the owned test root")
        elif not isinstance(args[0], int) and Path(os.fsdecode(args[0])).name == "llm_apis.json":
            _append(KEY_LEDGER, os.fsdecode(args[0]))
    if event in {"os.mkdir", "os.remove", "os.rmdir", "os.chmod", "os.utime"}:
        if not _inside(args[0]):
            raise PermissionError("write outside the owned test root")
    if event in {"os.rename", "os.replace", "os.link", "os.symlink"}:
        if not (_inside(args[0]) and _inside(args[1])):
            raise PermissionError("write outside the owned test root")
    if event in {"os.system", "os.exec", "os.posix_spawn"}:
        raise PermissionError("shell execution is forbidden in this test root")
    if event == "subprocess.Popen":
        executable, argv, cwd, env = args
        same_python = (
            (Path(executable).resolve() == Path(sys.executable).resolve())
            if executable
            else (
                isinstance(argv, str)
                and argv.startswith(subprocess.list2cmdline([sys.executable]) + " ")
            )
        )
        if not same_python:
            raise PermissionError("only Python child processes are allowed")
        if cwd is None or not Path(cwd).resolve().is_relative_to(OWNED):
            raise PermissionError("child cwd outside the owned test root")
        if env is None or env.get("E97_OWNED_ROOT") != str(OWNED):
            raise PermissionError("child guard not inherited")
        if any(key.upper().endswith("_API_KEY") for key in env):
            raise PermissionError("credentials in the child environment")


sys.addaudithook(audit)

if os.environ.get("QA100_STUB_HTTP") == "1":
    import requests

    responses = json.loads((OWNED / "stub-responses.json").read_text(encoding="utf-8"))

    class _StubResponse:
        status_code = 200

        def __init__(self, payload, question_id):
            self._payload = payload
            self.headers = {"x-request-id": "req_" + question_id}

        def json(self):
            return self._payload

        def raise_for_status(self):
            return None

    def _post(self, *args, **kwargs):
        match = re.search(r"Target question_id: ([A-Za-z0-9_.]+)\\.", kwargs["json"]["input"])
        if match is None:
            raise AssertionError("dispatch text is missing its target question id")
        question_id = match.group(1)
        _append(
            OWNED / "http-stub-sends.jsonl",
            json.dumps({"question_id": question_id, "model_requested": kwargs["json"]["model"], "synthetic_only": True}),
        )
        return _StubResponse(json.loads(responses[question_id]), question_id)

    requests.Session.post = _post
'''


def _prepare_root(tmp_path: Path, *, corrupt_question: str | None = None) -> dict:
    files = base._setup(tmp_path)
    (tmp_path / "temp").mkdir()
    guard = tmp_path / "guard"
    guard.mkdir()
    (guard / "sitecustomize.py").write_text(_GUARD + _GUARD_READY, encoding="utf-8", newline="\n")
    responses = {}
    for question_id in QUESTIONS:
        body = base._standard_answer(question_id)
        description = json.dumps(body, ensure_ascii=False)
        if question_id == corrupt_question:
            description = description.replace(
                '"summary": "Synthetic standard answer; not a real company conclusion."',
                '"summary": "first summary", "summary": "second ambiguous summary"',
                1,
            )
        outer = {
            "entity_id": base.ENTITY_ID,
            "company_name": base.COMPANY,
            "question_id": question_id,
            "status": "scored",
            "score": 8,
            "information_as_of": "2026-09-01",
            "description": description,
        }
        responses[question_id] = json.dumps(
            {
                "id": f"resp_{question_id}",
                "status": "completed",
                "model": base.MODEL,
                "output": [
                    {
                        "type": "web_search_call",
                        "id": f"ws_{question_id}",
                        "status": "completed",
                        "action": {
                            "type": "search",
                            "sources": [{"type": "url", "url": base.SOURCE_URL}],
                        },
                    },
                    {
                        "type": "message",
                        "content": [
                            {
                                "type": "output_text",
                                "text": json.dumps(outer, ensure_ascii=False),
                            }
                        ],
                    },
                ],
            },
            ensure_ascii=False,
        )
    (tmp_path / "stub-responses.json").write_text(
        json.dumps(responses, ensure_ascii=False), encoding="utf-8"
    )
    return files


def _child_env(tmp_path: Path, *, stub: bool) -> dict:
    keys = {"SYSTEMROOT", "WINDIR", "SYSTEMDRIVE", "PATH", "PATHEXT", "COMSPEC"}
    env = {key: value for key, value in os.environ.items() if key.upper() in keys}
    env.update(
        E97_OWNED_ROOT=str(tmp_path),
        PYTHONPATH=os.pathsep.join((str(tmp_path / "guard"), str(REPO_ROOT))),
        HOME=str(tmp_path),
        USERPROFILE=str(tmp_path),
        APPDATA=str(tmp_path),
        LOCALAPPDATA=str(tmp_path),
        RESEARCH_FEEDBACK_DIR=str(tmp_path / "feedback"),
    )
    env["QA100_STUB_HTTP"] = "1" if stub else "0"
    env["TEMP"] = env["TMP"] = env["TMPDIR"] = str(tmp_path / "temp")
    env["STOCKQA_RUN_LIVE_E2E"] = "0"
    env["PYTHONIOENCODING"] = "utf-8"
    env["PYTHONDONTWRITEBYTECODE"] = "1"
    return env


def _spawn(tmp_path: Path, argv: list[str], *, stub: bool) -> subprocess.CompletedProcess:
    return subprocess.run(
        guarded_cli_args(argv),
        cwd=tmp_path,
        env=_child_env(tmp_path, stub=stub),
        stdin=subprocess.DEVNULL,
        creationflags=getattr(subprocess, "CREATE_NO_WINDOW", 0),
        capture_output=True,
        text=True,
        encoding="utf-8",
        errors="replace",
        timeout=240,
    )


def test_guard_bootstrap_refuses_to_run_when_the_http_fixture_fails_to_import(tmp_path):
    (tmp_path / "temp").mkdir()
    guard = tmp_path / "guard"
    guard.mkdir()
    (guard / "sitecustomize.py").write_text(
        'raise ImportError("synthetic guard setup failure")\n', encoding="utf-8"
    )
    result = _spawn(tmp_path, ["--help"], stub=False)
    assert result.returncode == 1
    assert "StockQA offline fixture did not install" in result.stderr
    assert "usage:" not in result.stdout


def _cold_argv(files: dict) -> list[str]:
    return [
        "--company",
        base.COMPANY,
        "--entity-id",
        base.ENTITY_ID,
        "--provider",
        "openai",
        "--config",
        str(files["questions"]),
        "--output",
        str(files["output"]),
        "--require-search",
        "--identity-snapshot",
        str(files["identity"]),
        "--spend-authorization",
        str(files["spend"]),
        "--question-manifest",
        str(files["manifest"]),
        "--security-scope-id",
        base.SECURITY_SCOPE_ID,
        "--c06-authority",
        str(files["authority"]),
    ]


def _plans(output: str) -> list[dict]:
    return [json.loads(line) for line in output.splitlines() if line.startswith(PLAN_PREFIX)]


def _sends(tmp_path: Path) -> list[dict]:
    path = tmp_path / "http-stub-sends.jsonl"
    if not path.exists():
        return []
    return [json.loads(line) for line in path.read_text(encoding="utf-8").splitlines()]


def _no_network(tmp_path: Path) -> None:
    assert not (tmp_path / "network-attempts.jsonl").exists()


def _lifecycle_snapshot(store: QuickScanWorkStore, work_ids: list[str]) -> dict:
    """Durable per-question states that a public warm run must only read."""
    return {
        work_id: {
            "attempts": store.list_attempts(work_id),
            "checkpoint": store.get_answer_checkpoint(work_id),
            "delivery": store.get_result_delivery(work_id),
        }
        for work_id in work_ids
    }


def _assert_rejected_before_key_http_budget(tmp_path: Path, files: dict, result) -> None:
    assert result.returncode == 1, result.stdout[-3000:] + result.stderr[-3000:]
    assert _sends(tmp_path) == []
    assert not (tmp_path / "key-opens.jsonl").exists(), "key file was read"
    assert not (tmp_path / "quick_scan_work.sqlite").exists(), "work/budget rows exist"
    assert not files["output"].exists()
    combined = result.stdout + result.stderr
    assert "LLMProvider initialized" not in combined
    _no_network(tmp_path)


def test_real_subprocess_cold_warm_and_seal_with_the_stub_only_at_http(tmp_path):
    files = _prepare_root(tmp_path)

    cold = _spawn(tmp_path, _cold_argv(files), stub=True)
    assert cold.returncode == 0, cold.stdout[-4000:] + cold.stderr[-3000:]
    sends = _sends(tmp_path)
    assert len(sends) == len(QUESTIONS)
    assert sorted({entry["question_id"] for entry in sends}) == sorted(QUESTIONS)
    assert all(entry["synthetic_only"] for entry in sends)
    assert (tmp_path / "key-opens.jsonl").exists()
    _no_network(tmp_path)

    cold_plans = _plans(cold.stdout)
    assert cold_plans[-1]["counts"] == {"dispatch": len(QUESTIONS)}
    assert cold_plans[-1]["model_calls_planned"] == len(QUESTIONS)
    assert files["output"].exists()

    store = QuickScanWorkStore(tmp_path / "quick_scan_work.sqlite")
    work_ids = base._work_ids(store)
    assert len(work_ids) == len(QUESTIONS)
    for work_item_id in work_ids:
        item = store.get_item(work_item_id)
        assert item["status"] == "result_ready"
        question_id = item["question_id"]
        attempts = store.list_attempts(work_item_id)
        assert len(attempts) == 1
        attempt = attempts[0]
        assert attempt["work_item_id"] == work_item_id
        assert attempt["phase"] == "response_available"
        checkpoint = store.get_answer_checkpoint(work_item_id)
        assert checkpoint is not None and checkpoint["attempt_id"] == attempt["attempt_id"]
        checkpoint_answer = checkpoint["payload"]["answer"]
        standard = store.get_standard_answer(work_item_id)
        assert standard is not None
        assert standard["answer"] == base._standard_answer(question_id)
        assert checkpoint_answer["question_id"] == question_id
        assert checkpoint_answer["description"] == standard["answer"]["summary"]
        response = store.get_attempt_response(attempt["attempt_id"])
        assert response is not None
        assert response["attempt_id"] == attempt["attempt_id"]
        assert response["model_requested"] == attempt["model_requested"]
        assert response["receipt"]["response_id"] == f"resp_{question_id}"
        refs = {(row["run_id"], row["scan_id"]) for row in store.list_run_refs(work_item_id)}
        # the owner-frozen labels and the real dispatch run are BOTH durable
        assert ("fixture-run", "fixture-scan") in refs
        assert any(run.startswith("run-") and scan == "scan-l02" for run, scan in refs)
        delivery = store.get_result_delivery(work_item_id)
        assert delivery is not None and delivery["state"] == "ready"
        observation = delivery["package"]["items"][0]["observation"]
        assert observation["question_id"] == question_id
        assert observation["execution"]["model_requested"] == attempt["model_requested"]
        assert observation["execution"]["model_resolved"] == response["model_resolved"]
        assert observation["information_cutoff"] == base.CUTOFF

    lifecycle_before_warm = _lifecycle_snapshot(store, work_ids)

    # another process with the HTTP stub WITHDRAWN still recovers, at zero HTTP
    sends_before = (tmp_path / "http-stub-sends.jsonl").read_text(encoding="utf-8")
    warm = _spawn(tmp_path, _cold_argv(files), stub=False)
    assert warm.returncode == 0, warm.stdout[-4000:] + warm.stderr[-3000:]
    warm_plans = _plans(warm.stdout)
    assert warm_plans[-1]["counts"] == {"reuse": len(QUESTIONS)}
    assert warm_plans[-1]["model_calls_planned"] == 0
    assert (tmp_path / "http-stub-sends.jsonl").read_text(encoding="utf-8") == sends_before
    assert _lifecycle_snapshot(store, work_ids) == lifecycle_before_warm
    _no_network(tmp_path)

    seal = _spawn(
        tmp_path,
        ["--seal-deliveries", "--c06-authority", str(files["authority"])],
        stub=False,
    )
    assert seal.returncode == 0, seal.stdout[-4000:] + seal.stderr[-3000:]
    report = json.loads([line for line in seal.stdout.splitlines() if line.startswith("{")][-1])
    assert report["model_calls"] == 0
    assert len(report["already_sealed"]) == len(QUESTIONS)
    assert report["sealed"] == [] and report["blocked"] == []
    assert (tmp_path / "http-stub-sends.jsonl").read_text(encoding="utf-8") == sends_before
    _no_network(tmp_path)


def test_real_subprocess_wrong_template_metadata_is_rejected_before_key_http(tmp_path):
    files = _prepare_root(tmp_path)
    document = json.loads(files["authority"].read_text(encoding="utf-8"))
    document["observation_context"]["questions"][QUESTIONS[0]]["metadata"][
        "template_version"
    ] = "99.0.0"
    document["observation_context_sha256"] = canonical_sha256(document["observation_context"])
    files["authority"].write_text(json.dumps(document, ensure_ascii=False), encoding="utf-8")
    result = _spawn(tmp_path, _cold_argv(files), stub=True)
    _assert_rejected_before_key_http_budget(tmp_path, files, result)


def test_real_subprocess_duplicate_authority_json_key_is_rejected_before_key_http(
    tmp_path,
):
    files = _prepare_root(tmp_path)
    raw = (
        files["authority"]
        .read_text(encoding="utf-8")
        .replace(
            '"schema_version": "2.0.0"',
            '"schema_version": "1.0.0", "schema_version": "2.0.0"',
            1,
        )
    )
    files["authority"].write_text(raw, encoding="utf-8")
    result = _spawn(tmp_path, _cold_argv(files), stub=True)
    _assert_rejected_before_key_http_budget(tmp_path, files, result)


def test_real_subprocess_corrupt_standard_body_is_rejected_without_reasking(tmp_path):
    corrupt = QUESTIONS[0]
    files = _prepare_root(tmp_path, corrupt_question=corrupt)
    result = _spawn(tmp_path, _cold_argv(files), stub=True)
    assert result.returncode == 1, result.stdout[-4000:] + result.stderr[-3000:]
    _no_network(tmp_path)

    sends = _sends(tmp_path)
    counts: dict[str, int] = {}
    for entry in sends:
        counts[entry["question_id"]] = counts.get(entry["question_id"], 0) + 1
    assert counts == {question_id: 1 for question_id in QUESTIONS}, "a question was re-asked"

    store = QuickScanWorkStore(tmp_path / "quick_scan_work.sqlite")
    grouped = store.find_work_items(entity_id=base.ENTITY_ID, question_ids=[corrupt])
    rejected_id = grouped[corrupt][0]["work_item_id"]
    # Complete C06 refuses the unusable body before saving any checkpoint.
    # The physical request remains recoverable without a false ready item,
    # compact fallback checkpoint, newly created outbox head or repeat POST.
    assert store.get_answer_checkpoint(rejected_id) is None
    assert store.get_standard_answer(rejected_id) is None
    assert store.get_result_delivery(rejected_id) is None
    assert store.get_item(rejected_id)["status"] != "result_ready"

    work_ids = base._work_ids(store)
    healthy = [work_item_id for work_item_id in work_ids if work_item_id != rejected_id]
    assert len(healthy) == len(QUESTIONS) - 1
    for work_item_id in healthy:
        healthy_checkpoint = store.get_answer_checkpoint(work_item_id)
        assert healthy_checkpoint is not None
        assert healthy_checkpoint["payload"]["answer"]["status"] == "scored"
        assert store.get_item(work_item_id)["status"] == "result_ready"
        healthy_delivery = store.get_result_delivery(work_item_id)
        assert healthy_delivery is not None and healthy_delivery["state"] == "ready"


def test_q10_real_subprocess_alias_cold_then_independent_warm_and_seal(tmp_path):
    files = _prepare_root(tmp_path)
    config_path = tmp_path / "llm_apis.json"
    config = json.loads(config_path.read_text(encoding="utf-8"))
    resolved = "synthetic-resolved-v1"
    config["quick_scan_model_resolution"] = {
        "schema_version": "1.0.0",
        "aliases": [
            {
                "provider": "openai",
                "protocol": "responses",
                "requested_model": base.MODEL,
                "resolved_model": resolved,
            }
        ],
    }
    config_path.write_text(json.dumps(config), encoding="utf-8")
    response_path = tmp_path / "stub-responses.json"
    responses = json.loads(response_path.read_text(encoding="utf-8"))
    for question_id, raw in list(responses.items()):
        payload = json.loads(raw)
        payload["model"] = resolved
        responses[question_id] = json.dumps(payload)
    response_path.write_text(json.dumps(responses), encoding="utf-8")
    cold = _spawn(tmp_path, _cold_argv(files), stub=True)
    assert cold.returncode == 0, cold.stdout[-4000:] + cold.stderr[-3000:]
    store = QuickScanWorkStore(tmp_path / "quick_scan_work.sqlite")
    work_ids = base._work_ids(store)
    assert len(work_ids) == len(QUESTIONS)
    packages = {}
    for work_id in work_ids:
        checkpoint = store.get_answer_checkpoint(work_id)
        receipt = store.get_attempt_response(checkpoint["attempt_id"])
        assert receipt["model_requested"] == base.MODEL
        assert receipt["model_resolved"] == resolved
        delivery = store.get_result_delivery(work_id)
        execution = delivery["package"]["items"][0]["observation"]["execution"]
        assert execution["model_requested"] == base.MODEL
        assert execution["model_resolved"] == resolved
        packages[work_id] = delivery["package_bytes"]
    before = (tmp_path / "http-stub-sends.jsonl").read_bytes()
    assert all(item["model_requested"] == base.MODEL for item in _sends(tmp_path))
    warm = _spawn(tmp_path, _cold_argv(files), stub=False)
    assert warm.returncode == 0, warm.stdout[-4000:] + warm.stderr[-3000:]
    assert _plans(warm.stdout)[-1]["model_calls_planned"] == 0
    # Seal reconstructs the original response without reading current aliases.
    config.pop("quick_scan_model_resolution")
    config_path.write_text(json.dumps(config), encoding="utf-8")
    seal = _spawn(
        tmp_path, ["--seal-deliveries", "--c06-authority", str(files["authority"])], stub=False
    )
    assert seal.returncode == 0, seal.stdout[-4000:] + seal.stderr[-3000:]
    assert (tmp_path / "http-stub-sends.jsonl").read_bytes() == before
    for work_id in work_ids:
        assert store.get_result_delivery(work_id)["package_bytes"] == packages[work_id]
    _no_network(tmp_path)
