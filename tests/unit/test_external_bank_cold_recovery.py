"""Cold-restart invariants of the paid external search and continuation banks.

Every case here reopens the owner ledger in a *new* store instance, exactly as
a crashed or restarted process sees it. The migrated SQL now lives in
``src/storage/external_*_repo.py``; these checks prove the move kept the money
rules: one physical dispatch, one charge, one admission row, and no replay.
"""

from __future__ import annotations

import pytest

from src.interfaces.quick_scan_work_values import BudgetAdmissionError
from src.utils.quick_scan_work_store import QuickScanWorkStore, WorkConflictError
from tests.unit.test_external_research_continuation import (
    fixture,
    registration,
    seal,
)

COLD_CLOCK = 2000.0


def _cold(store) -> QuickScanWorkStore:
    """Reopen the same ledger as a fresh process would."""
    return QuickScanWorkStore(store.path, clock=lambda: COLD_CLOCK)


def _counts(store) -> dict:
    """Physical dispatch, operation, attempt, result and admission counts."""
    with store.transaction() as connection:
        return {
            table: connection.execute(f"SELECT COUNT(*) FROM {table}").fetchone()[0]
            for table in (
                "quick_scan_external_operation",
                "quick_scan_external_dispatch",
                "quick_scan_external_result",
                "quick_scan_budget_attempt",
                "quick_scan_external_research_admission",
            )
        }


@pytest.fixture
def bank(tmp_path):
    """A fresh synthetic bank per case: settled operations plus one unknown."""
    store, policy, projection, item, lease, slots, operations = fixture(tmp_path)
    return {
        "root": tmp_path,
        "store": store,
        "policy": policy,
        "projection": projection,
        "item": item,
        "lease": lease,
        "slots": slots,
        "operations": operations,
    }


def _pairs(bank):
    """Pair each begun slot request with its durable owner record, by property."""
    store = bank["store"]
    return [
        (bank["slots"][index]["request"], store.get_external_search(operation["operation_id"]))
        for index, operation in enumerate(bank["operations"])
    ]


def _settled(bank):
    for request, record in _pairs(bank):
        if record["dispatch"] is not None and record["result"] is not None:
            return request, record
    raise AssertionError("synthetic bank has no settled dispatched operation")


def _unresolved(bank):
    for request, record in _pairs(bank):
        if record["dispatch"] is not None and record["result"] is None:
            return request, record
    raise AssertionError("synthetic bank has no dispatched unresolved operation")


def _undispatched_request(bank):
    begun = len(bank["operations"])
    assert begun < len(bank["slots"])
    return bank["slots"][begun]["request"]


def test_cold_restart_reuses_the_settled_operation_without_new_billing(bank):
    store = bank["store"]
    request, settled = _settled(bank)
    before_budget = store.get_quick_scan_budget_status(bank["policy"]["policy_id"])
    before_counts = _counts(store)

    cold = _cold(store)
    again = cold.begin_external_search(
        bank["item"]["work_item_id"], bank["lease"], policy=bank["policy"], **request
    )

    assert again["operation_id"] == settled["operation_id"]
    assert again["budget_attempt_id"] == settled["budget_attempt_id"]
    assert again["send_required"] is False
    assert "resumed_unsent_intent" not in again
    assert cold.get_quick_scan_budget_status(bank["policy"]["policy_id"]) == before_budget
    assert _counts(cold) == before_counts


def test_cold_restart_never_resends_a_dispatched_unknown_operation(bank):
    store = bank["store"]
    request, dispatched = _unresolved(bank)
    before_budget = store.get_quick_scan_budget_status(bank["policy"]["policy_id"])
    before_counts = _counts(store)

    cold = _cold(store)
    with pytest.raises(BudgetAdmissionError):
        cold.begin_external_search(
            bank["item"]["work_item_id"], bank["lease"], policy=bank["policy"], **request
        )
    with pytest.raises(WorkConflictError):
        cold.consume_external_search(
            dispatched["operation_id"], budget_attempt_id=dispatched["budget_attempt_id"]
        )

    # The unresolved paid intent is neither replaced nor billed twice.
    assert cold.get_quick_scan_budget_status(bank["policy"]["policy_id"]) == before_budget
    assert _counts(cold) == before_counts
    assert cold.get_external_search(dispatched["operation_id"])["dispatch"] is not None


def test_cold_restart_replays_the_same_result_without_double_charge(bank):
    store = bank["store"]
    _request, settled = _settled(bank)
    before_budget = store.get_quick_scan_budget_status(bank["policy"]["policy_id"])
    before_counts = _counts(store)
    charge = settled["result"]["charge"]
    receipt = settled["result"]["receipt"]

    cold = _cold(store)
    replayed = cold.record_external_search(
        settled["operation_id"],
        receipt=receipt,
        actual_cost=charge["actual_cost_micros"] / 1_000_000,
        cost_source_ref=charge["cost_source_ref"],
    )
    assert replayed["result"]["charge"] == charge
    assert cold.get_quick_scan_budget_status(bank["policy"]["policy_id"]) == before_budget
    assert _counts(cold) == before_counts

    with pytest.raises(WorkConflictError):
        cold.record_external_search(
            settled["operation_id"],
            receipt=receipt,
            actual_cost=(charge["actual_cost_micros"] + 10_000) / 1_000_000,
            cost_source_ref=charge["cost_source_ref"],
        )
    assert _counts(cold) == before_counts


def test_cold_restart_admits_the_same_continuation_registration_once(bank):
    store = bank["store"]
    _request, unresolved = _unresolved(bank)
    source = seal(store, bank["policy"], bank["projection"], unresolved)
    task, reg = registration(store, bank["policy"], source, bank["slots"])
    before_counts = _counts(store)

    first = _cold(store).register_external_research_continuation(
        policy=bank["policy"], independent_task=task, registration=reg
    )
    after_first = _counts(_cold(store))
    second = _cold(store).register_external_research_continuation(
        policy=bank["policy"], independent_task=task, registration=reg
    )

    assert first["allowed_slot_keys"] == second["allowed_slot_keys"]
    # The admitted difference is exactly the never-begun slots of the matrix.
    assert len(first["allowed_slot_keys"]) == len(bank["slots"]) - len(bank["operations"])
    assert first["production_owner_verified"] is False
    assert second.get("existing") is True
    assert after_first["quick_scan_external_research_admission"] == (
        before_counts["quick_scan_external_research_admission"] + 1
    )
    assert _counts(_cold(store)) == after_first


def test_cold_restart_does_not_dispatch_an_admitted_continuation_slot_twice(bank):
    store = bank["store"]
    _request, unresolved = _unresolved(bank)
    source = seal(store, bank["policy"], bank["projection"], unresolved)
    task, reg = registration(store, bank["policy"], source, bank["slots"])
    _cold(store).register_external_research_continuation(
        policy=bank["policy"], independent_task=task, registration=reg
    )
    request = _undispatched_request(bank)

    cold = _cold(store)
    first = cold.begin_external_search(
        bank["item"]["work_item_id"],
        bank["lease"],
        policy=bank["policy"],
        independent_task=task,
        **request,
    )
    assert first["send_required"] is True
    cold.consume_external_search(
        first["operation_id"], budget_attempt_id=first["budget_attempt_id"]
    )
    after_send = _counts(cold)

    # A restarted process asking for the very same slot gets the existing paid
    # intent back, never a second physical dispatch.
    restarted = _cold(store)
    with pytest.raises(BudgetAdmissionError):
        restarted.begin_external_search(
            bank["item"]["work_item_id"],
            bank["lease"],
            policy=bank["policy"],
            independent_task=task,
            **request,
        )
    with pytest.raises(WorkConflictError):
        restarted.consume_external_search(
            first["operation_id"], budget_attempt_id=first["budget_attempt_id"]
        )
    assert _counts(restarted) == after_send
    assert restarted.get_external_search(first["operation_id"])["dispatch"] is not None
