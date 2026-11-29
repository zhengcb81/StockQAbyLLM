"""Native SQLite proofs for the Q09 budget unit of work."""

import sqlite3

import pytest

from src.utils.quick_scan_refresh_inspect import ReadOnlyWorkView
from src.utils.quick_scan_work_store import (
    BudgetAdmissionError,
    QuickScanWorkStore,
    WorkConflictError,
)
from tests.unit.test_quick_scan_budget import _policy, _reserve


def test_reserve_configures_policy_and_acquires_permit_in_one_transaction(tmp_path, monkeypatch):
    path = tmp_path / "ledger.sqlite"
    writer = QuickScanWorkStore(path)
    statements = []
    connect = sqlite3.connect

    def trace(*args, **kwargs):
        connection = connect(*args, **kwargs)
        connection.set_trace_callback(statements.append)
        return connection

    monkeypatch.setattr(sqlite3, "connect", trace)
    attempt = _reserve(writer, _policy(), "DISPATCH_owner")
    assert attempt["status"] == "in_flight"
    control = [sql.upper() for sql in statements if sql.upper() in ("BEGIN IMMEDIATE", "COMMIT")]
    assert control == ["BEGIN IMMEDIATE", "COMMIT"]


def test_refused_permit_rolls_back_policy_and_preserves_original_paid_history(tmp_path):
    path = tmp_path / "ledger.sqlite"
    writer = QuickScanWorkStore(path)
    policy = _policy()
    updated = _policy(policy_version="q09-fixture@v2", max_cost=20)
    attempt_id = "DISPATCH_original"
    _reserve(writer, policy, attempt_id)
    writer.reconcile_budget_attempt(
        attempt_id,
        resolved_outcome="completed",
        actual_cost=1.25,
        cost_source_ref="original-provider-invoice",
    )
    before = path.read_bytes()
    cold = ReadOnlyWorkView(path)
    prior = cold.get_quick_scan_budget_status(policy["policy_id"])
    with pytest.raises(BudgetAdmissionError, match="budget_route_not_in_policy"):
        writer.reserve_budget_attempt(
            updated,
            budget_attempt_id="DISPATCH_refused",
            route_id="missing-in-policy",
            provider="provider-a1",
            model_requested="fixture-a",
            quota_group="A",
        )
    assert path.read_bytes() == before
    reopened = ReadOnlyWorkView(path).get_quick_scan_budget_status(policy["policy_id"])
    assert reopened == prior
    assert reopened["spent_micros"] == 1_250_000
    assert reopened["reserved_micros"] == 0
    with pytest.raises(WorkConflictError, match="already reconciled differently"):
        writer.reconcile_budget_attempt(
            attempt_id,
            resolved_outcome="confirmed_not_sent",
            actual_cost=0,
            cost_source_ref="rewritten-invoice",
        )
    assert path.read_bytes() == before
