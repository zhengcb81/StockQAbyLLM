"""Short sources actually sent by the original research owner; never search proof."""

from __future__ import annotations

import copy
import hashlib
import json

from src.interfaces.provided_context_values import PROVIDED_MEMBER_FIELDS as _FIELDS
from src.interfaces.provided_context_values import validate_provided_sources as _sources
from src.storage.owner_decision_history_repo import (
    read_provided_sources as read_sources,
)


def canonical(value):
    return json.dumps(
        value, ensure_ascii=False, sort_keys=True, separators=(",", ":"), allow_nan=False
    )


def digest(value):
    return hashlib.sha256(canonical(value).encode("utf8")).hexdigest()


def prepare_provided_context(task, dynamic, *, store, work_item_ids, subject):
    """Called after original owner/task checks, before the actual send boundary."""
    board = task.evidence_board_doc
    if task.raw.get("protocol") != "iqs.company-scan-task/1.0.0" or not board.get("records"):
        return None
    reference = task.raw["evidence_epoch_ref"]
    raw = canonical(board).encode("utf8")
    if reference != dict(
        path="native-derived/evidence-board.json",
        bytes=len(raw),
        sha256=hashlib.sha256(raw).hexdigest(),
    ):
        raise ValueError("provided_context_original_board_mismatch")
    if (
        dynamic.get("company_ref") != task.company_ref
        or dynamic.get("information_cutoff") != task.raw["information_cutoff"]
    ):
        raise ValueError("provided_context_subject_or_cutoff_mismatch")
    original = {r["evidence_id"]: r for r in board["records"]}
    sent = []
    for record in dynamic.get("evidence", []):
        if record.get("evidence_id") not in original:
            continue  # Later search results do not become provided sources.
        if (
            record != original[record["evidence_id"]]
            or record.get("issuer_ref") != task.company_ref
        ):
            raise ValueError("provided_context_sent_record_mismatch")
        if hashlib.sha256(record["excerpt"].encode("utf8")).hexdigest() != record["excerpt_sha256"]:
            raise ValueError("provided_context_excerpt_mismatch")
        sent.append(record)
    if not sent:
        return None
    members = {}
    for work_id in work_item_ids:
        item = store.get_item(work_id)
        owner = store.get_owner_refresh_binding(work_id)
        if (
            owner is None
            or owner["binding"]["information_cutoff"] != task.raw["information_cutoff"]
            or owner["binding"]["perimeter_sha256"] != subject["perimeter_sha256"]
            or owner["binding"]["subject_key"]
            != subject["analysis_subject_id"] + "@" + str(subject["analysis_subject_revision"])
        ):
            raise ValueError("provided_context_original_owner_required")
        if (
            item["entity_id"] != subject["entity_id"]
            or item["scope"] != subject["scope"]
            or item["scope_id"] != subject["scope_id"]
        ):
            raise ValueError("provided_context_work_subject_mismatch")
        members[work_id] = {
            **{key: item[key] for key in _FIELDS},
            "owner_binding_sha256": owner["binding_sha256"],
        }
    return dict(
        schema="stockqa.provided_context/1.0.0",
        subject_ref=copy.deepcopy(subject),
        company_ref=copy.deepcopy(task.company_ref),
        information_cutoff=task.raw["information_cutoff"],
        evidence_epoch_ref=copy.deepcopy(reference),
        dynamic_context_sha256=digest(dynamic),
        records=_sources(sent, task.raw["information_cutoff"]),
        members=members,
    )


def assert_sent_context(context, prompt):
    """The original physical prompt must contain the exact actual dynamic JSON."""
    # Native search supplies bare user context; the existing research SDK
    # supplies its serialized messages. Inspect only actual user.content text,
    # never arbitrary nested JSON, configuration or a substring of a prompt.
    carriers = [prompt]
    try:
        messages = json.loads(prompt)
    except (ValueError, TypeError):
        messages = None
    if isinstance(messages, list):
        carriers.extend(
            message["content"]
            for message in messages
            if isinstance(message, dict)
            and message.get("role") == "user"
            and isinstance(message.get("content"), str)
        )
    matches = []
    for carrier in carriers:
        for line in carrier.splitlines():
            try:
                node = json.loads(line)
            except (ValueError, TypeError):
                continue
            if isinstance(node, dict) and digest(node) == context["dynamic_context_sha256"]:
                matches.append(node)
    if len(matches) != 1:
        raise ValueError("provided_context_not_actually_sent")
    node = matches[0]
    if (
        node.get("company_ref") != context["company_ref"]
        or node.get("information_cutoff") != context["information_cutoff"]
    ):
        raise ValueError("provided_context_sent_subject_mismatch")
    actual = {r["evidence_id"]: r for r in node.get("evidence", [])}
    for summary in context["records"]:
        record = actual.get(summary["evidence_id"])
        if record is None or _sources([record], context["information_cutoff"])[0] != summary:
            raise ValueError("provided_context_not_actually_sent")
        if (
            record.get("issuer_ref") != context["company_ref"]
            or hashlib.sha256(record["excerpt"].encode("utf8")).hexdigest()
            != record["excerpt_sha256"]
        ):
            raise ValueError("provided_context_sent_record_mismatch")


MODULE_API_PROTOCOL = "stockqa.quick-scan-provided-context-adapter/1.0.0"
STORE_TRANSACTION_PROTOCOL = "stockqa.quick_scan_work_store/1.4.0"
STORE_TABLE_DEPENDENCIES = frozenset(
    {
        "quick_scan_research_intent",
        "attempt",
        "quick_scan_question_pack_member",
        "quick_scan_question_pack_send",
        "work_item",
        "quick_scan_owner_refresh_binding",
    }
)
api_provided_context_assert_sent = assert_sent_context
api_provided_context_prepare = prepare_provided_context
api_provided_context_read_sources = read_sources
MODULE_API_EXPORTS = frozenset(
    {
        "api_provided_context_assert_sent",
        "api_provided_context_prepare",
        "api_provided_context_read_sources",
    }
)
