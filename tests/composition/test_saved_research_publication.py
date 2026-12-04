"""Original native state, isolated copies; injected authority is synthetic only."""

import hashlib
import json
import os
import shutil
import sqlite3
import subprocess
import sys
from contextlib import closing
from pathlib import Path

import pytest

pytestmark = pytest.mark.skipif(
    os.environ.get("IQS_SAVED_PUBLICATION_ROOT") is None,
    reason="owned original-software fixture only",
)


@pytest.fixture
def owned_store(tmp_path):
    from src.utils.quick_scan_work_store import QuickScanWorkStore

    root = Path(os.environ["IQS_SAVED_PUBLICATION_ROOT"])
    path = tmp_path / "native.sqlite"
    shutil.copyfile(root / "fixtures/actual102-uncertain.sqlite", path)
    return QuickScanWorkStore(path)


def test_original24_migrates_without_rewriting_historical_rows(owned_store):
    from src.utils.quick_scan_work_store import SCHEMA_VERSION

    assert SCHEMA_VERSION > 24
    with closing(owned_store._connect()) as db:
        policy_id = db.execute("SELECT policy_id FROM quick_scan_budget_policy").fetchone()[0]
    assert owned_store.get_quick_scan_budget_status(policy_id)["requests"] == 102
    with closing(owned_store._connect()) as c:
        assert c.execute("PRAGMA user_version").fetchone()[0] == SCHEMA_VERSION
        assert c.execute("SELECT COUNT(*) FROM answer_checkpoint").fetchone()[0] == 0


def test_derive_requires_original_saved_native_and_no_caller_answer(owned_store):
    from src.utils.quick_scan_saved_research_publication import derive_publication

    root = Path(os.environ["IQS_SAVED_PUBLICATION_ROOT"]).parent
    bundle = (root / "actual-native-catl-profile-01/cold-session/task-bundle.json").read_bytes()
    value = derive_publication(
        owned_store,
        bundle,
        sdk_id="4d46a825-728f-4372-8947-26ec3737ff3f",
        idempotency_key="publish-test",
    )
    assert value["request"]["kind"] == "publish_saved_research"
    assert value["request"]["purpose"] == "research_no_verified_search"
    assert [r["question_id"] for r in value["request"]["publication"]["members"]] == [
        "IQS_12",
        "IQS_16",
    ]
    assert all(r["standard_answer"]["score"] is None for r in value["members"])
    with pytest.raises(Exception):
        derive_publication(owned_store, bundle, sdk_id="foreign", idempotency_key="publish-test")


def source_inputs():
    from src.utils.quick_scan_c06_authority import load_c06_authority

    root = Path(os.environ["IQS_SAVED_PUBLICATION_ROOT"]).parent / "actual-native-catl-profile-01"
    config = json.loads((root / "run-config.json").read_bytes())
    return (root / "cold-session/task-bundle.json").read_bytes(), load_c06_authority(
        Path(config["bundle"]) / "authority.json"
    )


def synthetic_authority():
    from src.utils.quick_scan_known_outcome_journal import (
        OwnerWorkDecisionAuthority,
        OwnerWorkDecisionGrant,
    )
    from src.utils.quick_scan_result_outbox import canonical_sha256

    class Synthetic(OwnerWorkDecisionAuthority):
        revoked = False
        calls = 0

        def authorize(self, request):
            self.calls += 1
            if self.revoked:
                raise ValueError("synthetic_current_permission_revoked")
            return OwnerWorkDecisionGrant(
                owner_store_id="synthetic-owner",
                principal_id="synthetic-principal",
                confirmation_id="rc1_" + "a" * 64,
                action_id=request["idempotency_key"],
                request_sha256=canonical_sha256(request),
                confirmed_at="2026-10-18T00:00:00Z",
            )

    return Synthetic()


def test_two_uncertain_members_publish_and_seal_atomically_without_changing_budget(
    owned_store,
):
    from src.utils.quick_scan_saved_research_publication import publish_saved_research

    bundle, authority = source_inputs()
    owner = synthetic_authority()
    with closing(owned_store._connect()) as c:
        original = [
            tuple(row)
            for row in c.execute(
                "SELECT * FROM quick_scan_budget_attempt ORDER BY budget_attempt_id"
            )
        ]
        work = [
            tuple(row)
            for row in c.execute(
                "SELECT * FROM work_item WHERE status='leased' ORDER BY work_item_id"
            )
        ]
    result = publish_saved_research(
        owned_store,
        bundle,
        sdk_id="4d46a825-728f-4372-8947-26ec3737ff3f",
        idempotency_key="publish-test",
        owner_authority=owner,
        c06_authority=authority,
    )
    assert len(result["work_item_ids"]) == len(result["package_ids"]) == 2
    assert result["formal_search_checkpoint_created"] is False
    for wid in result["work_item_ids"]:
        cp = owned_store.get_answer_checkpoint(wid, allow_research=True)
        with pytest.raises(Exception):
            owned_store.get_answer_checkpoint(wid)
        assert cp["checkpoint_schema_version"] == 3
        assert (
            cp["payload"]["answer"]["score"] is None
            and cp["payload"]["provenance"]["search_status"] == "unverified"
        )
        assert cp["payload"]["provenance"]["search_receipt_id"] is None
        assert owned_store.get_item(wid)["status"] == "result_ready"
        assert owned_store.get_result_delivery(wid)["state"] == "ready"
    again = publish_saved_research(
        owned_store,
        bundle,
        sdk_id="4d46a825-728f-4372-8947-26ec3737ff3f",
        idempotency_key="publish-test",
        owner_authority=owner,
        c06_authority=authority,
    )
    assert again == result
    with closing(owned_store._connect()) as c:
        assert [
            tuple(row)
            for row in c.execute(
                "SELECT * FROM quick_scan_budget_attempt ORDER BY budget_attempt_id"
            )
        ] == original
        assert [
            tuple(row)
            for row in c.execute(
                "SELECT * FROM work_item WHERE status='leased' ORDER BY work_item_id"
            )
        ] == work
        assert c.execute("SELECT COUNT(*) FROM answer_checkpoint").fetchone()[0] == 2
    owner.revoked = True
    with pytest.raises(ValueError):
        publish_saved_research(
            owned_store,
            bundle,
            sdk_id="4d46a825-728f-4372-8947-26ec3737ff3f",
            idempotency_key="publish-test",
            owner_authority=owner,
            c06_authority=authority,
        )


def test_consumer_dictionary_never_authorizes_native_publication(owned_store):
    from src.utils.quick_scan_saved_research_publication import publish_saved_research

    bundle, authority = source_inputs()
    with pytest.raises(TypeError):
        publish_saved_research(
            owned_store,
            bundle,
            sdk_id="4d46a825-728f-4372-8947-26ec3737ff3f",
            idempotency_key="publish-test",
            owner_authority={"approved": True},
            c06_authority=authority,
        )
    with closing(owned_store._connect()) as c:
        assert c.execute("SELECT COUNT(*) FROM answer_checkpoint").fetchone()[0] == 0
        assert (
            c.execute("SELECT COUNT(*) FROM work_item WHERE status='uncertain'").fetchone()[0] == 2
        )


def test_original24_readonly_derive_does_not_migrate_or_change_bytes():
    from src.utils.quick_scan_refresh_inspect import (
        READ_ONLY_SCHEMA_VERSIONS,
        ReadOnlyWorkView,
    )
    from src.utils.quick_scan_saved_research_publication import derive_publication

    root = Path(os.environ["IQS_SAVED_PUBLICATION_ROOT"])
    path = root / "fixtures/actual102-uncertain.sqlite"
    before = path.read_bytes()
    assert 24 in READ_ONLY_SCHEMA_VERSIONS
    with closing(sqlite3.connect(path.resolve().as_uri() + "?mode=ro", uri=True)) as db:
        db.execute("PRAGMA query_only=ON")
        assert db.execute("PRAGMA user_version").fetchone()[0] == 24
    bundle, _ = source_inputs()
    result = derive_publication(
        ReadOnlyWorkView(path),
        bundle,
        sdk_id="4d46a825-728f-4372-8947-26ec3737ff3f",
        idempotency_key="readonly24-test",
    )
    assert len(result["members"]) == 2
    assert path.read_bytes() == before
    assert not any(path.with_name(path.name + s).exists() for s in ("-wal", "-shm", "-journal"))


def test_preauthorized_grant_must_equal_the_stored_publication_grant(owned_store):
    from src.utils.quick_scan_saved_research_publication import (
        publish_saved_research,
        require_publisher,
    )

    bundle, authority = source_inputs()
    owner = synthetic_authority()
    result = publish_saved_research(
        owned_store,
        bundle,
        sdk_id="4d46a825-728f-4372-8947-26ec3737ff3f",
        idempotency_key="publish-preauthorized",
        owner_authority=owner,
        c06_authority=authority,
    )
    work_item_id = result["work_item_ids"][0]
    with closing(owned_store._connect()) as connection:
        connection.execute("BEGIN")
        try:
            with pytest.raises(Exception, match="current_publisher_authority_changed"):
                require_publisher(
                    owned_store,
                    connection,
                    work_item_id,
                    owner,
                    preauthorized_grant={"confirmation_id": "rc1_" + "c" * 64},
                )
        finally:
            connection.rollback()


def test_require_publisher_without_a_checkpoint_returns_none(owned_store):
    from src.utils.quick_scan_saved_research_publication import require_publisher

    with closing(owned_store._connect()) as connection:
        assert require_publisher(owned_store, connection, "WORK_missing", object()) is None


def test_published_delivery_still_uses_original_grant_at_send_intent(owned_store):
    from src.utils.quick_scan_saved_research_publication import publish_saved_research
    from src.utils.quick_scan_work_store import WorkConflictError

    bundle, authority = source_inputs()
    owner = synthetic_authority()
    published = publish_saved_research(
        owned_store,
        bundle,
        sdk_id="4d46a825-728f-4372-8947-26ec3737ff3f",
        idempotency_key="exact-archive-delivery",
        owner_authority=owner,
        c06_authority=authority,
    )
    work_id = published["work_item_ids"][0]
    ready = owned_store.get_result_delivery(work_id)
    with closing(owned_store.connect()) as connection:
        before = [
            tuple(row)
            for row in connection.execute(
                "SELECT * FROM quick_scan_budget_attempt ORDER BY budget_attempt_id"
            )
        ]
    owner.revoked = True
    with pytest.raises(ValueError, match="synthetic_current_permission_revoked"):
        owned_store.begin_result_delivery(work_id, publisher_authority=owner)
    assert owned_store.get_result_delivery(work_id) == ready

    owner.revoked = False
    permit = owned_store.begin_result_delivery(work_id, publisher_authority=owner)
    assert permit["state"] == "send_uncertain"
    assert permit["request_bytes"] == ready["package_bytes"]
    with pytest.raises(WorkConflictError, match="not safely dispatchable"):
        owned_store.begin_result_delivery(work_id, publisher_authority=owner)
    with closing(owned_store.connect()) as connection:
        assert [
            tuple(row)
            for row in connection.execute(
                "SELECT * FROM quick_scan_budget_attempt ORDER BY budget_attempt_id"
            )
        ] == before


def test_native_request_publishes_the_original_without_a_stockwiki_process(
    owned_store, tmp_path, capsys
):
    from unittest.mock import patch

    from src.utils.quick_scan_saved_research_publication import publish_saved_research
    from src.utils.quick_scan_work_decision_apply_cli import main

    root = Path(os.environ["IQS_SAVED_PUBLICATION_ROOT"])
    projects = root.parents[3]
    actual = root.parent / "actual-native-catl-profile-01"
    original_bundle, original_authority = source_inputs()
    task_path = tmp_path / "task-bundle.json"
    task_path.write_bytes(original_bundle)
    reference = json.loads(original_bundle)["raw"]["native_inputs"]["authority.json"]
    raw_input = tmp_path / reference["path"]
    raw_input.parent.mkdir(parents=True)
    config = json.loads((actual / "run-config.json").read_bytes())
    raw_input.write_bytes((Path(config["bundle"]) / "authority.json").read_bytes())
    deploy = tmp_path / "deployment.json"
    deploy.write_text(
        json.dumps(
            {
                "company_agent_code_root": str(projects / "iqs-company-agent-lab"),
                "runtime_code_root": str(projects / "iqs-agent-runtime-lab"),
            }
        ),
        encoding="utf-8",
    )
    intent = tmp_path / "intent.json"
    sdk = "4d46a825-728f-4372-8947-26ec3737ff3f"
    intent.write_text(
        json.dumps(
            {
                "kind": "publish_saved_research",
                "sdk_id": sdk,
                "idempotency_key": "native-result",
            }
        ),
        encoding="utf-8",
    )
    with closing(owned_store._connect()) as db:
        before = [
            tuple(r)
            for r in db.execute(
                "SELECT * FROM quick_scan_budget_attempt ORDER BY budget_attempt_id"
            )
        ]
    argv = [
        "--ledger",
        str(owned_store.path),
        "--intent",
        str(intent),
        "--saved-research-task",
        str(task_path),
        "--saved-research-deployment",
        str(deploy),
    ]
    with patch(
        "src.utils.quick_scan_work_decision_authority.StockWikiWorkDecisionAuthority.inspect_confirmation",
        side_effect=AssertionError("unexpected StockWiki confirmation"),
    ):
        assert main(argv) == 0
        first = json.loads(capsys.readouterr().out)["decision"]
        assert first["confirmation_id"] is None
        intent.write_text(
            json.dumps(
                {
                    "kind": "publish_saved_research",
                    "sdk_id": sdk,
                    "idempotency_key": "second-click",
                }
            ),
            encoding="utf-8",
        )
        replay_args = list(argv)
        replay_args[replay_args.index(str(task_path))] = str(
            actual / "cold-session/task-bundle.json"
        )
        cold = subprocess.run(
            [
                sys.executable,
                "-B",
                "-m",
                "src.utils.quick_scan_work_decision_apply_cli",
                *replay_args,
                "--confirmation-id",
                "old-unused-value",
            ],
            cwd=Path(__file__).resolve().parents[2],
            capture_output=True,
            text=True,
            encoding="utf-8",
            timeout=120,
            check=True,
            creationflags=getattr(subprocess, "CREATE_NO_WINDOW", 0),
        )
        assert json.loads(cold.stdout)["decision"] == first
        with closing(owned_store._connect()) as db:
            rows = db.execute(
                "SELECT work_item_id,payload_json FROM answer_checkpoint ORDER BY work_item_id"
            ).fetchall()
            after = [
                tuple(r)
                for r in db.execute(
                    "SELECT * FROM quick_scan_budget_attempt ORDER BY budget_attempt_id"
                )
            ]
            assert (
                db.execute("SELECT count(*) FROM quick_scan_delivery_consumer_binding").fetchone()[
                    0
                ]
                == 0
            )
        assert before == after and len(rows) == 2
        for row in rows:
            cp = owned_store.get_answer_checkpoint(row[0], allow_research=True)
            proof = cp["payload"]["publication"]
            assert proof["method"] == "native_owner_request" and "grant" not in proof
            assert owned_store.get_result_delivery(row[0])["state"] == "ready"
        with pytest.raises(ValueError):
            publish_saved_research(
                owned_store,
                original_bundle,
                sdk_id="foreign-result",
                idempotency_key="native-result",
                c06_authority=original_authority,
            )
        raw_input.write_bytes(raw_input.read_bytes() + b"\n")
        assert main(argv) == 2
        from src.interfaces.quick_scan_work_values import WorkConflictError

        with pytest.raises(WorkConflictError, match="consumer"):
            owned_store.begin_result_delivery(rows[0][0])
        persisted = owned_store.get_answer_checkpoint(rows[0][0], allow_research=True)
        assert persisted["payload"] == json.loads(rows[0][1])

        # A rewritten envelope and matching outer digests do not replace the original subject.
        forged = json.loads(rows[0][1])
        publication = forged["publication"]
        publication["request"]["publication"]["subject_ref"]["entity_id"] = "other-entity"
        from src.utils.quick_scan_result_outbox import canonical_sha256

        publication["request_sha256"] = canonical_sha256(publication["request"])
        encoded = json.dumps(forged, sort_keys=True, separators=(",", ":"), ensure_ascii=True)
        from src.storage.research_checkpoint_repo import (
            validate_saved_research_checkpoint,
        )

        with closing(owned_store.connect()) as db:
            with pytest.raises(sqlite3.IntegrityError, match="immutable"):
                db.execute(
                    "UPDATE answer_checkpoint SET payload_json=?, payload_sha256=? WHERE work_item_id=?",
                    (encoded, hashlib.sha256(encoded.encode()).hexdigest(), rows[0][0]),
                )
            row = db.execute(
                "SELECT * FROM answer_checkpoint WHERE work_item_id=?", (rows[0][0],)
            ).fetchone()
            with pytest.raises(ValueError, match="original_members_invalid"):
                validate_saved_research_checkpoint(db, row, forged)
        assert owned_store.get_answer_checkpoint(rows[0][0], allow_research=True) == persisted


def test_native_publication_refuses_substituted_task_subject_sdk_and_unverified_adapter(
    owned_store,
):
    from src.utils.quick_scan_result_outbox import canonical_sha256
    from src.utils.quick_scan_saved_research_publication import publish_saved_research

    original, adapter = source_inputs()
    raw = json.loads(original)
    sdk = "4d46a825-728f-4372-8947-26ec3737ff3f"
    raw["raw"]["owner_binding"]["subject_ref"]["analysis_subject_id"] = "ASJ_other"
    raw["task_sha256"] = canonical_sha256(raw["raw"])
    changed = json.dumps(raw, ensure_ascii=False).encode("utf-8")
    actual = Path(os.environ["IQS_SAVED_PUBLICATION_ROOT"]).parent / "actual-native-catl-profile-01"
    authority_file = (
        Path(json.loads((actual / "run-config.json").read_bytes())["bundle"]) / "authority.json"
    )
    for bundle, attempt, authority in (
        (changed, sdk, authority_file),
        (original, "other-native-attempt", authority_file),
        (original, sdk, {**adapter, "producer_build_id": "borrowed-hash"}),
    ):
        with pytest.raises(ValueError):
            publish_saved_research(
                owned_store,
                bundle,
                sdk_id=attempt,
                idempotency_key="forgery-test",
                c06_authority=authority,
            )
    with closing(owned_store.connect()) as connection:
        assert connection.execute("SELECT count(*) FROM answer_checkpoint").fetchone()[0] == 0
        assert (
            connection.execute("SELECT count(*) FROM quick_scan_result_delivery").fetchone()[0] == 0
        )


def test_native_cold_replay_returns_the_original_confirmed_outbox(owned_store):
    from src.utils.quick_scan_saved_research_publication import publish_saved_research

    actual = Path(os.environ["IQS_SAVED_PUBLICATION_ROOT"]).parent / "actual-native-catl-profile-01"
    original, adapter = source_inputs()
    inputs = Path(json.loads((actual / "run-config.json").read_bytes())["bundle"])
    sdk = "4d46a825-728f-4372-8947-26ec3737ff3f"
    owner = synthetic_authority()
    original_receipt = publish_saved_research(
        owned_store,
        original,
        sdk_id=sdk,
        idempotency_key="existing-confirmed",
        owner_authority=owner,
        c06_authority=adapter,
    )
    owner.revoked = True
    calls = owner.calls
    work = original_receipt["work_item_ids"][0]
    original_package = owned_store.get_result_delivery(work)
    receipt = publish_saved_research(
        owned_store,
        original,
        sdk_id=sdk,
        idempotency_key="existing-confirmed",
        c06_authority=inputs / "authority.json",
    )
    assert receipt == original_receipt
    assert owned_store.get_result_delivery(work) == original_package
    assert owner.calls == calls


def test_persisted_catl_epoch_returns_the_exact_historical_receipt_before_component_validation(
    tmp_path, capsys
):
    from unittest.mock import patch

    from src.utils.quick_scan_result_outbox import canonical_sha256
    from src.utils.quick_scan_work_decision_apply_cli import main

    root = Path(os.environ["IQS_SAVED_PUBLICATION_ROOT"])
    original_db = root / "temp/realpub-prep/publish-copy.sqlite"
    original_sha = hashlib.sha256(original_db.read_bytes()).hexdigest()
    db = tmp_path / "historical.sqlite"
    shutil.copyfile(original_db, db)
    task = root.parent / "actual-native-catl-profile-01/cold-session/task-bundle.json"
    with closing(sqlite3.connect(db.resolve().as_uri() + "?mode=ro", uri=True)) as conn:
        rows = conn.execute(
            "SELECT work_item_id, payload_json FROM answer_checkpoint ORDER BY work_item_id"
        ).fetchall()
        outbox = dict(
            conn.execute("SELECT work_item_id, package_id FROM quick_scan_result_delivery")
        )
    assert len(rows) == len(outbox) == 2
    publication = json.loads(rows[0][1])["publication"]
    original = publication["request"]
    intent = tmp_path / "intent.json"
    intent.write_text(
        json.dumps(
            {
                "kind": "publish_saved_research",
                "sdk_id": original["publication"]["native_sdk_id"],
                "idempotency_key": "cold-new-click",
            }
        ),
        encoding="utf-8",
    )
    argv = ["--ledger", str(db), "--intent", str(intent), "--saved-research-task", str(task)]
    with patch(
        "src.utils.quick_scan_saved_research_publication.derive_publication",
        side_effect=AssertionError("historical publication revalidated by a new component"),
    ):
        assert main(argv) == 0
        assert main(argv + ["--confirmation-id", "obsolete"]) == 0
    results = [json.loads(line)["decision"] for line in capsys.readouterr().out.splitlines()]
    assert results[0] == results[1]
    assert results[0]["confirmation_id"] == publication["grant"]["confirmation_id"]
    assert results[0]["request_sha256"] == canonical_sha256(original)
    assert results[0]["package_ids"] == [outbox[wid] for wid in results[0]["work_item_ids"]]
    assert hashlib.sha256(db.read_bytes()).hexdigest() == original_sha
    assert hashlib.sha256(original_db.read_bytes()).hexdigest() == original_sha

    from src.storage.work_ledger_queries import ReadOnlyWorkView
    from src.utils.quick_scan_saved_research_publication import derive_publication

    # The same source can be inspected under a newer evidence-board implementation.
    # Only that observed epoch may vary; the historical receipt remains authoritative.
    current = derive_publication(
        ReadOnlyWorkView(root / "fixtures/actual102-uncertain.sqlite"),
        task.read_bytes(),
        sdk_id=original["publication"]["native_sdk_id"],
        idempotency_key=original["idempotency_key"],
    )["request"]
    assert (
        current["publication"]["evidence_epoch_sha256"]
        != original["publication"]["evidence_epoch_sha256"]
    )
    workspace = tmp_path / "owner"
    config = workspace / "config/research-components.json"
    config.parent.mkdir(parents=True)
    config.write_text(
        json.dumps(
            {
                "company_agent_code_root": str(root.parents[3] / "iqs-company-agent-lab"),
                "runtime_code_root": str(root.parents[3] / "iqs-agent-runtime-lab"),
            }
        ),
        encoding="utf-8",
    )
    inspected = {
        "protocol": "stockwiki.work_decision_inspection/1.3.0",
        "request": {"decision_request": current},
        "publication_source": {
            "task_bundle": {
                "path": str(task),
                "sha256": hashlib.sha256(task.read_bytes()).hexdigest(),
            },
            "deployment_config": str(config),
        },
    }
    request_file = tmp_path / "inspected.json"
    request_file.write_text(json.dumps(inspected), encoding="utf-8")
    argv = [
        "--ledger",
        str(db),
        "--request",
        str(request_file),
        "--owner-workspace",
        str(workspace),
    ]
    assert main(argv) == 0
    assert json.loads(capsys.readouterr().out)["decision"] == results[0]
    current["publication"]["evidence_epoch_sha256"] = "0" * 64
    request_file.write_text(json.dumps(inspected), encoding="utf-8")
    assert main(argv) == 2
    assert hashlib.sha256(db.read_bytes()).hexdigest() == original_sha

    from src.utils.quick_scan_work_decision_inspect_cli import main as inspect_main

    recorded_config = json.loads(
        (
            root
            / "public02/test_public_native_publication0/owner-workspace/config/quick_scan_refresh.json"
        ).read_bytes()
    )
    preview = [
        "--ledger",
        str(db),
        "--policy",
        recorded_config["qa"]["budget_policy_file"],
        "--saved-research-task",
        str(task),
        "--saved-research-deployment",
        str(config),
    ]
    with patch(
        "src.utils.quick_scan_saved_research_publication.derive_publication",
        side_effect=AssertionError("recomputed an already sealed publication preview"),
    ):
        capsys.readouterr()
        assert inspect_main(preview + ["--intent", str(intent)]) == 0
        clicked = json.loads(capsys.readouterr().out)
        assert clicked["request"] == {**original, "idempotency_key": "cold-new-click"}
        assert clicked["API_requests"] == clicked["database_writes"] == 0
        assert len(clicked["subject_dispatch_receipts"]) == len(original["publication"]["members"])
        assert all(
            row["receipt"]["dispatch_request"]["work_attempt_id"] == m["attempt_id"]
            for row, m in zip(
                clicked["subject_dispatch_receipts"], original["publication"]["members"]
            )
        )
        request_file.write_text(json.dumps(original), encoding="utf-8")
        assert inspect_main(preview + ["--request", str(request_file)]) == 0
        explicit = json.loads(capsys.readouterr().out)
        assert explicit["request_sha256"] == canonical_sha256(original)
        assert explicit["subject_dispatch_receipts"] == clicked["subject_dispatch_receipts"]
    request_file.write_text(json.dumps(current), encoding="utf-8")
    assert inspect_main(preview + ["--request", str(request_file)]) == 2
    assert hashlib.sha256(db.read_bytes()).hexdigest() == original_sha


def test_stockwiki_public_source_uses_the_original_task_and_the_selected_workspace_config(
    owned_store, tmp_path
):
    from unittest.mock import patch

    from src.utils.quick_scan_work_decision_apply_cli import main

    root = Path(os.environ["IQS_SAVED_PUBLICATION_ROOT"])
    task = root.parent / "actual-native-catl-profile-01/cold-session/task-bundle.json"
    request = json.loads(
        (root / "public02/test_public_native_publication0/publication-request.json").read_bytes()
    )
    from src.utils.quick_scan_saved_research_publication import derive_publication

    recorded = request["decision_request"]
    request["decision_request"] = derive_publication(
        owned_store,
        task.read_bytes(),
        sdk_id=recorded["publication"]["native_sdk_id"],
        idempotency_key=recorded["idempotency_key"],
    )["request"]
    proof = request["decision_request"]["publication"]
    workspace = tmp_path / "wiki"
    config = workspace / "config/research-components.json"
    config.parent.mkdir(parents=True)
    deploy = {
        "company_agent_code_root": str(root.parents[3] / "iqs-company-agent-lab"),
        "runtime_code_root": str(root.parents[3] / "iqs-agent-runtime-lab"),
    }
    config.write_text(json.dumps(deploy), encoding="utf-8")
    external = tmp_path / "unregistered-deployment.json"
    external.write_text(config.read_text(encoding="utf-8"), encoding="utf-8")
    source = {
        "task_bundle": {"path": str(task), "sha256": proof["task_bundle_sha256"]},
        "deployment_config": str(config),
    }
    inspection = tmp_path / "original-inspection.json"

    def write(selected, owner_request):
        inspection.write_text(
            json.dumps(
                {
                    "protocol": "stockwiki.work_decision_inspection/1.3.0",
                    "request": owner_request,
                    "publication_source": selected,
                    "confirmation": {"method": "native_owner_request"},
                }
            ),
            encoding="utf-8",
        )

    argv = [
        "--ledger",
        str(owned_store.path),
        "--request",
        str(inspection),
        "--owner-workspace",
        str(workspace),
    ]
    other = json.loads(json.dumps(request))
    other["decision_request"]["publication"]["members"][0]["generation"] += 1
    foreign = json.loads(json.dumps(request))
    foreign["decision_request"]["publication"]["subject_ref"]["entity_id"] = "another-entity"
    false_epoch = json.loads(json.dumps(request))
    false_epoch["decision_request"]["publication"]["evidence_epoch_sha256"] = "0" * 64
    with patch("subprocess.Popen", side_effect=AssertionError("unexpected child process")):
        for selected, owner_request in [
            ({**source, "deployment_config": str(external)}, request),
            ({**source, "company_agent_code_root": str(external.parent)}, request),
            ({**source, "task_bundle": {"path": str(task), "sha256": "0" * 64}}, request),
            (source, other),
            (source, foreign),
            (source, false_epoch),
        ]:
            write(selected, owner_request)
            assert main(argv) == 2
        with closing(owned_store.connect()) as db:
            assert db.execute("SELECT count(*) FROM answer_checkpoint").fetchone()[0] == 0
        alias = config.with_name("alias.json")
        os.link(config, alias)
        try:
            write(source, request)
            assert main(argv) == 2
        finally:
            alias.unlink()
        # Compatibility fields cannot confer or withdraw the right to read these original bytes.
        write(source, {**request, "permission_request": {"subject_refs": []}})
        assert main(argv) == 0
        assert main(argv) == 0
    for member in proof["members"]:
        work = member["work_item_id"]
        assert (
            owned_store.get_answer_checkpoint(work, allow_research=True)["attempt_id"]
            == member["attempt_id"]
        )
        assert owned_store.get_result_delivery(work)["state"] == "ready"


def test_paid_publication_inspection_keeps_original_dispatch_after_a_budget_change(
    owned_store, tmp_path, capsys
):
    from src.utils.quick_scan_work_decision_inspect_cli import main

    root = Path(os.environ["IQS_SAVED_PUBLICATION_ROOT"])
    cfg = json.loads(
        (
            root
            / "public02/test_public_native_publication0/owner-workspace/config/quick_scan_refresh.json"
        ).read_bytes()
    )
    policy = json.loads(Path(cfg["qa"]["budget_policy_file"]).read_bytes())
    policy["budget"]["max_cost"] = 1
    budget = tmp_path / "current-budget.json"
    budget.write_text(json.dumps(policy), encoding="utf-8")
    deployment = tmp_path / "research-components.json"
    deployment.write_text(
        json.dumps(
            {
                "company_agent_code_root": str(root.parents[3] / "iqs-company-agent-lab"),
                "runtime_code_root": str(root.parents[3] / "iqs-agent-runtime-lab"),
            }
        ),
        encoding="utf-8",
    )
    intent = tmp_path / "intent.json"
    intent.write_text(
        json.dumps(
            {
                "kind": "publish_saved_research",
                "sdk_id": "4d46a825-728f-4372-8947-26ec3737ff3f",
                "idempotency_key": "original-after-budget-change",
            }
        ),
        encoding="utf-8",
    )
    task = root.parent / "actual-native-catl-profile-01/cold-session/task-bundle.json"
    argv = [
        "--ledger",
        str(owned_store.path),
        "--policy",
        str(budget),
        "--saved-research-task",
        str(task),
        "--saved-research-deployment",
        str(deployment),
    ]
    before = hashlib.sha256(owned_store.path.read_bytes()).hexdigest()
    assert main(argv + ["--intent", str(intent)]) == 0
    inspected = json.loads(capsys.readouterr().out)
    original = inspected["request"]
    request = tmp_path / "original.json"
    request.write_text(json.dumps(original), encoding="utf-8")
    assert main(argv + ["--request", str(request)]) == 0
    checked = json.loads(capsys.readouterr().out)
    assert checked["request_sha256"] == inspected["request_sha256"]
    assert checked["API_requests"] == checked["database_writes"] == 0
    assert len(checked["subject_dispatch_receipts"]) == 2
    changed = json.loads(json.dumps(original))
    changed["publication"]["members"][0]["physical"]["budget_currency"] = "EUR"
    request.write_text(json.dumps(changed), encoding="utf-8")
    assert main(argv + ["--request", str(request)]) == 2
    assert hashlib.sha256(owned_store.path.read_bytes()).hexdigest() == before


def test_old_native_task_uses_its_recorded_c06_file_and_durable_dispatch(tmp_path, capsys):
    from src.utils.quick_scan_saved_research_publication import publish_saved_research
    from src.utils.quick_scan_work_decision_apply_cli import main
    from src.utils.quick_scan_work_store import QuickScanWorkStore

    root = Path(os.environ["IQS_SAVED_PUBLICATION_ROOT"])
    original = root / "temp/s2c763fd6"
    other = root / "temp/sc5c92829"
    task_path = original / "task-bundle.json"
    bundle = task_path.read_bytes()
    raw = json.loads(bundle)["raw"]
    assert "owner_binding" not in raw
    assert Path(raw["native_inputs"]["authority.json"]["path"]).is_absolute()
    catl = root.parent / "actual-native-catl-profile-01/run-config.json"
    foreign_authority = Path(json.loads(catl.read_bytes())["bundle"]) / "authority.json"
    intent = json.loads((original / "intent.json").read_bytes())
    db = tmp_path / "original.sqlite"
    shutil.copyfile(original / "native.sqlite", db)
    store = QuickScanWorkStore(db)
    for task, authority in (
        ((other / "task-bundle.json").read_bytes(), other / "authority.json"),
        (bundle, foreign_authority),
    ):
        with pytest.raises(ValueError):
            publish_saved_research(
                store,
                task,
                sdk_id=intent["sdk_id"],
                idempotency_key=intent["idempotency_key"],
                c06_authority=authority,
            )
    argv = [
        "--ledger",
        str(db),
        "--intent",
        str(original / "intent.json"),
        "--saved-research-task",
        str(task_path),
    ]
    assert main(argv) == 0
    first = json.loads(capsys.readouterr().out)["decision"]
    assert main(argv) == 0
    assert json.loads(capsys.readouterr().out)["decision"] == first
    assert len(first["package_ids"]) == len(first["work_item_ids"]) == 2
    for wid in first["work_item_ids"]:
        saved = store.get_answer_checkpoint(wid, allow_research=True)
        work = saved["payload"]["work"]
        dispatch = store.get_subject_dispatch_receipt(saved["attempt_id"])["receipt"][
            "dispatch_request"
        ]
        assert dispatch["subject_ref"]["scope_id"] == work["scope_id"]
        assert dispatch["work_item_id"] == wid
        assert store.get_result_delivery(wid)["state"] == "ready"
