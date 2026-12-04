"""Native selection request shapes stay separate from owner authorization."""

import json

import pytest

from src.utils.quick_scan_native_execution import _selection_values


@pytest.mark.parametrize(
    ("selection", "registration", "reason"),
    [
        ({"question_ids": ["Q1", "Q1"]}, True, "native_work_selection_question_ids_invalid"),
        (
            {"question_ids": ["Q1", "Q2"], "work_item_ids": ["A"]},
            False,
            "native_work_selection_not_bijective",
        ),
        ({"question_ids": ["Q1"], "work_item_ids": ["A"]}, True, "native_work_selection_invalid"),
        (
            {"question_ids": ["Q1"], "cache_clock": "implied"},
            True,
            "native_work_selection_cache_clock_invalid",
        ),
    ],
)
def test_native_selection_rejects_invalid_coordinates(tmp_path, selection, registration, reason):
    path = tmp_path / "selection.json"
    path.write_text(json.dumps(selection), encoding="utf8")
    with pytest.raises(ValueError, match=reason):
        _selection_values(path, registration=registration)
