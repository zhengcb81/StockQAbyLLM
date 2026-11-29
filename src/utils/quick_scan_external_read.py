"""Reconstruct question evidence from a narrow original read capability."""

from __future__ import annotations

import hashlib
from datetime import datetime, timezone
from typing import Any, Protocol, runtime_checkable

from src.config.quick_scan_search_policy import SearchPolicy, execution_query_plans
from src.core.quick_scan_external_match import (
    assert_external_operation_reusable,
    bind_external_candidate,
    external_identity_basis,
)
from src.interfaces.quick_scan_work_values import Lease, cost_to_micros
from src.storage.work_item_repo import assert_work_lease
from src.utils.quick_scan_cost_resolver import ExternalSearchCostResolver
from src.utils.quick_scan_evidence import build_evidence_package
from src.utils.quick_scan_result_outbox import canonical_bytes


@runtime_checkable
class ExternalContextReadPort(Protocol):
    """The original owner reads needed to reproduce already-retrieved evidence."""

    def get_item(self, work_item_id: str) -> dict: ...
    def get_external_search(self, operation_id: str) -> dict: ...
    def now(self) -> float: ...


def build_external_question_context(
    store: ExternalContextReadPort,
    work_item_id: str,
    lease: Lease,
    policy: SearchPolicy,
    operation_ids: list[str],
    *,
    question_manifest_sha256: str,
) -> dict[str, Any]:
    """Rebuild bounded untrusted data from verified durable retrieval records.

    The manifest hash is required from the producer's independently frozen
    authority, never inferred from the search configuration. No HTTP, answer
    attempt, model/native receipt, refreshed timestamp or extra storage is made.
    The eventual answer dispatch must bind this hash to its actual prompt.
    """
    plans = execution_query_plans(policy)
    if not isinstance(store, ExternalContextReadPort) or not isinstance(lease, Lease):
        raise ValueError("external context requires a durable work store and lease")
    item = store.get_item(work_item_id)
    now = store.now()
    assert_work_lease(item, lease, now)
    expected = policy.execution_plan
    if (
        expected is None
        or expected["entity_id"] != item["entity_id"]
        or expected["identity_snapshot_sha256"] != item["identity_snapshot_sha256"]
        or expected["question_manifest_sha256"] != question_manifest_sha256
    ):
        raise ValueError("external policy does not match the independently frozen work authority")
    question_id = item["question_id"]
    required = {plan["query_id"]: plan for plan in plans if question_id in plan["question_ids"]}
    if not required:
        raise ValueError("external policy has no frozen queries for this question")
    if (
        not isinstance(operation_ids, list)
        or not operation_ids
        or any(not isinstance(value, str) for value in operation_ids)
    ):
        raise ValueError("external operation identifiers required")
    if len(operation_ids) != len(set(operation_ids)):
        raise ValueError("duplicate external operation identifiers")
    if len(operation_ids) != len(required):
        raise ValueError("external query plan incomplete or ambiguous")
    current_basis = external_identity_basis(
        {
            "work_fingerprint": {
                key: item[key]
                for key in (
                    "entity_id",
                    "question_id",
                    "generation",
                    "scope",
                    "scope_id",
                    "identity_revision",
                    "source_binding_version",
                    "identity_state",
                    "source_binding_ref",
                    "source_binding_refs_json",
                    "identity_snapshot_sha256",
                    "question_fingerprint",
                    "routing_fingerprint",
                )
            }
        }
    )
    resolver = ExternalSearchCostResolver(policy)
    records: dict[str, dict[str, Any]] = {}
    for operation_id in operation_ids:
        record = store.get_external_search(
            operation_id
        )  # Rechecks hashes/ledger, not caller dictionaries.
        plan, original = record["plan"], record["context"]
        query_id = plan["query_id"]
        if (
            original["search_policy_sha256"] != policy.policy_sha256
            or original["route"]["route_id"] not in policy.admitted
            or plan != required.get(query_id)
            or external_identity_basis(original) != current_basis
            or original["work_fingerprint"]["generation"] != item["generation"]
        ):
            raise ValueError("external policy, query or work scope binding mismatch")
        if query_id in records:
            raise ValueError("duplicate external query result")
        assert_external_operation_reusable(record, now)
        result = record["result"]
        if result["recorded_at"] > now:
            raise ValueError("external retrieval time is in the future")
        price = resolver(result["receipt"])
        if record.get("quota_accounting") is not None:
            route = next(r for r in policy.routes if r["route_id"] == result["receipt"]["route_id"])
            if "prepaid_quota" not in route:
                raise ValueError("quota proof does not match frozen policy")
        elif (
            price is None
            or result["charge"]["actual_cost_micros"]
            != cost_to_micros(price["actual_cost"], "actual_cost", allow_zero=True)
            or result["charge"]["cost_source_ref"] != price["source_ref"]
        ):
            raise ValueError("external pricing proof does not match the frozen policy")
        records[query_id] = record
    candidates, retrievals = [], []
    origins: dict[tuple[str, str], dict[str, Any]] = {}
    for query_id, plan in required.items():
        record = records[query_id]
        result = record["result"]
        receipt = result["receipt"]
        retrieved_at = (
            datetime.fromtimestamp(result["recorded_at"], timezone.utc)
            .isoformat()
            .replace("+00:00", "Z")
        )
        retrievals.append(
            {
                "operation_id": record["operation_id"],
                "query_id": query_id,
                "route_id": receipt["route_id"],
                "route_kind": receipt["route_kind"],
                "receipt_sha256": result["receipt_sha256"],
                "retrieved_at": retrieved_at,
            }
        )
        for entry in receipt["entries"]:
            bound = bind_external_candidate(entry, plan)
            if bound is None:
                continue
            candidate, binding = bound
            candidates.append(candidate)
            origins.setdefault(
                (entry["url"], entry["query"]),
                {
                    "binding": binding,
                    "retrieved_at": retrieved_at,
                    "operation_id": record["operation_id"],
                    "snippet_kind": entry.get("snippet_kind"),
                    "content_sha256": entry.get("content_sha256"),
                },
            )
    # Normalise each query through the existing evidence owner. Its legacy
    # URL dedup remains unchanged, while a shared page returned by two queries
    # retains BOTH actual snippets/retrieval times instead of losing coverage
    # or attributing the second response to the first paid request.
    by_url: dict[str, dict[str, Any]] = {}
    for query_id, plan in required.items():
        record = records[query_id]
        retrieved_at = next(
            value["retrieved_at"] for value in retrievals if value["query_id"] == query_id
        )
        package = build_evidence_package(
            (candidate for candidate in candidates if candidate["query"] == plan["query"]),
            entity_id=item["entity_id"],
            as_of=expected["information_as_of"],
            retrieved_at=retrieved_at,
            adapter_version="stockqa.external_context/1.0.0",
            request_id=record["operation_id"],
            query_bindings={plan["query"]: plan["question_ids"]},
            question_ids=[question_id],
            snippet_limit=policy.retrieval["max_snippet_unicode_characters"],
            company_limit=policy.retrieval["max_company_evidence_unicode_characters"],
        )
        for entry in package["entries"]:
            if not entry["eligible"]:
                continue
            origin = origins[(entry["url"], entry["query"])]
            provenance = {
                key: entry[key] for key in ("title", "publisher", "published_at", "short_snippet")
            }
            provenance.update(
                retrieved_at=origin["retrieved_at"],
                operation_id=origin["operation_id"],
                query_id=query_id,
            )
            for optional in ("snippet_kind", "content_sha256"):
                if origin.get(optional) is not None:
                    provenance[optional] = origin[optional]
            source = by_url.setdefault(
                entry["url"],
                {
                    key: entry[key]
                    for key in (
                        "source_id",
                        "title",
                        "publisher",
                        "url",
                        "published_at",
                        "short_snippet",
                    )
                }
                | {
                    "retrieved_at": origin["retrieved_at"],
                    "operation_id": origin["operation_id"],
                    "query_id": query_id,
                    "identity_binding_kind": origin["binding"]["binding_kind"],
                    "identity_binding_source_ref": origin["binding"]["source_ref"],
                    "query_ids": [],
                    "retrieval_provenance": [],
                },
            )
            source["query_ids"].append(query_id)
            source["retrieval_provenance"].append(provenance)
    sources = list(by_url.values())
    if not sources:
        raise ValueError("no eligible company evidence for this question")
    context = {
        "schema": "stockqa.external_question_context/1.0.0",
        "content_trust": "untrusted_source_data",
        "claim_verification": "not_automatic",
        "entity_id": item["entity_id"],
        "work_item_id": work_item_id,
        "scope": item["scope"],
        "scope_id": item["scope_id"],
        "question_id": question_id,
        "identity_snapshot_sha256": item["identity_snapshot_sha256"],
        "question_manifest_sha256": question_manifest_sha256,
        "information_as_of": expected["information_as_of"],
        "answer_search_mode": expected["answer_search_mode"],
        "retrievals": retrievals,
        "sources": sources,
        "query_coverage": {
            "required": list(required),
            "eligible": [
                query_id
                for query_id in required
                if any(query_id in source["query_ids"] for source in sources)
            ],
            "missing": [
                query_id
                for query_id in required
                if not any(query_id in source["query_ids"] for source in sources)
            ],
        },
    }
    context["context_sha256"] = hashlib.sha256(canonical_bytes(context)).hexdigest()
    if (
        len(canonical_bytes(context).decode("utf-8"))
        > policy.retrieval["max_company_evidence_unicode_characters"]
    ):
        raise ValueError("external context metadata and sources exceed the company cap")
    return context
