"""Read-only inspection and derivation of saved native safe research publications.

Uses ONLY ``ReadOnlyWorkView`` and canonical ``src.storage/*`` read repositories;
never imports ``QuickScanWorkStore`` or legacy write-side journal facades.
"""

from __future__ import annotations

import copy
import hashlib
import stat
import sys
from datetime import datetime, timezone
from importlib import import_module
from pathlib import Path

from src.storage import research_checkpoint_repo
from src.storage.owner_decision_history_repo import derive_original_physical_receipt
from src.storage.refresh_admission_inputs import read_inspection_json
from src.storage.research_intent_repo import (
    read_original_intent_response,
    research_intent_hashes_for_sdk,
)
from src.storage.subject_dispatch_repo import receipt_record
from src.storage.work_ledger_queries import ReadOnlyWorkView
from src.utils.quick_scan_component_api import (
    companion_import_roots,
    supports_public_api_operations,
)

from .quick_scan_observation_context import (
    frozen_question_contract,
    validate_standard_answer,
)
from .quick_scan_result_outbox import (
    canonical_sha256,
    strict_json_loads,
)

KIND = research_checkpoint_repo.KIND
PURPOSE = research_checkpoint_repo.PURPOSE
WORK_KEYS = research_checkpoint_repo.WORK_KEYS
_reject = research_checkpoint_repo.reject_saved_research
validate_checkpoint = research_checkpoint_repo.validate_saved_research_checkpoint


def _task(bundle):
    company_api = import_module("iqs_company_agent_lab.api")
    if not isinstance(bundle, bytes):
        _reject("original_bundle_bytes_required")
    raw = strict_json_loads(bundle.decode("utf8"))
    try:
        return company_api.task_contract_from_bundle(raw)
    except (AttributeError, KeyError, TypeError, ValueError) as error:
        raise ValueError("saved_research_company_task_contract_invalid") from error


def derive_publication_in_transaction(store, connection, bundle, sdk_id, key, *, reuse_saved=False):
    company_api = import_module("iqs_company_agent_lab.api")
    runtime_api = import_module("iqs_agent_runtime_lab.api")

    task = _task(bundle)
    if not isinstance(key, str) or not key or len(key) > 160:
        _reject("action_key_invalid")
    view = ReadOnlyWorkView.from_transaction(store.path, connection)
    task_sha256 = canonical_sha256(task["raw"])
    candidates = research_intent_hashes_for_sdk(connection, task_sha256, sdk_id)
    if len(candidates) != 1:
        _reject("original_task_native_intent_required")
    intent_sha256 = candidates[0]
    original = read_original_intent_response(connection, task_sha256, intent_sha256)
    if original is None or not original.get("native_receipt") or not original.get("visible_output"):
        _reject("safe_native_response_required")
    receipt = original["native_receipt"]
    visible = original["visible_output"]
    workids = original["work_item_ids"]
    items = {w: dict(view.get_item(w)) for w in workids}
    selected = [q for q in task["question_ids"] if q in {i["question_id"] for i in items.values()}]
    if len(selected) != len(items):
        _reject("original_pack_members_required")
    runtime_api.batch_response_scope(task, selected)
    output = visible["visible_output"]
    projected = runtime_api.project_batch_response(
        task,
        selected,
        content=output["content"],
        tool_calls=output["tool_calls"],
        finish_reason=output["finish_reason"],
    )
    payload = company_api.parse_answers_payload(projected["content"])
    bodies = {a["question_id"]: a for a in payload["answers"]}
    validation = company_api.validate_task_answers(
        task, [bodies[qid] for qid in selected], claim_kind_gate=True
    )
    bodies = {a["question_id"]: a for a in validation["answers"]}
    members = []
    saved_key = None
    for qid in selected:
        body = bodies[qid]
        if (
            body.get("status") not in {"unknown", "insufficient_evidence", "not_applicable"}
            or body.get("score") is not None
        ):
            _reject("nonscored_only")
        item = next(i for i in items.values() if i["question_id"] == qid)
        if item["identity_state"] != "verified":
            _reject("original_identity_unverified")
        state = research_checkpoint_repo.read_publication_member_state(connection, item)
        if not state.attempts:
            _reject("original_attempt_required")
        attempt = state.attempts[0]
        physical = derive_original_physical_receipt(connection, item, attempt)
        if physical["execution_attempt_id"] != sdk_id:
            _reject("foreign_native_attempt")
        context = view.get_observation_context(item["work_item_id"])
        if context is None:
            _reject("frozen_context_required")
        urls = list(dict.fromkeys(e["url"] for e in body["evidence"]))
        normal = dict(
            entity_id=item["entity_id"],
            question_id=qid,
            status=body["status"],
            score=None,
            description=body["summary"],
        )
        question_context = context["context"]["questions"][qid]
        validate_standard_answer(
            body,
            metadata=question_context["metadata"],
            question_contract=frozen_question_contract(question_context),
            normalized_answer=normal,
            source_urls=urls,
            research_only=True,
        )
        dispatch = receipt_record(connection, state.subject_receipt_row)
        cp = state.checkpoint_row
        if state.has_later_generation and (cp is None or not reuse_saved):
            _reject("generation_superseded")
        if cp is None:
            if item["status"] not in {"uncertain", "leased"}:
                _reject("unpublished_work_state_required")
            if item["status"] == "leased":
                if item["lease_expires_at"] is None:
                    _reject("lease_state_invalid")
                now = store.current_time() if isinstance(store, ReadOnlyWorkView) else store.now()
                if item["lease_expires_at"] > now:
                    _reject("active_generation_lease_not_publication")
            if state.has_result_delivery:
                _reject("existing_delivery_without_checkpoint")
        else:
            saved = strict_json_loads(cp["payload_json"])
            previous_key = saved.get("publication", {}).get("request", {}).get("idempotency_key")
            if (
                cp["checkpoint_schema_version"] != 3
                or not isinstance(previous_key, str)
                or not previous_key
                or saved_key is not None
                and previous_key != saved_key
                or not reuse_saved
                and previous_key != key
            ):
                _reject("checkpoint_conflict")
            saved_key = previous_key
            if item["status"] not in {"result_ready", "delivered"}:
                _reject("published_work_state_invalid")
        members.append(
            dict(
                item=item,
                attempt=dict(attempt),
                physical=physical,
                standard_answer=copy.deepcopy(body),
                normalized_answer=normal,
                source_urls=urls,
                context=context,
                subject_dispatch_receipt=dispatch,
            )
        )
    publication = dict(
        protocol="stockqa.saved_research_publication/1.0.0",
        task_sha256=canonical_sha256(task["raw"]),
        task_bundle_sha256=hashlib.sha256(bundle).hexdigest(),
        execution_profile_sha256=task["raw"]["execution_profile_sha256"],
        native_sdk_id=sdk_id,
        native_intent_sha256=intent_sha256,
        safe_payload_sha256=research_checkpoint_repo.read_visible_output_payload_sha256(
            connection, visible["attempt_id"]
        ),
        evidence_epoch_sha256=validation["evidence_epoch_sha256"],
        information_cutoff=task["raw"]["information_cutoff"],
        c06_authority_sha256=task["raw"]["native_inputs"]["authority.json"]["sha256"],
        question_ids=selected,
        subject_ref=members[0]["physical"]["subject_binding"]["subject_ref"],
        members=[
            dict(
                work_item_id=m["item"]["work_item_id"],
                attempt_id=m["attempt"]["attempt_id"],
                question_id=m["item"]["question_id"],
                generation=m["item"]["generation"],
                physical=m["physical"],
                answer_sha256=canonical_sha256(m["standard_answer"]),
                context_sha256=m["context"]["context_sha256"],
            )
            for m in members
        ],
    )
    request = dict(
        kind=KIND,
        purpose=PURPOSE,
        work_item_id=members[0]["item"]["work_item_id"],
        attempt_id=members[0]["attempt"]["attempt_id"],
        idempotency_key=saved_key or key,
        physical=members[0]["physical"],
        publication=publication,
    )
    return dict(
        request=request,
        members=members,
        task=task,
        native_receipt=receipt,
        native_visible=visible,
    )


def derive_publication(store, bundle, *, sdk_id, idempotency_key, reuse_saved=False):
    with research_checkpoint_repo.open_publication_read_snapshot(store) as connection:
        return derive_publication_in_transaction(
            store,
            connection,
            bundle,
            sdk_id,
            idempotency_key,
            reuse_saved=reuse_saved,
        )


def publication_receipt(request, work_item_ids, package_ids, confirmation_id):
    return dict(
        package_ids=package_ids,
        protocol="stockqa.saved_research_publication_receipt/1.0.0",
        work_item_ids=work_item_ids,
        request_sha256=canonical_sha256(request),
        confirmation_id=confirmation_id,
        API_requests=0,
        formal_search_checkpoint_created=False,
    )


def archived_publication(reader, bundle, sdk_id):
    if not isinstance(bundle, bytes):
        _reject("original_bundle_bytes_required")
    task = strict_json_loads(bundle)
    task_sha = canonical_sha256(task["raw"])
    with ReadOnlyWorkView(reader.path).inspection_transaction() as connection:
        intents = research_intent_hashes_for_sdk(connection, task_sha, sdk_id)
        if len(intents) != 1:
            return None
        original = read_original_intent_response(connection, task_sha, intents[0])
        if not original or not original["native_receipt"]:
            return None
        view = ReadOnlyWorkView.from_transaction(reader.path, connection)
        stored = {}
        for work_id in original["work_item_ids"]:
            checkpoint = view.get_answer_checkpoint(work_id, allow_research=True)
            delivery = view.get_result_delivery(work_id) if checkpoint is not None else None
            if (
                not checkpoint
                or checkpoint["checkpoint_schema_version"] != 3
                or not delivery
                or not delivery.get("package")
            ):
                return None
            stored[work_id] = (checkpoint["payload"], delivery["package_id"])
        if not stored:
            return None
        proof = next(iter(stored.values()))[0]["publication"]
        request = proof["request"]
        source = request["publication"]
        ordered = [member["work_item_id"] for member in source["members"]]
        if (
            source["task_sha256"] != task_sha
            or source["task_bundle_sha256"] != hashlib.sha256(bundle).hexdigest()
            or source["native_sdk_id"] != sdk_id
            or source["native_intent_sha256"] != intents[0]
            or sorted(ordered) != original["work_item_ids"]
            or any(payload["publication"] != proof for payload, _ in stored.values())
        ):
            _reject("immutable_publication_conflict")
        members = [
            {
                "subject_dispatch_receipt": view.get_subject_dispatch_receipt(member["attempt_id"]),
            }
            for member in source["members"]
        ]
        receipt = publication_receipt(
            request,
            ordered,
            [stored[wid][1] for wid in ordered],
            proof.get("grant", {}).get("confirmation_id"),
        )
        return {"request": request, "task": task, "members": members, "receipt": receipt}


def read_publication(
    reader,
    bundle,
    sdk_id,
    action_key,
    *,
    expected_request=None,
    deployment=None,
    derive_fn=None,
):
    """Resolve the same recorded work for both inspection and local publication."""
    if not isinstance(action_key, str) or not action_key or len(action_key) > 160:
        _reject("action_key_invalid")
    if (
        expected_request is not None
        and hashlib.sha256(bundle).hexdigest()
        != expected_request["publication"]["task_bundle_sha256"]
    ):
        _reject("original_bundle_bytes_changed")
    archive = archived_publication(reader, bundle, sdk_id)
    if archive is not None:
        prior = {**archive["request"], "idempotency_key": action_key}
        if expected_request is None or expected_request == prior:
            return archive
        # A new validation may calculate a new evidence-board epoch for the same bytes.
        # Verify that claim with the selected component, keeping the stored receipt intact.
        current_epoch = expected_request["publication"]["evidence_epoch_sha256"]
        if expected_request != {
            **prior,
            "publication": {**prior["publication"], "evidence_epoch_sha256": current_epoch},
        }:
            _reject("executor_original_request_mismatch")
    if deployment is not None:
        native_dependencies(
            read_inspection_json(deployment) if isinstance(deployment, Path) else deployment
        )
    deriver = derive_publication if derive_fn is None else derive_fn
    before = deriver(reader, bundle, sdk_id=sdk_id, idempotency_key=action_key, reuse_saved=True)
    if expected_request is not None and expected_request != {
        **before["request"],
        "idempotency_key": action_key,
    }:
        _reject("executor_original_request_mismatch")
    return archive if archive is not None else before


def _publication_inspection(value, request):
    """Return the verified original decision with its actual dispatch receipts."""
    return dict(
        protocol="stockqa.work_decision_inspection/1.2.0",
        request=copy.deepcopy(request),
        request_sha256=canonical_sha256(request),
        subject_dispatch_receipts=[m["subject_dispatch_receipt"] for m in value["members"]],
        observed_at=datetime.now(timezone.utc).isoformat().replace("+00:00", "Z"),
        API_requests=0,
        database_writes=0,
    )


def derive_publication_inspection(path, intent, *, policy, task_path, deployment):
    value = read_publication(
        ReadOnlyWorkView(path),
        task_path.read_bytes(),
        intent["sdk_id"],
        intent["idempotency_key"],
        deployment=deployment,
    )
    return _publication_inspection(
        value, {**value["request"], "idempotency_key": intent["idempotency_key"]}
    )


def inspect_publication(path, request, *, policy, task_bundle, deployment=None):
    value = read_publication(
        ReadOnlyWorkView(path),
        task_bundle,
        request["publication"]["native_sdk_id"],
        request["idempotency_key"],
        expected_request=request,
        deployment=deployment,
    )
    return _publication_inspection(value, request)


def _supports_declared_public_facade(module, family, minimum_version, operations):
    """Require every invoked operation to be both declared and callable."""
    return supports_public_api_operations(module, family, minimum_version, operations)


def native_dependencies(deployment):
    """Only two fixed original component roles; no factory or global install."""
    roles = {
        "company_agent_code_root": "iqs_company_agent_lab",
        "runtime_code_root": "iqs_agent_runtime_lab",
    }
    if not isinstance(deployment, dict) or set(deployment) != set(roles):
        _reject("fixed_component_roles_required")
    roots = {}
    inits = {}
    for key, package in roles.items():
        root = Path(deployment[key])
        if not root.is_absolute():
            _reject("absolute_component_root_required")
        init = root / "src" / package / "__init__.py"
        for path in (init, *init.parents):
            if path.exists():
                info = path.lstat()
                if (
                    path.is_symlink()
                    or getattr(info, "st_file_attributes", 0)
                    & getattr(stat, "FILE_ATTRIBUTE_REPARSE_POINT", 0)
                    or stat.S_ISREG(info.st_mode)
                    and info.st_nlink != 1
                ):
                    _reject("component_root_redirected")
        init = root / "src" / package / "__init__.py"
        if not init.is_file():
            _reject("original_component_package_missing")
        if not init.resolve().is_relative_to(root.resolve() / "src" / package):
            _reject("component_root_redirected")
        loaded = sys.modules.get(package)
        loaded_file = getattr(loaded, "__file__", None)
        if loaded is not None and (
            not isinstance(loaded_file, str) or Path(loaded_file).resolve() != init.resolve()
        ):
            _reject("component_import_origin_changed")
        roots[package] = str(root / "src")
        inits[package] = init
    with companion_import_roots(roots):
        modules = {package: import_module(package) for package in roots}
        scan = import_module("iqs_company_agent_lab.api")
        mapping = import_module("iqs_agent_runtime_lab.api")
    for package, init in inits.items():
        module_file = getattr(modules[package], "__file__", None)
        if not isinstance(module_file, str) or Path(module_file).resolve() != init.resolve():
            _reject("component_import_origin_changed")
    if not _supports_declared_public_facade(
        scan,
        "iqs.company-agent-public-api",
        (2, 3, 0),
        ("task_contract_from_bundle", "validate_task_answers"),
    ) or not _supports_declared_public_facade(
        mapping,
        "iqs.agent-runtime-public-api",
        (1, 4, 0),
        ("batch_response_scope", "project_batch_response", "build_model_receipt"),
    ):
        _reject("original_component_capability_missing")


__all__ = [
    "KIND",
    "PURPOSE",
    "WORK_KEYS",
    "archived_publication",
    "derive_publication",
    "derive_publication_in_transaction",
    "derive_publication_inspection",
    "inspect_publication",
    "native_dependencies",
    "publication_receipt",
    "read_publication",
    "validate_checkpoint",
]
