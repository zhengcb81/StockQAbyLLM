"""Offline public preflight checks for the configured request and cost ledger."""

import json

import pytest

from src.utils.quick_scan_work_store import QuickScanWorkStore
from tests.integration.test_quick_scan_cli import (
    _invoke,
    _ordered_policy,
    _ordered_provider_configs,
    _response,
)


@pytest.mark.parametrize("legacy", ["absent", "missing", "zero"])
def test_public_run_uses_configured_route_without_legacy_spend_snapshot(
    tmp_path, monkeypatch, legacy
):
    path = tmp_path / "obsolete.json"
    if legacy == "zero":
        path.write_text('{"hard_cap": 0, "currency": "USD"}', encoding="utf8")
    original = path.read_bytes() if path.exists() else None

    code, output, session = _invoke(
        monkeypatch,
        tmp_path,
        spend_authorization=None if legacy == "absent" else path,
    )

    assert code == 0 and session.post.call_count == 1
    assert json.loads(output.read_bytes())["answers"]["IQS_05"]["score"] == 8
    assert (path.read_bytes() if path.exists() else None) == original


def test_legacy_spend_snapshot_cannot_raise_the_original_request_budget(tmp_path, monkeypatch):
    legacy = tmp_path / "legacy.json"
    legacy.write_text('{"hard_cap": 10000, "currency": "USD"}', encoding="utf8")
    original = legacy.read_bytes()
    policy = _ordered_policy()
    policy["budget"]["max_requests"] = 1
    options = dict(
        provider_configs=_ordered_provider_configs(),
        provider_name="primary",
        model_policy=policy,
        spend_authorization=legacy,
    )
    code, _, first = _invoke(monkeypatch, tmp_path, responses=[_response()], **options)
    assert code == 0 and first.post.call_count == 1
    store = QuickScanWorkStore(tmp_path / "quick_scan_work.sqlite")
    before = store.get_quick_scan_budget_status(policy["policy_id"])
    assert before["requests"] == 1 and before["spent_micros"] == 10_000
    code, output, second = _invoke(monkeypatch, tmp_path, responses=[], **options)
    assert code == 0 and second.post.call_count == 0
    receipt = json.loads(output.read_bytes())["execution_receipts"]["IQS_05"]
    assert receipt["attempts"] == [] and receipt["failure_type"] == "budget_deferred"
    assert receipt["dispatch_outcome"]["wait_reason"] == "budget_request_limit"
    after = store.get_quick_scan_budget_status(policy["policy_id"])
    assert (after["requests"], after["spent_micros"], after["reserved_micros"]) == (1, 10_000, 0)
    assert legacy.read_bytes() == original
