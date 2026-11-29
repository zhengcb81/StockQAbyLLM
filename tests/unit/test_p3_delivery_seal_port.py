import pytest

from src.utils.quick_scan_delivery_seal import seal_result_delivery


class RecoveredCheckpoint:
    """A caller can recover an existing publication without a writer connection."""

    def get_answer_checkpoint(self, work_item_id, *, allow_research):
        assert work_item_id == "WORK_original" and allow_research
        return {
            "checkpoint_schema_version": 3,
            "payload": {"publication": {"request": {}, "grant": {}}},
        }

    def now(self):
        return 1_800_000_000.0


def test_sealing_recovered_checkpoint_checks_authority_without_sql_connection():
    with pytest.raises(TypeError, match="owner_work_trusted_authority_required"):
        seal_result_delivery(
            RecoveredCheckpoint(),
            "WORK_original",
            authority=None,
            publisher_authority=object(),
        )
