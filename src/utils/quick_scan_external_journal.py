"""Private retrieval journal over the existing Q09 transaction/ledger owner.

This is not a second work scheduler or budget store. Search requests have their
own origin and immutable short-data receipts; no search service becomes an LLM
answer attempt. All HTTP sends require a persisted one-use dispatch boundary.
"""

from __future__ import annotations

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
)
from src.config.quick_scan_search_policy import EXTERNAL_ENDPOINTS as ENDPOINTS
from src.core.quick_scan_external_match import (
    MODEL_BUDGET_LABEL,
    assert_external_operation_reusable,
    bind_external_candidate,
    external_identity_basis,
    external_outcome_pending,
    same_external_request,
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
from src.storage.budget_journal import (
    current_budget_route,
    ensure_policy,
    record_outcome,
)
from src.storage.external_request_repo import (
    build_external_request_context as read_external_request_context,
)
from src.storage.external_search_repo import (
    ExternalSearchPort,
    external_search_repository,
)
from src.storage.mcp_stage_repo import (
    assert_no_pending_control,
    bind_search,
    read_mcp_search_binding,
    read_search_binding,
)
from src.storage.prepaid_quota_repo import (
    record_tx,
    reserve_tx,
)
from src.storage.uncertain_budget_repo import (
    normalize_independent_task,
)
from src.storage.work_schema_external import DDL_V9_ADDITIONS as DDL_V9_ADDITIONS
from src.storage.work_schema_external import DDL_V10_ADDITIONS as DDL_V10_ADDITIONS
from src.utils.quick_scan_external_read import build_external_question_context

if TYPE_CHECKING:
    import sqlite3

    from src.storage.budget_ledger_repo import BudgetLedgerRepository
    from src.utils.quick_scan_work_store import QuickScanWorkStore


def _resolution(repo: ExternalSearchPort | None) -> ExternalSearchPort:
    return external_search_repository() if repo is None else repo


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


def read_record(
    connection: SQLiteReadConnection, row: "sqlite3.Row", *, repo: ExternalSearchPort | None = None
) -> dict:
    repo = _resolution(repo)
    context = strict_search_json(row["context_json"])
    if (
        canonical_external_json(context) != row["context_json"]
        or digest_external_json(context) != row["context_sha256"]
    ):
        raise ValueError("external operation context hash mismatch")
    validate_external_plan(context["plan"])
    if "research_task" in context:
        from src.utils.quick_scan_external_continuation import validate_context

        # Admission is the continuation owner's rule, so it resolves that
        # owner's own repository; this journal holds no continuation port.
        validate_context(
            connection,
            context,
            context["research_task"],
            existing_operation_id=row["operation_id"],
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
    work = repo.work_item_row(connection, row["work_item_id"])
    budget = repo.budget_attempt_row(connection, row["budget_attempt_id"])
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
        mcp = read_search_binding(connection, row, context)
    raw = repo.result_row(connection, row["operation_id"])
    result = None
    dispatch = repo.dispatch_row(connection, row["operation_id"])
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
        if retained != raw["retained_entry_chars"]:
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
        "quota_accounting": repo.quota_projection(connection, row["budget_attempt_id"]),
        "result": result,
        "dispatch": None if dispatch is None else dict(dispatch),
    }
    if mcp is not None:
        record["mcp_search_binding"] = mcp
    return record


def validate_tables(
    connection: SQLiteReadConnection, *, repo: ExternalSearchPort | None = None
) -> None:
    repo = _resolution(repo)
    for row in repo.iter_operations(connection):
        read_record(connection, row, repo=repo)


def build_external_request_context(
    store: "QuickScanWorkStore",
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
        from src.utils.quick_scan_external_continuation import validate_context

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
            # Account-level gate, independent of key/route aliases. Atomic with
            # dispatch: every process using this existing owner shares it.
            last = repo.latest_dispatch_sent_at(connection, record["context"]["route"]["provider"])
            if last is not None and store.now() - last < 0.2:
                raise BudgetAdmissionError.for_rule("deepseek_account_rate_wait")
        repo.insert_dispatch(connection, operation_id, store.now())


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


def read_use(
    connection: SQLiteReadConnection, row: "sqlite3.Row", *, repo: ExternalSearchPort | None = None
) -> dict:
    """Read immutable intent, derive proof only from the existing actual response."""
    repo = _resolution(repo)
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
    attempt = repo.attempt_row(connection, row["attempt_id"])
    item = repo.work_item_row(connection, row["work_item_id"])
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
        external = repo.operation_row(connection, ref["operation_id"])
        if external is None:
            raise ValueError("external context use retrieval missing")
        record = read_record(connection, external, repo=repo)
        result = record["result"]
        if (
            result is None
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
    response_row = repo.attempt_response_row(connection, row["attempt_id"])
    proof = None
    if response_row is not None and attempt["phase"] in {"response_available", "completed"}:
        response = repo.response_record(connection, response_row)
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
