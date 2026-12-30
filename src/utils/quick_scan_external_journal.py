"""Private retrieval journal over the existing Q09 transaction/ledger owner.

This is not a second work scheduler or budget store. Search requests have their
own origin and immutable short-data receipts; no search service becomes an LLM
answer attempt. All HTTP sends require a persisted one-use dispatch boundary.
"""

from __future__ import annotations

import time
from typing import TYPE_CHECKING, Any, cast

from src.config.quick_scan_external_values import (
    WORK_FINGERPRINT_KEYS as WORK_FINGERPRINT_KEYS,
    _corpus_key as _corpus_key,
    can_resume_unsent_external_operation,
    external_operation_cache_key,
    validate_external_hash as validate_sha256,
    validate_external_plan as validate_external_plan,
    validate_external_receipt,
)
from src.config.quick_scan_search_policy import EXTERNAL_ENDPOINTS as ENDPOINTS  # noqa: F401
from src.core.quick_scan_external_match import (
    MODEL_BUDGET_LABEL,
    assert_external_operation_reusable,
    external_identity_basis,
    external_outcome_pending,
    same_external_request,
)
from src.interfaces.json_fields import (
    canonical_external_json,
    digest_external_json,
    strict_search_json as strict_search_json,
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
from src.storage.budget_journal import (
    current_budget_route,
    ensure_policy,
    record_outcome,
)
from src.storage.external_journal_read import (
    _USE_KEYS as _USE_KEYS,
    _resolution as _resolution,
    read_record as read_record,
    read_use as read_use,
    validate_tables as validate_tables,
)
from src.storage.external_request_repo import (
    build_external_request_context as read_external_request_context,
)
from src.storage.external_search_repo import (
    ExternalSearchPort,
)
from src.storage.mcp_stage_repo import (
    assert_no_pending_control,
    bind_search,
    read_mcp_search_binding,
)
from src.storage.prepaid_quota_repo import (
    record_tx,
    reserve_tx,
)
from src.storage.uncertain_budget_repo import (
    normalize_independent_task,
)
from src.storage.work_schema_external import (
    DDL_V9_ADDITIONS as DDL_V9_ADDITIONS,
    DDL_V10_ADDITIONS as DDL_V10_ADDITIONS,
)
from src.utils.quick_scan_external_continuation import validate_context
from src.utils.quick_scan_external_read import build_external_question_context

if TYPE_CHECKING:
    import sqlite3

    from src.storage.budget_ledger_repo import BudgetLedgerRepository
    from src.utils.quick_scan_work_store import QuickScanWorkStore


def build_external_request_context(
    store: Any,
    connection: SQLiteReadConnection,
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
        context["research_task"] = normalize_independent_task(independent_task)
        # The same deliberate fallback as ``read_record``.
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


def assert_scope_resolved(
    connection: SQLiteReadConnection,
    context: dict,
    *,
    repo: ExternalSearchPort | None = None,
) -> None:
    repo = _resolution(repo)
    for row in repo.iter_work_operations(connection, context["work_item_id"]):
        old = read_record(connection, row, repo=repo)
        if external_outcome_pending(old) and same_external_request(old["plan"], context["plan"]):
            raise BudgetAdmissionError.for_rule("external_search_unresolved")
    assert_no_pending_control(connection, context)
    route = context["route"]
    for row in repo.iter_over_bound_operations(
        connection,
        context["budget"]["policy_id"],
        route["provider"],
        route["quota_group"],
    ):
        old = read_record(connection, row, repo=repo)
        previous = old["context"]
        observed = old["result"]["receipt"]["usage"]["count"]
        old_terms = previous["budget"].get("external_metering")
        terms = context["budget"].get("external_metering")
        if terms is not None and old_terms is not None:
            if old_terms["pricing_ref"] != terms["pricing_ref"]:
                continue
        elif previous["route"]["route_id"] != route["route_id"]:
            continue
        if terms is not None:
            maximum = terms["max_usage_units"]
            if maximum is not None and observed <= maximum:
                continue
        elif (
            old_terms is None
            and previous["budget"]["policy_version"] != context["budget"]["policy_version"]
        ):
            continue
        raise BudgetAdmissionError.for_rule("external_pricing_bound_exceeded")


def lookup(
    store: "QuickScanWorkStore",
    work_item_id: str,
    lease: "Lease",
    *,
    policy: dict,
    repo: ExternalSearchPort | None = None,
    **request: Any,
) -> dict | None:
    """Find the actual durable result before key/health/reservation side effects.

    Known failures remain available for the coordinator to price and skip;
    this is neither a successful-evidence verdict nor permission to send.
    """
    normalized = budget_policy_projection(policy)
    repo = _resolution(repo)
    return repo.operation_for_request(
        store.path,
        build_context=lambda connection: build_external_request_context(
            store, connection, work_item_id, lease, normalized=normalized, **request
        ),
        verify_scope=lambda connection, context: assert_scope_resolved(
            connection, context, repo=repo
        ),
        decode=lambda connection, row: read_record(connection, row, repo=repo),
    )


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
    repo: ExternalSearchPort | None = None,
) -> dict:
    normalized = budget_policy_projection(policy)
    now = store.now()
    repo = _resolution(repo)
    with repo.owner_transaction(store) as connection:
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
        cache_key, corpus_key = external_operation_cache_key(context), _corpus_key(context)
        previous = repo.operation_row_by_cache_key(connection, cache_key)
        if previous is not None:
            record = read_record(connection, previous, repo=repo)
            if can_resume_unsent_external_operation(record, work_item_id, lease):
                return {**record, "send_required": True, "resumed_unsent_intent": True}
            assert_external_operation_reusable(record, now)
            return {**record, "send_required": False}
        assert_scope_resolved(connection, context, repo=repo)
        ensure_policy(connection, normalized, now=now)
        current = current_budget_route(connection, normalized, route_id)
        context["budget"].update(
            {key: current[key] for key in ("policy_version", "policy_snapshot_sha256")}
        )
        operation_id = "SEARCH_" + digest_external_json(context)
        if provider == "zai_mcp_streamable":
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
        repo.insert_operation(
            connection,
            operation_id=operation_id,
            cache_key=cache_key,
            corpus_key=corpus_key,
            work_item_id=work_item_id,
            budget_attempt_id=budget_attempt_id,
            lease_epoch=lease.lease_epoch,
            lease_token=lease.lease_token,
            context_json=canonical_external_json(context),
            context_sha256=digest_external_json(context),
            created_at=now,
        )
        if provider == "zai_mcp_streamable":
            bind_search(connection, operation_id, context, now=now)
        row = repo.operation_row(connection, operation_id)
        return {
            **read_record(connection, cast("sqlite3.Row", row), repo=repo),
            "send_required": True,
        }


def consume(
    store: "QuickScanWorkStore",
    operation_id: str,
    *,
    budget_attempt_id: str,
    repo: ExternalSearchPort | None = None,
) -> None:
    repo = _resolution(repo)
    for _ in range(10):
        wait_seconds = 0.0
        with repo.owner_transaction(store) as connection:
            row = repo.operation_row(connection, operation_id)
            if row is None:
                raise KeyError("unknown external operation")
            record = read_record(connection, row, repo=repo)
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
                # Account-level pacing gate, independent of key/route aliases. Atomic
                # with dispatch: every process using this existing owner shares it, and
                # concurrent callers pace cleanly outside the write lock instead of
                # aborting the question and leaking an in-flight search slot.
                now = store.now()
                last = repo.latest_dispatch_sent_at(
                    connection, record["context"]["route"]["provider"]
                )
                if last is not None and now - last < 0.2:
                    wait_seconds = 0.2 - (now - last)
            if wait_seconds <= 0.0:
                repo.insert_dispatch(connection, operation_id, store.now())
                return
        before_sleep = store.now()
        time.sleep(min(wait_seconds + 0.01, 0.25))
        if store.now() <= before_sleep:
            raise BudgetAdmissionError.for_rule("deepseek_account_rate_wait")
    raise BudgetAdmissionError.for_rule("deepseek_account_rate_wait")


def get(
    store: "QuickScanWorkStore", operation_id: str, *, repo: ExternalSearchPort | None = None
) -> dict:
    repo = _resolution(repo)
    return repo.operation_by_id(
        store.path, operation_id, lambda connection, row: read_record(connection, row, repo=repo)
    )


def record_result(
    store: "QuickScanWorkStore",
    operation_id: str,
    *,
    receipt: dict,
    actual_cost: Any = None,
    cost_source_ref: str | None = None,
    repo: ExternalSearchPort | None = None,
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
    repo = _resolution(repo)
    with repo.owner_transaction(store) as connection:
        row = repo.operation_row(connection, operation_id)
        if row is None:
            raise KeyError("unknown external operation")
        record = read_record(connection, row, repo=repo)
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
            retained = sum(len(canonical_external_json(entry)) for entry in safe["entries"])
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
        repo.insert_result(
            connection,
            operation_id=operation_id,
            receipt_json=canonical_external_json(safe),
            receipt_sha256=digest_external_json(safe),
            input_receipt_sha256=input_sha256,
            charge_json=canonical_external_json(charge),
            retained_entry_chars=retained,
            entries_retention_truncated=int(truncated),
            recorded_at=now,
            late=int(late),
        )
        record_tx(
            connection,
            row["budget_attempt_id"],
            receipt=safe,
            receipt_sha256=digest_external_json(safe),
            now=now,
            category="search_tool",
        )
        return read_record(connection, row, repo=repo)


def record_use(
    store: Any,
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
    repo: ExternalSearchPort | None = None,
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
    repo = _resolution(repo)
    with repo.owner_transaction(store) as connection:
        store.assert_lease(store.item_in_transaction(connection, work_item_id), lease, store.now())
        previous = repo.use_intent_row(connection, attempt_id)
        if previous is not None:
            existing = read_use(connection, previous, repo=repo)
            if {key: value for key, value in meta.items() if key != "created_at"} != {
                key: value for key, value in existing["intent"].items() if key != "created_at"
            }:
                raise WorkConflictError("external context use intent already differs")
            return existing
        repo.insert_use_intent(
            connection,
            attempt_id=attempt_id,
            work_item_id=work_item_id,
            use_id="EXTUSE_" + digest_external_json(meta),
            metadata_json=canonical_external_json(meta),
            metadata_sha256=digest_external_json(meta),
            created_at=meta["created_at"],
        )
        row = repo.use_intent_row(connection, attempt_id)
        return read_use(connection, cast("sqlite3.Row", row), repo=repo)


def get_use(
    store: "QuickScanWorkStore", attempt_id: str, *, repo: ExternalSearchPort | None = None
) -> dict | None:
    repo = _resolution(repo)
    return repo.use_by_attempt(
        store.path, attempt_id, lambda connection, row: read_use(connection, row, repo=repo)
    )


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
