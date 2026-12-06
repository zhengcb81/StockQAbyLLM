"""Exercise the public StockQA F4 owner against the F2 native ledger fixture."""

from __future__ import annotations

import argparse
import hashlib
import json
import os
import sqlite3
import subprocess
import sys
from contextlib import closing
from pathlib import Path

if __name__ == "__main__":
    sys.path.insert(0, str(Path(__file__).resolve().parents[2]))

from src.storage.feedback_repo import feedback_repository  # noqa: E402
from src.utils.quick_scan_feedback_registry import bind_feedback_ledger  # noqa: E402
from src.utils.quick_scan_work_store import quick_scan_receipt_sha256  # noqa: E402
from tests.unit.test_quick_scan_feedback_observation import (  # noqa: E402
    _invoke,
    _policy,
    _request,
    _settled_without_answer,
)
from tests.unit.test_quick_scan_work_store import _created  # noqa: E402
from tests.unit.test_quick_scan_work_store import (
    _prepared,
    _store,
    _synthetic_search_receipt,
)

ROOT = Path(__file__).resolve().parents[2]
PORT = "src.utils.quick_scan_feedback_owner"
OLD_PROJECTION = """
from src.utils.quick_scan_refresh_inspect import ReadOnlyWorkView
from src.utils.quick_scan_refresh_inspect_cli import main
import sys

read = ReadOnlyWorkView.owner_refresh_projection
def legacy_status(view, **request):
    rows = read(view, **request)
    for row in rows.values():
        if row["status"] == "failed":
            row["status"] = "pending"
    return rows

ReadOnlyWorkView.owner_refresh_projection = legacy_status
raise SystemExit(main(sys.argv[1:]))
"""
LOST_REPLY = """
import os
from src.utils.quick_scan_feedback_owner import main
import sys
sys.stdout = type("LostStdout", (), {"write": lambda *_: os._exit(47)})()
raise SystemExit(main(sys.argv[1:]))
"""


def fixture(root):
    root.mkdir(parents=True, exist_ok=True)
    store, item, attempt = _settled_without_answer(root)
    policy = _policy()
    request = _request(store, item, policy)
    policy_file = root / "policy.json"
    request_file = root / "request.json"
    policy_file.write_text(json.dumps(policy), encoding="utf-8")
    request_file.write_text(json.dumps(request), encoding="utf-8")
    normal = _invoke(store.path, policy_file, request_file, {})
    assert normal.returncode == 0, normal.stderr
    current = json.loads(normal.stdout)
    assert current["work_items"][item["question_id"]]["status"] == "failed"
    before = store.path.read_bytes()
    sidecar = root / "sample.jsonl"
    state = root / "feedback.sqlite"
    old = subprocess.run(
        [
            sys.executable,
            "-B",
            "-X",
            "utf8",
            "-c",
            OLD_PROJECTION,
            "--ledger",
            str(store.path),
            "--policy",
            str(policy_file),
            "--request",
            str(request_file),
        ],
        cwd=ROOT,
        env={
            **os.environ,
            "RESEARCH_FEEDBACK_OUT": str(sidecar),
            "RESEARCH_FEEDBACK_RUN_ID": "stockqa-f4-reconstructed",
            "RESEARCH_FEEDBACK_ATTEMPT_ID": "wrapper-attempt",
            "STOCKQA_FEEDBACK_STATE": str(state),
        },
        stdin=subprocess.DEVNULL,
        creationflags=getattr(subprocess, "CREATE_NO_WINDOW", 0),
        capture_output=True,
        check=True,
        timeout=30,
    )
    result = json.loads(old.stdout)
    rows = [json.loads(line) for line in sidecar.read_text(encoding="utf-8").splitlines()]
    observation = next(row for row in rows if row.get("issue_key") == "settled-answer-replayed")
    assert result["API_requests"] == current["API_requests"] == 0
    assert store.path.read_bytes() == before
    return {
        "owner": "stockqa",
        "ledger": str(store.path),
        "policy": str(policy_file),
        "request": str(request_file),
        "sidecar": str(sidecar),
        "state": str(state),
        "attempt_id": attempt["attempt_id"],
        "observation": observation,
    }


def _digest(value):
    return hashlib.sha256(
        json.dumps(value, ensure_ascii=True, sort_keys=True, separators=(",", ":")).encode()
    ).hexdigest()


def _action(kind, payload):
    key = _digest([kind, payload])
    return {
        "schema_version": "feedback-action/1",
        "method": "lookup" if kind == "reconcile" else "submit",
        "owner": "stockqa",
        "action_id": key,
        "kind": kind,
        "request_digest": _digest(["stockqa", kind, key, payload]),
        "payload": payload,
    }


def _run(ledger, state, kind, action=None, *suffix, lost=False, observation_dir=None):
    command = ["-c", LOST_REPLY] if lost else ["-m", PORT]
    ledger_args = ["--ledger", str(ledger)] if ledger is not None else []
    inbox_args = ["--observation-dir", str(observation_dir)] if observation_dir is not None else []
    return subprocess.run(
        [
            sys.executable,
            "-B",
            "-X",
            "utf8",
            *command,
            *ledger_args,
            *inbox_args,
            "--state",
            str(state),
            kind,
            *suffix,
        ],
        cwd=ROOT,
        input=b"" if action is None else json.dumps(action).encode(),
        creationflags=getattr(subprocess, "CREATE_NO_WINDOW", 0),
        capture_output=True,
        check=False,
        timeout=30,
    )


def _apply(ledger, state, kind, payload, *, observation_dir=None):
    process = _run(ledger, state, kind, _action(kind, payload), observation_dir=observation_dir)
    assert process.returncode == 0, process.stderr.decode(errors="replace")
    response = json.loads(process.stdout)
    if kind == "reconcile":
        assert response["state"] == "done"
    return response["result"]


def test_republishes_settled_attempt_and_recovers_original_action_without_ledger_writes(tmp_path):
    data = fixture(tmp_path)
    ledger = Path(data["ledger"])
    state = tmp_path / "feedback.sqlite"
    before = ledger.read_bytes()
    observation = data["observation"]
    assert observation["attempt_id"] == "wrapper-attempt"
    assert observation["details_ref"] == f"qa-attempt/1/{data['attempt_id']}"
    occurrence = _digest(observation)
    triage = _apply(
        None, state, "triage", {"occurrence_id": occurrence, "observation": observation}
    )
    assert triage["decision"] == "repair"
    issue = triage["issue_ref"]
    repair_input = {"issue_ref": issue, "generation": triage["generation"]}
    repair = _action("repair", repair_input)
    lost = _run(None, state, "repair", repair, lost=True)
    assert lost.returncode == 47 and lost.stdout == b""
    lookup = _run(None, state, "get-action", None, repair["action_id"])
    receipt = json.loads(lookup.stdout)["receipt"]
    assert receipt["request"] == repair
    publication = receipt["result"]["publication"]
    assert publication["attempt_id"] == data["attempt_id"]
    assert publication["status"] == "failed_settled"
    assert (
        publication["API_requests"]
        == publication["new_attempts"]
        == publication["new_generations"]
        == 0
    )
    version = receipt["result"]["fixed_version"]
    assert _apply(None, state, "repair", repair_input) == receipt["result"]
    replay = _apply(
        None,
        state,
        "replay",
        {
            "issue_ref": issue,
            "issue_owner": "stockqa",
            "fixed_version": version,
            "occurrence_id": occurrence,
            "original_occurrence_id": occurrence,
            "observation": observation,
            "acquisition": "reuse_only",
        },
    )
    assert replay["verdict"] == "verified"
    report = _action(
        "report",
        {
            "occurrence_id": occurrence,
            "original_occurrence_id": occurrence,
            "origin_owner": "stockqa",
            "issue_ref": issue,
            "fixed_version": version,
            "verdict": "verified",
            "evidence_ref": replay["evidence_ref"],
        },
    )
    lost = _run(None, state, "report", report, lost=True)
    assert lost.returncode == 47 and lost.stdout == b""
    lookup = _run(None, state, "get-action", None, report["action_id"])
    assert json.loads(lookup.stdout)["receipt"]["request"] == report
    assert json.loads(lookup.stdout)["receipt"]["result"]["recorded"] is True
    assert ledger.read_bytes() == before


def test_wrong_attempt_is_never_repaired_and_unknown_old_billing_not_zero(tmp_path):
    data = fixture(tmp_path)
    state = Path(data["state"])
    observation = data["observation"]
    bogus = {**observation, "details_ref": "qa-attempt/1/ATTEMPT_OTHER"}
    assert _apply(None, state, "triage", {"occurrence_id": "bad", "observation": bogus}) == {
        "decision": "needs_evidence"
    }
    reconcile = _apply(None, state, "reconcile", {"occurrence_id": "r", "observation": observation})
    assert reconcile == {
        "status": "cost_unknown",
        "job_status": "failed",
        "cost_state": "unknown",
        "evidence_ref": observation["evidence_ref"],
    }


def test_explicit_legacy_read_can_restore_original_ref_and_never_writes_the_ledger(tmp_path):
    data = fixture(tmp_path)
    ledger = Path(data["ledger"])
    before = ledger.read_bytes()
    state = tmp_path / "explicit-feedback.sqlite"
    observation = {**data["observation"], "attempt_id": data["attempt_id"]}
    observation.pop("details_ref")
    observation.pop("run_id")  # A direct legacy lookup uses only the canonical native identity.
    payload = {"occurrence_id": "old", "observation": observation}
    assert _apply(ledger, state, "triage", payload)["decision"] == "repair"
    rejected = _run(ledger, ledger, "triage", _action("triage", payload))
    assert rejected.returncode == 2
    assert ledger.read_bytes() == before


def test_reconcile_knows_the_exact_native_paid_cost_without_changing_it(tmp_path):
    store = _store(tmp_path, [1_800_000_000.0])
    item = _created(store)
    work_id = item["work_item_id"]
    lease = store.claim(work_id, lease_seconds=60)
    policy = _policy()
    route = policy["routes"][0]
    route.update(provider_config_ref="mimo", model="mimo-v2.6-flash")
    store.configure_quick_scan_budget(policy)
    attempt = _prepared(store, work_id, lease, route_id=route["id"])["attempt_id"]
    store.mark_send_intent(
        work_id,
        lease,
        attempt,
        budget_policy=policy,
        budget_route={
            "route_id": route["id"],
            "provider": route["provider_config_ref"],
            "model_requested": route["model"],
            "quota_group": route["quota_group"],
        },
    )
    receipt = _synthetic_search_receipt(provider="mimo", model="mimo-v2.6-flash")
    store.record_attempt_outcome(
        work_id,
        lease,
        attempt,
        outcome="response_available",
        http_status_code=200,
        request_id=receipt["request_id"],
        receipt_sha256=quick_scan_receipt_sha256(receipt),
        execution_receipt=receipt,
        actual_cost=0.25,
        cost_source_ref="fixture-original-invoice",
    )
    store.fail_received_without_answer(work_id, lease, attempt, reason_code="missing_question")
    baseline = store.path.read_bytes()
    evidence = f"qa:{work_id}/g1"
    expect = {
        "status": "known",
        "job_status": "failed",
        "cost_state": "known",
        "evidence_ref": evidence,
    }
    state = tmp_path / "feedback.sqlite"
    observation = {"evidence_ref": evidence, "details_ref": f"qa-attempt/1/{attempt}"}
    payload = {"observation": observation}
    assert _apply(store.path, state, "reconcile", payload) == expect

    inbox = tmp_path / "previous-owner-inbox"
    registry = inbox / "bindings.sqlite"
    bind_feedback_ledger(registry, store.path, [observation], repo=feedback_repository())
    before_bindings = registry.read_bytes()
    assert _apply(None, state, "reconcile", payload, observation_dir=inbox) == expect
    missing = _apply(None, state, "reconcile", payload, observation_dir=tmp_path / "unused")
    assert missing["cost_state"] == "unknown"
    assert list(inbox.iterdir()) == [registry]
    assert registry.read_bytes() == before_bindings
    assert not state.exists()
    assert store.path.read_bytes() == baseline

    # The real inspect CLI publishes the hosted envelope around the same native paid receipt.
    policy_file = tmp_path / "policy.json"
    request_file = tmp_path / "request.json"
    policy_file.write_text(json.dumps(policy), encoding="utf8")
    request_file.write_text(json.dumps(_request(store, item, policy)), encoding="utf8")
    observed = tmp_path / "original-host"
    process = _invoke(
        store.path,
        policy_file,
        request_file,
        {
            "RESEARCH_FEEDBACK_DIR": str(observed),
            "RESEARCH_FEEDBACK_RUN_ID": "fixture-host-run",
            "RESEARCH_FEEDBACK_ATTEMPT_ID": "fixture-host-attempt",
        },
    )
    assert process.returncode == 0 and json.loads(process.stdout)["API_requests"] == 0
    (published,) = [
        row
        for marker in observed.glob("feedback-*.ready")
        if (row := json.loads(marker.with_suffix(".jsonl").read_bytes()))["check_id"]
        == "settled-disposition"
    ]
    assert (published["run_id"], published["attempt_id"]) == (
        "fixture-host-run",
        "fixture-host-attempt",
    )
    original_bindings = {path.name: path.read_bytes() for path in observed.iterdir()}
    index_only = tmp_path / "retained-index"
    index_only.mkdir()
    (index_only / "bindings.sqlite").write_bytes(original_bindings["bindings.sqlite"])
    ready_only = tmp_path / "retained-legacy-ready"
    ready_only.mkdir()
    for name, content in original_bindings.items():
        if name != "bindings.sqlite":
            (ready_only / name).write_bytes(content)
    with closing(sqlite3.connect(ready_only / "bindings.sqlite")) as connection, connection:
        connection.execute("CREATE TABLE ledger_bindings (evidence, attempt, ledger)")
        connection.execute(
            "INSERT INTO ledger_bindings VALUES (?, ?, ?)",
            (evidence, f"qa-attempt/1/{attempt}", str(store.path)),
        )
    calls = [
        ("native", None),
        ("explicit-ledger", store.path),
    ]
    for variant, direct_ledger in calls:
        assert (
            _apply(
                direct_ledger,
                state,
                "reconcile",
                {"observation": published},
                observation_dir=observed,
            )
            == expect
        ), variant
        for field in ("run_id", "attempt_id"):
            edited = {**published, field: "a-different-host-label"}
            result = _apply(
                direct_ledger, state, "reconcile", {"observation": edited}, observation_dir=observed
            )
            assert result["cost_state"] == "unknown" and result["job_status"] == "unconfirmed", (
                variant,
                field,
            )
    for directory in (index_only, ready_only):
        files_before_query = {path.name: path.read_bytes() for path in directory.iterdir()}
        assert (
            _apply(None, state, "reconcile", {"observation": published}, observation_dir=directory)
            == expect
        )
        assert {path.name: path.read_bytes() for path in directory.iterdir()} == files_before_query
    assert {path.name: path.read_bytes() for path in observed.iterdir()} == original_bindings
    assert store.path.read_bytes() == baseline

    marker = next(
        path
        for path in ready_only.glob("*.ready")
        if json.loads(path.with_suffix(".jsonl").read_bytes()) == published
    )
    marker_bytes = marker.read_bytes()
    body = marker.with_suffix(".jsonl").read_bytes()
    bom = b"\xef\xbb\xbf"
    sibling = (json.dumps({**published, "check_id": "retained-legacy-extra"}) + "\n").encode()
    conflict = (json.dumps({**published, "actual": "contradictory-legacy-value"}) + "\n").encode()
    malformed = (json.dumps({**published, "issue_key": 12}) + "\n").encode()
    variants = {
        "legacy-lf": (body, marker_bytes),
        "legacy-multiple": (body + sibling, marker_bytes),
        "body-malformed-optional": (malformed, marker_bytes),
        "body-late-corrupt": (body + b"{\n", marker_bytes),
        "body-conflict": (body + conflict, marker_bytes),
        "body-conflicting-refusal": (
            body + (json.dumps({**published, "refusal_code": "fixture_refusal"}) + "\n").encode(),
            marker_bytes,
        ),
        "legacy-bom-marker": (body, bom + marker_bytes),
        "body-no-lf": (body.rstrip(b"\n"), marker_bytes),
        "body-bom": (bom + body, marker_bytes),
        "body-duplicate": (b'{"owner":"other-synthetic",' + body[1:], marker_bytes),
        "marker-duplicate": (body, b'{"owner":"other-synthetic",' + marker_bytes[1:]),
        "host-marker": (body, b'{"host_process":null,' + marker_bytes[1:]),
    }
    noncanonical = {
        "wrong-stem-local": "feedback-local-result.ready",
        "wrong-stem-short": "feedback-" + "a" * 31 + ".ready",
        "wrong-stem-long": "feedback-" + "a" * 33 + ".ready",
        "wrong-stem-uppercase": "feedback-" + "A" * 32 + ".ready",
        "wrong-stem-nonhex": "feedback-" + "g" * 32 + ".ready",
    }
    variants.update({variant: (body, marker_bytes) for variant in noncanonical})
    actual = {}
    for variant, (encoded_body, encoded_marker) in variants.items():
        directory = tmp_path / variant
        directory.mkdir()
        marker_name = Path(noncanonical.get(variant, marker.name))
        receipt = {
            "bindings.sqlite": (ready_only / "bindings.sqlite").read_bytes(),
            marker_name.name: encoded_marker,
            marker_name.with_suffix(".jsonl").name: encoded_body,
        }
        for name, encoded in receipt.items():
            (directory / name).write_bytes(encoded)
        results = [
            _apply(None, state, "reconcile", {"observation": published}, observation_dir=directory)
            for _ in range(2)
        ]
        assert results[0] == results[1]
        actual[variant] = results[0]["cost_state"]
        assert {path.name: path.read_bytes() for path in directory.iterdir()} == receipt
    assert not state.exists() and store.path.read_bytes() == baseline
    assert actual == {
        variant: "known" if variant.startswith("legacy-") else "unknown" for variant in variants
    }

    raw_alias = ("sk-stockqa-paid-run-synthetic", "tvly-stockqa-paid-attempt-synthetic")
    private_labels = tmp_path / "private-shaped-ids"
    inspected = _invoke(
        store.path,
        policy_file,
        request_file,
        {
            "RESEARCH_FEEDBACK_DIR": str(private_labels),
            "RESEARCH_FEEDBACK_RUN_ID": raw_alias[0],
            "RESEARCH_FEEDBACK_ATTEMPT_ID": raw_alias[1],
        },
    )
    assert inspected.returncode == 0 and json.loads(inspected.stdout)["API_requests"] == 0
    raw = {**published, "run_id": raw_alias[0], "attempt_id": raw_alias[1]}
    safe = {
        **published,
        **dict(
            zip(
                ("run_id", "attempt_id"),
                ("ref-" + hashlib.sha256(label.encode()).hexdigest() for label in raw_alias),
            )
        ),
    }
    files = {path.name: path.read_bytes() for path in private_labels.iterdir()}
    assert all(label.encode() not in content for label in raw_alias for content in files.values())
    for observation in (raw, safe):
        assert (
            _apply(
                None,
                state,
                "reconcile",
                {"observation": observation},
                observation_dir=private_labels,
            )
            == expect
        )
    assert files == {path.name: path.read_bytes() for path in private_labels.iterdir()}
    assert not state.exists() and store.path.read_bytes() == baseline


if __name__ == "__main__":
    parser = argparse.ArgumentParser()
    parser.add_argument("--fixture-root", required=True, type=Path)
    print(json.dumps(fixture(parser.parse_args().fixture_root)))
