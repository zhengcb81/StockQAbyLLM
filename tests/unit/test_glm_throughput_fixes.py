"""Regression tests for GLM throughput fixes: >5000-char preflight, zombie recovery, ConsoleReporter OSError."""

from __future__ import annotations

import builtins
from pathlib import Path

import pytest

from src.core.models import QUICK_SCAN_ANSWER_DESCRIPTION_MAX_CHARS
from src.runners.llm_runner import _preflight_checkpoint
from src.utils.console_reporter import ConsoleReporter
from src.utils.quick_scan_work_store import QuickScanWorkStore


def _valid_receipt() -> dict:
    return {
        "provider": "glm",
        "actual_model": "glm-5.4",
        "requested_model": "glm-5.4",
        "response_id": "resp-123",
        "attempt_id": "att-123",
        "search_status": "unverified",
        "response_status": "completed",
        "http_status_code": 200,
        "completed_at": "2026-12-31T08:44:01Z",
        "source_urls": [],
    }


def _valid_search_projection() -> dict:
    return {
        "search_status": "executed",
        "search_receipt_id": "ext-search-1",
        "source_urls": ["https://example.com/filing"],
    }


def test_preflight_checkpoint_accepts_long_description_above_5000():
    long_desc = "深度分析" * 2000  # 8,000 chars (> old 5,000 cap, well within 1MB)
    payload = {
        "entity_id": "ENT_528eb488-0aed-4811-b96c-b879a99ddd96",
        "question_id": "DUPONT_01",
        "status": "scored",
        "score": 6,
        "description": long_desc,
    }
    _preflight_checkpoint(
        payload,
        _valid_receipt(),
        search_projection=_valid_search_projection(),
    )


def test_preflight_checkpoint_still_rejects_above_1mb():
    too_long = "x" * (QUICK_SCAN_ANSWER_DESCRIPTION_MAX_CHARS + 1)
    payload = {
        "entity_id": "ENT_528eb488-0aed-4811-b96c-b879a99ddd96",
        "question_id": "DUPONT_01",
        "status": "scored",
        "score": 6,
        "description": too_long,
    }
    with pytest.raises(ValueError, match="answer description"):
        _preflight_checkpoint(
            payload,
            _valid_receipt(),
            search_projection=_valid_search_projection(),
        )


def test_console_reporter_ignores_oserror_on_closed_stdout(monkeypatch):
    def _boom(*args, **kwargs):
        raise OSError(22, "Invalid argument")

    monkeypatch.setattr(builtins, "print", _boom)
    reporter = ConsoleReporter()
    reporter.start_batch(5, "starting")
    reporter.update_progress(1, 5, "Q1")
    reporter.log_message("msg", "info")
    reporter.finish_batch("done")


def test_reconcile_recovers_orphaned_response_available_attempt_on_pending_work(tmp_path: Path):
    now = [1_800_000_000.0]
    store = QuickScanWorkStore(tmp_path / "work.sqlite", clock=lambda: now[0])
    item = store.create_or_attach(
        entity_id="ENT_528eb488-0aed-4811-b96c-b879a99ddd96",
        question_id="IQS_21",
        generation=1,
        scope="entity",
        scope_id="ENT_528eb488-0aed-4811-b96c-b879a99ddd96",
        identity_revision=1,
        source_binding_version=1,
        identity_state="verified",
        source_binding_ref="BIND_" + "0" * 32,
        source_binding_refs=["BIND_" + "0" * 32],
        identity_snapshot_sha256="a" * 64,
        question_fingerprint="b" * 64,
        routing_fingerprint="c" * 64,
        run_id="run-1",
        scan_id="scan-1",
    )
    policy = {
        "configured": True,
        "policy_id": "glm-fixture",
        "policy_version": "glm-fixture@v1",
        "budget": {
            "currency": "USD",
            "max_cost": 10,
            "max_requests": 20,
            "max_cost_per_attempt": 1,
        },
        "cost_policy": {
            "pricing_basis": "verified_rate_card",
            "pricing_ref": "fixture-price-v1",
            "reserve_before_dispatch": True,
            "unknown_actual_cost_action": "retain_reservation_and_pause",
        },
        "dispatch": {"max_in_flight_total": 4},
        "quota_groups": [{"id": "glm-coding", "max_in_flight": 4}],
        "routes": [
            {
                "id": "glm-54-secondary",
                "provider_config_ref": "glm",
                "model": "glm-5.4",
                "quota_group": "glm-coding",
                "max_in_flight": 4,
                "eligible": True,
                "unavailable_reason": None,
            }
        ],
    }
    budget_route = {
        "route_id": "glm-54-secondary",
        "provider": "glm",
        "model_requested": "glm-5.4",
        "quota_group": "glm-coding",
    }
    from src.utils.quick_scan_work_transport import configure_budget_binding

    configure_budget_binding(store, policy)
    lease = store.claim(item["work_item_id"], lease_seconds=60.0)
    assert lease is not None
    prepared = store.prepare_attempt(
        item["work_item_id"],
        lease,
        route_id="glm-54-secondary",
        provider="glm",
        model_requested="glm-5.4",
        request_cache_key="REQ_" + "d" * 64,
        prompt_sha256="e" * 64,
    )
    store.mark_send_intent(
        item["work_item_id"],
        lease,
        prepared["attempt_id"],
        budget_policy=policy,
        budget_route=budget_route,
    )
    store.record_attempt_outcome(
        item["work_item_id"],
        lease,
        prepared["attempt_id"],
        outcome="response_available",
        http_status_code=200,
        receipt_sha256="f" * 64,
        actual_cost=0,
        cost_source_ref="rate:glm-coding-zero",
    )
    # Simulate checkpoint preflight failure followed by lease expiry & reconcile.
    now[0] += 120.0
    store.reconcile_stale_in_flight_attempts()

    attempts = store.list_attempts(item["work_item_id"])
    assert len(attempts) == 1
    assert attempts[0]["phase"] == "confirmed_failure"
    assert attempts[0]["failure_category"] == "checkpoint_rejected_or_lost"

    # Re-claiming and preparing a fresh attempt must now succeed cleanly (no BudgetAdmissionError / WorkConflictError).
    lease2 = store.claim(item["work_item_id"], lease_seconds=60.0)
    assert lease2 is not None
    prepared2 = store.prepare_attempt(
        item["work_item_id"],
        lease2,
        route_id="glm-54-secondary",
        provider="glm",
        model_requested="glm-5.4",
        request_cache_key="REQ_" + "1" * 64,
        prompt_sha256="2" * 64,
    )
    assert prepared2["ordinal"] == 2


def test_subject_dispatch_session_survives_deepcopy():
    import copy

    from src.utils.quick_scan_subject_owner import SubjectDispatchSession

    session = SubjectDispatchSession({"stockwiki_code_root": "C:/tmp"})
    copied = copy.deepcopy(session)
    assert copied is session


def test_external_search_waits_briefly_when_capacity_temporarily_full():
    from src.utils.quick_scan_external_context import (
        _begin_external_search_with_capacity_wait,
    )
    from src.utils.quick_scan_work_store import BudgetAdmissionError

    calls = {"n": 0}

    class _FakeStore:
        def begin_external_search(self, work_item_id, lease, **request):
            calls["n"] += 1
            if calls["n"] < 3:
                raise BudgetAdmissionError.for_rule("dispatch_route_capacity_full")
            return {"operation_id": "SEARCH_OK", "send_required": False}

    result = _begin_external_search_with_capacity_wait(
        _FakeStore(),  # type: ignore[arg-type]
        "WORK_1",
        None,  # type: ignore[arg-type]
        {},
        max_wait_seconds=2.0,
        poll_seconds=0.01,
    )
    assert result["operation_id"] == "SEARCH_OK"
    assert calls["n"] == 3


def test_delivered_work_from_prior_cutoff_or_model_does_not_block_new_generation():
    from src.utils.quick_scan_owner_refresh import OwnerRefreshRejected, OwnerRefreshSession

    class _StubStore:
        def __init__(self, binding_doc):
            self._binding = binding_doc

        def get_owner_refresh_binding(self, work_item_id):
            return {"binding": self._binding}

    base_plan = {
        "subject_key": "ASJ_1@1",
        "perimeter_sha256": "a" * 64,
        "decision_id": "route_" + "b" * 64,
        "anchor_version": 2,
        "manifest_raw_sha256": "c" * 64,
        "provider": "glm",
        "model": "glm-5.4",
        "information_cutoff": "2026-12-31",
        "identity_revision": 2,
        "fields": [
            {
                "field_id": "IQS_01",
                "decision": "dispatch_new_work",
                "freshness_status": "absent",
                "generation": 2,
                "request_identity_key": "RID_" + "d" * 64,
            }
        ],
    }
    scopes = {"IQS_01": {"scope": "entity", "scope_id": "ENT_1"}}
    projection = {"IQS_01": {"work_item_id": "WORK_OLD", "status": "delivered", "generation": 1}}

    # Prior cutoff + retired model -> allowed to dispatch new generation!
    old_binding = {
        "subject_key": "ASJ_1@1",
        "perimeter_sha256": "a" * 64,
        "identity_revision": 2,
        "manifest_raw_sha256": "c" * 64,
        "information_cutoff": "2026-12-17",
        "provider": "minimax",
        "model": "MiniMax-M3.1-Flash",
    }
    session_upgrade = OwnerRefreshSession(
        None,  # type: ignore[arg-type]
        {},
        base_plan,
        scopes,
        projection,
        {"entity_id": "ENT_1", "identity_revision": 2},
        _StubStore(old_binding),  # type: ignore[arg-type]
    )
    bound = session_upgrade.binding("IQS_01")
    assert bound is not None
    assert bound["target_generation"] == 2
    assert bound["model"] == "glm-5.4"

    # Exact same cutoff + model + manifest -> STILL raises owner_refresh_ack_observation_missing!
    same_binding = {
        **old_binding,
        "information_cutoff": "2026-12-31",
        "provider": "glm",
        "model": "glm-5.4",
    }
    session_missing = OwnerRefreshSession(
        None,  # type: ignore[arg-type]
        {},
        base_plan,
        scopes,
        projection,
        {"entity_id": "ENT_1", "identity_revision": 2},
        _StubStore(same_binding),  # type: ignore[arg-type]
    )
    with pytest.raises(OwnerRefreshRejected, match="owner_refresh_ack_observation_missing"):
        session_missing.binding("IQS_01")
