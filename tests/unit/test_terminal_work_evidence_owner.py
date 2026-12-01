"""Read-only terminal evidence never bootstraps a vanished native ledger."""

import sqlite3

import pytest

from src.utils.quick_scan_work_store import QuickScanWorkStore


@pytest.mark.parametrize("operation", ["physical_pack", "skipped_question"])
def test_terminal_observation_keeps_a_missing_original_missing(tmp_path, operation):
    path = tmp_path / "work.sqlite"
    store = QuickScanWorkStore(path)
    original = tmp_path / "original.sqlite"
    path.rename(original)
    before = original.read_bytes()

    with pytest.raises(sqlite3.OperationalError):
        if operation == "physical_pack":
            store.assert_question_pack_terminal_persistence(
                [{"claimed": True, "work_item_id": "work-1"}],
                {},
                entity_id="entity-1",
                expected_bindings={"q-1": ("entity", "entity-1", 0)},
            )
        else:
            store.inspect_question_skip_terminal(
                "work-1",
                question_id="q-1",
                entity_id="entity-1",
                scope="entity",
                scope_id="entity-1",
                generation=0,
                identity={},
                question_fingerprint="a" * 64,
                subject_binding={},
            )

    assert not path.exists()
    assert original.read_bytes() == before
