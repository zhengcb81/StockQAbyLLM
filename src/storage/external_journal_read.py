"""Read and audit helpers for external search operations and context-use rows.

Owned by ``src.storage`` so storage repositories (``checkpoint_repo``,
``work_record_audit``) never import upward into ``src.utils``.
"""

from __future__ import annotations

from datetime import datetime, timezone
from typing import TYPE_CHECKING

from src.config.quick_scan_external_values import (
    WORK_FINGERPRINT_KEYS,
    external_operation_cache_key,
    validate_external_hash as validate_sha256,
    validate_external_plan,
    validate_external_receipt,
)
from src.config.quick_scan_search_policy import EXTERNAL_ENDPOINTS as ENDPOINTS
from src.core.quick_scan_external_match import (
    MODEL_BUDGET_LABEL,
    bind_external_candidate,
    external_identity_basis,
)
from src.interfaces.json_fields import (
    canonical_external_json,
    digest_external_json,
    strict_search_json,
)
from src.interfaces.model_resolution import model_resolution_allowed
from src.interfaces.quick_scan_work_values import canonical_source_urls
from src.interfaces.sqlite_reader import SQLiteReadConnection
from src.storage.external_search_repo import (
    ExternalSearchPort,
    external_search_repository,
)
from src.storage.mcp_stage_repo import read_search_binding
from src.utils.quick_scan_external_continuation import validate_context

if TYPE_CHECKING:
    import sqlite3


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
