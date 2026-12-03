"""Verify a published research checkpoint against its original SQLite evidence."""

from typing import NoReturn

from src.interfaces.quick_scan_work_values import validate_safe_identifier
from src.interfaces.sqlite_reader import SQLiteReadConnection
from src.storage.attempt_repo import read_final_checkpoint_response
from src.storage.c06_observation_repo import read_observation_context
from src.storage.owner_decision_history_repo import derive_original_physical_receipt
from src.storage.research_intent_repo import (
    read_original_intent_response,
    research_intent_hashes_for_sdk,
)
from src.storage.research_output_repo import read_visible_output
from src.utils.quick_scan_result_outbox import canonical_sha256, strict_json_loads

KIND = "publish_saved_research"
PURPOSE = "research_no_verified_search"
WORK_KEYS = (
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


def reject_saved_research(reason: str) -> NoReturn:
    raise ValueError("saved_research_" + reason)


def native_publication_proof(request):
    return {
        "method": "native_owner_request",
        "request": request,
        "request_sha256": canonical_sha256(request),
    }


def _validate_native_source(connection, request):
    source = request["publication"]
    members = source["members"]
    sdk = source["native_sdk_id"]
    task = source["task_sha256"]
    intent = source["native_intent_sha256"]
    if research_intent_hashes_for_sdk(connection, task, sdk) != (intent,):
        reject_saved_research("checkpoint_original_task_invalid")
    original = read_original_intent_response(connection, task, intent)
    if not original or not original["native_receipt"] or not members:
        reject_saved_research("checkpoint_original_members_invalid")
    if (
        sorted(member["work_item_id"] for member in members) != original["work_item_ids"]
        or [member["question_id"] for member in members] != source["question_ids"]
        or request["work_item_id"] != members[0]["work_item_id"]
        or request["attempt_id"] != members[0]["attempt_id"]
        or request["physical"] != members[0]["physical"]
        or any(
            member["physical"]["execution_attempt_id"] != sdk
            or member["physical"]["subject_binding"]["subject_ref"] != source["subject_ref"]
            for member in members
        )
    ):
        reject_saved_research("checkpoint_original_members_invalid")


def saved_research_provenance(member, native, response):
    a = member["attempt"]
    return dict(
        attempt_lease_epoch=a["lease_epoch"],
        route_id=a["route_id"],
        route_provider=a["provider"],
        actual_provider=native["provider"],
        model_requested=a["model_requested"],
        actual_model=native["actual_model"],
        model_resolution_binding="durable-response-v1",
        response_sha256=response["response_sha256"],
        work_prompt_sha256=a["prompt_sha256"],
        provider_prompt_sha256=native["prompt_sha256"],
        request_id=native["request_id"],
        provider_attempt_id=native["attempt_id"],
        response_id=native["response_id"],
        search_receipt_id=None,
        response_status=native["response_status"],
        http_status_code=native["http_status_code"],
        search_status="unverified",
        source_urls=member["source_urls"],
        response_completed_at=native["completed_at"],
        receipt_sha256=response["receipt_sha256"],
        answer_contract="saved-research-nonscored-v1",
        execution_kind=PURPOSE,
    )


def validate_saved_research_checkpoint(
    connection: SQLiteReadConnection, row, payload, *, validate_status=True
):
    """A new explicit checkpoint variant; old versions keep old validators."""
    if (
        payload.get("checkpoint_schema") != "quick-scan-answer"
        or payload.get("checkpoint_schema_version") != 3
        or row["checkpoint_schema_version"] != 3
        or payload.get("work_item_id") != row["work_item_id"]
        or payload.get("attempt_id") != row["attempt_id"]
        or payload.get("checkpointed_at") != row["checkpointed_at"]
    ):
        reject_saved_research("checkpoint_binding_invalid")
    item = dict(
        connection.execute(
            "SELECT * FROM work_item WHERE work_item_id=?", (row["work_item_id"],)
        ).fetchone()
    )
    attempt = connection.execute(
        "SELECT * FROM attempt WHERE attempt_id=? AND work_item_id=?",
        (row["attempt_id"], row["work_item_id"]),
    ).fetchone()
    if (
        attempt is None
        or payload.get("work") != {k: item[k] for k in WORK_KEYS}
        or item["identity_state"] != "verified"
        or validate_status
        and item["status"] not in {"result_ready", "delivered"}
    ):
        reject_saved_research("checkpoint_original_work_invalid")
    publication = payload.get("publication", {})
    request = publication.get("request", {})
    if request.get("kind") != KIND or request.get("purpose") != PURPOSE:
        reject_saved_research("checkpoint_publication_proof_invalid")
    if "method" in publication:
        if publication != native_publication_proof(request):
            reject_saved_research("checkpoint_publication_proof_invalid")
        _validate_native_source(connection, request)
    else:
        grant = publication.get("grant", {})
        if (
            grant.get("request_sha256") != canonical_sha256(request)
            or not isinstance(grant.get("confirmation_id"), str)
            or not grant["confirmation_id"].startswith("rc1_")
        ):
            reject_saved_research("checkpoint_publication_proof_invalid")
    members = request["publication"]["members"]
    member = next((m for m in members if m["work_item_id"] == item["work_item_id"]), None)
    if (
        member is None
        or member["attempt_id"] != attempt["attempt_id"]
        or member["generation"] != item["generation"]
    ):
        reject_saved_research("checkpoint_original_member_invalid")
    if derive_original_physical_receipt(connection, item, attempt) != member["physical"]:
        reject_saved_research("checkpoint_native_proof_changed")
    native = read_visible_output(connection, request["publication"]["native_sdk_id"])
    if (
        native is None
        or connection.execute(
            "SELECT payload_sha256 FROM quick_scan_research_visible_output WHERE attempt_id=?",
            (native["attempt_id"],),
        ).fetchone()[0]
        != request["publication"]["safe_payload_sha256"]
    ):
        reject_saved_research("checkpoint_safe_source_changed")
    original_output = native["visible_output"]
    calls = original_output["tool_calls"]
    if calls:
        if len(calls) != 1 or calls[0].get("name") != "submit_answers":
            reject_saved_research("checkpoint_original_carrier_invalid")
        args = calls[0]["arguments"]
        if isinstance(args, str):
            args = strict_json_loads(args)
        declared = args.get("question_ids")
        originals = args.get("answers")
    else:
        args = strict_json_loads(original_output["content"])
        declared = args.get("declared_question_ids")
        originals = args.get("answers")
    if not isinstance(originals, list) or declared != request["publication"]["question_ids"]:
        reject_saved_research("checkpoint_original_declarations_invalid")
    matching = [a for a in originals if a.get("question_id") == item["question_id"]]
    if len(matching) != 1:
        reject_saved_research("checkpoint_original_answer_changed")
    if canonical_sha256(matching[0]) != member["answer_sha256"]:
        reject_saved_research("checkpoint_original_answer_changed")
    standard = connection.execute(
        "SELECT * FROM quick_scan_standard_answer WHERE work_item_id=?",
        (item["work_item_id"],),
    ).fetchone()
    if standard is None:
        reject_saved_research("checkpoint_standard_body_required")
    body = strict_json_loads(standard["answer_json"])
    if not isinstance(body, dict):
        reject_saved_research("checkpoint_nonscored_body_invalid")
    if canonical_sha256(body) != member["answer_sha256"]:
        reject_saved_research("checkpoint_nonscored_body_invalid")
    if (
        body["status"] not in {"unknown", "insufficient_evidence", "not_applicable"}
        or body["score"] is not None
    ):
        reject_saved_research("checkpoint_nonscored_body_invalid")
    expected = dict(
        entity_id=item["entity_id"],
        question_id=item["question_id"],
        status=body["status"],
        score=None,
        description=body["summary"],
    )
    validate_safe_identifier(item["work_item_id"], "work_item_id")
    context = read_observation_context(connection, item["work_item_id"])
    if context is None:
        reject_saved_research("checkpoint_body_context_changed")
    if context["context_sha256"] != member["context_sha256"] or payload.get("answer") != expected:
        reject_saved_research("checkpoint_body_context_changed")
    response = read_final_checkpoint_response(
        connection, attempt, member["physical"]["receipt_sha256"]
    )
    original = response["receipt"]
    m = dict(
        attempt=dict(attempt),
        source_urls=list(dict.fromkeys(e["url"] for e in body["evidence"])),
    )
    if payload.get("provenance") != saved_research_provenance(m, original, response):
        reject_saved_research("checkpoint_provenance_invalid")
    return {
        k: row[k]
        for k in (
            "checkpoint_id",
            "work_item_id",
            "attempt_id",
            "checkpoint_schema_version",
            "payload_sha256",
            "checkpointed_at",
        )
    } | dict(payload=payload)
