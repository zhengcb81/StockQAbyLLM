"""Private retrieval journal over the existing Q09 transaction/ledger owner.

This is not a second work scheduler or budget store. Search requests have their
own origin and immutable short-data receipts; no search service becomes an LLM
answer attempt. All HTTP sends require a persisted one-use dispatch boundary.
"""

from __future__ import annotations

import hashlib
import re
from contextlib import closing
from datetime import datetime, timezone
from typing import TYPE_CHECKING, Any, cast

from src.config.quick_scan_external_values import (
    WORK_FINGERPRINT_KEYS,
    can_resume_unsent_external_operation,
    external_operation_cache_key,
)
from src.config.quick_scan_external_values import (
    validate_external_hash as validate_sha256,
)
from src.config.quick_scan_external_values import (
    validate_external_plan,
    validate_external_receipt,
    validate_external_text,
)
from src.config.quick_scan_search_policy import EXTERNAL_ENDPOINTS as ENDPOINTS
from src.core.quick_scan_external_match import (
    MODEL_BUDGET_LABEL,
    assert_external_operation_reusable,
    bind_external_candidate,
    external_identity_basis,
    external_usage_accounted,
)
from src.interfaces.json_fields import canonical_external_json, digest_external_json
from src.interfaces.json_fields import strict_search_json as strict_search_json
from src.interfaces.model_resolution import (
    model_resolution_allowed,
)
from src.interfaces.quick_scan_work_values import (
    BudgetAdmissionError,
    Lease,
    LeaseFencedError,
    WorkConflictError,
    budget_policy_projection,
    canonical_source_urls,
    cost_to_micros,
    validate_transport_text,
)
from src.interfaces.sqlite_reader import SQLiteReadConnection
from src.storage.attempt_repo import response_record
from src.storage.budget_journal import record_outcome
from src.storage.external_request_repo import (
    build_external_request_context as read_external_request_context,
)
from src.storage.uncertain_budget_repo import (
    normalize_independent_task,
)
from src.utils.quick_scan_external_read import build_external_question_context
from src.utils.quick_scan_prepaid_quota import (
    projection,
    record_tx,
    reserve_tx,
)

if TYPE_CHECKING:
    import sqlite3

    from src.storage.budget_ledger_repo import BudgetLedgerRepository
    from src.utils.quick_scan_work_store import QuickScanWorkStore

DDL_V9_ADDITIONS = (
    """CREATE TABLE quick_scan_external_operation (
        operation_id TEXT PRIMARY KEY,
        cache_key TEXT NOT NULL UNIQUE CHECK(length(cache_key)=64),
        corpus_key TEXT NOT NULL CHECK(length(corpus_key)=64),
        work_item_id TEXT NOT NULL REFERENCES work_item(work_item_id),
        budget_attempt_id TEXT NOT NULL UNIQUE REFERENCES quick_scan_budget_attempt(budget_attempt_id),
        lease_epoch INTEGER NOT NULL CHECK(lease_epoch>=1),
        lease_token TEXT NOT NULL,
        context_json TEXT NOT NULL,
        context_sha256 TEXT NOT NULL CHECK(length(context_sha256)=64),
        created_at REAL NOT NULL
    )""",
    """CREATE TRIGGER quick_scan_external_operation_insert_guard
        BEFORE INSERT ON quick_scan_external_operation BEGIN
        SELECT RAISE(ABORT,'invalid external search intent') WHERE NOT EXISTS (
            SELECT 1 FROM work_item w,quick_scan_budget_attempt b
            WHERE w.work_item_id=NEW.work_item_id AND w.status='leased'
            AND w.lease_epoch=NEW.lease_epoch AND w.lease_token=NEW.lease_token
            AND w.lease_expires_at>NEW.created_at
            AND b.budget_attempt_id=NEW.budget_attempt_id AND b.work_attempt_id IS NULL
            AND b.model_requested='external_retrieval_v1' AND b.status='in_flight'); END""",
    """CREATE TRIGGER quick_scan_external_operation_no_update BEFORE UPDATE ON quick_scan_external_operation
        BEGIN SELECT RAISE(ABORT,'external operations are immutable'); END""",
    """CREATE TRIGGER quick_scan_external_operation_no_delete BEFORE DELETE ON quick_scan_external_operation
        BEGIN SELECT RAISE(ABORT,'external operations are immutable'); END""",
    """CREATE TABLE quick_scan_external_dispatch (
        operation_id TEXT PRIMARY KEY REFERENCES quick_scan_external_operation(operation_id),
        sent_at REAL NOT NULL
    )""",
    """CREATE TRIGGER quick_scan_external_dispatch_insert_guard BEFORE INSERT ON quick_scan_external_dispatch
        BEGIN SELECT RAISE(ABORT,'invalid external search dispatch') WHERE NOT EXISTS (
            SELECT 1 FROM quick_scan_external_operation o
            JOIN work_item w USING(work_item_id)
            JOIN quick_scan_budget_attempt b USING(budget_attempt_id)
            WHERE o.operation_id=NEW.operation_id AND w.status='leased'
            AND w.lease_epoch=o.lease_epoch AND w.lease_token=o.lease_token
            AND w.lease_expires_at>NEW.sent_at AND b.status='in_flight'); END""",
    """CREATE TRIGGER quick_scan_external_dispatch_no_update BEFORE UPDATE ON quick_scan_external_dispatch
        BEGIN SELECT RAISE(ABORT,'external dispatches are immutable'); END""",
    """CREATE TRIGGER quick_scan_external_dispatch_no_delete BEFORE DELETE ON quick_scan_external_dispatch
        BEGIN SELECT RAISE(ABORT,'external dispatches are immutable'); END""",
    """CREATE TABLE quick_scan_external_result (
        operation_id TEXT PRIMARY KEY REFERENCES quick_scan_external_operation(operation_id),
        receipt_json TEXT NOT NULL,
        receipt_sha256 TEXT NOT NULL CHECK(length(receipt_sha256)=64),
        input_receipt_sha256 TEXT NOT NULL CHECK(length(input_receipt_sha256)=64),
        charge_json TEXT NOT NULL,
        retained_entry_chars INTEGER NOT NULL CHECK(retained_entry_chars>=0),
        entries_retention_truncated INTEGER NOT NULL CHECK(entries_retention_truncated IN (0,1)),
        recorded_at REAL NOT NULL,
        late INTEGER NOT NULL CHECK(late IN (0,1))
    )""",
    """CREATE TRIGGER quick_scan_external_result_insert_guard BEFORE INSERT ON quick_scan_external_result
        BEGIN SELECT RAISE(ABORT,'external result without dispatch and outcome') WHERE NOT EXISTS (
            SELECT 1 FROM quick_scan_external_operation o
            JOIN quick_scan_external_dispatch d USING(operation_id)
            JOIN quick_scan_budget_attempt b USING(budget_attempt_id)
            WHERE o.operation_id=NEW.operation_id AND b.status!='in_flight'); END""",
    """CREATE TRIGGER quick_scan_external_result_no_update BEFORE UPDATE ON quick_scan_external_result
        BEGIN SELECT RAISE(ABORT,'external results are immutable'); END""",
    """CREATE TRIGGER quick_scan_external_result_no_delete BEFORE DELETE ON quick_scan_external_result
        BEGIN SELECT RAISE(ABORT,'external results are immutable'); END""",
)

DDL_V10_ADDITIONS = (
    """CREATE TABLE quick_scan_external_use_intent (
        attempt_id TEXT PRIMARY KEY REFERENCES attempt(attempt_id),
        work_item_id TEXT NOT NULL REFERENCES work_item(work_item_id),
        use_id TEXT NOT NULL UNIQUE,
        metadata_json TEXT NOT NULL CHECK(length(metadata_json)<=30000),
        metadata_sha256 TEXT NOT NULL CHECK(length(metadata_sha256)=64),
        created_at REAL NOT NULL
    )""",
    """CREATE TRIGGER quick_scan_external_use_insert_guard BEFORE INSERT ON quick_scan_external_use_intent
        BEGIN SELECT RAISE(ABORT,'invalid external context use intent') WHERE NOT EXISTS (
            SELECT 1 FROM attempt a JOIN work_item w USING(work_item_id)
            WHERE a.attempt_id=NEW.attempt_id AND a.work_item_id=NEW.work_item_id
            AND a.phase='prepared' AND w.status='leased' AND w.lease_expires_at>NEW.created_at
            AND w.lease_epoch=json_extract(NEW.metadata_json,'$.lease_epoch')
            AND w.lease_token=json_extract(NEW.metadata_json,'$.lease_token')
            AND a.prompt_sha256=json_extract(NEW.metadata_json,'$.prompt_sha256'));
        END""",
    """CREATE TRIGGER quick_scan_external_use_no_update BEFORE UPDATE ON quick_scan_external_use_intent
        BEGIN SELECT RAISE(ABORT,'external context use intents are immutable'); END""",
    """CREATE TRIGGER quick_scan_external_use_no_delete BEFORE DELETE ON quick_scan_external_use_intent
        BEGIN SELECT RAISE(ABORT,'external context use intents are immutable'); END""",
)


def _corpus_key(context: dict) -> str:
    return digest_external_json(
        {
            "identity": external_identity_basis(context),
            "generation": context["work_fingerprint"]["generation"],
            "plan": {
                key: context["plan"][key]
                for key in (
                    "question_manifest_sha256",
                    "information_as_of",
                    "company_limit",
                    "snippet_limit",
                    "entity_domain_bindings",
                )
            },
            "search_policy_sha256": context["search_policy_sha256"],
        }
    )


def read_record(connection: SQLiteReadConnection, row: "sqlite3.Row") -> dict:
    context = strict_search_json(row["context_json"])
    if (
        canonical_external_json(context) != row["context_json"]
        or digest_external_json(context) != row["context_sha256"]
    ):
        raise ValueError("external operation context hash mismatch")
    validate_external_plan(context["plan"])
    if "research_task" in context:
        from src.utils.quick_scan_external_continuation import validate_context

        validate_context(
            connection, context, context["research_task"], existing_operation_id=row["operation_id"]
        )
    route = context["route"]
    if route["endpoint"] != ENDPOINTS.get(route["provider"]):
        raise ValueError("external operation endpoint mismatch")
    validate_sha256(context["search_policy_sha256"])
    if row["cache_key"] != external_operation_cache_key(context) or row[
        "corpus_key"
    ] != _corpus_key(context):
        raise ValueError("external operation cache binding mismatch")
    if row["operation_id"] != "SEARCH_" + digest_external_json(context) or row[
        "budget_attempt_id"
    ] != "DISPATCH_" + digest_external_json({"external_operation": row["operation_id"]}):
        raise ValueError("external operation identity mismatch")
    work = connection.execute(
        "SELECT * FROM work_item WHERE work_item_id=?", (row["work_item_id"],)
    ).fetchone()
    budget = connection.execute(
        "SELECT * FROM quick_scan_budget_attempt WHERE budget_attempt_id=?",
        (row["budget_attempt_id"],),
    ).fetchone()
    if (
        work is None
        or budget is None
        or context["work_item_id"] != row["work_item_id"]
        or context["work_fingerprint"] != {name: work[name] for name in WORK_FINGERPRINT_KEYS}
        or budget["work_attempt_id"] is not None
        or budget["model_requested"] != MODEL_BUDGET_LABEL
        or budget["policy_id"] != context["budget"]["policy_id"]
        or budget["policy_version"] != context["budget"]["policy_version"]
        or budget["route_id"] != route["route_id"]
        or budget["provider"] != route["provider"]
        or budget["quota_group"] != route["quota_group"]
    ):
        raise ValueError("external operation durable binding mismatch")
    mcp = None
    if route["provider"] == "zai_mcp_streamable":
        from src.utils.quick_scan_mcp_journal import read_search_binding

        mcp = read_search_binding(connection, row, context)
    raw = connection.execute(
        "SELECT * FROM quick_scan_external_result WHERE operation_id=?", (row["operation_id"],)
    ).fetchone()
    result = None
    dispatch = connection.execute(
        "SELECT * FROM quick_scan_external_dispatch WHERE operation_id=?", (row["operation_id"],)
    ).fetchone()
    if raw is not None:
        receipt = validate_external_receipt(
            strict_search_json(raw["receipt_json"]), context, row["budget_attempt_id"]
        )
        if (
            canonical_external_json(receipt) != raw["receipt_json"]
            or digest_external_json(receipt) != raw["receipt_sha256"]
            or dispatch is None
            or budget["status"] == "in_flight"
        ):
            raise ValueError("external result durable binding mismatch")
        charge = strict_search_json(raw["charge_json"])
        if canonical_external_json(charge) != raw["charge_json"] or set(charge) != {
            "actual_cost_micros",
            "cost_source_ref",
        }:
            raise ValueError("external result charge binding mismatch")
        validate_sha256(raw["input_receipt_sha256"])
        if (
            charge["actual_cost_micros"] is not None
            and budget["status"] == "settled"
            and (
                charge["actual_cost_micros"] != budget["actual_cost_micros"]
                or charge["cost_source_ref"] != budget["cost_source_ref"]
            )
        ):
            raise ValueError("external result charge ledger mismatch")
        retained = sum(len(canonical_external_json(entry)) for entry in receipt.get("entries", []))
        if retained != raw["retained_entry_chars"] or retained > context["plan"]["company_limit"]:
            raise ValueError("external result retained data bound mismatch")
        result = {
            "receipt": receipt,
            "receipt_sha256": raw["receipt_sha256"],
            "input_receipt_sha256": raw["input_receipt_sha256"],
            "charge": charge,
            "retained_entry_chars": retained,
            "entries_retention_truncated": bool(raw["entries_retention_truncated"]),
            "recorded_at": raw["recorded_at"],
            "late": bool(raw["late"]),
        }
    record = {
        **dict(row),
        "context": context,
        "plan": context["plan"],
        "budget": dict(budget),
        "quota_accounting": projection(connection, row["budget_attempt_id"]),
        "result": result,
        "dispatch": None if dispatch is None else dict(dispatch),
    }
    if mcp is not None:
        record["mcp_search_binding"] = mcp
    return record


def validate_tables(connection: SQLiteReadConnection) -> None:
    for row in connection.execute("SELECT * FROM quick_scan_external_operation"):
        read_record(connection, row)
    for row in connection.execute(
        "SELECT o.corpus_key,o.context_json,SUM(r.retained_entry_chars) AS retained FROM quick_scan_external_operation o JOIN quick_scan_external_result r USING(operation_id) GROUP BY o.corpus_key"
    ):
        context = strict_search_json(row["context_json"])
        if row["retained"] > context["plan"]["company_limit"]:
            raise ValueError("company retained evidence cap exceeded")


def build_external_request_context(
    store: "QuickScanWorkStore",
    connection: "sqlite3.Connection",
    work_item_id: str,
    lease: "Lease",
    *,
    normalized: dict,
    plan: dict,
    route_id: str,
    provider: str,
    quota_group: str,
    adapter_version: str,
    search_policy_sha256: str,
    endpoint: str,
    independent_task: dict | None = None,
) -> dict:
    context = read_external_request_context(
        connection,
        work_item_id,
        lease,
        normalized=normalized,
        plan=plan,
        route_id=route_id,
        provider=provider,
        quota_group=quota_group,
        adapter_version=adapter_version,
        search_policy_sha256=search_policy_sha256,
        endpoint=endpoint,
        now=store.now,
    )
    if independent_task is not None:
        from src.utils.quick_scan_external_continuation import validate_context

        context["research_task"] = normalize_independent_task(independent_task)
        validate_context(
            connection,
            context,
            context["research_task"],
            existing_operation_id="SEARCH_" + digest_external_json(context),
        )
    return context


def validate_fetch_parent(store: "QuickScanWorkStore", record: dict) -> dict:
    """Resolve exact paid search evidence through its owner, never caller lists."""
    plan = record["plan"]
    if (
        record["context"]["route"]["provider"] != "deepseek_fetch"
        or plan.get("operation") != "fetch"
    ):
        raise ValueError("fetch_operation_required")
    parent = store.get_external_search(plan["source_operation_id"])
    assert_external_operation_reusable(parent, store.now())
    result = parent["result"]
    if (
        parent["context"]["route"]["provider"] == "deepseek_fetch"
        or result["receipt_sha256"] != plan["source_receipt_sha256"]
        or external_identity_basis(parent["context"]) != external_identity_basis(record["context"])
        or parent["context"]["work_fingerprint"]["generation"]
        != record["context"]["work_fingerprint"]["generation"]
        or any(
            parent["plan"][key] != plan[key]
            for key in (
                "entity_id",
                "identity_snapshot_sha256",
                "question_manifest_sha256",
                "information_as_of",
            )
        )
    ):
        raise ValueError("fetch_parent_binding_mismatch")
    entries = [entry for entry in result["receipt"]["entries"] if entry["url"] == plan["query"]]
    if len(entries) != 1:
        raise ValueError("fetch_url_not_in_actual_search")
    return cast(dict, entries[0])


def _assert_no_unknown_scope(connection: SQLiteReadConnection, context: dict) -> None:
    item = context["work_fingerprint"]
    for row in connection.execute(
        "SELECT o.* FROM quick_scan_external_operation o JOIN work_item w USING(work_item_id) WHERE w.entity_id=? AND w.scope=? AND w.scope_id=?",
        (item["entity_id"], item["scope"], item["scope_id"]),
    ):
        old = read_record(connection, row)
        terminal = connection.execute(
            "SELECT terminal_outcome FROM quick_scan_budget_terminal WHERE budget_attempt_id=?",
            (old["budget_attempt_id"],),
        ).fetchone()
        if not external_usage_accounted(old) or (
            old.get("quota_accounting") is None and (terminal is None or terminal[0] == "unknown")
        ):
            from src.utils.quick_scan_external_continuation import may_exclude

            if not may_exclude(connection, context, old["budget_attempt_id"]):
                raise BudgetAdmissionError.for_rule("external_search_unresolved")
        # Changing only the scan generation/query cannot make an observed
        # under-declared price bound trustworthy. A changed, admitted pricing
        # policy gets a different shared budget version; historical fees stay.
        if (
            old["result"] is not None
            and old["result"]["receipt"].get("usage_status") == "exceeds_verified_bound"
            and old["context"]["budget"]["policy_version"] == context["budget"]["policy_version"]
        ):
            raise BudgetAdmissionError.for_rule("external_pricing_bound_exceeded")
    # MCP control uncertainty must remain visible even when a caller changes
    # search route or budget identity. Both journals use this same Q09 owner.
    from src.utils.quick_scan_mcp_journal import (
        assert_no_unknown_scope as assert_mcp_scope,
    )

    assert_mcp_scope(connection, context)


def lookup(
    store: "QuickScanWorkStore", work_item_id: str, lease: "Lease", *, policy: dict, **request: Any
) -> dict | None:
    """Find the actual durable result before key/health/reservation side effects.

    Known failures remain available for the coordinator to price and skip;
    this is neither a successful-evidence verdict nor permission to send.
    """
    normalized = budget_policy_projection(policy)
    with closing(store.connect()) as connection:
        context = build_external_request_context(
            store, connection, work_item_id, lease, normalized=normalized, **request
        )
        previous = connection.execute(
            "SELECT * FROM quick_scan_external_operation WHERE cache_key=?",
            (external_operation_cache_key(context),),
        ).fetchone()
        if previous is not None:
            return read_record(connection, previous)
        _assert_no_unknown_scope(connection, context)
        return None


def begin(
    store: "QuickScanWorkStore",
    work_item_id: str,
    lease: "Lease",
    *,
    budget: "BudgetLedgerRepository",
    policy: dict,
    plan: dict,
    route_id: str,
    provider: str,
    quota_group: str,
    adapter_version: str,
    search_policy_sha256: str,
    endpoint: str,
    independent_task: dict | None = None,
) -> dict:
    normalized = store.configure_quick_scan_budget(policy)
    now = store.now()
    with store.transaction() as connection:
        context = build_external_request_context(
            store,
            connection,
            work_item_id,
            lease,
            normalized=normalized,
            plan=plan,
            route_id=route_id,
            provider=provider,
            quota_group=quota_group,
            adapter_version=adapter_version,
            search_policy_sha256=search_policy_sha256,
            endpoint=endpoint,
            independent_task=independent_task,
        )
        operation_id = "SEARCH_" + digest_external_json(context)
        cache_key, corpus_key = external_operation_cache_key(context), _corpus_key(context)
        previous = connection.execute(
            "SELECT * FROM quick_scan_external_operation WHERE cache_key=?", (cache_key,)
        ).fetchone()
        if previous is not None:
            record = read_record(connection, previous)
            if can_resume_unsent_external_operation(record, work_item_id, lease):
                return {**record, "send_required": True, "resumed_unsent_intent": True}
            assert_external_operation_reusable(record, now)
            return {**record, "send_required": False}
        _assert_no_unknown_scope(connection, context)
        if provider == "zai_mcp_streamable":
            from src.utils.quick_scan_mcp_journal import read_mcp_search_binding

            read_mcp_search_binding(connection, cache_key, now=now)
        budget_attempt_id = "DISPATCH_" + digest_external_json({"external_operation": operation_id})
        budget.reserve_in_transaction(
            connection,
            normalized_policy=normalized,
            budget_attempt_id=budget_attempt_id,
            work_attempt_id=None,
            route_id=route_id,
            provider=provider,
            model_requested=MODEL_BUDGET_LABEL,
            quota_group=quota_group,
            now=now,
            work_item_id=work_item_id,
            independent_task=context.get("research_task"),
        )
        reserve_tx(connection, budget_attempt_id, context, "search_tool")
        connection.execute(
            "INSERT INTO quick_scan_external_operation (operation_id,cache_key,corpus_key,work_item_id,budget_attempt_id,lease_epoch,lease_token,context_json,context_sha256,created_at) VALUES (?,?,?,?,?,?,?,?,?,?)",
            (
                operation_id,
                cache_key,
                corpus_key,
                work_item_id,
                budget_attempt_id,
                lease.lease_epoch,
                lease.lease_token,
                canonical_external_json(context),
                digest_external_json(context),
                now,
            ),
        )
        if provider == "zai_mcp_streamable":
            from src.utils.quick_scan_mcp_journal import bind_search

            bind_search(connection, operation_id, context, now=now)
        row = connection.execute(
            "SELECT * FROM quick_scan_external_operation WHERE operation_id=?", (operation_id,)
        ).fetchone()
        return {**read_record(connection, row), "send_required": True}


def consume(store: "QuickScanWorkStore", operation_id: str, *, budget_attempt_id: str) -> None:
    with store.transaction() as connection:
        row = connection.execute(
            "SELECT * FROM quick_scan_external_operation WHERE operation_id=?", (operation_id,)
        ).fetchone()
        if row is None:
            raise KeyError("unknown external operation")
        record = read_record(connection, row)
        if (
            record["budget_attempt_id"] != budget_attempt_id
            or record["dispatch"] is not None
            or record["budget"]["status"] != "in_flight"
        ):
            raise WorkConflictError("external send intent already consumed or mismatched")
        store.assert_lease(
            store.item_in_transaction(connection, row["work_item_id"]),
            Lease(row["lease_token"], row["lease_epoch"]),
            store.now(),
        )
        if record["context"]["route"]["provider"].startswith("deepseek_"):
            # Account-level gate, independent of key/route aliases. Atomic with
            # dispatch: every process using this existing owner shares it.
            last = connection.execute(
                "SELECT MAX(d.sent_at) FROM quick_scan_external_dispatch d JOIN quick_scan_external_operation o USING(operation_id) WHERE json_extract(o.context_json,'$.route.provider')=?",
                (record["context"]["route"]["provider"],),
            ).fetchone()[0]
            if last is not None and store.now() - last < 0.2:
                raise BudgetAdmissionError.for_rule("deepseek_account_rate_wait")
        connection.execute(
            "INSERT INTO quick_scan_external_dispatch (operation_id,sent_at) VALUES (?,?)",
            (operation_id, store.now()),
        )


def get(store: "QuickScanWorkStore", operation_id: str) -> dict:
    with closing(store.connect()) as connection:
        row = connection.execute(
            "SELECT * FROM quick_scan_external_operation WHERE operation_id=?", (operation_id,)
        ).fetchone()
        if row is None:
            raise KeyError("unknown external operation")
        return read_record(connection, row)


def record_result(
    store: "QuickScanWorkStore",
    operation_id: str,
    *,
    receipt: dict,
    actual_cost: Any = None,
    cost_source_ref: str | None = None,
) -> dict:
    micros = (
        None if actual_cost is None else cost_to_micros(actual_cost, "actual_cost", allow_zero=True)
    )
    if micros is not None:
        cost_source_ref = validate_transport_text(cost_source_ref, "cost_source_ref", maximum=300)
    elif cost_source_ref is not None:
        raise ValueError("cost reference without an exact cost")
    charge = {"actual_cost_micros": micros, "cost_source_ref": cost_source_ref}
    now = store.now()
    with store.transaction() as connection:
        row = connection.execute(
            "SELECT * FROM quick_scan_external_operation WHERE operation_id=?", (operation_id,)
        ).fetchone()
        if row is None:
            raise KeyError("unknown external operation")
        record = read_record(connection, row)
        safe = validate_external_receipt(receipt, record["context"], row["budget_attempt_id"])
        input_sha256 = digest_external_json(safe)
        if record["result"] is not None:
            if (
                record["result"]["input_receipt_sha256"] != input_sha256
                or record["result"]["charge"] != charge
            ):
                raise WorkConflictError("external operation already has a different result")
            return record
        if record["dispatch"] is None:
            raise WorkConflictError("external result arrived before durable dispatch")
        retained, truncated = 0, False
        if "entries" in safe:
            previously_retained = connection.execute(
                "SELECT COALESCE(SUM(r.retained_entry_chars),0) FROM quick_scan_external_operation o JOIN quick_scan_external_result r USING(operation_id) WHERE o.corpus_key=?",
                (row["corpus_key"],),
            ).fetchone()[0]
            remaining = record["plan"]["company_limit"] - previously_retained
            entries = []
            for entry in safe["entries"]:
                size = len(canonical_external_json(entry))
                if retained + size > remaining:
                    truncated = True
                    break
                retained += size
                entries.append(entry)
            safe["entries"] = entries
        late = False
        try:
            store.assert_lease(
                store.item_in_transaction(connection, row["work_item_id"]),
                Lease(row["lease_token"], row["lease_epoch"]),
                now,
            )
        except LeaseFencedError:
            late = True
        record_outcome(
            connection,
            row["budget_attempt_id"],
            outcome=safe["outcome"],
            http_status_code=safe.get("http_status_code"),
            now=now,
            actual_cost_micros=micros,
            cost_source_ref=cost_source_ref,
        )
        connection.execute(
            "INSERT INTO quick_scan_external_result (operation_id,receipt_json,receipt_sha256,input_receipt_sha256,charge_json,retained_entry_chars,entries_retention_truncated,recorded_at,late) VALUES (?,?,?,?,?,?,?,?,?)",
            (
                operation_id,
                canonical_external_json(safe),
                digest_external_json(safe),
                input_sha256,
                canonical_external_json(charge),
                retained,
                int(truncated),
                now,
                int(late),
            ),
        )
        record_tx(
            connection,
            row["budget_attempt_id"],
            receipt=safe,
            receipt_sha256=digest_external_json(safe),
            now=now,
            category="search_tool",
        )
        return read_record(connection, row)


_USE_KEYS = frozenset(
    {
        "schema",
        "attempt_id",
        "work_item_id",
        "entity_id",
        "question_id",
        "identity_snapshot_sha256",
        "question_manifest_sha256",
        "search_policy_sha256",
        "context_sha256",
        "answer_search_mode",
        "prompt_sha256",
        "prompt_text_sha256",
        "retrievals",
        "lease_epoch",
        "lease_token",
        "created_at",
    }
)


def read_use(connection: SQLiteReadConnection, row: "sqlite3.Row") -> dict:
    """Read immutable intent, derive proof only from the existing actual response."""
    meta = strict_search_json(row["metadata_json"])
    schema = meta.get("schema") if isinstance(meta, dict) else None
    keys = (
        _USE_KEYS | {"source_urls"}
        if schema == "stockqa.external_context_use_intent/1.1.0"
        else _USE_KEYS
    )
    if (
        not isinstance(meta, dict)
        or set(meta) != keys
        or canonical_external_json(meta) != row["metadata_json"]
        or digest_external_json(meta) != row["metadata_sha256"]
        or row["use_id"] != "EXTUSE_" + digest_external_json(meta)
        or schema
        not in {
            "stockqa.external_context_use_intent/1.0.0",
            "stockqa.external_context_use_intent/1.1.0",
        }
        or meta["attempt_id"] != row["attempt_id"]
        or meta["work_item_id"] != row["work_item_id"]
        or meta["created_at"] != row["created_at"]
    ):
        raise ValueError("external context use intent hash/binding mismatch")
    for key in (
        "context_sha256",
        "prompt_sha256",
        "prompt_text_sha256",
        "identity_snapshot_sha256",
        "question_manifest_sha256",
        "search_policy_sha256",
    ):
        validate_sha256(meta[key])
    attempt = connection.execute(
        "SELECT * FROM attempt WHERE attempt_id=?", (row["attempt_id"],)
    ).fetchone()
    item = connection.execute(
        "SELECT * FROM work_item WHERE work_item_id=?", (row["work_item_id"],)
    ).fetchone()
    if (
        attempt is None
        or item is None
        or attempt["work_item_id"] != row["work_item_id"]
        or attempt["prompt_sha256"] != meta["prompt_sha256"]
        or item["entity_id"] != meta["entity_id"]
        or item["question_id"] != meta["question_id"]
        or item["identity_snapshot_sha256"] != meta["identity_snapshot_sha256"]
        or meta["answer_search_mode"]
        not in {"external_context_only", "native_with_external_context"}
    ):
        raise ValueError("external context use work/prompt binding mismatch")
    refs = meta["retrievals"]
    ref_keys = {
        "operation_id",
        "query_id",
        "route_id",
        "route_kind",
        "receipt_sha256",
        "retrieved_at",
    }
    if (
        not isinstance(refs, list)
        or not refs
        or any(
            not isinstance(ref, dict)
            or set(ref) != ref_keys
            or not isinstance(ref.get("operation_id"), str)
            for ref in refs
        )
        or len(refs) != len({ref["operation_id"] for ref in refs})
    ):
        raise ValueError("external context use retrieval references invalid")
    eligible_urls = set()
    for ref in refs:
        external = connection.execute(
            "SELECT * FROM quick_scan_external_operation WHERE operation_id=?",
            (ref["operation_id"],),
        ).fetchone()
        if external is None:
            raise ValueError("external context use retrieval missing")
        record = read_record(connection, external)
        result = record["result"]
        if (
            result is None
            or not external_usage_accounted(record)
            or result["receipt"]["outcome"] != "response_available"
            or record["context"]["search_policy_sha256"] != meta["search_policy_sha256"]
            or record["plan"]["question_manifest_sha256"] != meta["question_manifest_sha256"]
            or record["plan"]["identity_snapshot_sha256"] != meta["identity_snapshot_sha256"]
            or record["plan"]["entity_id"] != meta["entity_id"]
            or record["context"]["work_fingerprint"]["generation"] != item["generation"]
            or meta["question_id"] not in record["plan"]["question_ids"]
            or result["receipt_sha256"] != ref["receipt_sha256"]
            or record["plan"]["query_id"] != ref["query_id"]
            or result["receipt"]["route_id"] != ref["route_id"]
            or result["receipt"]["route_kind"] != ref["route_kind"]
            or datetime.fromtimestamp(result["recorded_at"], timezone.utc)
            .isoformat()
            .replace("+00:00", "Z")
            != ref["retrieved_at"]
            or result["recorded_at"] > meta["created_at"]
            or meta["created_at"] >= result["recorded_at"] + record["plan"]["ttl_seconds"]
        ):
            raise ValueError("external context use retrieval binding mismatch")
        if "source_urls" in meta:
            for entry in result["receipt"].get("entries", []):
                if bind_external_candidate(entry, record["plan"]) is not None:
                    eligible_urls.update(canonical_source_urls([entry["url"]]))
    if "source_urls" in meta:
        urls = meta["source_urls"]
        if not urls or canonical_source_urls(urls) != urls or not set(urls) <= eligible_urls:
            raise ValueError(
                "external context use source URLs differ from actual eligible retrieval"
            )
    response_row = connection.execute(
        "SELECT * FROM quick_scan_attempt_response WHERE attempt_id=?", (row["attempt_id"],)
    ).fetchone()
    proof = None
    if response_row is not None and attempt["phase"] in {"response_available", "completed"}:
        response = response_record(connection, response_row)
        original = response["receipt"]
        allowed = model_resolution_allowed(
            response["provider"],
            response["protocol"],
            attempt["model_requested"],
            response["model_resolved"],
            response["model_resolution"],
        )
        if meta["answer_search_mode"] == "external_context_only":
            allowed = (
                allowed
                and original.get("search_status") == "unverified"
                and not original.get("source_urls")
                and original.get("search_receipt_id") is None
            )
        else:
            allowed = allowed and original.get("search_status") == "executed"
        if (
            allowed
            and original.get("prompt_sha256") == meta["prompt_text_sha256"]
            and response["recorded_at"] >= meta["created_at"]
        ):
            proof = {
                "schema": "stockqa.external_context_use/1.0.0",
                "state": "request_and_response_bound",
                "use_id": row["use_id"],
                "work_item_id": row["work_item_id"],
                "work_attempt_id": row["attempt_id"],
                "context_sha256": meta["context_sha256"],
                "question_manifest_sha256": meta["question_manifest_sha256"],
                "answer_search_mode": meta["answer_search_mode"],
                "request_prompt_sha256": meta["prompt_sha256"],
                "llm_receipt_sha256": response["receipt_sha256"],
                "provider": response["provider"],
                "actual_model": response["model_resolved"],
                "used_at": response["recorded_at"],
                "retrievals": refs,
            }
            if "source_urls" in meta:
                proof.update(
                    schema="stockqa.external_context_use/1.1.0", source_urls=meta["source_urls"]
                )
            proof["proof_sha256"] = digest_external_json(proof)
    return {"intent": meta, "use_id": row["use_id"], "proof": proof}


def record_use(
    store: "QuickScanWorkStore",
    work_item_id: str,
    lease: "Lease",
    attempt_id: str,
    *,
    policy: Any,
    operation_ids: list[str],
    question_manifest_sha256: str,
    context_sha256: str,
    prompt_sha256: str,
    prompt_text_sha256: str,
) -> dict:
    context = build_external_question_context(
        store,
        work_item_id,
        lease,
        policy,
        operation_ids,
        question_manifest_sha256=question_manifest_sha256,
    )
    if context["context_sha256"] != context_sha256:
        raise ValueError("external context changed before answer send")
    meta = {
        "schema": "stockqa.external_context_use_intent/1.1.0",
        "attempt_id": attempt_id,
        "work_item_id": work_item_id,
        "entity_id": context["entity_id"],
        "question_id": context["question_id"],
        "identity_snapshot_sha256": context["identity_snapshot_sha256"],
        "question_manifest_sha256": question_manifest_sha256,
        "search_policy_sha256": policy.policy_sha256,
        "context_sha256": context_sha256,
        "answer_search_mode": context["answer_search_mode"],
        "prompt_sha256": validate_sha256(prompt_sha256),
        "prompt_text_sha256": validate_sha256(prompt_text_sha256),
        "retrievals": context["retrievals"],
        "lease_epoch": lease.lease_epoch,
        "lease_token": lease.lease_token,
        "created_at": store.now(),
    }
    meta["source_urls"] = canonical_source_urls([source["url"] for source in context["sources"]])
    if len(canonical_external_json(meta)) > 30000:
        raise ValueError("external context use metadata exceeds cap")
    with store.transaction() as connection:
        store.assert_lease(store.item_in_transaction(connection, work_item_id), lease, store.now())
        previous = connection.execute(
            "SELECT * FROM quick_scan_external_use_intent WHERE attempt_id=?", (attempt_id,)
        ).fetchone()
        if previous is not None:
            existing = read_use(connection, previous)
            if {key: value for key, value in meta.items() if key != "created_at"} != {
                key: value for key, value in existing["intent"].items() if key != "created_at"
            }:
                raise WorkConflictError("external context use intent already differs")
            return existing
        connection.execute(
            "INSERT INTO quick_scan_external_use_intent (attempt_id,work_item_id,use_id,metadata_json,metadata_sha256,created_at) VALUES (?,?,?,?,?,?)",
            (
                attempt_id,
                work_item_id,
                "EXTUSE_" + digest_external_json(meta),
                canonical_external_json(meta),
                digest_external_json(meta),
                meta["created_at"],
            ),
        )
        row = connection.execute(
            "SELECT * FROM quick_scan_external_use_intent WHERE attempt_id=?", (attempt_id,)
        ).fetchone()
        return read_use(connection, row)


def get_use(store: "QuickScanWorkStore", attempt_id: str) -> dict | None:
    with closing(store.connect()) as connection:
        row = connection.execute(
            "SELECT * FROM quick_scan_external_use_intent WHERE attempt_id=?", (attempt_id,)
        ).fetchone()
        return None if row is None else read_use(connection, row)


# Versioned cross-module contract. Consumers use these exports, never owner internals.
MODULE_API_PROTOCOL = "stockqa.external-journal-module/1.1.0"
MODULE_API_EXPORTS = frozenset(
    [
        "DDL_V9_ADDITIONS",
        "DDL_V10_ADDITIONS",
        "ENDPOINTS",
        "MODEL_BUDGET_LABEL",
        "WORK_FINGERPRINT_KEYS",
        "begin",
        "consume",
        "assert_external_operation_reusable",
        "assert_scope_resolved",
        "build_external_request_context",
        "can_resume_unsent_external_operation",
        "canonical_external_json",
        "digest_external_json",
        "external_identity_basis",
        "external_operation_cache_key",
        "get",
        "get_use",
        "lookup",
        "read_use",
        "record_result",
        "record_use",
        "strict_search_json",
        "validate_external_plan",
        "validate_external_receipt",
        "validate_fetch_parent",
        "validate_sha256",
        "validate_tables",
    ]
)
assert_scope_resolved = _assert_no_unknown_scope
