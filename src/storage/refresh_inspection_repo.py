"""Original budget, decision, and allocation data for a refresh preview."""

import json
from dataclasses import dataclass

from src.interfaces.sqlite_reader import SQLiteReadConnection
from src.storage.budget_journal import active_capacity
from src.storage.budget_ledger_repo import read_budget_policy
from src.storage.owner_decision_history_repo import read_native_owner_work_decision


@dataclass(frozen=True)
class RefreshBudgetPolicy:
    policy_snapshot_sha256: str
    max_in_flight_total: int
    max_cost_per_attempt_micros: int
    route_identity: dict
    quota_group_limits_json: str
    route_limits_json: str


def read_refresh_policy(
    connection: SQLiteReadConnection,
    policy_id: str,
    normalized: dict,
) -> RefreshBudgetPolicy:
    stored = read_budget_policy(connection, policy_id)
    if stored is None:
        raise ValueError("refresh_executor_policy_unavailable")
    contracts = stored["route_contracts_json"] if "route_contracts_json" in stored.keys() else None
    identities = (
        normalized["route_identity"]
        if not contracts
        else {key: contract["identity"] for key, contract in json.loads(contracts).items()}
    )
    return RefreshBudgetPolicy(
        policy_snapshot_sha256=stored["policy_snapshot_sha256"],
        max_in_flight_total=stored["max_in_flight_total"],
        max_cost_per_attempt_micros=stored["max_cost_per_attempt_micros"],
        route_identity=identities,
        quota_group_limits_json=stored["quota_group_limits_json"],
        route_limits_json=stored["route_limits_json"],
    )


def read_control_decision(
    connection: SQLiteReadConnection,
    *,
    work_item_id: str,
    decision_id: str,
) -> dict:
    row = connection.execute(
        "SELECT * FROM quick_scan_owner_work_decision WHERE decision_id=? AND work_item_id=?",
        (decision_id, work_item_id),
    ).fetchone()
    if row is None:
        raise ValueError("refresh_control_decision_missing")
    return read_native_owner_work_decision(connection, row)


def refresh_capacity(connection: SQLiteReadConnection, policy_id: str, group: str, route_id: str):
    tables = {
        row[0]
        for row in connection.execute(
            "SELECT name FROM sqlite_master WHERE name IN ('quick_scan_uncertain_seal','quick_scan_owner_continuation_cell')"
        )
    }
    risk = 0
    if "quick_scan_owner_continuation_cell" in tables:
        from src.utils.quick_scan_owner_budget_continuation import risk_hold_total

        risk = risk_hold_total(connection, policy_id)
    return (
        active_capacity(
            connection,
            policy_id,
            group,
            route_id,
            supports_seals="quick_scan_uncertain_seal" in tables,
        ),
        risk,
    )
