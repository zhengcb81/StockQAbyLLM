"""Reconstruct question evidence from a narrow original read capability."""

from __future__ import annotations

import hashlib
import json
import re
from datetime import date, datetime, timedelta, timezone
from typing import Any, Protocol, runtime_checkable

from src.config.quick_scan_search_policy import (
    QUOTA_POLICY_SCHEMA_ID,
    TOOLS_POLICY_SCHEMA_ID,
    SearchPolicy,
    execution_query_plans,
)
from src.core.quick_scan_external_match import (
    assert_external_operation_reusable,
    bind_external_candidate,
    external_identity_basis,
)
from src.core.quick_scan_locale_values import parse_external_locale
from src.interfaces.quick_scan_work_values import Lease
from src.storage.work_item_repo import assert_work_lease
from src.utils.quick_scan_cost_resolver import ExternalSearchCostResolver
from src.utils.quick_scan_evidence import build_evidence_package
from src.utils.quick_scan_result_outbox import canonical_bytes


def _clean_query_text(value: Any, *, max_chars: int = 120) -> str:
    if not isinstance(value, str):
        return ""
    cleaned = "".join(ch if ord(ch) >= 32 else " " for ch in value)
    cleaned = " ".join(cleaned.split()).strip()
    if len(cleaned) > max_chars:
        cleaned = cleaned[:max_chars].rstrip()
    return cleaned


def _valid_iso_date(value: Any) -> str | None:
    if not isinstance(value, str) or len(value.strip()) != 10:
        return None
    candidate = value.strip()
    try:
        return candidate if date.fromisoformat(candidate).isoformat() == candidate else None
    except ValueError:
        return None


def _utc_date_from_epoch(epoch: Any) -> str:
    seconds = float(epoch) if isinstance(epoch, (int, float)) else 0.0
    return (datetime(1970, 1, 1, tzinfo=timezone.utc) + timedelta(seconds=seconds)).date().isoformat()


def _resolve_observation_document(
    store: Any, work_item_id: str, observation_context: dict[str, Any] | None
) -> dict[str, Any]:
    if isinstance(observation_context, dict):
        nested = observation_context.get("context")
        return nested if isinstance(nested, dict) else observation_context
    getter = getattr(store, "get_observation_context", None)
    if callable(getter):
        stored = getter(work_item_id)
        if isinstance(stored, dict):
            nested = stored.get("context")
            return nested if isinstance(nested, dict) else stored
    return {}


def _as_dict(value: Any) -> dict[str, Any]:
    return value if isinstance(value, dict) else {}


_PROMPT_HEADER_RE = re.compile(r"对象与口径\s*=\s*(\{.*\})")


def _extract_prompt_header_context(raw_prompt: Any) -> dict[str, Any]:
    """Extract structured company/ticker metadata embedded in IQS frozen prompt headers."""
    if not isinstance(raw_prompt, str) or not raw_prompt.strip():
        return {}
    first_line = next((line.strip() for line in raw_prompt.splitlines() if line.strip()), "")
    match = _PROMPT_HEADER_RE.search(first_line)
    if match is None:
        return {}
    try:
        parsed = json.loads(match.group(1))
    except ValueError:
        return {}
    return parsed if isinstance(parsed, dict) else {}


def _extract_prompt_topic_line(raw_prompt: Any) -> str:
    """Return the first substantive question line, skipping structured header lines."""
    if not isinstance(raw_prompt, str) or not raw_prompt.strip():
        return ""
    lines = [line.strip() for line in raw_prompt.splitlines() if line.strip()]
    for line in lines:
        if _PROMPT_HEADER_RE.search(line):
            continue
        return line
    return lines[0] if lines else ""


def _extract_cutoff_from_observation(obs_doc: dict[str, Any], question_id: str) -> str | None:
    questions_map = _as_dict(obs_doc.get("questions"))
    q_entry = _as_dict(questions_map.get(question_id)) or obs_doc
    q_meta = _as_dict(q_entry.get("metadata"))
    profile = _as_dict(obs_doc.get("profile"))
    for candidate in (
        obs_doc.get("information_cutoff"),
        obs_doc.get("information_as_of"),
        q_meta.get("information_cutoff"),
        profile.get("as_of"),
    ):
        valid = _valid_iso_date(candidate)
        if valid is not None:
            return valid
    return None


def synthesize_dynamic_query_plans(
    store: Any,
    item: dict[str, Any],
    policy: SearchPolicy,
    *,
    question_manifest_sha256: str,
    observation_context: dict[str, Any] | None = None,
    identity: dict[str, Any] | None = None,
) -> tuple[list[dict[str, Any]], str, str]:
    """Synthesize 1-2 deterministic, bounded per-question queries when execution_plan is None."""
    question_id = item["question_id"]
    obs_doc = _resolve_observation_document(store, item["work_item_id"], observation_context)
    questions_map = _as_dict(obs_doc.get("questions"))
    q_entry = _as_dict(questions_map.get(question_id)) or obs_doc
    q_meta = _as_dict(q_entry.get("metadata"))
    subject_binding = _as_dict(q_entry.get("subject_binding"))
    q_contract = _as_dict(subject_binding.get("question_contract"))
    profile = _as_dict(obs_doc.get("profile"))
    identity_doc = _as_dict(identity)
    prompt_header = _extract_prompt_header_context(
        q_contract.get("prompt")
    ) or _extract_prompt_header_context(obs_doc.get("question_text"))

    information_as_of = _extract_cutoff_from_observation(obs_doc, question_id)
    if information_as_of is None:
        information_as_of = _valid_iso_date(prompt_header.get("as_of"))
    if information_as_of is None:
        fallback_ts = item.get("created_at") if item.get("created_at") is not None else store.now()
        information_as_of = _utc_date_from_epoch(fallback_ts)
    cutoff_year = information_as_of[:4]

    company_name = ""
    for candidate in (
        obs_doc.get("canonical_name"),
        obs_doc.get("company_name"),
        profile.get("company"),
        profile.get("company_name"),
        q_meta.get("company_name"),
        q_contract.get("company_name"),
        identity_doc.get("canonical_name"),
        identity_doc.get("company_name"),
        prompt_header.get("company"),
        prompt_header.get("company_name"),
    ):
        company_name = _clean_query_text(candidate, max_chars=80)
        if company_name:
            break

    ticker = ""
    for candidate in (
        obs_doc.get("ticker"),
        profile.get("ticker"),
        q_meta.get("ticker"),
        identity_doc.get("ticker"),
        identity_doc.get("primary_ticker"),
        identity_doc.get("symbol"),
        prompt_header.get("ticker"),
    ):
        ticker = _clean_query_text(candidate, max_chars=32)
        if ticker:
            break

    subject_parts: list[str] = []
    if company_name:
        subject_parts.append(company_name)
    if ticker and not re.search(
        rf"(?<![A-Za-z0-9]){re.escape(ticker)}(?![A-Za-z0-9])",
        company_name,
        flags=re.IGNORECASE,
    ):
        subject_parts.append(ticker)
    if not subject_parts:
        subject_parts.append(_clean_query_text(item["entity_id"], max_chars=80))
    entity_label = " ".join(subject_parts)

    topic = ""
    for candidate in (
        obs_doc.get("question_topic"),
        q_entry.get("question_topic"),
        q_contract.get("title"),
        q_contract.get("topic"),
        q_contract.get("name"),
    ):
        topic = _clean_query_text(candidate, max_chars=80)
        if topic:
            break
    if not topic:
        for raw_prompt in (q_contract.get("prompt"), obs_doc.get("question_text")):
            line = _extract_prompt_topic_line(raw_prompt)
            if line:
                topic = _clean_query_text(line, max_chars=80)
                if topic:
                    break
    if not topic:
        field_id = q_meta.get("field_id")
        if isinstance(field_id, str) and field_id.strip():
            cleaned_field = re.sub(r"^(?:score|fact)\.", "", field_id.strip())
            topic = _clean_query_text(cleaned_field.replace("_", " ").replace(".", " "), max_chars=80)
    if not topic:
        topic = _clean_query_text(question_id.replace("_", " "), max_chars=80)

    locale: str | None = None
    for candidate in (
        obs_doc.get("locale"),
        profile.get("locale"),
        policy.retrieval.get("default_locale"),
    ):
        if isinstance(candidate, str) and parse_external_locale(candidate) is not None:
            locale = candidate
            break
    if locale is None:
        has_cjk = any(0x4E00 <= ord(ch) <= 0x9FFF for ch in f"{entity_label} {topic}")
        locale = "zh-CN" if has_cjk else "en-US"

    query_count = 2 if policy.retrieval.get("dynamic_queries_per_question") == 2 else 1
    primary_query = _clean_query_text(f"{entity_label} {topic} {cutoff_year}", max_chars=240)
    queries = [primary_query]
    if query_count == 2:
        filing_hint = "年报 财报" if locale.startswith("zh") else "annual report filing"
        secondary_query = _clean_query_text(
            f"{entity_label} {filing_hint} {topic} {cutoff_year}", max_chars=240
        )
        if secondary_query and secondary_query != primary_query:
            queries.append(secondary_query)

    is_v1_2 = policy.schema_id in {TOOLS_POLICY_SCHEMA_ID, QUOTA_POLICY_SCHEMA_ID}
    ttl_seconds = policy.retrieval.get("search_ttl_seconds")
    if type(ttl_seconds) is not int or ttl_seconds < 1:
        ttl_seconds = 3600
    top_k = policy.retrieval.get("default_top_k")
    if type(top_k) is not int or top_k < 1:
        top_k = 5
    company_limit = policy.retrieval.get("max_company_evidence_unicode_characters", 30000)
    snippet_limit = policy.retrieval.get("max_snippet_unicode_characters", 500)

    common: dict[str, Any] = {
        "schema_version": (
            "quick_scan_external_plan/1.2.0" if is_v1_2 else "quick_scan_external_plan/1.1.0"
        ),
        "entity_id": item["entity_id"],
        "identity_snapshot_sha256": item["identity_snapshot_sha256"],
        "question_manifest_sha256": question_manifest_sha256,
        "information_as_of": information_as_of,
        "locale": locale,
        "ttl_seconds": ttl_seconds,
        "company_limit": company_limit,
        "snippet_limit": snippet_limit,
        "entity_domain_bindings": [],
    }
    if is_v1_2:
        common.update(
            operation="search",
            source_operation_id=None,
            source_receipt_sha256=None,
        )

    plans = [
        {
            **common,
            "query_id": f"dyn_{question_id}_{index}",
            "query": query_text,
            "question_ids": [question_id],
            "top_k": top_k,
        }
        for index, query_text in enumerate(queries, start=1)
    ]
    mode_map = {
        "external_context": "external_context_only",
        "explicit_hybrid": "native_with_external_context",
    }
    answer_search_mode = mode_map.get(policy.mode, "external_context_only")
    return plans, information_as_of, answer_search_mode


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
    observation_context: dict[str, Any] | None = None,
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
    question_id = item["question_id"]
    expected = policy.execution_plan
    dynamic_mode = expected is None
    if not dynamic_mode:
        if (
            expected is None
            or expected["entity_id"] != item["entity_id"]
            or expected["identity_snapshot_sha256"] != item["identity_snapshot_sha256"]
            or expected["question_manifest_sha256"] != question_manifest_sha256
        ):
            raise ValueError("external policy does not match the independently frozen work authority")
        required = {plan["query_id"]: plan for plan in plans if question_id in plan["question_ids"]}
        if not required:
            raise ValueError("external policy has no frozen queries for this question")
        information_as_of = expected["information_as_of"]
        answer_search_mode = expected["answer_search_mode"]
    else:
        obs_doc = _resolve_observation_document(store, work_item_id, observation_context)
        obs_cutoff = _extract_cutoff_from_observation(obs_doc, question_id)
        required = {}
        mode_map = {
            "external_context": "external_context_only",
            "explicit_hybrid": "native_with_external_context",
        }
        answer_search_mode = mode_map.get(policy.mode, "external_context_only")
        information_as_of = obs_cutoff or ""
    if (
        not isinstance(operation_ids, list)
        or not operation_ids
        or any(not isinstance(value, str) for value in operation_ids)
    ):
        raise ValueError("external operation identifiers required")
    if len(operation_ids) != len(set(operation_ids)):
        raise ValueError("duplicate external operation identifiers")
    if not dynamic_mode and len(operation_ids) != len(required):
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
        if dynamic_mode:
            if (
                original["search_policy_sha256"] != policy.policy_sha256
                or original["route"]["route_id"] not in policy.admitted
                or plan["entity_id"] != item["entity_id"]
                or plan["identity_snapshot_sha256"] != item["identity_snapshot_sha256"]
                or plan["question_manifest_sha256"] != question_manifest_sha256
                or question_id not in plan["question_ids"]
                or external_identity_basis(original) != current_basis
                or original["work_fingerprint"]["generation"] != item["generation"]
            ):
                raise ValueError("external policy, query or work scope binding mismatch")
            required[query_id] = plan
            plan_as_of = plan["information_as_of"]
            if not information_as_of:
                information_as_of = plan_as_of
            elif plan_as_of < information_as_of:
                information_as_of = plan_as_of
        elif (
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
        resolver.verify_recorded_charge(record)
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
        effective_plan = (
            plan
            if plan["information_as_of"] <= information_as_of
            else {**plan, "information_as_of": information_as_of}
        )
        for entry in receipt["entries"]:
            bound = bind_external_candidate(entry, effective_plan)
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
            as_of=information_as_of,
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
        "information_as_of": information_as_of,
        "answer_search_mode": answer_search_mode,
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
