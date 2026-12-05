"""SQA-G09 regressions: O(1) SQLite init, corrupt-row isolation, and read-only ledger doctor."""

from __future__ import annotations

import json
import sqlite3
from contextlib import closing
from pathlib import Path

import pytest

from src.utils.quick_scan_ledger_doctor import diagnose_work_ledger
from src.utils.quick_scan_ledger_doctor import main as doctor_main
from src.utils.quick_scan_work_store import QuickScanWorkStore
from tests.unit.test_quick_scan_work_store import (
    _answer_for,
    _created,
    _store,
    _successful_search_attempt,
)


def _tamper_row(db_path: Path, table: str, sql: str, params: tuple = ()) -> None:
    with closing(sqlite3.connect(db_path)) as con:
        triggers = con.execute(
            "SELECT name,sql FROM sqlite_master WHERE type='trigger' AND tbl_name=?",
            (table,),
        ).fetchall()
        for name, _ in triggers:
            con.execute('DROP TRIGGER "' + name.replace('"', '""') + '"')
        con.execute(sql, params)
        for _, ddl in triggers:
            con.execute(ddl)
        con.commit()


def test_corrupt_company_a_row_does_not_block_opening_and_scanning_company_b(tmp_path):
    """SQA-G09: Corrupt row in company A must not block opening DB or scanning company B."""
    clock = [1_800_000_000.0]
    store = _store(tmp_path, clock)

    # Company A completes and checkpoints, then gets a corrupt checkpoint payload.
    item_a = _created(
        store, entity_id="ENT_COMPANY_A", scope_id="ENT_COMPANY_A", question_id="IQS_01"
    )
    lease_a, attempt_a, receipt_a = _successful_search_attempt(store, item_a["work_item_id"])
    store.save_answer_checkpoint(
        item_a["work_item_id"],
        lease_a,
        attempt_a["attempt_id"],
        answer=_answer_for(item_a),
        execution_receipt=receipt_a,
    )
    _tamper_row(
        store.path,
        "answer_checkpoint",
        "UPDATE answer_checkpoint SET payload_json='{}' WHERE work_item_id=?",
        (item_a["work_item_id"],),
    )
    # Also inject a corrupt unrelated observation context row.
    with closing(sqlite3.connect(store.path)) as con:
        con.execute(
            "INSERT INTO quick_scan_observation_context VALUES (?,?,?)",
            ("f" * 64, "{not-json", 1.0),
        )
        con.commit()

    # Opening the DB for Company B succeeds in O(1) without scanning Company A's rows.
    reopened = _store(tmp_path, clock)
    item_b = _created(
        reopened, entity_id="ENT_COMPANY_B", scope_id="ENT_COMPANY_B", question_id="IQS_01"
    )
    lease_b, attempt_b, receipt_b = _successful_search_attempt(reopened, item_b["work_item_id"])
    reopened.save_answer_checkpoint(
        item_b["work_item_id"],
        lease_b,
        attempt_b["attempt_id"],
        answer=_answer_for(item_b),
        execution_receipt=receipt_b,
    )
    checkpoint_b = reopened.get_answer_checkpoint(item_b["work_item_id"])
    assert checkpoint_b is not None
    assert checkpoint_b["work_item_id"] == item_b["work_item_id"]

    # Reading corrupt Company A directly still fails closed (row-level integrity preserved).
    with pytest.raises(ValueError, match="hash mismatch"):
        reopened.get_answer_checkpoint(item_a["work_item_id"])

    # Standalone read-only doctor reports BOTH isolated issues without modifying a single byte.
    before = store.path.read_bytes()
    report = diagnose_work_ledger(store.path)
    assert store.path.read_bytes() == before
    assert report["ok"] is False
    tables_flagged = {issue["table"] for issue in report["issues"]}
    assert "answer_checkpoint" in tables_flagged
    assert "quick_scan_observation_context" in tables_flagged
    assert any(
        issue["table"] == "answer_checkpoint" and issue["row_key"] == item_a["work_item_id"]
        for issue in report["issues"]
    )


def test_ledger_doctor_cli_healthy_and_unhealthy_without_writes(tmp_path, capsys):
    clock = [1_800_000_000.0]
    store = _store(tmp_path, clock)
    item = _created(store, entity_id="ENT_HEALTHY", scope_id="ENT_HEALTHY", question_id="IQS_01")
    lease, attempt, receipt = _successful_search_attempt(store, item["work_item_id"])
    store.save_answer_checkpoint(
        item["work_item_id"],
        lease,
        attempt["attempt_id"],
        answer=_answer_for(item),
        execution_receipt=receipt,
    )
    before = store.path.read_bytes()
    rc = doctor_main(["--ledger", str(store.path)])
    assert rc == 0
    payload = json.loads(capsys.readouterr().out)
    assert payload["ok"] is True
    assert payload["issues"] == []
    assert store.path.read_bytes() == before

    # Injecting a corrupt row in an already-upgraded ledger does not block O(1) reopen for
    # Company B, while the read-only doctor CLI flags it cleanly.
    with closing(sqlite3.connect(store.path)) as con:
        con.execute(
            "INSERT INTO quick_scan_observation_context VALUES (?,?,?)",
            ("a" * 64, "{corrupt", 1.0),
        )
        con.commit()

    reopened = QuickScanWorkStore(store.path, clock=lambda: clock[0])
    assert reopened.get_answer_checkpoint(item["work_item_id"]) is not None
    rc_bad = doctor_main(["--ledger", str(store.path)])
    assert rc_bad == 1
    bad_payload = json.loads(capsys.readouterr().out)
    assert bad_payload["ok"] is False
    assert any(i["table"] == "quick_scan_observation_context" for i in bad_payload["issues"])

    # Historical schema migrations (user_version < current) still run the full audit and roll back
    # corruption so historical ledgers never migrate silently across damaged rows.
    from tests.c06_legacy_fixture import remove_c06_additions

    with closing(sqlite3.connect(store.path)) as con:
        remove_c06_additions(con, after_version=27)
        con.execute("PRAGMA user_version=27")
        con.commit()

    with pytest.raises(ValueError, match="not valid JSON"):
        QuickScanWorkStore(store.path, clock=lambda: clock[0])
    with closing(sqlite3.connect(store.path)) as con:
        assert con.execute("PRAGMA user_version").fetchone()[0] == 27
