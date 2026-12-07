"""A paid visible archive is reconstructible through native SQLite alone."""

import json
import os
import sqlite3
import subprocess
import sys
from pathlib import Path

import pytest

from src.providers.llm_research_client import ResearchChatSession
from src.storage import research_output_repo
from src.utils.quick_scan_work_transport import QuickScanWorkPersistenceError
from tests.unit.test_llm_research_client import (
    TOOLS,
    budget,
    client,
)
from tests.unit.test_llm_research_client import deny_network as deny_network
from tests.unit.test_llm_research_client import (
    response,
)
from tests.unit.test_llm_research_client import transport as transport

ROOT = Path(__file__).resolve().parents[2]


@pytest.mark.parametrize("projection", ["normal", "recovery", "both"])
def test_detached_paid_archive_reads_original_without_loading_application(
    tmp_path, transport, monkeypatch, projection
):
    wire, sent = transport
    wire.payloads = [response(tools=True)]
    with budget(tmp_path) as (store, dispatch):
        session = ResearchChatSession(client(), system_prefix="stable", tools=TOOLS)
        if projection == "recovery":

            def fail_projection(*args, **kwargs):
                raise sqlite3.OperationalError("recorded archive projection fault")

            monkeypatch.setattr(research_output_repo, "persist_visible_output", fail_projection)
            with pytest.raises(QuickScanWorkPersistenceError) as error:
                session.step(user_context="original recorded output", dispatch_context=dispatch)
            receipt = error.value.attempt_receipt
        else:
            receipt = session.step(
                user_context="original recorded output", dispatch_context=dispatch
            )["receipt"]
    provider_attempt = receipt["attempt_id"]
    expected = store.get_research_visible_output(provider_attempt)
    attempt = expected["attempt_id"]
    if "work_attempt_id" in receipt:
        assert attempt == receipt["work_attempt_id"]
    if projection == "both":
        with store.transaction() as connection:
            research_output_repo.stage_visible_output(
                connection, attempt, expected["visible_output"], now=store.now()
            )
    with sqlite3.connect(store.path) as connection:
        assert connection.execute(
            "SELECT COUNT(*) FROM quick_scan_research_visible_output"
        ).fetchone()[0] == (projection != "recovery")
        assert connection.execute(
            "SELECT COUNT(*) FROM quick_scan_research_visible_output_recovery"
        ).fetchone()[0] == (projection != "normal")
    before = store.path.read_bytes()
    native = """
import json
import sys
from contextlib import closing
from pathlib import Path
from src.storage.research_output_repo import read_visible_output
from src.storage.sqlite_engine import open_owned_read_connection

with closing(open_owned_read_connection(Path(sys.argv[1]))) as connection:
    queries = []
    connection.set_trace_callback(queries.append)
    connection.execute("BEGIN")
    physical = read_visible_output(connection, sys.argv[2])
    assert physical is not None
    assert physical == read_visible_output(connection, sys.argv[3])
    row = connection.execute(
        'SELECT status,actual_cost_micros FROM quick_scan_budget_attempt WHERE budget_attempt_id=?',
        (sys.argv[2],),
    ).fetchone()
    print(json.dumps({
        "record": physical,
        "accounting": dict(row),
        "source_reads": sum(
            query.startswith("SELECT * FROM quick_scan_attempt_response WHERE")
            for query in queries
        ),
    }))
assert not any(
    name.startswith(("src.providers.", "src.utils.quick_scan_")) for name in sys.modules
), sorted(sys.modules)
"""
    completed = subprocess.run(
        [sys.executable, "-B", "-c", native, str(store.path), attempt, provider_attempt],
        cwd=tmp_path,
        env={**os.environ, "PYTHONPATH": str(ROOT)},
        stdin=subprocess.DEVNULL,
        capture_output=True,
        text=True,
        timeout=30,
        creationflags=getattr(subprocess, "CREATE_NO_WINDOW", 0),
    )
    assert completed.returncode == 0, completed.stderr
    actual = json.loads(completed.stdout)
    assert actual["record"] == expected
    assert actual["accounting"] == {"status": "settled", "actual_cost_micros": 1000}
    assert actual["source_reads"] == 2  # One read per reference even with two projections.
    assert len(sent) == 1
    assert store.path.read_bytes() == before
