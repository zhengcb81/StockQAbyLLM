"""Q09 budget and capacity records within an existing ledger transaction."""

import json
import math
import sqlite3
import time
from contextlib import closing
from dataclasses import dataclass
from pathlib import Path
from typing import Callable, Optional, Protocol

from src.interfaces.quick_scan_owner_refresh import QuickScanOwnerRefreshPort
from src.interfaces.quick_scan_work_values import (
    BudgetAdmissionError,
    BudgetPolicyConflict,
    WorkConflictError,
    validate_safe_identifier as _safe,
    validate_transport_text as _safe_text,
)
from src.interfaces.sqlite_reader import SQLiteReadConnection
from src.storage.attempt_repo import freeze_resolution
from src.storage.uncertain_budget_repo import (
    STOPPED_ATTEMPT_PREDICATE,
    bind_dispatch_task,
    normalize_independent_task,
)
from src.utils.logger import get_package_logger

logger = get_package_logger(__name__)


class OwnerExposureCheck(Protocol):
    def __call__(
        self,
        connection: sqlite3.Connection,
        *,
        budget_attempt_id: str,
        work_attempt_id: str | None,
        policy_id: str,
        route_id: str,
        provider: str,
        model_requested: str,
        quota_group: str,
        now: float,
        work_item_id: str | None,
        owner_refresh: QuickScanOwnerRefreshPort | None = None,
    ) -> dict | None: ...


@dataclass(frozen=True)
class ReservationChecks:
    # Owner checks run while the budget reservation holds its native lock.

    read_binding: Callable[[sqlite3.Connection, str], dict | None]
    owner_exposure: OwnerExposureCheck
    risk_hold: Callable[[sqlite3.Connection, str], int]


def ensure_policy(
    connection: sqlite3.Connection,
    normalized: dict,
    *,
    now: float,
    update_existing: bool = False,
) -> dict:
    """Bootstrap a missing budget. Explicit configuration may revise future admissions."""
    contracts = json.dumps(normalized["route_contracts"], sort_keys=True, separators=(",", ":"))
    previous = connection.execute(
        "SELECT currency,route_contracts_json,policy_snapshot_sha256 FROM quick_scan_budget_policy WHERE policy_id=?",
        (normalized["policy_id"],),
    ).fetchone()
    if previous is not None:
        if previous["policy_snapshot_sha256"] == normalized["policy_snapshot_sha256"]:
            if previous["route_contracts_json"] is None:
                connection.execute(
                    "UPDATE quick_scan_budget_policy SET route_contracts_json=? WHERE policy_id=?",
                    (contracts, normalized["policy_id"]),
                )
                return normalized
            if previous["route_contracts_json"] == contracts:
                return normalized
        if not update_existing and (
            previous["policy_snapshot_sha256"] != normalized.get("legacy_metering_snapshot_sha256")
        ):
            # An old native snapshot can acquire its metering fields once, with
            # identical policy version, routes and monetary limits. Other revisions
            # still require configuration by the owner.
            return normalized
        if (
            previous["currency"] != normalized["currency"]
            and connection.execute(
                "SELECT 1 FROM quick_scan_budget_attempt WHERE policy_id=? LIMIT 1",
                (normalized["policy_id"],),
            ).fetchone()
        ):
            raise BudgetPolicyConflict("currency cannot change after budget attempts")
        unreconciled = connection.execute(
            "SELECT COUNT(*) FROM quick_scan_budget_attempt WHERE policy_id=? "
            "AND status IN ('response_unpriced','failure_unpriced','outcome_uncertain')",
            (normalized["policy_id"],),
        ).fetchone()[0]
        if unreconciled:
            logger.warning(
                "Revising budget policy %s to version %s (max_cost_micros=%d) while %d "
                "unreconciled attempt(s) remain conservatively reserved.",
                normalized["policy_id"],
                normalized["policy_version"],
                normalized["max_cost_micros"],
                unreconciled,
            )
    connection.execute(
        "INSERT INTO quick_scan_budget_policy (policy_id,policy_version,currency,"
        "pricing_basis,pricing_ref,max_cost_micros,max_requests,"
        "max_cost_per_attempt_micros,max_in_flight_total,quota_group_limits_json,"
        "route_limits_json,route_contracts_json,max_daily_utc_cost_micros,"
        "policy_snapshot_sha256,updated_at) "
        "VALUES (?,?,?,?,?,?,?,?,?,?,?,?,?,?,?) "
        "ON CONFLICT(policy_id) DO UPDATE SET policy_version=excluded.policy_version,"
        "currency=excluded.currency,pricing_basis=excluded.pricing_basis,"
        "pricing_ref=excluded.pricing_ref,max_cost_micros=excluded.max_cost_micros,"
        "max_requests=excluded.max_requests,"
        "max_cost_per_attempt_micros=excluded.max_cost_per_attempt_micros,"
        "max_in_flight_total=excluded.max_in_flight_total,"
        "quota_group_limits_json=excluded.quota_group_limits_json,"
        "route_limits_json=excluded.route_limits_json,route_contracts_json=excluded.route_contracts_json,"
        "max_daily_utc_cost_micros=excluded.max_daily_utc_cost_micros,"
        "policy_snapshot_sha256=excluded.policy_snapshot_sha256,updated_at=excluded.updated_at,"
        "policy_revision=quick_scan_budget_policy.policy_revision+1",
        (
            normalized["policy_id"],
            normalized["policy_version"],
            normalized["currency"],
            normalized["pricing_basis"],
            normalized["pricing_ref"],
            normalized["max_cost_micros"],
            normalized["max_requests"],
            normalized["max_cost_per_attempt_micros"],
            normalized["max_in_flight_total"],
            normalized["group_limits_json"],
            normalized["route_limits_json"],
            contracts,
            normalized.get("max_daily_utc_cost_micros"),
            normalized["policy_snapshot_sha256"],
            now,
        ),
    )
    return normalized


def current_budget_route(
    connection: SQLiteReadConnection,
    submitted: dict,
    route_id: str,
) -> sqlite3.Row:
    """Compare the actual charged route with the active policy inside the ledger transaction."""
    current: sqlite3.Row | None = connection.execute(
        "SELECT * FROM quick_scan_budget_policy WHERE policy_id=?", (submitted["policy_id"],)
    ).fetchone()
    if current is None:
        raise BudgetAdmissionError.for_rule("budget_policy_not_configured")
    if current["route_contracts_json"] is None:
        if current["policy_snapshot_sha256"] != submitted["policy_snapshot_sha256"]:
            raise BudgetAdmissionError.for_rule("budget_route_binding_unavailable")
        contracts = submitted["route_contracts"]
    else:
        contracts = json.loads(current["route_contracts_json"])
    actual = contracts.get(route_id)
    claimed = submitted["route_contracts"].get(route_id)
    if actual is None or claimed is None or actual["identity"] != claimed["identity"]:
        raise BudgetAdmissionError.for_rule("budget_route_not_in_policy")
    shared_terms = (
        ("currency",)
        if "external_tariff_sha256" in actual
        else ("currency", "pricing_basis", "pricing_ref")
    )
    if actual != claimed or any(current[key] != submitted[key] for key in shared_terms):
        raise BudgetAdmissionError.for_rule("budget_pricing_changed")
    if actual.get("external_request_cap_micros", 0) > current["max_cost_per_attempt_micros"]:
        raise BudgetAdmissionError.for_rule("budget_cost_limit")
    return current


def _utc_midnight_epoch(now_epoch: float) -> float:
    """Return UTC midnight epoch seconds for any finite POSIX timestamp (Windows-safe)."""
    if (
        isinstance(now_epoch, bool)
        or not isinstance(now_epoch, (int, float))
        or not math.isfinite(now_epoch)
    ):
        raise ValueError("invalid now_epoch")
    return float((int(math.floor(now_epoch)) // 86400) * 86400)


def daily_utc_spend_micros(
    connection: SQLiteReadConnection,
    *,
    now: float,
    currency: Optional[str] = None,
    policy_id: Optional[str] = None,
) -> int:
    """Sum settled actual cost + active/unpriced reservations within the current UTC day."""
    midnight = _utc_midnight_epoch(now)
    next_midnight = midnight + 86400.0
    row = connection.execute(
        "SELECT COALESCE(SUM(CASE WHEN status='settled' THEN COALESCE(actual_cost_micros, 0) "
        "ELSE COALESCE(reserved_cost_micros, 0) END), 0) "
        "FROM quick_scan_budget_attempt "
        "WHERE COALESCE(send_intent_at, created_at) >= ? "
        "AND COALESCE(send_intent_at, created_at) < ? "
        "AND (? IS NULL OR currency = ?) "
        "AND (? IS NULL OR policy_id = ?)",
        (midnight, next_midnight, currency, currency, policy_id, policy_id),
    ).fetchone()
    return int(row[0] or 0)


def read_daily_utc_spend_micros(
    db_path: Path | str,
    *,
    now_epoch: float | None = None,
    currency: Optional[str] = None,
    policy_id: Optional[str] = None,
) -> int:
    """Read today's UTC spend + pending reservations in micros without creating the DB."""
    path = Path(db_path)
    if not path.exists():
        return 0
    effective_now = time.time() if now_epoch is None else now_epoch
    uri = f"{path.resolve().as_uri()}?mode=ro"
    try:
        with closing(sqlite3.connect(uri, uri=True)) as connection:
            connection.execute("PRAGMA query_only=ON")
            has_table = connection.execute(
                "SELECT 1 FROM sqlite_master WHERE type='table' "
                "AND name='quick_scan_budget_attempt'"
            ).fetchone()
            if has_table is None:
                return 0
            return daily_utc_spend_micros(
                connection,
                now=effective_now,
                currency=currency,
                policy_id=policy_id,
            )
    except sqlite3.OperationalError:
        if not path.exists():
            return 0
        raise


def budget_totals(connection: SQLiteReadConnection, policy_id: str) -> sqlite3.Row:
    """Use the same recorded charges and pending reservations for admission and reporting."""
    row: sqlite3.Row = connection.execute(
        "SELECT COALESCE(SUM(CASE WHEN status='settled' THEN actual_cost_micros ELSE 0 END),0) "
        "AS spent,COALESCE(SUM(CASE WHEN status!='settled' THEN reserved_cost_micros ELSE 0 END),0) "
        "AS reserved,COALESCE(SUM(request_counted),0) AS requests,"
        "COALESCE(SUM(in_flight),0) AS in_flight,"
        "SUM(CASE WHEN status IN ('response_unpriced','failure_unpriced','outcome_uncertain') "
        "THEN 1 ELSE 0 END) AS unreconciled "
        "FROM quick_scan_budget_attempt WHERE policy_id=?",
        (policy_id,),
    ).fetchone()
    return row


STALE_UNCERTAIN_SLOT_SECONDS = 30.0
STALE_IN_FLIGHT_SLOT_SECONDS = 360.0


def active_capacity(
    connection: SQLiteReadConnection,
    policy_id: str,
    quota_group: str,
    route_id: str,
    *,
    supports_seals: bool = True,
    now: Optional[float] = None,
    stale_uncertain_seconds: float = STALE_UNCERTAIN_SLOT_SECONDS,
    stale_in_flight_seconds: float = STALE_IN_FLIGHT_SLOT_SECONDS,
) -> tuple[int, int, int]:
    """Read occupied slots after applying stopped-process receipts and stale-slot expiry."""
    exclusions: list[str] = []
    params: list[object] = [quota_group, route_id, policy_id]
    if supports_seals:
        exclusions.append(STOPPED_ATTEMPT_PREDICATE)
    if now is not None and stale_uncertain_seconds > 0:
        exclusions.append(
            "(status='outcome_uncertain' AND COALESCE(completed_at, send_intent_at, created_at) <= ?)"
        )
        params.append(now - stale_uncertain_seconds)
    if now is not None and stale_in_flight_seconds > 0:
        exclusions.append(
            "(status='in_flight' AND COALESCE(send_intent_at, created_at) <= ?)"
        )
        params.append(now - stale_in_flight_seconds)
    exclusion_sql = " OR ".join(exclusions) if exclusions else "0"
    row = connection.execute(
        "SELECT COUNT(*),COALESCE(SUM(quota_group=?),0),COALESCE(SUM(route_id=?),0) "
        "FROM quick_scan_budget_attempt WHERE policy_id=? AND in_flight=1 "
        f"AND NOT ({exclusion_sql})",  # nosec B608 - constant native predicates only
        tuple(params),
    ).fetchone()
    return row[0], row[1], row[2]


def reserve_attempt(
    connection: sqlite3.Connection,
    *,
    checks: ReservationChecks,
    normalized_policy: dict,
    budget_attempt_id: str,
    work_attempt_id: Optional[str],
    route_id: str,
    provider: str,
    model_requested: str,
    quota_group: str,
    now: float,
    model_resolution: Optional[dict] = None,
    work_item_id: Optional[str] = None,
    independent_task: Optional[dict] = None,
    company_request_scope=None,
    owner_refresh: Optional[QuickScanOwnerRefreshPort] = None,
) -> dict:
    _safe(budget_attempt_id, "budget_attempt_id")
    _check_company_request_scope(connection, company_request_scope, checks.read_binding)
    if work_attempt_id is not None:
        _safe(work_attempt_id, "work_attempt_id")
    route_id = _safe_text(route_id, "route_id", maximum=200)
    provider = _safe_text(provider, "provider", maximum=200)
    model_requested = _safe_text(model_requested, "model_requested", maximum=200)
    quota_group = _safe_text(quota_group, "quota_group", maximum=200)
    policy_id = normalized_policy["policy_id"]
    if connection.execute(
        "SELECT 1 FROM quick_scan_budget_attempt WHERE budget_attempt_id=? OR work_attempt_id=?",
        (budget_attempt_id, work_attempt_id),
    ).fetchone():
        raise WorkConflictError("budget attempt already reserved; inspect the original attempt")
    current = current_budget_route(connection, normalized_policy, route_id)
    route_identity = normalized_policy["route_identity"].get(route_id)
    if route_identity != {
        "quota_group": quota_group,
        "provider_config_ref": provider,
        "model": model_requested,
    }:
        raise BudgetAdmissionError.for_rule("budget_route_not_in_policy")
    task = normalize_independent_task(independent_task)
    if task is not None and work_attempt_id is not None:
        raise BudgetAdmissionError.for_rule("research_continuation_cannot_bind_owner_work")
    bind_dispatch_task(connection, policy_id, task)
    in_flight, group_active, route_active = active_capacity(
        connection, policy_id, quota_group, route_id, now=now
    )
    try:
        owner_projection = checks.owner_exposure(
            connection,
            budget_attempt_id=budget_attempt_id,
            work_attempt_id=work_attempt_id,
            policy_id=policy_id,
            route_id=route_id,
            provider=provider,
            model_requested=model_requested,
            quota_group=quota_group,
            now=now,
            work_item_id=work_item_id,
            owner_refresh=owner_refresh,
        )
    except ValueError as error:
        raise BudgetAdmissionError(str(error)) from error
    if owner_projection is not None and task is not None:
        raise BudgetAdmissionError.for_rule("owner_exposure_cannot_mix_research_task")
    try:
        extra_risk_hold = checks.risk_hold(connection, policy_id)
    except ValueError as error:
        raise BudgetAdmissionError(str(error)) from error
    route_contracts = (
        json.loads(current["route_contracts_json"])
        if current["route_contracts_json"] is not None
        else normalized_policy.get("route_contracts", {})
    )
    route_contract = route_contracts.get(route_id) or {}
    external_cap = route_contract.get("external_request_cap_micros")
    if isinstance(external_cap, int) and not isinstance(external_cap, bool) and external_cap > 0:
        attempt_reserve_micros = min(int(current["max_cost_per_attempt_micros"]), external_cap)
    else:
        attempt_reserve_micros = int(current["max_cost_per_attempt_micros"])
    totals = budget_totals(connection, policy_id)
    if (
        totals["spent"]
        + totals["reserved"]
        + extra_risk_hold
        + attempt_reserve_micros
        > current["max_cost_micros"]
    ):
        raise BudgetAdmissionError.for_rule("budget_cost_limit")
    if totals["requests"] >= current["max_requests"]:
        raise BudgetAdmissionError.for_rule("budget_request_limit")
    persisted_daily_cap = (
        current["max_daily_utc_cost_micros"]
        if "max_daily_utc_cost_micros" in current.keys()
        else None
    )
    submitted_daily_cap = normalized_policy.get("max_daily_utc_cost_micros")
    daily_caps = [cap for cap in (persisted_daily_cap, submitted_daily_cap) if cap is not None]
    effective_daily_cap = min(daily_caps) if daily_caps else None
    if effective_daily_cap is not None:
        daily_spent = daily_utc_spend_micros(
            connection,
            now=now,
            currency=current["currency"],
        )
        if daily_spent + attempt_reserve_micros > effective_daily_cap:
            raise BudgetAdmissionError.for_rule("daily_budget_exhausted")

    # Retain actual in-flight capacity. A sealed stopped process may release its slot.
    if in_flight >= current["max_in_flight_total"]:
        raise BudgetAdmissionError.for_rule("dispatch_global_capacity_full")
    group_limits = json.loads(current["quota_group_limits_json"])
    route_limits = json.loads(current["route_limits_json"])
    if quota_group not in group_limits or route_id not in route_limits:
        raise BudgetAdmissionError.for_rule("budget_route_limit_missing")
    if group_active >= group_limits[quota_group]:
        raise BudgetAdmissionError.for_rule("dispatch_quota_group_capacity_full")
    if route_active >= route_limits[route_id]:
        raise BudgetAdmissionError.for_rule("dispatch_route_capacity_full")
    connection.execute(
        "INSERT INTO quick_scan_budget_attempt (budget_attempt_id,work_attempt_id,policy_id,"
        "policy_version,route_id,provider,model_requested,quota_group,currency,pricing_basis,"
        "pricing_ref,reserved_cost_micros,actual_cost_micros,request_counted,in_flight,status,"
        "created_at,send_intent_at) VALUES (?,?,?,?,?,?,?,?,?,?,?, ?,NULL,1,1,'in_flight',?,?)",
        (
            budget_attempt_id,
            work_attempt_id,
            policy_id,
            current["policy_version"],
            route_id,
            provider,
            model_requested,
            quota_group,
            current["currency"],
            current["pricing_basis"],
            current["pricing_ref"],
            attempt_reserve_micros,
            now,
            now,
        ),
    )
    if task is not None:
        connection.execute(
            "INSERT INTO quick_scan_research_attempt VALUES (?,?,?)",
            (budget_attempt_id, policy_id, task["task_id"]),
        )
    if work_attempt_id is None:
        freeze_resolution(
            connection,
            budget_attempt_id,
            model_requested,
            model_resolution,
            budget_only=True,
            now=now,
        )
    return dict(
        connection.execute(
            "SELECT * FROM quick_scan_budget_attempt WHERE budget_attempt_id=?",
            (budget_attempt_id,),
        ).fetchone()
    )


def record_outcome(
    connection: sqlite3.Connection,
    budget_attempt_id: str,
    *,
    outcome: str,
    http_status_code: Optional[int],
    now: float,
    actual_cost_micros: Optional[int] = None,
    cost_source_ref: Optional[str] = None,
) -> dict:
    row = connection.execute(
        "SELECT * FROM quick_scan_budget_attempt WHERE budget_attempt_id=?",
        (budget_attempt_id,),
    ).fetchone()
    if row is None:
        raise KeyError("unknown budget attempt")
    if outcome not in {"confirmed_failure", "response_available", "unknown"}:
        raise ValueError("invalid budget attempt outcome")
    if http_status_code is not None and (
        type(http_status_code) is not int or not 100 <= http_status_code <= 599
    ):
        raise ValueError("invalid http_status_code")
    if outcome == "response_available" and (
        http_status_code is None or not 200 <= http_status_code < 300
    ):
        raise ValueError("successful outcome requires a 2xx response")
    if outcome == "confirmed_failure" and (
        http_status_code is None or not 400 <= http_status_code <= 599
    ):
        raise ValueError("confirmed failure requires a received error response")
    if actual_cost_micros is not None:
        if type(actual_cost_micros) is not int or actual_cost_micros < 0:
            raise ValueError("invalid actual cost")
        if not cost_source_ref:
            raise ValueError("exact actual cost requires a source reference")
        cost_source_ref = _safe_text(cost_source_ref, "cost_source_ref", maximum=300)
    if actual_cost_micros is not None and (outcome != "unknown" or http_status_code is not None):
        status = "settled"
        in_flight = 0
        reconciled_at = now
    else:
        reconciled_at = None
        if outcome == "unknown" and http_status_code is None:
            status = "outcome_uncertain"
            in_flight = 1
        elif outcome == "response_available":
            status = "response_unpriced"
            in_flight = 0
        else:
            status = "failure_unpriced"
            in_flight = 0
    expected_cost = actual_cost_micros if status == "settled" else None
    expected_source = cost_source_ref if status == "settled" else None
    if row["status"] != "in_flight":
        terminal_matches = True
        if row["status"] == "settled":
            prior_terminal = connection.execute(
                "SELECT terminal_outcome FROM quick_scan_budget_terminal "
                "WHERE budget_attempt_id=?",
                (budget_attempt_id,),
            ).fetchone()
            expected_terminal = {
                "response_available": "completed",
                "confirmed_failure": "confirmed_failure",
                "unknown": "unknown",
            }[outcome]
            terminal_matches = (
                prior_terminal is not None
                and prior_terminal["terminal_outcome"] == expected_terminal
            )
        if (
            row["status"] == status
            and row["in_flight"] == in_flight
            and row["http_status_code"] == http_status_code
            and row["actual_cost_micros"] == expected_cost
            and row["cost_source_ref"] == expected_source
            and terminal_matches
        ):
            return dict(row)
        raise WorkConflictError("budget attempt already has a different outcome")
    connection.execute(
        "UPDATE quick_scan_budget_attempt SET status=?,in_flight=?,http_status_code=?,"
        "actual_cost_micros=?,cost_source_ref=?,completed_at=?,reconciled_at=? "
        "WHERE budget_attempt_id=? AND status='in_flight'",
        (
            status,
            in_flight,
            http_status_code,
            expected_cost,
            expected_source,
            now,
            reconciled_at,
            budget_attempt_id,
        ),
    )
    if status == "settled":
        terminal_outcome = {
            "response_available": "completed",
            "confirmed_failure": "confirmed_failure",
            "unknown": "unknown",
        }[outcome]
        connection.execute(
            "INSERT INTO quick_scan_budget_terminal "
            "(budget_attempt_id,terminal_outcome,settled_at) VALUES (?,?,?)",
            (budget_attempt_id, terminal_outcome, now),
        )
    return dict(
        connection.execute(
            "SELECT * FROM quick_scan_budget_attempt WHERE budget_attempt_id=?",
            (budget_attempt_id,),
        ).fetchone()
    )


def attempt_failure_is_settled(
    connection: SQLiteReadConnection, attempt_id: str, *, allow_unmetered: bool = False
) -> bool:
    """Check the original single or pack charge, including pre-budget work."""
    row = connection.execute(
        "SELECT b.status,b.in_flight,t.terminal_outcome FROM quick_scan_budget_attempt b "
        "LEFT JOIN quick_scan_budget_terminal t USING(budget_attempt_id) "
        "LEFT JOIN quick_scan_question_pack_send s USING(budget_attempt_id) "
        "LEFT JOIN quick_scan_question_pack_member m ON m.pack_id=s.pack_id "
        "WHERE b.work_attempt_id=? OR m.attempt_id=? LIMIT 1",
        (attempt_id, attempt_id),
    ).fetchone()
    if row is None:
        return allow_unmetered
    if row["status"] == "settled" and row["terminal_outcome"] == "confirmed_failure":
        return True
    if (
        row["status"] == "settled"
        and row["in_flight"] == 0
        and row["terminal_outcome"] == "completed"
    ):
        att = connection.execute(
            "SELECT phase,failure_category FROM attempt WHERE attempt_id=?",
            (attempt_id,),
        ).fetchone()
        if (
            att is not None
            and att["phase"] == "confirmed_failure"
            and att["failure_category"] == "checkpoint_rejected_or_lost"
        ):
            return True
    return False


def company_request_count(connection, work_ids):
    encoded_ids = json.dumps(list(work_ids))
    return connection.execute(
        "SELECT COUNT(DISTINCT b.budget_attempt_id) FROM quick_scan_budget_attempt b "
        "LEFT JOIN attempt a ON a.attempt_id=b.work_attempt_id "
        "LEFT JOIN quick_scan_question_pack_send s ON s.budget_attempt_id=b.budget_attempt_id "
        "LEFT JOIN quick_scan_question_pack_member m ON m.pack_id=s.pack_id "
        "WHERE b.request_counted=1 "
        "AND (a.work_item_id IN (SELECT value FROM json_each(?)) "
        "OR m.work_item_id IN (SELECT value FROM json_each(?)))",
        (encoded_ids, encoded_ids),
    ).fetchone()[0]


def _check_company_request_scope(connection, scope, read_binding):
    if scope is None:
        return
    work_ids, cap = scope
    if (
        not isinstance(work_ids, (list, tuple))
        or not work_ids
        or len(set(work_ids)) != len(work_ids)
        or type(cap) is not int
        or cap < 1
    ):
        raise ValueError("original_company_request_scope_required")
    for wid in work_ids:
        binding = read_binding(connection, wid)
        if (
            binding is None
            or binding["binding"]["protocol"] != "stockqa.owner_refresh_binding/5.0.0"
        ):
            raise ValueError("original_company_ordered_binding_required")
    if company_request_count(connection, work_ids) >= cap:
        raise BudgetAdmissionError.for_rule("shared_company_model_request_cap_reached")
