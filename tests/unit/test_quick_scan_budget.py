import asyncio
import hashlib
import json
import sqlite3
from concurrent.futures import ThreadPoolExecutor
from contextlib import closing
from decimal import Decimal
from unittest.mock import AsyncMock, Mock

import pytest

from src.interfaces.dispatch_context import DispatchContext, RouteBinding
from src.providers.llm_client import AsyncLLMClient, LLMClient
from src.utils.quick_scan_work_store import (
    SCHEMA_VERSION,
    BudgetAdmissionError,
    QuickScanWorkStore,
    WorkConflictError,
)
from src.utils.quick_scan_work_transport import (
    QuickScanBudgetDeferredError,
    configure_budget_binding,
)


def _policy(
    *,
    policy_version="q09-fixture@v1",
    max_cost=10,
    max_requests=20,
    max_cost_per_attempt=6,
    max_in_flight_total=4,
    model="fixture-a",
):
    return {
        "configured": True,
        "policy_id": "q09-fixture",
        "policy_version": policy_version,
        "budget": {
            "currency": "USD",
            "max_cost": max_cost,
            "max_requests": max_requests,
            "max_cost_per_attempt": max_cost_per_attempt,
        },
        "cost_policy": {
            "pricing_basis": "verified_rate_card",
            "pricing_ref": "fixture-price-v1",
            "reserve_before_dispatch": True,
            "unknown_actual_cost_action": "retain_reservation_and_pause",
        },
        "dispatch": {"max_in_flight_total": max_in_flight_total},
        "quota_groups": [
            {"id": "A", "max_in_flight": 2},
            {"id": "B", "max_in_flight": 2},
        ],
        "routes": [
            {
                "id": "route-a1",
                "provider_config_ref": "provider-a1",
                "model": model,
                "quota_group": "A",
                "max_in_flight": 1,
                "eligible": True,
                "unavailable_reason": None,
            },
            {
                "id": "route-a2",
                "provider_config_ref": "provider-a2",
                "model": "fixture-a2",
                "quota_group": "A",
                "max_in_flight": 1,
                "eligible": True,
                "unavailable_reason": None,
            },
            {
                "id": "route-a3",
                "provider_config_ref": "provider-a3",
                "model": "fixture-a3",
                "quota_group": "A",
                "max_in_flight": 1,
                "eligible": True,
                "unavailable_reason": None,
            },
            {
                "id": "route-b1",
                "provider_config_ref": "provider-b1",
                "model": "fixture-b1",
                "quota_group": "B",
                "max_in_flight": 1,
                "eligible": True,
                "unavailable_reason": None,
            },
            {
                "id": "route-b2",
                "provider_config_ref": "provider-b2",
                "model": "fixture-b2",
                "quota_group": "B",
                "max_in_flight": 1,
                "eligible": True,
                "unavailable_reason": None,
            },
        ],
    }


def _reserve(store, policy, attempt_id, route_id="route-a1"):
    route = next(route for route in policy["routes"] if route["id"] == route_id)
    return store.reserve_budget_attempt(
        policy,
        budget_attempt_id=attempt_id,
        route_id=route_id,
        provider=route["provider_config_ref"],
        model_requested=route["model"],
        quota_group=route["quota_group"],
    )


def _new_work(store, suffix):
    item = store.create_or_attach(
        entity_id=f"ENT_Q09_{suffix}",
        question_id="CORE_01",
        generation=1,
        scope="entity",
        scope_id=f"ENT_Q09_{suffix}",
        identity_revision=1,
        source_binding_version=1,
        identity_state="verified",
        source_binding_ref=f"BND_Q09_{suffix}",
        source_binding_refs=[f"BND_Q09_{suffix}"],
        identity_snapshot_sha256=hashlib.sha256(b"identity").hexdigest(),
        question_fingerprint=hashlib.sha256(b"question").hexdigest(),
        routing_fingerprint=hashlib.sha256(b"routing").hexdigest(),
        run_id=f"RUN_Q09_{suffix}",
        scan_id=f"SCAN_Q09_{suffix}",
    )
    lease = store.claim(item["work_item_id"], lease_seconds=30)
    assert lease is not None
    attempt = store.prepare_attempt(
        item["work_item_id"],
        lease,
        route_id="route-a1",
        provider="provider-a1",
        model_requested="fixture-a",
        request_cache_key="REQ_" + hashlib.sha256(suffix.encode()).hexdigest(),
        prompt_sha256=hashlib.sha256((suffix + "-prompt").encode()).hexdigest(),
    )
    return item["work_item_id"], lease, attempt


def test_two_connections_atomically_admit_only_one_over_budget_reservation(tmp_path):
    path = tmp_path / "budget.sqlite"
    store_a = QuickScanWorkStore(path)
    store_b = QuickScanWorkStore(path)
    policy = _policy(max_cost=10, max_cost_per_attempt=6)

    def reserve(store, attempt_id):
        try:
            _reserve(store, policy, attempt_id)
            return "admitted"
        except BudgetAdmissionError as error:
            return error.reason

    with ThreadPoolExecutor(max_workers=2) as pool:
        results = list(
            pool.map(
                lambda pair: reserve(*pair),
                [(store_a, "DISPATCH_race_a"), (store_b, "DISPATCH_race_b")],
            )
        )

    assert results.count("admitted") == 1
    assert results.count("budget_cost_limit") == 1
    status = store_a.get_quick_scan_budget_status(policy["policy_id"])
    assert status["reserved_micros"] == 6_000_000
    assert status["spent_micros"] + status["reserved_micros"] <= 10_000_000


def test_over_budget_exact_settlement_blocks_fallback_under_same_policy(tmp_path):
    store = QuickScanWorkStore(tmp_path / "budget.sqlite")
    policy = _policy(max_cost=10, max_cost_per_attempt=3)
    _reserve(store, policy, "DISPATCH_primary")
    store.reconcile_budget_attempt(
        "DISPATCH_primary",
        resolved_outcome="confirmed_failure",
        actual_cost=8,
        cost_source_ref="provider-invoice-fixture",
    )

    with pytest.raises(BudgetAdmissionError, match="budget_cost_limit"):
        _reserve(store, policy, "DISPATCH_backup", route_id="route-a2")

    status = store.get_quick_scan_budget_status(policy["policy_id"])
    assert status["spent_micros"] == 8_000_000
    assert status["reserved_micros"] == 0
    assert status["requests"] == 1


def test_unknown_timeout_retains_cost_and_slot_until_reconciliation(tmp_path):
    store = QuickScanWorkStore(tmp_path / "budget.sqlite")
    policy = _policy(max_cost=10, max_cost_per_attempt=2)
    _reserve(store, policy, "DISPATCH_timeout")
    store.record_budget_outcome("DISPATCH_timeout", outcome="unknown", http_status_code=None)

    status = store.get_quick_scan_budget_status(policy["policy_id"])
    assert status["reserved_micros"] == 2_000_000
    assert status["in_flight"] == 1
    assert status["requests"] == 1
    with pytest.raises(BudgetAdmissionError, match="dispatch_route_capacity_full"):
        _reserve(store, policy, "DISPATCH_no_blind_retry")

    store.reconcile_budget_attempt(
        "DISPATCH_timeout",
        resolved_outcome="completed",
        actual_cost=0.75,
        cost_source_ref="provider-usage-fixture",
    )
    status = store.get_quick_scan_budget_status(policy["policy_id"])
    assert status["spent_micros"] == 750_000
    assert status["reserved_micros"] == 0
    assert status["in_flight"] == 0
    _reserve(store, policy, "DISPATCH_after_reconciliation")


def test_success_with_unknown_actual_cost_retains_money_and_frees_the_route(
    tmp_path,
):
    store = QuickScanWorkStore(tmp_path / "budget.sqlite")
    policy = _policy(max_cost=10, max_cost_per_attempt=2)
    _reserve(store, policy, "DISPATCH_unpriced")
    store.record_budget_outcome(
        "DISPATCH_unpriced", outcome="response_available", http_status_code=200
    )

    status = store.get_quick_scan_budget_status(policy["policy_id"])
    assert status["reserved_micros"] == 2_000_000
    assert status["in_flight"] == 0
    assert status["unreconciled_attempts"] == 1
    second = _reserve(store, policy, "DISPATCH_independent")
    assert second["reserved_cost_micros"] == 2_000_000

    store.reconcile_budget_attempt(
        "DISPATCH_unpriced",
        resolved_outcome="completed",
        actual_cost=0,
        cost_source_ref="verified-zero-charge-fixture",
    )
    _reserve(store, policy, "DISPATCH_resumed", "route-b1")


@pytest.mark.parametrize(
    "first_outcome,replay_outcome,expected_first_count",
    [
        ("confirmed_not_sent", "completed", 0),
        ("completed", "confirmed_not_sent", 1),
    ],
)
def test_reconciliation_replay_rejects_changed_request_count_semantics(
    tmp_path, first_outcome, replay_outcome, expected_first_count
):
    store = QuickScanWorkStore(tmp_path / "budget.sqlite")
    policy = _policy(max_cost=10, max_cost_per_attempt=2)
    _reserve(store, policy, "DISPATCH_reconcile_replay")
    first = store.reconcile_budget_attempt(
        "DISPATCH_reconcile_replay",
        resolved_outcome=first_outcome,
        actual_cost=0,
        cost_source_ref="fixture-reconciliation",
    )

    assert first["request_counted"] == expected_first_count
    with pytest.raises(WorkConflictError, match="reconciled differently"):
        store.reconcile_budget_attempt(
            "DISPATCH_reconcile_replay",
            resolved_outcome=replay_outcome,
            actual_cost=0,
            cost_source_ref="fixture-reconciliation",
        )
    assert (
        store.get_quick_scan_budget_status(policy["policy_id"])["requests"] == expected_first_count
    )


@pytest.mark.parametrize(
    "first_outcome,replay_outcome,expected_first_count",
    [
        ("completed", "confirmed_failure", 1),
        ("confirmed_failure", "completed", 1),
    ],
)
def test_reconciliation_replay_rejects_changed_terminal_outcome(
    tmp_path, first_outcome, replay_outcome, expected_first_count
):
    store = QuickScanWorkStore(tmp_path / "budget.sqlite")
    policy = _policy(max_cost=10, max_cost_per_attempt=2)
    _reserve(store, policy, "DISPATCH_terminal_outcome")
    first = store.reconcile_budget_attempt(
        "DISPATCH_terminal_outcome",
        resolved_outcome=first_outcome,
        actual_cost=0,
        cost_source_ref="fixture-reconciliation",
    )

    assert first["request_counted"] == expected_first_count
    assert (
        store.reconcile_budget_attempt(
            "DISPATCH_terminal_outcome",
            resolved_outcome=first_outcome,
            actual_cost=0,
            cost_source_ref="fixture-reconciliation",
        )
        == first
    )
    with pytest.raises(WorkConflictError, match="reconciled differently"):
        store.reconcile_budget_attempt(
            "DISPATCH_terminal_outcome",
            resolved_outcome=replay_outcome,
            actual_cost=0,
            cost_source_ref="fixture-reconciliation",
        )
    assert store.get_quick_scan_budget_status(policy["policy_id"])["requests"] == 1


def test_exact_decimal_cost_ceiling_preserves_subcontext_precision(tmp_path):
    store = QuickScanWorkStore(tmp_path / "budget.sqlite")
    policy = _policy(max_cost=10, max_cost_per_attempt=2)
    _reserve(store, policy, "DISPATCH_exact_decimal")

    settled = store.record_budget_outcome(
        "DISPATCH_exact_decimal",
        outcome="response_available",
        http_status_code=200,
        actual_cost=Decimal("0.0000010000000000000000000000000000000001"),
        cost_source_ref="fixture-exact-decimal",
    )

    assert settled["actual_cost_micros"] == 2


def test_settled_transport_replay_rejects_changed_terminal_outcome(tmp_path):
    store = QuickScanWorkStore(tmp_path / "budget.sqlite")
    policy = _policy(max_cost=10, max_cost_per_attempt=2)
    _reserve(store, policy, "DISPATCH_transport_outcome")
    first = store.record_budget_outcome(
        "DISPATCH_transport_outcome",
        outcome="unknown",
        http_status_code=503,
        actual_cost=0,
        cost_source_ref="fixture-transport-outcome",
    )
    assert (
        store.record_budget_outcome(
            "DISPATCH_transport_outcome",
            outcome="unknown",
            http_status_code=503,
            actual_cost=0,
            cost_source_ref="fixture-transport-outcome",
        )
        == first
    )

    with pytest.raises(WorkConflictError, match="different outcome"):
        store.record_budget_outcome(
            "DISPATCH_transport_outcome",
            outcome="confirmed_failure",
            http_status_code=503,
            actual_cost=0,
            cost_source_ref="fixture-transport-outcome",
        )


def test_v3_migration_preserves_settlement_and_marks_legacy_outcome_unverifiable(
    tmp_path,
):
    path = tmp_path / "budget-v3-migration.sqlite"
    store = QuickScanWorkStore(path)
    policy = _policy(max_cost=10, max_cost_per_attempt=2)
    _reserve(store, policy, "DISPATCH_legacy_settled")
    store.reconcile_budget_attempt(
        "DISPATCH_legacy_settled",
        resolved_outcome="completed",
        actual_cost=0.5,
        cost_source_ref="fixture-legacy-reconciliation",
    )
    with closing(sqlite3.connect(path)) as connection, connection:
        before = connection.execute(
            "SELECT status,actual_cost_micros,request_counted FROM quick_scan_budget_attempt "
            "WHERE budget_attempt_id='DISPATCH_legacy_settled'"
        ).fetchone()
        from tests.unit.test_quick_scan_work_store import _q10_reconstruct_old_schema

        _q10_reconstruct_old_schema(connection, 3)
        connection.execute("DROP TABLE quick_scan_delivery_consumer_binding")
        connection.execute("DROP TRIGGER quick_scan_budget_terminal_no_update")
        connection.execute("DROP TRIGGER quick_scan_budget_terminal_no_delete")
        connection.execute("DROP TABLE quick_scan_budget_terminal")
        for trigger in (
            "quick_scan_delivery_package_immutable",
            "quick_scan_delivery_state_transition",
            "quick_scan_delivery_no_delete",
            "quick_scan_delivery_event_no_update",
            "quick_scan_delivery_event_no_delete",
            "quick_scan_delivery_ack_immutable",
        ):
            connection.execute(f"DROP TRIGGER {trigger}")
        connection.execute("DROP TABLE quick_scan_result_delivery_event")
        connection.execute("DROP TABLE quick_scan_result_delivery")
        # strip the v5/v6 objects too: this fixture must be a real v3 database
        for table in (
            "quick_scan_work_context",
            "quick_scan_standard_answer",
            "quick_scan_delivery_revision",
            "quick_scan_observation_context",
        ):
            connection.execute(f"DROP TABLE {table}")
        connection.execute("PRAGMA user_version=3")

    migrated = QuickScanWorkStore(path)

    with closing(migrated._connect()) as connection:
        assert connection.execute("PRAGMA user_version").fetchone()[0] == SCHEMA_VERSION
        assert (
            connection.execute("SELECT COUNT(*) FROM quick_scan_result_delivery").fetchone()[0] == 0
        )
        terminal = connection.execute(
            "SELECT terminal_outcome FROM quick_scan_budget_terminal "
            "WHERE budget_attempt_id='DISPATCH_legacy_settled'"
        ).fetchone()
        after = connection.execute(
            "SELECT status,actual_cost_micros,request_counted FROM quick_scan_budget_attempt "
            "WHERE budget_attempt_id='DISPATCH_legacy_settled'"
        ).fetchone()
    assert tuple(after) == tuple(before)
    assert terminal["terminal_outcome"] == "legacy_unverified"
    with pytest.raises(WorkConflictError, match="reconciled differently"):
        migrated.reconcile_budget_attempt(
            "DISPATCH_legacy_settled",
            resolved_outcome="completed",
            actual_cost=0.5,
            cost_source_ref="fixture-legacy-reconciliation",
        )


def test_policy_revision_applies_to_new_attempts_and_preserves_prior_fees(
    tmp_path,
):
    store = QuickScanWorkStore(tmp_path / "budget.sqlite")
    first = _policy(max_cost=10, max_cost_per_attempt=2)
    _reserve(store, first, "DISPATCH_v1")
    store.record_budget_outcome(
        "DISPATCH_v1",
        outcome="response_available",
        http_status_code=200,
        actual_cost=1.25,
        cost_source_ref="fixture-price-v1",
    )
    upgraded = _policy(
        policy_version="q09-fixture@v2",
        max_cost=20,
        max_cost_per_attempt=2,
        model="fixture-a-v2",
    )
    store.configure_quick_scan_budget(upgraded)

    status = store.get_quick_scan_budget_status(first["policy_id"])
    assert status["policy_version"] == "q09-fixture@v2"
    assert status["spent_micros"] == 1_250_000
    assert status["requests"] == 1
    _reserve(store, upgraded, "DISPATCH_v2")

    prior = store.get_quick_scan_budget_status(first["policy_id"])
    store.configure_quick_scan_budget(
        _policy(policy_version="q09-fixture@v3", model="fixture-a-v3")
    )
    current = store.get_quick_scan_budget_status(first["policy_id"])
    assert current["policy_version"] == "q09-fixture@v3"
    assert (current["reserved_micros"], current["spent_micros"], current["requests"]) == (
        prior["reserved_micros"],
        prior["spent_micros"],
        prior["requests"],
    )


def test_group_and_route_concurrency_limits_are_enforced_independently(tmp_path):
    store = QuickScanWorkStore(tmp_path / "budget.sqlite")
    policy = _policy(max_cost=100, max_cost_per_attempt=1)
    _reserve(store, policy, "DISPATCH_route_a1")
    with pytest.raises(BudgetAdmissionError, match="dispatch_route_capacity_full"):
        _reserve(store, policy, "DISPATCH_route_a1_again")
    _reserve(store, policy, "DISPATCH_route_a2", route_id="route-a2")
    with pytest.raises(BudgetAdmissionError, match="dispatch_quota_group_capacity_full"):
        _reserve(store, policy, "DISPATCH_route_a3", route_id="route-a3")


def test_budget_denial_rolls_back_work_send_intent_and_linked_reservation(tmp_path):
    store = QuickScanWorkStore(tmp_path / "budget.sqlite")
    policy = _policy(max_cost=6, max_cost_per_attempt=6)
    _reserve(store, policy, "DISPATCH_spends_reservation")
    work_id, lease, attempt = _new_work(store, "atomic")

    with pytest.raises(BudgetAdmissionError, match="budget_cost_limit"):
        store.mark_send_intent(
            work_id,
            lease,
            attempt["attempt_id"],
            budget_policy=policy,
            budget_route={
                "route_id": "route-a1",
                "provider": "provider-a1",
                "model_requested": "fixture-a",
                "quota_group": "A",
            },
        )

    assert store.list_attempts(work_id)[0]["phase"] == "prepared"
    status = store.get_quick_scan_budget_status(policy["policy_id"])
    assert status["requests"] == 1
    assert status["reserved_micros"] == 6_000_000
    with closing(store._connect()) as connection:
        assert (
            connection.execute(
                "SELECT COUNT(*) FROM quick_scan_budget_attempt WHERE work_attempt_id=?",
                (attempt["attempt_id"],),
            ).fetchone()[0]
            == 0
        )


def test_budget_denial_happens_before_sync_http_post(tmp_path, monkeypatch):
    store = QuickScanWorkStore(tmp_path / "budget.sqlite")
    policy = _policy(max_cost=6, max_cost_per_attempt=6)
    _reserve(store, policy, "DISPATCH_exhausts_budget")
    session = Mock()
    monkeypatch.setattr(
        "src.providers.llm_client.http_client_manager.get_sync_session",
        lambda: session,
    )
    client = LLMClient(
        api_key="fixture-only",
        model="fixture-a",
        base_url="https://api.openai.com/v1/responses",
        provider_name="openai",
    )

    dispatch = DispatchContext(
        budget=configure_budget_binding(store, policy),
        route=RouteBinding(
            route_id="route-a1",
            provider="provider-a1",
            model_requested="fixture-a",
            quota_group="A",
        ),
    )
    with pytest.raises(QuickScanBudgetDeferredError, match="budget_cost_limit"):
        client.send_search_request("budget denied before send", dispatch_context=dispatch)

    session.post.assert_not_called()


@pytest.mark.parametrize("is_async", [False, True])
def test_search_clients_settle_and_persist_the_same_durable_budget_ledger(
    tmp_path, monkeypatch, is_async
):
    store = QuickScanWorkStore(tmp_path / "budget.sqlite")
    policy = _policy(max_cost=10, max_cost_per_attempt=2)
    response = Mock()
    response.status_code = 200
    response.headers = {"x-request-id": "async-budget-fixture"}
    response.json.return_value = {
        "id": "async-budget-response",
        "status": "completed",
        "model": "fixture-a",
        "output": [
            {
                "type": "web_search_call",
                "id": "async-budget-search",
                "status": "completed",
                "action": {
                    "type": "search",
                    "sources": [{"type": "url", "url": "https://example.test/async-budget"}],
                },
            },
            {
                "type": "message",
                "content": [{"type": "output_text", "text": "fixture"}],
            },
        ],
    }
    http_client = Mock()
    http_client.post = AsyncMock(return_value=response) if is_async else Mock(return_value=response)
    if is_async:
        monkeypatch.setattr(
            "src.providers.llm_client.http_client_manager.get_async_client",
            AsyncMock(return_value=http_client),
        )
    else:
        monkeypatch.setattr(
            "src.providers.llm_client.http_client_manager.get_sync_session", lambda: http_client
        )
    client = (AsyncLLMClient if is_async else LLMClient)(
        api_key="fixture-only",
        model="fixture-a",
        base_url="https://api.openai.com/v1/responses",
        provider_name="openai",
    )

    async def dispatch():
        ctx = DispatchContext(
            budget=configure_budget_binding(
                store,
                policy,
                cost_resolver=lambda _receipt: {
                    "actual_cost": 0.75,
                    "pricing_ref": "fixture-price-v1",
                    "source_ref": "async-provider-usage-fixture",
                },
            ),
            route=RouteBinding(
                route_id="route-a1",
                provider="provider-a1",
                model_requested="fixture-a",
                quota_group="A",
            ),
        )
        if is_async:
            return await client.send_search_request_async("fixture question", dispatch_context=ctx)
        return client.send_search_request("fixture question", dispatch_context=ctx)

    result = asyncio.run(dispatch())
    status = store.get_quick_scan_budget_status(policy["policy_id"])
    assert result.search_verified is True
    assert http_client.post.call_count == 1
    if is_async:
        assert http_client.post.await_count == 1
    assert status["requests"] == 1
    assert status["spent_micros"] == 750_000
    assert status["reserved_micros"] == 0
    assert status["in_flight"] == 0

    sent = http_client.post.call_args.kwargs["json"]
    digest = hashlib.sha256(
        json.dumps(
            sent, ensure_ascii=False, sort_keys=True, separators=(",", ":"), allow_nan=False
        ).encode("utf8")
    ).hexdigest()
    assert result.execution_metadata["request_payload_sha256"] == digest
    attempt_id = result.execution_metadata["work_transport"]["work_attempt_id"]
    saved = store.get_research_visible_output(attempt_id)
    assert saved["request_payload_sha256"] == digest
    assert saved["visible_output"]["content"] == "fixture"


def test_stale_uncertain_and_orphaned_in_flight_slots_expire_past_ttl(tmp_path):
    """Timed-out outcome_uncertain (>30s) and crashed in_flight (>360s) rows do not permanently deadlock capacity."""
    clock_now = [1_800_000_000.0]
    store = QuickScanWorkStore(tmp_path / "stale_slots.sqlite", clock=lambda: clock_now[0])
    policy = _policy(max_cost=100, max_cost_per_attempt=1)
    # Limit route-a1 to 1 slot, group A to 2, global to 3.
    _reserve(store, policy, "DISPATCH_uncertain_1", route_id="route-a1")
    store.record_budget_outcome("DISPATCH_uncertain_1", outcome="unknown", http_status_code=None)
    # Immediately after timeout (<30s), route-a1 slot is still held.
    assert store.count_route_in_flight_budget_attempts(policy["policy_id"], "route-a1") == 1
    with pytest.raises(BudgetAdmissionError, match="dispatch_route_capacity_full"):
        _reserve(store, policy, "DISPATCH_too_early", route_id="route-a1")

    # After 31s past completion, the stale outcome_uncertain slot expires for capacity.
    clock_now[0] += 31.0
    assert store.count_route_in_flight_budget_attempts(policy["policy_id"], "route-a1") == 0
    _reserve(store, policy, "DISPATCH_after_ttl", route_id="route-a1")
    assert store.count_route_in_flight_budget_attempts(policy["policy_id"], "route-a1") == 1

    # Simulate crashed worker leaving DISPATCH_after_ttl in_flight with no outcome.
    # At +359s still counted; at +361s expired.
    clock_now[0] += 359.0
    assert store.count_route_in_flight_budget_attempts(policy["policy_id"], "route-a1") == 1
    clock_now[0] += 2.0
    assert store.count_route_in_flight_budget_attempts(policy["policy_id"], "route-a1") == 0
    _reserve(store, policy, "DISPATCH_after_crash_ttl", route_id="route-a1")


def test_reconcile_stale_in_flight_attempts_settles_dead_rows_and_frees_daily_budget(tmp_path):
    """reconcile_stale_in_flight_attempts settles stale uncertain/crashed rows with audit trail and frees phantom spend."""
    from src.storage.budget_journal import read_daily_utc_spend_micros

    clock_now = [1_800_000_000.0]
    db_path = tmp_path / "reconcile_stale.sqlite"
    store = QuickScanWorkStore(db_path, clock=lambda: clock_now[0])
    policy = _policy(max_cost=100, max_cost_per_attempt=0.25)
    # 1) Stale outcome_uncertain on route-a1 (prepaid -> $0)
    _reserve(store, policy, "DISPATCH_u1", route_id="route-a1")
    store.record_budget_outcome("DISPATCH_u1", outcome="unknown", http_status_code=None)
    # 2) Crashed in_flight on route-a2 (search -> $0.001)
    _reserve(store, policy, "DISPATCH_c1", route_id="route-a2")
    # 3) Work-item-backed uncertain attempt on route-b1 (must also reset work_item -> pending)
    work_id, lease, attempt = _new_work(store, "stale_work")
    store.mark_send_intent(
        work_id,
        lease,
        attempt["attempt_id"],
        budget_policy=policy,
        budget_route={
            "route_id": "route-b1",
            "provider": "provider-b1",
            "model_requested": "fixture-b1",
            "quota_group": "B",
        },
    )
    store.record_attempt_outcome(work_id, lease, attempt["attempt_id"], outcome="unknown")

    # Advance 361s, then add a fresh in_flight attempt on route-b1 (must NOT be reconciled).
    clock_now[0] += 361.0
    _reserve(store, policy, "DISPATCH_fresh", route_id="route-b1")

    before_spend = read_daily_utc_spend_micros(db_path, now_epoch=clock_now[0])
    assert before_spend == 1_000_000  # 4 * $0.25 reserved

    reconciled = store.reconcile_stale_in_flight_attempts(
        cost_by_route_usd={"route-a1": 0.0, "route-a2": 0.001},
        default_cost_usd=0.0,
    )
    assert [r["budget_attempt_id"] for r in reconciled] == [
        "DISPATCH_u1",
        "DISPATCH_c1",
        attempt["attempt_id"],
    ]
    assert reconciled[0]["actual_cost_micros"] == 0
    assert reconciled[1]["actual_cost_micros"] == 1000
    assert reconciled[2]["work_item_reset"] is True

    # Phantom $0.75 released -> only $0.001 settled + $0.25 fresh reserved remains!
    after_spend = read_daily_utc_spend_micros(db_path, now_epoch=clock_now[0])
    assert after_spend == 251_000

    # Immutable terminal records written for all 3 reconciled rows; work_item back to pending!
    with closing(store._connect()) as conn:
        terminals = conn.execute(
            "SELECT budget_attempt_id, terminal_outcome FROM quick_scan_budget_terminal ORDER BY budget_attempt_id"
        ).fetchall()
        assert [(r["budget_attempt_id"], r["terminal_outcome"]) for r in terminals] == sorted(
            [
                ("DISPATCH_c1", "confirmed_failure"),
                ("DISPATCH_u1", "confirmed_failure"),
                (attempt["attempt_id"], "confirmed_failure"),
            ]
        )
        item = conn.execute(
            "SELECT status, uncertain_attempt_id FROM work_item WHERE work_item_id=?", (work_id,)
        ).fetchone()
        assert (item["status"], item["uncertain_attempt_id"]) == ("pending", None)
        fresh = conn.execute(
            "SELECT status, in_flight FROM quick_scan_budget_attempt WHERE budget_attempt_id='DISPATCH_fresh'"
        ).fetchone()
        assert (fresh["status"], fresh["in_flight"]) == ("in_flight", 1)

    # Idempotent second call reconciles nothing.
    assert store.reconcile_stale_in_flight_attempts() == []


def test_fallback_on_timeout_policy_and_cascade_classification():
    """on_timeout='fallback_next' passes validation and classifies outcome_uncertain for next-route fallback."""
    from src.config.llm_config import LLMConfig
    from src.utils.llm_integration import OrderedSearchProviderCascade, SearchResult

    timeout_res = SearchResult(
        title="timeout",
        snippet="provider request timed out",
        source="error",
        status="error",
        metadata={"failure_type": "outcome_uncertain", "attempts": [{"http_status_code": None}]},
    )
    assert OrderedSearchProviderCascade._fallback_failure_category(timeout_res) is None
    assert (
        OrderedSearchProviderCascade._fallback_failure_category(
            timeout_res, fallback_on_timeout=True
        )
        == "provider_timeout"
    )
    # Validate config accepts on_timeout='fallback_next'
    sample = {
        "schema_version": "2.0.0",
        "configured": True,
        "execution_owner": "StockQAbyLLM",
        "policy_id": "pol-timeout-fb",
        "budget": {
            "currency": "USD",
            "max_cost": 10,
            "max_requests": 100,
            "max_cost_per_attempt": 0.05,
        },
        "cost_policy": {"pricing_basis": "user_cap"},
        "dispatch": {"max_in_flight_total": 2},
        "quota_groups": [{"id": "g1", "max_in_flight": 2, "unknown_reset_cooldown_seconds": 60}],
        "models": [
            {
                "id": "r1",
                "enabled": True,
                "provider_config_ref": "glm",
                "model": "glm-5.4",
                "quota_group": "g1",
                "max_in_flight": 2,
            }
        ],
        "fallback": {"on_timeout": "fallback_next"},
    }
    LLMConfig.validate_quick_scan_model_policy(sample)


def test_reconcile_stale_reclaims_expired_work_leases_and_orphaned_uncertain(tmp_path):
    """reconcile_stale_in_flight_attempts also reclaims expired leased and orphaned uncertain work_items."""
    clock_now = [1_800_000_000.0]
    store = QuickScanWorkStore(tmp_path / "stale_work_items.sqlite", clock=lambda: clock_now[0])
    policy = _policy(max_cost=100, max_cost_per_attempt=0.05)
    store.configure_quick_scan_budget(policy)

    # 1) Expired leased work_item (no active in_flight budget attempt)
    w_leased, lease1, _ = _new_work(store, "expired_lease")
    # 2) Orphaned uncertain work_item whose budget attempt is already settled (in_flight=0)
    w_unc, lease2, att2 = _new_work(store, "orphaned_unc")
    store.mark_send_intent(
        w_unc,
        lease2,
        att2["attempt_id"],
        budget_policy=policy,
        budget_route={
            "route_id": "route-a1",
            "provider": "provider-a1",
            "model_requested": "fixture-a",
            "quota_group": "A",
        },
    )
    store.record_attempt_outcome(w_unc, lease2, att2["attempt_id"], outcome="unknown")
    # Settle budget row independently (leaving work_item stuck in uncertain)
    store.reconcile_budget_attempt(
        att2["attempt_id"],
        resolved_outcome="confirmed_failure",
        actual_cost=0.0,
        cost_source_ref="prior-manual-settle",
    )

    # Advance past lease expiry (default 60s+) and stale_uncertain_seconds (30s)
    clock_now[0] += 7200.0
    reconciled = store.reconcile_stale_in_flight_attempts()
    assert reconciled == []  # budget attempt was already settled

    assert store.get_item(w_leased)["status"] == "pending"
    assert store.get_item(w_leased)["lease_token"] is None
    assert store.get_item(w_unc)["status"] == "pending"
    assert store.get_item(w_unc)["uncertain_attempt_id"] is None

    # Reclaimed unsent prepared attempt must be closed to abandoned_unsent so
    # re-claiming and preparing a fresh attempt succeeds without WorkConflictError.
    assert store.list_attempts(w_leased)[-1]["phase"] == "abandoned_unsent"
    new_lease = store.claim(w_leased, lease_seconds=60.0)
    assert new_lease is not None
    re_att = store.prepare_attempt(
        w_leased,
        new_lease,
        route_id="route-a1",
        provider="provider-a1",
        model_requested="fixture-a",
        request_cache_key="REQ_" + hashlib.sha256(b"reclaimed_prepared_retry").hexdigest(),
        prompt_sha256="a" * 64,
    )
    assert re_att["ordinal"] == 2
    assert re_att["phase"] == "prepared"


def test_reconcile_stale_closes_crashed_send_intent_attempt_for_redispatch(tmp_path):
    """Crashed mid-flight send_intent attempts (leased or already reclaimed pending) close to confirmed_failure."""
    clock_now = [1_800_000_000.0]
    store = QuickScanWorkStore(tmp_path / "stale_send_intent.sqlite", clock=lambda: clock_now[0])
    policy = _policy(max_cost=100, max_cost_per_attempt=0.05)
    store.configure_quick_scan_budget(policy)

    # Case 1: Worker crashed mid-HTTP while work_item is still leased and attempt is send_intent.
    w_crashed, lease1, att1 = _new_work(store, "crashed_send_intent")
    store.mark_send_intent(
        w_crashed,
        lease1,
        att1["attempt_id"],
        budget_policy=policy,
        budget_route={
            "route_id": "route-a1",
            "provider": "provider-a1",
            "model_requested": "fixture-a",
            "quota_group": "A",
        },
    )
    # Case 2: Historical work_item already reclaimed to pending with settled budget confirmed_failure
    #         but attempt left behind in send_intent.
    w_hist, lease2, att2 = _new_work(store, "historical_send_intent")
    store.mark_send_intent(
        w_hist,
        lease2,
        att2["attempt_id"],
        budget_policy=policy,
        budget_route={
            "route_id": "route-b1",
            "provider": "provider-b1",
            "model_requested": "fixture-b1",
            "quota_group": "B",
        },
    )
    store.reconcile_budget_attempt(
        att2["attempt_id"],
        resolved_outcome="confirmed_failure",
        actual_cost=0.0,
        cost_source_ref="prior-stale-settle",
    )

    clock_now[0] += 7200.0
    reconciled = store.reconcile_stale_in_flight_attempts()
    assert [r["budget_attempt_id"] for r in reconciled] == [att1["attempt_id"]]

    for wid, key_seed in ((w_crashed, b"retry_crashed"), (w_hist, b"retry_hist")):
        assert store.get_item(wid)["status"] == "pending"
        assert store.list_attempts(wid)[-1]["phase"] == "confirmed_failure"
        fresh_lease = store.claim(wid, lease_seconds=60.0)
        assert fresh_lease is not None
        fresh_att = store.prepare_attempt(
            wid,
            fresh_lease,
            route_id="route-a1",
            provider="provider-a1",
            model_requested="fixture-a",
            request_cache_key="REQ_" + hashlib.sha256(key_seed).hexdigest(),
            prompt_sha256="b" * 64,
        )
        assert fresh_att["ordinal"] == 2
        assert fresh_att["phase"] == "prepared"
