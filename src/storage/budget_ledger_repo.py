"""Application-facing Q09 operations with a single budget unit of work."""

import inspect
import sqlite3
from contextlib import AbstractContextManager, closing
from typing import Callable, Optional

from src.interfaces.quick_scan_owner_refresh import QuickScanOwnerRefreshPort
from src.interfaces.quick_scan_work_values import (
    WorkConflictError,
    budget_policy_projection,
    cost_to_micros,
    validate_safe_identifier as _safe,
    validate_transport_text as _safe_text,
)
from src.interfaces.sqlite_reader import SQLiteReadConnection
from src.storage.attempt_repo import persist_response
from src.storage.budget_journal import (
    STALE_IN_FLIGHT_SLOT_SECONDS,
    STALE_UNCERTAIN_SLOT_SECONDS,
    ReservationChecks,
    active_capacity,
    budget_totals,
    current_budget_route,
    daily_utc_spend_micros as daily_utc_spend_micros,
    ensure_policy,
    read_daily_utc_spend_micros as read_daily_utc_spend_micros,
    record_outcome,
    reserve_attempt,
)
from src.storage.prepaid_quota_repo import configure_entitlements
from src.storage.work_item_repo import append_work_event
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
    totals = budget_totals(connection, policy_id)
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
        if "audit_records" in inspect.signature(validate_legacy_schema).parameters:
            validate_legacy_schema(connection, schema_version=18, audit_records=False)
        else:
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

    def configure_quick_scan_budget(self, policy: dict, *, update_existing: bool = True) -> dict:
        """Persist a secret-free budget/dispatch snapshot without resetting spend."""
        normalized = budget_policy_projection(policy)
        with self.__transaction() as connection:
            return ensure_policy(
                connection, normalized, now=self.__now(), update_existing=update_existing
            )

    def configure_prepaid_search_quota(
        self,
        policy: dict,
        *,
        routes: list[dict],
        search_policy_sha256: str,
        update_existing: bool = True,
    ) -> None:
        """Commit the cash limits and the prepaid entitlement as one policy."""
        normalized = budget_policy_projection(policy)
        with self.__transaction() as connection:
            ensure_policy(connection, normalized, now=self.__now(), update_existing=update_existing)
            for route in routes:
                current = current_budget_route(connection, normalized, route["route_id"])
                configure_entitlements(
                    connection,
                    {**normalized, "policy_version": current["policy_version"]},
                    routes=[route],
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
        owner_refresh: Optional[QuickScanOwnerRefreshPort] = None,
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
                owner_refresh=owner_refresh,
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
        owner_refresh: Optional[QuickScanOwnerRefreshPort] = None,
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
            owner_refresh=owner_refresh,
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
        """Record transport completion. An unknown charge retains its own reservation."""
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

    def original_refusal_cost_pending(
        self, policy_id: str, receipt_sha256: str, budget_only_id: str | None
    ) -> bool:
        """Find an unpriced refusal for this policy and original physical send."""
        with closing(self.__connect()) as connection:
            row = connection.execute(
                "SELECT 1 FROM quick_scan_budget_attempt b "
                "LEFT JOIN attempt a ON a.attempt_id=b.work_attempt_id "
                "LEFT JOIN quick_scan_question_pack_send s USING(budget_attempt_id) "
                "LEFT JOIN quick_scan_question_pack_outcome p USING(pack_id) "
                "WHERE b.policy_id=? AND b.status='failure_unpriced' AND "
                "(b.budget_attempt_id=? OR a.receipt_sha256=? OR p.receipt_sha256=?) LIMIT 1",
                (policy_id, budget_only_id, receipt_sha256, receipt_sha256),
            ).fetchone()
        return row is not None

    def reconcile_stale_in_flight_attempts(
        self,
        *,
        policy_id: Optional[str] = None,
        stale_uncertain_seconds: float = STALE_UNCERTAIN_SLOT_SECONDS,
        stale_in_flight_seconds: float = STALE_IN_FLIGHT_SLOT_SECONDS,
        cost_by_route_usd: Optional[dict[str, float]] = None,
        default_cost_usd: float = 0.0,
        cost_source_prefix: str = "auto_reconcile_stale_timeout",
    ) -> list[dict]:
        """Settle timed-out outcome_uncertain or orphaned in_flight attempts past their TTL.

        Frees permanently dead concurrency slots and phantom per-attempt reservations while
        preserving full audit trails in ``quick_scan_budget_terminal``. Never modifies rows
        that carry an explicit research seal or observed prepaid quota proof.
        """
        if policy_id is not None:
            _safe(policy_id, "policy_id")
        if (
            isinstance(stale_uncertain_seconds, bool)
            or not isinstance(stale_uncertain_seconds, (int, float))
            or stale_uncertain_seconds < 0
        ):
            raise ValueError("stale_uncertain_seconds must be non-negative")
        if (
            isinstance(stale_in_flight_seconds, bool)
            or not isinstance(stale_in_flight_seconds, (int, float))
            or stale_in_flight_seconds < 0
        ):
            raise ValueError("stale_in_flight_seconds must be non-negative")
        prefix = _safe_text(cost_source_prefix, "cost_source_prefix", maximum=180)
        route_costs = dict(cost_by_route_usd or {})
        default_micros = cost_to_micros(default_cost_usd, "default_cost_usd", allow_zero=True)

        with self.__transaction() as connection:
            now = self.__now()
            tables = {
                row[0]
                for row in connection.execute(
                    "SELECT name FROM sqlite_master WHERE type='table' "
                    "AND name IN ('quick_scan_uncertain_seal','quick_scan_quota_proof',"
                    "'quick_scan_external_operation','quick_scan_external_dispatch')"
                ).fetchall()
            }
            exclusions = [
                "b.budget_attempt_id NOT IN (SELECT budget_attempt_id FROM quick_scan_budget_terminal)"
            ]
            if "quick_scan_uncertain_seal" in tables:
                exclusions.append(
                    "b.budget_attempt_id NOT IN (SELECT budget_attempt_id FROM quick_scan_uncertain_seal)"
                )
            if "quick_scan_quota_proof" in tables:
                exclusions.append(
                    "b.budget_attempt_id NOT IN (SELECT budget_attempt_id FROM quick_scan_quota_proof)"
                )
            uncertain_cutoff = now - float(stale_uncertain_seconds)
            in_flight_cutoff = now - float(stale_in_flight_seconds)
            unsent_external_cutoff = now - min(60.0, float(stale_in_flight_seconds))
            reconciled: list[dict] = []
            # Release pre-dispatch external search reservations that aborted before
            # writing quick_scan_external_dispatch (guaranteed zero HTTP sent, $0 cost).
            if {"quick_scan_external_operation", "quick_scan_external_dispatch"} <= tables:
                unsent_rows = connection.execute(
                    "SELECT b.budget_attempt_id, b.policy_id, b.route_id, b.quota_group, "
                    "b.reserved_cost_micros, b.created_at "
                    "FROM quick_scan_budget_attempt b "
                    "JOIN quick_scan_external_operation o ON o.budget_attempt_id = b.budget_attempt_id "
                    "LEFT JOIN quick_scan_external_dispatch d ON d.operation_id = o.operation_id "
                    "WHERE b.in_flight=1 AND b.status='in_flight' "
                    "AND d.operation_id IS NULL "
                    "AND (? IS NULL OR b.policy_id=?) "
                    f"AND {' AND '.join(exclusions)} "  # nosec B608 - constant native predicates only
                    "AND b.created_at <= ? "
                    "ORDER BY b.created_at ASC",
                    (policy_id, policy_id, unsent_external_cutoff),
                ).fetchall()
                for row in unsent_rows:
                    attempt_id = row["budget_attempt_id"]
                    age_seconds = max(0.0, now - float(row["created_at"]))
                    source_ref = _safe_text(
                        f"{prefix}:unsent_external_abandoned:age_{int(age_seconds)}s",
                        "cost_source_ref",
                        maximum=300,
                    )
                    changed = connection.execute(
                        "UPDATE quick_scan_budget_attempt SET status='settled',actual_cost_micros=0,"
                        "request_counted=0,in_flight=0,cost_source_ref=?,"
                        "completed_at=COALESCE(completed_at,?),reconciled_at=? "
                        "WHERE budget_attempt_id=? AND status='in_flight' AND in_flight=1",
                        (source_ref, now, now, attempt_id),
                    )
                    if changed.rowcount != 1:
                        continue
                    connection.execute(
                        "INSERT INTO quick_scan_budget_terminal "
                        "(budget_attempt_id,terminal_outcome,settled_at) VALUES (?,?,?)",
                        (attempt_id, "confirmed_failure", now),
                    )
                    reconciled.append(
                        {
                            "budget_attempt_id": attempt_id,
                            "policy_id": row["policy_id"],
                            "route_id": row["route_id"],
                            "quota_group": row["quota_group"],
                            "prior_status": "in_flight",
                            "released_reserved_micros": int(row["reserved_cost_micros"]),
                            "actual_cost_micros": 0,
                            "age_seconds": round(age_seconds, 1),
                            "cost_source_ref": source_ref,
                            "work_item_reset": False,
                        }
                    )
            rows = connection.execute(
                "SELECT b.budget_attempt_id, b.work_attempt_id, b.policy_id, b.route_id, b.quota_group, b.status, "
                "b.reserved_cost_micros, b.created_at, b.send_intent_at, b.completed_at "
                "FROM quick_scan_budget_attempt b "
                "WHERE b.in_flight=1 "
                "AND (? IS NULL OR b.policy_id=?) "
                f"AND {' AND '.join(exclusions)} "  # nosec B608 - constant native predicates only
                "AND ("
                "(b.status='outcome_uncertain' AND COALESCE(b.completed_at, b.send_intent_at, b.created_at) <= ?) "
                "OR (b.status='in_flight' AND COALESCE(b.send_intent_at, b.created_at) <= ?)"
                ") ORDER BY b.created_at ASC",
                (policy_id, policy_id, uncertain_cutoff, in_flight_cutoff),
            ).fetchall()
            for row in rows:
                attempt_id = row["budget_attempt_id"]
                work_attempt_id = row["work_attempt_id"]
                route_id = row["route_id"]
                prior_status = row["status"]
                ref_ts = (
                    row["completed_at"]
                    if prior_status == "outcome_uncertain" and row["completed_at"] is not None
                    else (row["send_intent_at"] or row["created_at"])
                )
                age_seconds = max(0.0, now - float(ref_ts))
                if route_id in route_costs:
                    actual_micros = cost_to_micros(
                        route_costs[route_id], "route_cost_usd", allow_zero=True
                    )
                else:
                    actual_micros = default_micros
                source_ref = _safe_text(
                    f"{prefix}:{prior_status}:age_{int(age_seconds)}s",
                    "cost_source_ref",
                    maximum=300,
                )
                changed = connection.execute(
                    "UPDATE quick_scan_budget_attempt SET status='settled',actual_cost_micros=?,"
                    "request_counted=1,in_flight=0,cost_source_ref=?,"
                    "completed_at=COALESCE(completed_at,?),reconciled_at=? "
                    "WHERE budget_attempt_id=? AND status IN ('in_flight','outcome_uncertain') "
                    "AND in_flight=1",
                    (actual_micros, source_ref, now, now, attempt_id),
                )
                if changed.rowcount != 1:
                    continue
                connection.execute(
                    "INSERT INTO quick_scan_budget_terminal "
                    "(budget_attempt_id,terminal_outcome,settled_at) VALUES (?,?,?)",
                    (attempt_id, "confirmed_failure", now),
                )
                work_item_reset = False
                if work_attempt_id is not None:
                    connection.execute(
                        "UPDATE attempt SET phase='confirmed_failure',"
                        "completed_at=COALESCE(completed_at,?) "
                        "WHERE attempt_id=? AND phase IN ('uncertain','send_intent')",
                        (now, work_attempt_id),
                    )
                    linked = connection.execute(
                        "SELECT w.work_item_id, w.lease_epoch FROM work_item w "
                        "WHERE w.status='uncertain' AND w.uncertain_attempt_id=?",
                        (work_attempt_id,),
                    ).fetchone()
                    if linked is not None:
                        connection.execute(
                            "UPDATE work_item SET status='pending',uncertain_attempt_id=NULL,"
                            "lease_token=NULL,lease_expires_at=NULL,updated_at=? "
                            "WHERE work_item_id=? AND status='uncertain' AND uncertain_attempt_id=?",
                            (now, linked["work_item_id"], work_attempt_id),
                        )
                        append_work_event(
                            connection,
                            linked["work_item_id"],
                            "auto_reconcile_stale_timeout",
                            linked["lease_epoch"],
                            now,
                            attempt_id=work_attempt_id,
                            old="uncertain",
                            new="pending",
                        )
                        work_item_reset = True
                reconciled.append(
                    {
                        "budget_attempt_id": attempt_id,
                        "policy_id": row["policy_id"],
                        "route_id": route_id,
                        "quota_group": row["quota_group"],
                        "prior_status": prior_status,
                        "released_reserved_micros": int(row["reserved_cost_micros"]),
                        "actual_cost_micros": actual_micros,
                        "age_seconds": round(age_seconds, 1),
                        "cost_source_ref": source_ref,
                        "work_item_reset": work_item_reset,
                    }
                )

            # Also recover stale work_item rows left behind by crashed processes or
            # already-settled/failed uncertain attempts so delivery and re-dispatch unblock.
            work_tables = {
                row[0]
                for row in connection.execute(
                    "SELECT name FROM sqlite_master WHERE type='table' "
                    "AND name IN ('work_item','attempt','work_event')"
                ).fetchall()
            }
            if {"work_item", "attempt", "work_event"} <= work_tables:
                expired_leases = connection.execute(
                    "SELECT w.work_item_id, w.lease_epoch FROM work_item w "
                    "WHERE w.status='leased' AND w.lease_expires_at IS NOT NULL "
                    "AND w.lease_expires_at <= ? "
                    "AND NOT EXISTS ("
                    "SELECT 1 FROM attempt a JOIN quick_scan_budget_attempt b "
                    "ON b.work_attempt_id = a.attempt_id "
                    "WHERE a.work_item_id = w.work_item_id AND b.in_flight = 1"
                    ")",
                    (now,),
                ).fetchall()
                for item in expired_leases:
                    changed = connection.execute(
                        "UPDATE work_item SET status='pending',lease_token=NULL,"
                        "lease_expires_at=NULL,updated_at=? "
                        "WHERE work_item_id=? AND status='leased' AND lease_expires_at <= ?",
                        (now, item["work_item_id"], now),
                    )
                    if changed.rowcount == 1:
                        append_work_event(
                            connection,
                            item["work_item_id"],
                            "auto_reclaim_expired_lease",
                            item["lease_epoch"],
                            now,
                            old="leased",
                            new="pending",
                        )

                # Close orphaned attempts left on already-pending work items so re-dispatch
                # does not trip WorkConflictError("previous attempt is unresolved"):
                # 1) Unsent prepared attempts (never reached send_intent or budget ledger).
                connection.execute(
                    "UPDATE attempt SET phase='abandoned_unsent',"
                    "completed_at=COALESCE(completed_at,?) "
                    "WHERE phase='prepared' AND send_intent_at IS NULL "
                    "AND work_item_id IN (SELECT work_item_id FROM work_item WHERE status='pending') "
                    "AND attempt_id NOT IN ("
                    "SELECT work_attempt_id FROM quick_scan_budget_attempt "
                    "WHERE work_attempt_id IS NOT NULL"
                    ")",
                    (now,),
                )
                # 2) Send-intent / uncertain attempts whose budget row is already settled as
                # confirmed_failure with no recorded provider response.
                has_attempt_resp = (
                    connection.execute(
                        "SELECT 1 FROM sqlite_master WHERE type='table' "
                        "AND name='quick_scan_attempt_response'"
                    ).fetchone()
                    is not None
                )
                resp_exclusion = (
                    "AND attempt_id NOT IN (SELECT attempt_id FROM quick_scan_attempt_response) "
                    if has_attempt_resp
                    else ""
                )
                connection.execute(
                    "UPDATE attempt SET phase='confirmed_failure',"
                    "completed_at=COALESCE(completed_at,?) "
                    "WHERE phase IN ('send_intent','uncertain') "
                    "AND work_item_id IN (SELECT work_item_id FROM work_item WHERE status='pending') "
                    "AND attempt_id IN ("
                    "SELECT b.work_attempt_id FROM quick_scan_budget_attempt b "
                    "JOIN quick_scan_budget_terminal t ON t.budget_attempt_id = b.budget_attempt_id "
                    "WHERE b.work_attempt_id IS NOT NULL AND b.status='settled' "
                    "AND b.in_flight=0 AND b.http_status_code IS NULL "
                    "AND t.terminal_outcome='confirmed_failure'"
                    ") "
                    + resp_exclusion,
                    (now,),
                )
                # 3) Orphaned response_available attempts on already-pending work items
                # where checkpoint saving never persisted (e.g. preflight rejection or
                # mid-checkpoint crash followed by lease expiry) and no delivery or
                # in-flight budget reservation exists. Leaving phase='response_available'
                # permanently bricks future re-dispatch with WorkConflictError.
                existing_tables = {
                    row[0]
                    for row in connection.execute(
                        "SELECT name FROM sqlite_master WHERE type='table' "
                        "AND name IN ('answer_checkpoint','quick_scan_result_delivery',"
                        "'quick_scan_question_pack_member')"
                    ).fetchall()
                }
                orphan_guards = []
                if "answer_checkpoint" in existing_tables:
                    orphan_guards.append(
                        "AND work_item_id NOT IN (SELECT work_item_id FROM answer_checkpoint)"
                    )
                if "quick_scan_result_delivery" in existing_tables:
                    orphan_guards.append(
                        "AND work_item_id NOT IN "
                        "(SELECT work_item_id FROM quick_scan_result_delivery)"
                    )
                if "quick_scan_question_pack_member" in existing_tables:
                    orphan_guards.append(
                        "AND attempt_id NOT IN "
                        "(SELECT attempt_id FROM quick_scan_question_pack_member)"
                    )
                connection.execute(
                    "UPDATE attempt SET phase='confirmed_failure',"
                    "failure_category=COALESCE(failure_category,'checkpoint_rejected_or_lost'),"
                    "completed_at=COALESCE(completed_at,?) "
                    "WHERE phase='response_available' "
                    "AND work_item_id IN (SELECT work_item_id FROM work_item WHERE status='pending') "
                    "AND attempt_id NOT IN ("
                    "SELECT work_attempt_id FROM quick_scan_budget_attempt "
                    "WHERE work_attempt_id IS NOT NULL AND in_flight=1"
                    ") "
                    + " ".join(orphan_guards),
                    (now,),
                )

                orphaned_uncertain = connection.execute(
                    "SELECT w.work_item_id, w.lease_epoch, w.uncertain_attempt_id "
                    "FROM work_item w "
                    "WHERE w.status='uncertain' AND w.uncertain_attempt_id IS NOT NULL "
                    "AND w.updated_at <= ? "
                    "AND NOT EXISTS ("
                    "SELECT 1 FROM quick_scan_budget_attempt b "
                    "WHERE b.work_attempt_id = w.uncertain_attempt_id AND b.in_flight = 1"
                    ")",
                    (uncertain_cutoff,),
                ).fetchall()
                for item in orphaned_uncertain:
                    connection.execute(
                        "UPDATE attempt SET phase='confirmed_failure',"
                        "completed_at=COALESCE(completed_at,?) "
                        "WHERE attempt_id=? AND phase IN ('uncertain','send_intent')",
                        (now, item["uncertain_attempt_id"]),
                    )
                    changed = connection.execute(
                        "UPDATE work_item SET status='pending',uncertain_attempt_id=NULL,"
                        "lease_token=NULL,lease_expires_at=NULL,updated_at=? "
                        "WHERE work_item_id=? AND status='uncertain' AND uncertain_attempt_id=?",
                        (now, item["work_item_id"], item["uncertain_attempt_id"]),
                    )
                    if changed.rowcount == 1:
                        append_work_event(
                            connection,
                            item["work_item_id"],
                            "auto_reconcile_orphaned_uncertain",
                            item["lease_epoch"],
                            now,
                            attempt_id=item["uncertain_attempt_id"],
                            old="uncertain",
                            new="pending",
                        )
            return reconciled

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
            has_seals = (
                connection.execute(
                    "SELECT 1 FROM sqlite_master WHERE type='table' "
                    "AND name='quick_scan_uncertain_seal'"
                ).fetchone()
                is not None
            )
            _, _, route_active = active_capacity(
                connection,
                policy_id,
                "",
                route_id,
                supports_seals=has_seals,
                now=self.__now(),
            )
            return int(route_active or 0)
