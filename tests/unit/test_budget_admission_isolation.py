"""A pending provider invoice holds its own cost and never invents a charge."""

import sqlite3
from contextlib import closing
from copy import deepcopy

import pytest

from src.utils.quick_scan_work_store import BudgetAdmissionError, QuickScanWorkStore
from tests.unit.test_quick_scan_budget import _policy, _reserve


@pytest.mark.parametrize(
    ("outcome", "http_status", "in_flight"),
    [
        ("response_available", 200, 0),
        ("confirmed_failure", 503, 0),
        ("unknown", None, 1),
    ],
)
def test_unpriced_attempt_and_later_company_share_only_the_real_budget(
    tmp_path,
    outcome,
    http_status,
    in_flight,
):
    db = tmp_path / "company-tasks.sqlite"
    first = QuickScanWorkStore(db)
    policy = _policy(max_cost=6, max_cost_per_attempt=2, max_requests=3)
    _reserve(first, policy, "DISPATCH_company_a")
    first.record_budget_outcome("DISPATCH_company_a", outcome=outcome, http_status_code=http_status)
    second = QuickScanWorkStore(db)
    before = second.get_quick_scan_budget_status(policy["policy_id"])
    assert (before["reserved_micros"], before["spent_micros"], before["in_flight"]) == (
        2_000_000,
        0,
        in_flight,
    )
    _reserve(second, policy, "DISPATCH_company_b", "route-b1")
    after = first.get_quick_scan_budget_status(policy["policy_id"])
    assert (after["requests"], after["reserved_micros"], after["spent_micros"]) == (2, 4_000_000, 0)
    second.reconcile_budget_attempt(
        "DISPATCH_company_b",
        resolved_outcome="completed",
        actual_cost=4,
        cost_source_ref="offline-provider-invoice",
    )
    with pytest.raises(BudgetAdmissionError, match="budget_cost_limit"):
        _reserve(first, policy, "DISPATCH_company_c", "route-b2")
    final = first.get_quick_scan_budget_status(policy["policy_id"])
    assert (final["requests"], final["reserved_micros"], final["spent_micros"]) == (
        2,
        2_000_000,
        4_000_000,
    )


@pytest.mark.parametrize("version", ["q09-fixture@v1", "rev-2"])
def test_limit_revision_with_pending_attempts_preserves_ledger_and_blocks_stale_limit(
    tmp_path, version
):
    db = tmp_path / "revision.sqlite"
    store = QuickScanWorkStore(db)
    old = _policy(max_cost=12, max_cost_per_attempt=2, max_requests=10)
    _reserve(store, old, "DISPATCH_before")
    store.record_budget_outcome(
        "DISPATCH_before", outcome="response_available", http_status_code=200
    )
    new = deepcopy(old)
    new["policy_version"] = version
    new["budget"].update(max_cost=3, max_requests=1)
    store.configure_quick_scan_budget(new)
    other = QuickScanWorkStore(db)
    for submitted in (new, old):
        with pytest.raises(BudgetAdmissionError):
            _reserve(other, submitted, "DISPATCH_stale", "route-b1")
        snapshot = other.get_quick_scan_budget_status(old["policy_id"])
        assert (
            snapshot["max_cost_micros"],
            snapshot["max_requests"],
            snapshot["reserved_micros"],
            snapshot["spent_micros"],
            snapshot["requests"],
        ) == (3_000_000, 1, 2_000_000, 0, 1)
    new["budget"].update(max_cost=12, max_requests=3)
    store.configure_quick_scan_budget(new)
    _reserve(other, new, "DISPATCH_after", "route-b1")
    assert other.get_quick_scan_budget_status(old["policy_id"])["requests"] == 2


def test_connected_legacy_writer_cannot_restore_superseded_caps(tmp_path):
    db = tmp_path / "mixed-writers.sqlite"
    current = QuickScanWorkStore(db)
    initial = _policy(max_cost=9, max_requests=8, max_cost_per_attempt=1)
    _reserve(current, initial, "DISPATCH_before_revision")
    current.reconcile_budget_attempt(
        "DISPATCH_before_revision",
        resolved_outcome="completed",
        actual_cost=1,
        cost_source_ref="original-invoice",
    )
    with closing(sqlite3.connect(db)) as legacy:
        before = legacy.execute(
            "SELECT policy_snapshot_sha256 FROM quick_scan_budget_policy"
        ).fetchone()[0]
        edited = deepcopy(initial)
        edited["policy_version"] = "tighter"
        edited["budget"].update(max_requests=1, max_cost=2)
        current.configure_quick_scan_budget(edited)
        with pytest.raises(sqlite3.IntegrityError):
            with legacy:
                legacy.execute(
                    "UPDATE quick_scan_budget_policy SET policy_snapshot_sha256=?, policy_version=?, "
                    "max_requests=8, max_cost_micros=9000000 WHERE policy_id=?",
                    (before, initial["policy_version"], initial["policy_id"]),
                )
    status = QuickScanWorkStore(db).get_quick_scan_budget_status(initial["policy_id"])
    assert (status["max_requests"], status["requests"], status["spent_micros"]) == (1, 1, 1000000)
    current.configure_quick_scan_budget(initial)
    assert current.get_quick_scan_budget_status(initial["policy_id"])["max_requests"] == 8


def test_new_process_cannot_resend_unknown_task_using_a_new_attempt_id(tmp_path):
    db = tmp_path / "stopped.sqlite"
    policy = _policy(max_cost=20, max_cost_per_attempt=1)
    options = dict(
        route_id="route-a2", provider="provider-a2", model_requested="fixture-a2", quota_group="A"
    )
    identity = {"task_id": "native-frozen-task", "task_sha256": "a" * 64}
    first = QuickScanWorkStore(db)
    first.reserve_budget_attempt(
        policy, budget_attempt_id="DISPATCH_initial", independent_task=identity, **options
    )
    first.record_budget_outcome("DISPATCH_initial", outcome="unknown", http_status_code=None)
    cold = QuickScanWorkStore(db)
    alternate = dict(
        route_id="route-b1", provider="provider-b1", model_requested="fixture-b1", quota_group="B"
    )
    with pytest.raises(BudgetAdmissionError, match="research_task_outcome_pending"):
        cold.reserve_budget_attempt(
            policy, budget_attempt_id="DISPATCH_retry", independent_task=identity, **alternate
        )
    cold.reserve_budget_attempt(
        policy,
        budget_attempt_id="DISPATCH_other",
        independent_task={"task_id": "other", "task_sha256": "b" * 64},
        **alternate,
    )
    status = cold.get_quick_scan_budget_status(policy["policy_id"])
    assert (status["requests"], status["reserved_micros"]) == (2, 2000000)


def test_reopen_v27_policy_and_paid_receipt_without_implicit_migration(tmp_path):
    from src.utils.quick_scan_refresh_inspect import ReadOnlyWorkView
    from src.utils.quick_scan_work_store import SCHEMA_VERSION
    from tests.c06_legacy_fixture import remove_c06_additions

    db = tmp_path / "v27.sqlite"
    current = QuickScanWorkStore(db)
    policy = _policy(max_cost=7, max_cost_per_attempt=2)
    _reserve(current, policy, "DISPATCH_paid")
    current.reconcile_budget_attempt(
        "DISPATCH_paid",
        resolved_outcome="completed",
        actual_cost=1,
        cost_source_ref="original-invoice",
    )
    with closing(sqlite3.connect(db)) as connection, connection:
        receipt = connection.execute("SELECT * FROM quick_scan_budget_attempt").fetchone()
        remove_c06_additions(connection, after_version=27)
        connection.execute("PRAGMA user_version=27")
    original = db.read_bytes()
    reader = ReadOnlyWorkView(db)
    with reader.inspection_transaction():
        assert reader.get_quick_scan_budget_status(policy["policy_id"])["spent_micros"] == 1_000_000
    assert db.read_bytes() == original
    upgraded = QuickScanWorkStore(db, create=False)
    assert upgraded.get_quick_scan_budget_status(policy["policy_id"])["spent_micros"] == 1_000_000
    with closing(sqlite3.connect(db)) as connection:
        assert connection.execute("PRAGMA user_version").fetchone()[0] == SCHEMA_VERSION
        assert connection.execute("SELECT * FROM quick_scan_budget_attempt").fetchone() == receipt


def test_budget_only_send_recovers_execution_identity_without_deduplicating_prompts(tmp_path):
    from src.interfaces.dispatch_context import DispatchContext, RouteBinding
    from src.utils.quick_scan_work_transport import (
        QuickScanWorkPersistenceError,
        begin_quick_scan_send,
        configure_budget_binding,
    )

    db = tmp_path / "execution.sqlite"
    policy = _policy(max_cost=8, max_cost_per_attempt=1)

    def open_send(execution, route_id):
        store = QuickScanWorkStore(db)
        route = next(item for item in policy["routes"] if item["id"] == route_id)
        dispatch = DispatchContext(
            budget=configure_budget_binding(store, policy),
            route=RouteBinding(
                route_id=route_id,
                provider=route["provider_config_ref"],
                model_requested=route["model"],
                quota_group=route["quota_group"],
            ),
        )
        handle = begin_quick_scan_send(
            "same prompt",
            "same system",
            model_requested=route["model"],
            execution_attempt_id=execution,
            dispatch_context=dispatch,
        )
        handle.consume_for_post()
        return handle.attempt_id

    execution = "041a61e7-3600-4e87-86c9-ca751792742b"
    original = open_send(execution, "route-a1")
    store = QuickScanWorkStore(db)
    store.record_budget_outcome(original, outcome="unknown", http_status_code=None)
    with pytest.raises(QuickScanWorkPersistenceError):
        open_send(execution, "route-b1")
    assert store.get_quick_scan_budget_status(policy["policy_id"])["requests"] == 1
    store.reconcile_budget_attempt(
        original, resolved_outcome="completed", actual_cost=0.2, cost_source_ref="original-invoice"
    )
    open_send("01234567-89ab-4cde-89ab-0123456789ab", "route-b1")
    status = store.get_quick_scan_budget_status(policy["policy_id"])
    assert (status["requests"], status["spent_micros"], status["reserved_micros"]) == (
        2,
        200_000,
        1_000_000,
    )


def _another_question(store, plan, *, entity_id="ENT_BYD"):
    from tests.unit.test_quick_scan_work_store import _created

    work = _created(
        store,
        entity_id=entity_id,
        scope_id=entity_id,
        question_id="IQS_06",
        question_fingerprint="8" * 64,
    )
    lease = store.claim(work["work_item_id"], lease_seconds=60)
    plan = dict(
        plan,
        entity_id=entity_id,
        question_ids=["IQS_06"],
        query_id="debt",
        query="Synthetic issuer debt",
    )
    return work, lease, plan


def test_external_returned_material_and_new_question_share_only_real_limits(tmp_path):
    from tests.unit.test_quick_scan_external_context import (
        _begin_search,
        _journal,
        _journal_budget,
        _journal_plan,
        _search_receipt,
    )

    store, item, lease, clock = _journal(tmp_path)
    policy = _journal_budget()
    policy["budget"]["max_requests"] = 2
    original = _begin_search(store, item, lease, policy=policy)
    stored = store.record_external_search(
        original["operation_id"], receipt=_search_receipt(original)
    )
    cold = QuickScanWorkStore(store.path, clock=lambda: clock[0])
    assert cold.get_external_search(original["operation_id"])["result"] == stored["result"]
    replay = _begin_search(cold, item, lease, policy=policy)
    assert replay["budget_attempt_id"] == original["budget_attempt_id"]
    assert not replay["send_required"]
    assert replay["budget"]["status"] == "response_unpriced"
    other, second_lease, plan = _another_question(cold, _journal_plan())
    new = _begin_search(cold, other, second_lease, policy=policy, plan=plan)
    assert new["budget_attempt_id"] != original["budget_attempt_id"]
    assert cold.get_quick_scan_budget_status(policy["policy_id"])["reserved_micros"] == 2_000_000
    with pytest.raises(BudgetAdmissionError, match="budget_request_limit"):
        _begin_search(cold, other, second_lease, policy=policy, plan=dict(plan, query="New query"))
    assert cold.get_quick_scan_budget_status(policy["policy_id"])["requests"] == 2


@pytest.mark.parametrize("prepaid", [False, True])
def test_unknown_mcp_holds_original_sequence_and_admits_another_question(
    tmp_path, monkeypatch, prepaid
):
    from tests.unit.test_prepaid_search_quota import _fixture
    from tests.unit.test_quick_scan_mcp import _control_receipt, _mcp_fixture, _stage

    if prepaid:
        args, request, clock = _fixture(tmp_path, monkeypatch)
    else:
        args, request, _, clock = _mcp_fixture(tmp_path, monkeypatch)
    store = args["store"]
    first = _stage(args, request, "initialize")
    store.consume_mcp_stage(first["stage_id"], budget_attempt_id=first["budget_attempt_id"])
    saved = store.record_mcp_stage(
        first["stage_id"],
        receipt=_control_receipt(first, outcome="unknown", status=None),
        control=None,
    )
    assert saved["quota_accounting"] is None
    cold = QuickScanWorkStore(store.path, clock=lambda: clock[0])
    args["store"] = cold
    with pytest.raises(BudgetAdmissionError, match="mcp_control_unresolved"):
        _stage(args, request, "initialize")
    with pytest.raises(BudgetAdmissionError, match="mcp_parent_not_ready"):
        _stage(args, request, "initialized")
    other, lease, plan = _another_question(cold, request["plan"])
    second = cold.begin_mcp_stage(
        other["work_item_id"], lease, stage="initialize", **dict(request, plan=plan)
    )
    assert second["stage_id"] != first["stage_id"] and second["send_required"]
    assert cold.get_quick_scan_budget_status("q09-fixture")["requests"] == 2


@pytest.mark.parametrize(
    ("entity", "route_id", "stop"),
    [("ENT_BYD", "brave-secondary", False), ("ENT_OTHER", "brave-primary", True)],
)
def test_observed_price_bound_follows_the_actual_route(
    tmp_path, monkeypatch, entity, route_id, stop
):
    from src.config.quick_scan_search_policy import execution_query_plans
    from src.utils.quick_scan_external_context import (
        build_shared_external_budget_policy,
    )
    from tests.unit.test_external_search_provider import _response
    from tests.unit.test_quick_scan_external_context import (
        _coordinator_fixture,
        _retrieve,
    )

    def credits(document):
        primary = document["external_routes"][0]
        primary.update(kind="tavily", endpoint="https://api.tavily.com/search")
        primary["pricing"]["basis"] = "per_search"
        primary["metering"].update(charge_policy="provider_usage", usage_unit="credits")

    args, session, clock = _coordinator_fixture(
        tmp_path, monkeypatch, mutate=credits, second_route=True
    )
    session.request.return_value = _response(
        b'{"usage":{"credits":2},"results":[{"url":"https://fixture.example/ir","content":"Margin","published_date":"2026-10-01"}]}'
    )
    from src.utils.quick_scan_external_context import ExternalRetrievalBlocked

    try:
        _retrieve(args)
    except ExternalRetrievalBlocked as error:
        assert error.reason == "external_pricing_bound_exceeded"
    assert session.request.call_count == 1
    cold = QuickScanWorkStore(args["store"].path, clock=lambda: clock[0])
    policy = args["policy"]
    item, lease, plan = _another_question(cold, execution_query_plans(policy)[0], entity_id=entity)
    route = next(r for r in policy.routes if r["route_id"] == route_id)
    request = dict(
        policy=build_shared_external_budget_policy(args["model_policy"], policy),
        plan=plan,
        route_id=route_id,
        provider=route["kind"],
        quota_group=route["dispatch"]["quota_group"],
        adapter_version="stockqa.external_retrieval/1.0.0",
        search_policy_sha256=policy.policy_sha256,
        endpoint=route["endpoint"],
    )
    if stop:
        with pytest.raises(BudgetAdmissionError, match="external_pricing_bound_exceeded"):
            cold.begin_external_search(item["work_item_id"], lease, **request)
    else:
        assert cold.begin_external_search(item["work_item_id"], lease, **request)["send_required"]
    status = cold.get_quick_scan_budget_status("q09-fixture")
    assert status["spent_micros"] == 6000 and status["requests"] == (1 if stop else 2)

    if stop:
        # A different request allowance does not correct the observed tariff.
        from copy import deepcopy

        unchanged = deepcopy(request["policy"])
        unchanged["policy_version"] += "-larger-wallet"
        unchanged["budget"]["max_requests"] += 1
        cold.configure_quick_scan_budget(unchanged)
        with pytest.raises(BudgetAdmissionError, match="external_pricing_bound_exceeded"):
            cold.begin_external_search(
                item["work_item_id"], lease, **dict(request, policy=unchanged)
            )

        # Omission in a historical client is not evidence of a corrected price.
        historical = deepcopy(unchanged)
        for external in historical["routes"]:
            external.pop("external_metering", None)
        with pytest.raises(BudgetAdmissionError, match="external_pricing_bound_exceeded"):
            cold.begin_external_search(
                item["work_item_id"], lease, **dict(request, policy=historical)
            )

        # An ordinary reserve call cannot rewrite a registered rate with the same revision.
        revised = deepcopy(unchanged)
        next(row for row in revised["routes"] if row["id"] == route_id)["external_metering"][
            "max_usage_units"
        ] = 2
        with pytest.raises(BudgetAdmissionError):
            cold.begin_external_search(item["work_item_id"], lease, **dict(request, policy=revised))
        revised["policy_version"] += "-credits-two"
        cold.configure_quick_scan_budget(revised)
        amended = cold.begin_external_search(
            item["work_item_id"], lease, **dict(request, policy=revised)
        )
        assert amended["send_required"]
        assert cold.get_quick_scan_budget_status("q09-fixture")["spent_micros"] == 6000


@pytest.mark.parametrize("legacy", [False, True])
def test_company_service_uses_actual_request_without_spend_authorization(
    tmp_path, monkeypatch, caplog, legacy
):
    from src.runners.llm_runner import LLMRunner

    monkeypatch.chdir(tmp_path)
    runner = LLMRunner()
    calls = []

    def record_single(**kwargs):
        calls.append(kwargs)
        return 0

    monkeypatch.setattr(runner, "_run_single_company", record_single)
    options = (
        dict(
            refresh_confirmation_id="retired-confirmation",
            spend_authorization=str(tmp_path / "retired-spend.json"),
            c06_authority=str(tmp_path / "retired-authority.json"),
            owner_refresh_config=str(tmp_path / "retired-owner.json"),
        )
        if legacy
        else {}
    )
    result = runner.run(
        company="Synthetic",
        entity_id="ENT_BYD",
        require_search=True,
        config="questions.json",
        **options,
    )
    assert result == 0 and len(calls) == 1
    assert calls[0]["c06_authority_path"] is None
    assert calls[0]["owner_refresh_config"] is None
    assert calls[0]["refresh_confirmation_id"] is None
    assert len([message for message in caplog.messages if "deprecated" in message]) == int(legacy)


def test_unpriced_native_mcp_controls_lead_to_one_tool_send_and_free_replay(tmp_path, monkeypatch):
    from tests.unit.test_quick_scan_mcp import _finish, _mcp_fixture, _stage

    args, request, _, clock = _mcp_fixture(tmp_path, monkeypatch)
    controls = {
        "initialize": {"protocol_version": "2025-03-26", "session_id": None},
        "initialized": {"initialized": True},
        "discovery": {"tool_name": "webSearchPrime", "input_schema_sha256": "9" * 64},
    }
    for stage, control in controls.items():
        _finish(
            args,
            _stage(args, request, stage),
            control,
            cost=None,
            status=202 if stage == "initialized" else 200,
        )
    cold = QuickScanWorkStore(args["store"].path, clock=lambda: clock[0])
    args["store"] = cold
    for stage in controls:
        assert not _stage(args, request, stage)["send_required"]
    op = cold.begin_external_search(args["work_item_id"], args["lease"], **request)
    assert op["send_required"] and cold.get_quick_scan_budget_status("q09-fixture")["requests"] == 4


def test_legacy_implicit_search_and_explicit_search_identify_the_original_request():
    from src.core.quick_scan_external_match import same_external_request
    from tests.unit.test_quick_scan_external_context import _journal_plan

    plan = _journal_plan()
    assert same_external_request(
        plan, dict(plan, operation="search", query="  SYNTHETIC issuer margin ")
    )
    assert not same_external_request(
        dict(plan, operation="fetch", query="https://example.org/A"),
        dict(plan, operation="fetch", query="https://example.org/a"),
    )


def test_v28_unpriced_control_reopens_unchanged_and_the_original_session_continues(
    tmp_path, monkeypatch
):
    from src.utils.quick_scan_refresh_inspect import ReadOnlyWorkView
    from tests.c06_legacy_fixture import remove_c06_additions
    from tests.unit.test_quick_scan_mcp import _control_receipt, _mcp_fixture, _stage

    args, request, _, clock = _mcp_fixture(tmp_path, monkeypatch)
    store = args["store"]
    first = _stage(args, request, "initialize")
    store.consume_mcp_stage(first["stage_id"], budget_attempt_id=first["budget_attempt_id"])
    store.record_mcp_stage(
        first["stage_id"],
        receipt=_control_receipt(first),
        control={"protocol_version": "2025-03-26", "session_id": None},
    )
    with closing(sqlite3.connect(store.path)) as connection, connection:
        original_rows = connection.execute("SELECT * FROM quick_scan_budget_attempt").fetchall()
        remove_c06_additions(connection, after_version=28)
        connection.execute("PRAGMA user_version=28")
    original = store.path.read_bytes()
    reader = ReadOnlyWorkView(store.path)
    with reader.inspection_transaction():
        assert reader.get_quick_scan_budget_status("q09-fixture")["requests"] == 1
    assert store.path.read_bytes() == original
    args["store"] = QuickScanWorkStore(store.path, clock=lambda: clock[0], create=False)
    with closing(sqlite3.connect(store.path)) as connection:
        assert (
            connection.execute("SELECT * FROM quick_scan_budget_attempt").fetchall()
            == original_rows
        )
    assert not _stage(args, request, "initialize")["send_required"]
    assert _stage(args, request, "initialized")["send_required"]
    assert args["store"].get_quick_scan_budget_status("q09-fixture")["requests"] == 2


def test_legacy_budget_acquires_same_route_terms_without_resetting_old_charges(tmp_path):
    from copy import deepcopy

    from tests.unit.test_quick_scan_external_context import (
        _begin_search,
        _journal,
        _journal_budget,
    )

    store, item, lease, _ = _journal(tmp_path)
    old = _journal_budget()
    store.configure_quick_scan_budget(old)
    original = _begin_search(store, item, lease, policy=old)
    before = store.get_quick_scan_budget_status(old["policy_id"])
    current = deepcopy(old)
    next(route for route in current["routes"] if route["id"] == "brave-primary")[
        "external_metering"
    ] = {
        "pricing_ref": "fixture-search-rate",
        "max_usage_units": 1,
    }
    store.configure_quick_scan_budget(current, update_existing=False)
    assert (
        store.get_quick_scan_budget_status(old["policy_id"])["reserved_micros"]
        == before["reserved_micros"]
    )
    assert (
        store.get_external_search(original["operation_id"])["budget"]["reserved_cost_micros"]
        == 1000000
    )
    with pytest.raises(BudgetAdmissionError, match="budget_pricing_changed"):
        _begin_search(
            store,
            item,
            lease,
            policy=old,
            plan=dict(original["plan"], query="A separate real query"),
        )


def test_connected_model_uses_current_funds_for_the_same_priced_route(tmp_path):
    path = tmp_path / "active-route.sqlite"
    owner, worker = QuickScanWorkStore(path), QuickScanWorkStore(path)
    old = _policy(max_cost=8, max_cost_per_attempt=1, max_requests=4)
    owner.configure_quick_scan_budget(old)
    current = deepcopy(old)
    current["policy_version"] = "owner-current"
    current["budget"].update(max_cost=2, max_requests=3, max_cost_per_attempt=2)
    owner.configure_quick_scan_budget(current)
    receipt = _reserve(worker, old, "DISPATCH_still_available")
    assert (receipt["policy_version"], receipt["reserved_cost_micros"]) == (
        "owner-current",
        2000000,
    )
    with pytest.raises(BudgetAdmissionError, match="budget_cost_limit"):
        _reserve(worker, old, "DISPATCH_exceeds_current", "route-b1")
    assert owner.get_quick_scan_budget_status(old["policy_id"])["requests"] == 1


@pytest.mark.parametrize("mutation", ["provider", "price", "currency"])
def test_connected_model_rejects_a_changed_charge_or_route(tmp_path, mutation):
    path = tmp_path / "changed-route.sqlite"
    owner, worker = QuickScanWorkStore(path), QuickScanWorkStore(path)
    old = _policy(max_cost=8, max_cost_per_attempt=1, max_requests=4)
    owner.configure_quick_scan_budget(old)
    current = deepcopy(old)
    current["policy_version"] = "owner-current"
    if mutation == "provider":
        current["routes"][0]["provider_config_ref"] = "different-account"
    elif mutation == "price":
        current["cost_policy"]["pricing_ref"] = "current-rate-card"
    else:
        current["budget"]["currency"] = "CNY"
    owner.configure_quick_scan_budget(current)
    with pytest.raises(BudgetAdmissionError) as exc:
        _reserve(worker, old, "DISPATCH_changed_physical")
    assert exc.value.reason == (
        "budget_route_not_in_policy" if mutation == "provider" else "budget_pricing_changed"
    )
    assert owner.get_quick_scan_budget_status(old["policy_id"])["requests"] == 0


def test_external_receipt_freezes_the_active_version_and_current_reservation(tmp_path):
    from tests.unit.test_quick_scan_external_context import (
        _begin_search,
        _journal,
        _journal_budget,
    )

    store, item, lease, clock = _journal(tmp_path)
    old = _journal_budget()
    store.configure_quick_scan_budget(old)
    worker = QuickScanWorkStore(store.path, clock=lambda: clock[0])
    new = deepcopy(old)
    new["policy_version"] = "new-total"
    new["budget"]["max_cost_per_attempt"] = 2
    store.configure_quick_scan_budget(new)
    operation = _begin_search(worker, item, lease, policy=old)
    received = store.get_external_search(operation["operation_id"])
    assert received["context"]["budget"]["policy_version"] == "new-total"
    assert received["budget"]["policy_version"] == "new-total"
    assert received["budget"]["reserved_cost_micros"] == 2_000_000


@pytest.mark.parametrize("revision", ["cash_cap", "model_rate", "external_rate"])
def test_external_dispatch_uses_its_own_fare_and_current_cash_cap(tmp_path, monkeypatch, revision):
    import json

    from src.config.quick_scan_search_policy import (
        execution_query_plans,
        load_search_policy,
    )
    from src.utils.quick_scan_external_context import (
        build_shared_external_budget_policy,
    )
    from tests.unit.test_quick_scan_external_context import (
        _begin_search,
        _coordinator_fixture,
    )

    args, session, clock = _coordinator_fixture(tmp_path, monkeypatch)
    search = args["policy"]
    old = build_shared_external_budget_policy(args["model_policy"], search)
    owner = args["store"]
    owner.configure_quick_scan_budget(old)
    current = deepcopy(old)
    current["policy_version"] = "owner-next"
    if revision == "cash_cap":
        current["budget"]["max_cost_per_attempt"] = 0.000001
    elif revision == "model_rate":
        current["cost_policy"]["pricing_ref"] = "revised-model-pricing"
    else:
        other_price = tmp_path / "new-external-price.json"
        document = json.loads((tmp_path / "execution-policy.json").read_bytes())
        document["external_routes"][0]["pricing"]["unit_cost_micros"] -= 1
        other_price.write_text(json.dumps(document), encoding="utf8")
        current = build_shared_external_budget_policy(
            args["model_policy"], load_search_policy(other_price)
        )
    owner.configure_quick_scan_budget(current)
    worker = QuickScanWorkStore(owner.path, clock=lambda: clock[0])
    item = owner.get_item(args["work_item_id"])
    plan = execution_query_plans(search)[0]

    def begin():
        return _begin_search(
            worker,
            item,
            args["lease"],
            policy=old,
            plan=plan,
            quota_group=search.routes[0]["dispatch"]["quota_group"],
            consume=False,
        )

    if revision == "model_rate":
        assert begin()["send_required"]
    else:
        reason = "budget_cost_limit" if revision == "cash_cap" else "budget_pricing_changed"
        with pytest.raises(BudgetAdmissionError, match=reason):
            begin()
        assert owner.get_quick_scan_budget_status(old["policy_id"])["requests"] == 0
    session.request.assert_not_called()


def test_sqa_g11_unpriced_ten_cent_allows_task2_and_raising_max_cost_to_twenty(tmp_path, caplog):
    """SQA-G11 regression: 1 x $0.10 unpriced attempt still admits task 2 and allows raising max_cost to $20."""
    import logging

    db = tmp_path / "sqa_g11.sqlite"
    store = QuickScanWorkStore(db)
    policy = _policy(max_cost=1.0, max_cost_per_attempt=0.10, max_requests=10)
    task1 = {"task_id": "task-company-a-1", "task_sha256": "1" * 64}
    store.reserve_budget_attempt(
        policy,
        budget_attempt_id="DISPATCH_task1",
        route_id="route-a2",
        provider="provider-a2",
        model_requested="fixture-a2",
        quota_group="A",
        independent_task=task1,
    )
    store.record_budget_outcome("DISPATCH_task1", outcome="unknown", http_status_code=None)

    # Raising max_cost to $20 succeeds with a warning while preserving the $0.10 reservation.
    raised = deepcopy(policy)
    raised["policy_version"] = "sqa-g11-raised-v2"
    raised["budget"]["max_cost"] = 20.0
    with caplog.at_level(logging.WARNING, logger="src.storage.budget_journal"):
        store.configure_quick_scan_budget(raised)
    assert any("unreconciled attempt(s) remain" in rec.message for rec in caplog.records)

    # Task 2 executes cleanly under the revised $20 budget.
    task2 = {"task_id": "task-company-b-2", "task_sha256": "2" * 64}
    store.reserve_budget_attempt(
        raised,
        budget_attempt_id="DISPATCH_task2",
        route_id="route-b1",
        provider="provider-b1",
        model_requested="fixture-b1",
        quota_group="B",
        independent_task=task2,
    )
    status = store.get_quick_scan_budget_status(policy["policy_id"])
    assert status["max_cost_micros"] == 20_000_000
    assert status["reserved_micros"] == 200_000
    assert status["requests"] == 2

    # SQA-G17 guardrail: task 1 itself MUST NOT be redispatched while uncertain!
    with pytest.raises(BudgetAdmissionError, match="research_task_outcome_pending"):
        store.reserve_budget_attempt(
            raised,
            budget_attempt_id="DISPATCH_task1_retry",
            route_id="route-b2",
            provider="provider-b2",
            model_requested="fixture-b2",
            quota_group="B",
            independent_task=task1,
        )
