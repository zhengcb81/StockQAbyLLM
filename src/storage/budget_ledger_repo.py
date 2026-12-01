"""Application-facing Q09 operations with a single budget unit of work."""

import sqlite3
from contextlib import AbstractContextManager, closing
from typing import Callable, Optional

from src.interfaces.quick_scan_work_values import (
    WorkConflictError,
    budget_policy_projection,
    cost_to_micros,
)
from src.interfaces.quick_scan_work_values import validate_safe_identifier as _safe
from src.interfaces.quick_scan_work_values import validate_transport_text as _safe_text
from src.interfaces.sqlite_reader import SQLiteReadConnection
from src.storage.attempt_repo import persist_response
from src.storage.budget_journal import (
    ReservationChecks,
    ensure_policy,
    record_outcome,
    reserve_attempt,
)
from src.storage.prepaid_quota_repo import configure_entitlements
from src.storage.work_schema_migrations import SchemaValidator


def read_budget_policy(connection: SQLiteReadConnection, policy_id: str) -> sqlite3.Row | None:
    row: sqlite3.Row | None = connection.execute(
        "SELECT * FROM quick_scan_budget_policy WHERE policy_id=?", (policy_id,)
    ).fetchone()
    return row


def validate_original_decision_policy(
    con: SQLiteReadConnection, policy: dict, physical: dict
) -> None:
    projected = budget_policy_projection(policy)
    stored = read_budget_policy(con, projected["policy_id"])
    if (
        stored is None
        or stored["policy_snapshot_sha256"] != projected["policy_snapshot_sha256"]
        or stored["policy_version"] != projected["policy_version"]
        or physical["budget_policy_id"] != projected["policy_id"]
        or physical["budget_currency"] != projected["currency"]
    ):
        raise ValueError("owner_work_deployment_policy_changed")
    route = projected["route_identity"].get(physical["route_id"])
    if (
        route is None
        or route["provider_config_ref"] != physical["route_provider"]
        or route["model"] != physical["model_requested"]
    ):
        raise ValueError("owner_work_deployment_route_changed")


def read_budget_status(
    connection: SQLiteReadConnection,
    policy_id: str,
    *,
    validate_legacy_schema: SchemaValidator,
    include_isolation: bool = False,
) -> dict:
    """Project the native fees without owning, replacing or settling any entry."""
    _safe(policy_id, "policy_id")
    policy = read_budget_policy(connection, policy_id)
    if policy is None:
        raise KeyError("unknown budget policy")
    totals = connection.execute(
        "SELECT COALESCE(SUM(CASE WHEN status='settled' THEN actual_cost_micros ELSE 0 END),0) "
        "AS spent,COALESCE(SUM(CASE WHEN status!='settled' THEN reserved_cost_micros ELSE 0 END),0) "
        "AS reserved,COALESCE(SUM(request_counted),0) AS requests,"
        "COALESCE(SUM(in_flight),0) AS in_flight,"
        "SUM(CASE WHEN status IN ('response_unpriced','failure_unpriced','outcome_uncertain') "
        "THEN 1 ELSE 0 END) AS unreconciled "
        "FROM quick_scan_budget_attempt WHERE policy_id=?",
        (policy_id,),
    ).fetchone()
    result = {
        "policy_id": policy["policy_id"],
        "policy_version": policy["policy_version"],
        "currency": policy["currency"],
        "max_cost_micros": policy["max_cost_micros"],
        "max_requests": policy["max_requests"],
        "spent_micros": totals["spent"],
        "reserved_micros": totals["reserved"],
        "requests": totals["requests"],
        "in_flight": totals["in_flight"],
        "unreconciled_attempts": totals["unreconciled"] or 0,
    }

    # The public read-only inspector explicitly supports historical
    # v18. Its verified schema predates quota/seal metadata. Missing
    # those capabilities does not settle or release any unknown fee.
    legacy_v18 = connection.execute("PRAGMA user_version").fetchone()[0] == 18
    if legacy_v18:
        validate_legacy_schema(connection, schema_version=18)
        quota = 0
        quota_accounts = []
    else:
        quota = connection.execute(
            "SELECT COUNT(*) FROM quick_scan_quota_proof p JOIN quick_scan_budget_attempt b USING(budget_attempt_id) WHERE b.policy_id=? AND b.status='response_unpriced'",
            (policy_id,),
        ).fetchone()[0]
        quota_accounts = [
            dict(row)
            for row in connection.execute(
                "SELECT r.account_group,SUM(COALESCE(p.actual_quota_micros,0)) AS used_quota_micros,SUM(CASE WHEN p.budget_attempt_id IS NULL THEN r.reserved_quota_micros ELSE 0 END) AS held_quota_micros FROM quick_scan_quota_reservation r JOIN quick_scan_budget_attempt b USING(budget_attempt_id) LEFT JOIN quick_scan_quota_proof p USING(budget_attempt_id) WHERE b.policy_id=? GROUP BY r.account_group",
                (policy_id,),
            )
        ]
    result["quota_accounted_attempts"] = quota
    result["blocking_unreconciled_attempts"] = result["unreconciled_attempts"] - quota
    result["cash_actual_complete"] = result["unreconciled_attempts"] == 0
    result["quota_accounts"] = quota_accounts
    if include_isolation:
        if legacy_v18:
            raise ValueError("budget_isolation_unavailable_for_legacy_schema")
        sealed = connection.execute(
            "SELECT COUNT(*) FROM quick_scan_budget_attempt b "
            "JOIN quick_scan_uncertain_seal s USING(budget_attempt_id) "
            "WHERE b.policy_id=? AND b.status='outcome_uncertain' "
            "AND b.in_flight=1 AND b.actual_cost_micros IS NULL",
            (policy_id,),
        ).fetchone()[0]
        result.update(
            sealed_unknown_attempts=sealed,
            effective_in_flight=result["in_flight"] - sealed,
            blocking_unreconciled_attempts=result["unreconciled_attempts"] - sealed - quota,
        )
    return result


class BudgetLedgerRepository:
    """Manage admission and settlement against one authoritative ledger."""

    def __init__(
        self,
        transaction: Callable[[], AbstractContextManager[sqlite3.Connection]],
        connect: Callable[[], sqlite3.Connection],
        now: Callable[[], float],
        checks: ReservationChecks,
    ) -> None:
        self.__transaction = transaction
        self.__connect = connect
        self.__now = now
        self.__checks = checks

    def configure_quick_scan_budget(self, policy: dict) -> dict:
        """Persist a secret-free budget/dispatch snapshot without resetting spend."""
        normalized = budget_policy_projection(policy)
        with self.__transaction() as connection:
            return ensure_policy(connection, normalized, now=self.__now())

    def configure_prepaid_search_quota(
        self, policy: dict, *, routes: list[dict], search_policy_sha256: str
    ) -> None:
        """Commit the cash limits and the prepaid entitlement as one policy."""
        normalized = budget_policy_projection(policy)
        with self.__transaction() as connection:
            registered_policy = ensure_policy(connection, normalized, now=self.__now())
            configure_entitlements(
                connection,
                registered_policy,
                routes=routes,
                search_policy_sha256=search_policy_sha256,
            )

    def reserve_budget_attempt(
        self,
        policy: dict,
        *,
        budget_attempt_id: str,
        route_id: str,
        provider: str,
        model_requested: str,
        quota_group: str,
        model_resolution: Optional[dict] = None,
        independent_task: Optional[dict] = None,
        company_request_scope=None,
    ) -> dict:
        """Atomically reserve cost, request count, and global/group/route slots."""
        normalized = budget_policy_projection(policy)
        with self.__transaction() as connection:
            now = self.__now()
            ensure_policy(connection, normalized, now=now)
            return self.reserve_in_transaction(
                connection,
                normalized_policy=normalized,
                budget_attempt_id=budget_attempt_id,
                work_attempt_id=None,
                route_id=route_id,
                provider=provider,
                model_requested=model_requested,
                quota_group=quota_group,
                now=now,
                model_resolution=model_resolution,
                independent_task=independent_task,
                company_request_scope=company_request_scope,
            )

    def reserve_in_transaction(
        self,
        connection: sqlite3.Connection,
        *,
        normalized_policy: dict,
        budget_attempt_id: str,
        work_attempt_id: str | None,
        route_id: str,
        provider: str,
        model_requested: str,
        quota_group: str,
        now: float,
        work_item_id: str | None = None,
        model_resolution: dict | None = None,
        independent_task: dict | None = None,
        company_request_scope=None,
    ) -> dict:
        return reserve_attempt(
            connection,
            checks=self.__checks,
            normalized_policy=normalized_policy,
            budget_attempt_id=budget_attempt_id,
            work_attempt_id=work_attempt_id,
            route_id=route_id,
            provider=provider,
            model_requested=model_requested,
            quota_group=quota_group,
            now=now,
            work_item_id=work_item_id,
            model_resolution=model_resolution,
            independent_task=independent_task,
            company_request_scope=company_request_scope,
        )

    def record_budget_outcome(
        self,
        budget_attempt_id: str,
        *,
        outcome: str,
        http_status_code: Optional[int],
        actual_cost: Optional[object] = None,
        cost_source_ref: Optional[str] = None,
        execution_receipt: Optional[dict] = None,
    ) -> dict:
        """Record transport completion; unknown charges remain reserved and pause admission."""
        actual_micros = (
            None
            if actual_cost is None
            else cost_to_micros(actual_cost, "actual_cost", allow_zero=True)
        )
        with self.__transaction() as connection:
            now = self.__now()
            if execution_receipt is not None:
                persist_response(
                    connection,
                    budget_attempt_id,
                    execution_receipt,
                    receipt_sha256=None,
                    now=now,
                )
            return record_outcome(
                connection,
                budget_attempt_id,
                outcome=outcome,
                http_status_code=http_status_code,
                now=now,
                actual_cost_micros=actual_micros,
                cost_source_ref=cost_source_ref,
            )

    def reconcile_budget_attempt(
        self,
        budget_attempt_id: str,
        *,
        resolved_outcome: str,
        actual_cost: object,
        cost_source_ref: str,
    ) -> dict:
        """Settle a retained reservation only after a verifiable provider cost/outcome."""
        if resolved_outcome not in {
            "completed",
            "confirmed_failure",
            "confirmed_not_sent",
        }:
            raise ValueError("invalid reconciled outcome")
        actual_micros = cost_to_micros(actual_cost, "actual_cost", allow_zero=True)
        if resolved_outcome == "confirmed_not_sent" and actual_micros != 0:
            raise ValueError("confirmed_not_sent must have zero cost")
        request_counted = 0 if resolved_outcome == "confirmed_not_sent" else 1
        source = _safe_text(cost_source_ref, "cost_source_ref", maximum=300)
        with self.__transaction() as connection:
            now = self.__now()
            row = connection.execute(
                "SELECT * FROM quick_scan_budget_attempt WHERE budget_attempt_id=?",
                (budget_attempt_id,),
            ).fetchone()
            if row is None:
                raise KeyError("unknown budget attempt")
            quota_proof = connection.execute(
                "SELECT 1 FROM quick_scan_quota_proof WHERE budget_attempt_id=?",
                (budget_attempt_id,),
            ).fetchone()
            if quota_proof is not None and resolved_outcome != "completed":
                raise WorkConflictError(
                    "observed prepaid response cannot be reclassified as not sent or failed"
                )
            if row["status"] == "settled":
                prior_terminal = connection.execute(
                    "SELECT terminal_outcome FROM quick_scan_budget_terminal "
                    "WHERE budget_attempt_id=?",
                    (budget_attempt_id,),
                ).fetchone()
                if (
                    prior_terminal is not None
                    and prior_terminal["terminal_outcome"] == resolved_outcome
                    and row["actual_cost_micros"] == actual_micros
                    and row["cost_source_ref"] == source
                    and row["request_counted"] == request_counted
                ):
                    return dict(row)
                raise WorkConflictError("budget attempt was already reconciled differently")
            prior_terminal = connection.execute(
                "SELECT terminal_outcome FROM quick_scan_budget_terminal "
                "WHERE budget_attempt_id=?",
                (budget_attempt_id,),
            ).fetchone()
            if prior_terminal is not None:
                raise WorkConflictError("budget attempt has an unexpected prior terminal outcome")
            connection.execute(
                "UPDATE quick_scan_budget_attempt SET status='settled',actual_cost_micros=?,"
                "request_counted=?,in_flight=0,cost_source_ref=?,completed_at=?,reconciled_at=? "
                "WHERE budget_attempt_id=?",
                (actual_micros, request_counted, source, now, now, budget_attempt_id),
            )
            connection.execute(
                "INSERT INTO quick_scan_budget_terminal "
                "(budget_attempt_id,terminal_outcome,settled_at) VALUES (?,?,?)",
                (budget_attempt_id, resolved_outcome, now),
            )
            return dict(
                connection.execute(
                    "SELECT * FROM quick_scan_budget_attempt WHERE budget_attempt_id=?",
                    (budget_attempt_id,),
                ).fetchone()
            )

    def count_route_in_flight_budget_attempts(self, policy_id: str, route_id: str) -> int:
        """Count active reservations for one route without exposing ledger SQL."""
        _safe(policy_id, "policy_id")
        _safe(route_id, "route_id")
        with closing(self.__connect()) as connection:
            if not connection.in_transaction:
                connection.execute("BEGIN")
            if (
                connection.execute(
                    "SELECT 1 FROM quick_scan_budget_policy WHERE policy_id=?", (policy_id,)
                ).fetchone()
                is None
            ):
                raise KeyError("unknown budget policy")
            row = connection.execute(
                "SELECT COUNT(*) FROM quick_scan_budget_attempt "
                "WHERE policy_id=? AND route_id=? AND in_flight=1",
                (policy_id, route_id),
            ).fetchone()
            return int(row[0] or 0)
