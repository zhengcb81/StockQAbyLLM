"""Original budget, decision, and allocation data for a refresh preview."""

from collections.abc import Iterable
from dataclasses import dataclass

from src.interfaces.sqlite_reader import SQLiteReadConnection
from src.storage.budget_ledger_repo import read_budget_policy
from src.storage.work_schema_base import SCHEMA_VERSION
from src.utils.quick_scan_known_outcome_journal import read_native_owner_work_decision


@dataclass(frozen=True)
class RefreshBudgetPolicy:
    policy_snapshot_sha256: str
    max_in_flight_total: int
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
    if (
        stored["policy_snapshot_sha256"] != normalized["policy_snapshot_sha256"]
        or stored["policy_version"] != normalized["policy_version"]
    ):
        raise ValueError("refresh_executor_policy_changed")
    comparisons = {
        k: normalized[k]
        for k in (
            "currency",
            "pricing_basis",
            "pricing_ref",
            "max_cost_micros",
            "max_requests",
            "max_cost_per_attempt_micros",
            "max_in_flight_total",
            "route_limits_json",
        )
    }
    comparisons["quota_group_limits_json"] = normalized["group_limits_json"]
    if any(stored[k] != v for k, v in comparisons.items()):
        raise ValueError("refresh_executor_policy_changed")

    return RefreshBudgetPolicy(
        policy_snapshot_sha256=stored["policy_snapshot_sha256"],
        max_in_flight_total=stored["max_in_flight_total"],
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


def require_current_exposure_layout(connection: SQLiteReadConnection) -> None:
    if connection.execute("PRAGMA user_version").fetchone()[0] != SCHEMA_VERSION:
        raise ValueError("owner_exposure_writer_schema_required")


def read_exposure_blockers(
    connection: SQLiteReadConnection,
    policy_id: str,
    retained_attempts: Iterable[str],
) -> int:
    refs = tuple(retained_attempts)
    marks = ",".join("?" for _ in refs)
    row = connection.execute(
        "SELECT COUNT(*) FROM quick_scan_budget_attempt WHERE policy_id=? "
        "AND status IN ('response_unpriced','failure_unpriced','outcome_uncertain') "
        "AND budget_attempt_id NOT IN (" + marks + ")",  # nosec B608 - placeholders only
        (policy_id, *refs),
    ).fetchone()
    return int(row[0])


def read_exposure_capacity(
    connection: SQLiteReadConnection,
    policy_id: str,
    quota_group: str,
    route_id: str,
) -> tuple[int, int, int]:
    row = connection.execute(
        "SELECT COALESCE(SUM(in_flight),0),"
        "COALESCE(SUM(CASE WHEN quota_group=? THEN in_flight ELSE 0 END),0),"
        "COALESCE(SUM(CASE WHEN route_id=? THEN in_flight ELSE 0 END),0) "
        "FROM quick_scan_budget_attempt WHERE policy_id=?",
        (quota_group, route_id, policy_id),
    ).fetchone()
    return int(row[0]), int(row[1]), int(row[2])


def continuation_cell_is_allocated(
    connection: SQLiteReadConnection,
    policy_id: str,
    cell_key: str,
) -> bool:
    return (
        connection.execute(
            "SELECT 1 FROM quick_scan_owner_continuation_cell WHERE policy_id=? AND cell_key=?",
            (policy_id, cell_key),
        ).fetchone()
        is not None
    )
