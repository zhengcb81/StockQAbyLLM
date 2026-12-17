"""Native selection request shapes stay separate from owner authorization."""

import json

import pytest

from src.config.llm_config import LLMConfig
from src.utils.quick_scan_native_execution import _new_route, _selection_values
from src.utils.quick_scan_refresh_admission import AdmissionRejected


def test_new_route_resolves_external_context_chat_completions_and_skips_unsupported(tmp_path):
    cfg_path = tmp_path / "llm_apis.json"
    cfg_path.write_text(
        json.dumps(
            {
                "default_provider": "minimax",
                "providers": {
                    "minimax": {
                        "enabled": True,
                        "base_url": "https://api.minimaxi.com/v1/chat/completions",
                        "model": "MiniMax-M3.1-Flash",
                    },
                    "glm": {
                        "enabled": True,
                        "base_url": "https://api.z.ai/api/coding/paas/v4/chat/completions",
                        "model": "glm-5.3-flash",
                    },
                    "mimo": {
                        "enabled": True,
                        "base_url": "https://api.xiaomimimo.com/v1/chat/completions",
                        "model": "mimo-v2.6-flash",
                    },
                    "bad": {
                        "enabled": True,
                        "base_url": "https://example.invalid/v1/chat/completions",
                        "model": "bad-model",
                    },
                },
            }
        ),
        encoding="utf-8",
    )
    budget = {
        "routes": [
            {
                "id": "minimax-flash-primary",
                "provider_config_ref": "minimax",
                "model": "MiniMax-M3.1-Flash",
                "quota_group": "minimax-payg",
                "eligible": True,
            },
            {
                "id": "glm-flash-secondary",
                "provider_config_ref": "glm",
                "model": "glm-5.3-flash",
                "quota_group": "glm-coding",
                "eligible": True,
            },
            {
                "id": "mimo-flash-tertiary",
                "provider_config_ref": "mimo",
                "model": "mimo-v2.6-flash",
                "quota_group": "mimo-payg",
                "eligible": True,
            },
            {
                "id": "bad-route",
                "provider_config_ref": "bad",
                "model": "bad-model",
                "quota_group": "bad-group",
                "eligible": True,
            },
        ]
    }
    routes = _new_route(budget, LLMConfig(str(cfg_path)), None)
    assert [(r["route_id"], r["provider"], r["model"]) for r in routes] == [
        ("minimax-flash-primary", "minimax", "MiniMax-M3.1-Flash"),
        ("glm-flash-secondary", "glm", "glm-5.3-flash"),
        ("mimo-flash-tertiary", "mimo", "mimo-v2.6-flash"),
    ]
    only_bad = {"routes": [budget["routes"][-1]]}
    with pytest.raises(AdmissionRejected, match="native_execution_route_unavailable"):
        _new_route(only_bad, LLMConfig(str(cfg_path)), None)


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
