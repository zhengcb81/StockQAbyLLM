"""Publish an existing native safe research response; never send or settle HTTP.

Recover the original task, SDK response, subject and work from their owner.
Legacy confirmed publications retain their existing receipt and consumer.
"""

from __future__ import annotations

import copy
import hashlib
import json
import uuid
from contextlib import closing
from datetime import datetime, timezone
from pathlib import Path

from src.storage import research_checkpoint_repo
from src.storage.attempt_repo import read_final_checkpoint_response
from src.storage.refresh_admission_inputs import read_inspection_json
from src.storage.research_delivery_authority import (
    require_checkpoint_publisher,
)
from src.storage.research_delivery_authority import (
    require_saved_publication_authority as require_saved_publication_authority,
)
from src.storage.research_intent_repo import (
    read_original_intent_response,
    research_intent_hashes_for_sdk,
)
from src.storage.work_ledger_queries import ReadOnlyWorkView
from src.utils.quick_scan_c06_authority import load_c06_authority
from src.utils.quick_scan_component_api import (
    companion_import_roots,
    supports_public_api_operations,
)
from src.utils.quick_scan_delivery_package import build_complete_checkpoint_package

from .quick_scan_known_outcome_journal import (
    api_known_outcome_journal_authorize as _authorize,
)
from .quick_scan_known_outcome_journal import (
    derive_original_physical_receipt,
)
from .quick_scan_result_outbox import (
    canonical_sha256,
    strict_json_loads,
)

KIND = research_checkpoint_repo.KIND
PURPOSE = research_checkpoint_repo.PURPOSE
WORK_KEYS = research_checkpoint_repo.WORK_KEYS
_reject = research_checkpoint_repo.reject_saved_research
_provenance = research_checkpoint_repo.saved_research_provenance
validate_checkpoint = research_checkpoint_repo.validate_saved_research_checkpoint


def _task(bundle):
    from importlib import import_module

    company_api = import_module("iqs_company_agent_lab.api")
    if not isinstance(bundle, bytes):
        _reject("original_bundle_bytes_required")
    raw = strict_json_loads(bundle.decode("utf8"))
    try:
        return company_api.task_contract_from_bundle(raw)
    except (AttributeError, KeyError, TypeError, ValueError) as error:
        raise ValueError("saved_research_company_task_contract_invalid") from error


def _derive(store, connection, bundle, sdk_id, key, *, reuse_saved=False):
    from importlib import import_module

    company_api = import_module("iqs_company_agent_lab.api")
    runtime_api = import_module("iqs_agent_runtime_lab.api")
    from .quick_scan_observation_context import (
        frozen_question_contract,
        validate_standard_answer,
    )
    from .quick_scan_subject_journal import receipt_record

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
        later = connection.execute(
            "SELECT 1 FROM work_item WHERE entity_id=? AND question_id=? AND scope=? AND scope_id=? AND generation>? LIMIT 1",
            (
                item["entity_id"],
                qid,
                item["scope"],
                item["scope_id"],
                item["generation"],
            ),
        ).fetchone()
        attempts = connection.execute(
            "SELECT * FROM attempt WHERE work_item_id=? ORDER BY ordinal DESC",
            (item["work_item_id"],),
        ).fetchall()
        if not attempts:
            _reject("original_attempt_required")
        attempt = attempts[0]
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
        pre = connection.execute(
            "SELECT * FROM quick_scan_subject_send_receipt WHERE attempt_id=?",
            (attempt["attempt_id"],),
        ).fetchone()
        dispatch = receipt_record(connection, pre)
        cp = connection.execute(
            "SELECT * FROM answer_checkpoint WHERE work_item_id=?",
            (item["work_item_id"],),
        ).fetchone()
        if later and (cp is None or not reuse_saved):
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
            if connection.execute(
                "SELECT 1 FROM quick_scan_result_delivery WHERE work_item_id=?",
                (item["work_item_id"],),
            ).fetchone():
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
        safe_payload_sha256=connection.execute(
            "SELECT payload_sha256 FROM quick_scan_research_visible_output WHERE attempt_id=?",
            (visible["attempt_id"],),
        ).fetchone()[0],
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
    inspection_transaction = getattr(store, "inspection_transaction", None)
    if callable(inspection_transaction):
        with inspection_transaction() as connection:
            return _derive(
                store,
                connection,
                bundle,
                sdk_id,
                idempotency_key,
                reuse_saved=reuse_saved,
            )
    with closing(store.connect()) as connection:
        connection.execute("BEGIN")
        try:
            return _derive(
                store,
                connection,
                bundle,
                sdk_id,
                idempotency_key,
                reuse_saved=reuse_saved,
            )
        finally:
            connection.rollback()


def _original_authority_path(task_path, reference):
    original = Path(reference["path"])
    if ".." in original.parts or (original.anchor and not original.is_absolute()):
        _reject("original_input_location_invalid")
    path = task_path.parent / original
    if original.is_absolute() or path.exists():
        return path
    # Historical cold sessions keep the original native inputs in the bundle
    # directory recorded by their run configuration.
    config = strict_json_loads((task_path.parent.parent / "run-config.json").read_bytes())
    return Path(config["bundle"]) / "authority.json"


def _original_c06_authority(task, *, authority_file, task_path):
    reference = task["raw"]["native_inputs"]["authority.json"]
    if task_path is not None:
        authority_file = _original_authority_path(task_path, reference)
    if not isinstance(authority_file, (str, Path)):
        _reject("original_authority_file_required")
    authority = load_c06_authority(authority_file)
    if authority["authority_sha256"] != reference["sha256"]:
        _reject("original_c06_authority_required")
    return authority


def _workspace_deployment(workspace, source_path):
    import stat

    if workspace is None:
        _reject("publication_workspace_required")
    config_root = workspace.absolute() / "config"
    path = Path(source_path)
    if not path.is_absolute() or ".." in path.parts or not path.is_relative_to(config_root):
        _reject("publication_deployment_outside_workspace_config")
    for entry in (path, *path.parents):
        info = entry.lstat()
        if stat.S_ISLNK(info.st_mode) or getattr(info, "st_file_attributes", 0) & getattr(
            stat, "FILE_ATTRIBUTE_REPARSE_POINT", 0
        ):
            _reject("publication_deployment_redirected")
        if entry == path and (not stat.S_ISREG(info.st_mode) or info.st_nlink != 1):
            _reject("publication_deployment_redirected")
    return path


def apply_saved_research_inspection(ledger, inspection_path, workspace):
    inspected = read_inspection_json(inspection_path)
    if inspected.get("protocol") != "stockwiki.work_decision_inspection/1.3.0":
        _reject("publication_source_required")
    source = inspected.get("publication_source")
    if not isinstance(source, dict) or set(source) != {"task_bundle", "deployment_config"}:
        _reject("publication_source_required")
    ref = source["task_bundle"]
    if not isinstance(ref, dict) or set(ref) != {"path", "sha256"}:
        _reject("original_bundle_reference_invalid")
    request = inspected["request"]["decision_request"]
    if request.get("kind") != KIND:
        _reject("original_intent_invalid")
    public = request["publication"]
    if ref["sha256"] != public["task_bundle_sha256"]:
        _reject("original_bundle_bytes_changed")
    task_path = Path(ref["path"])
    if not task_path.is_absolute():
        _reject("original_bundle_reference_invalid")
    deployment_path = _workspace_deployment(workspace, source["deployment_config"])
    return _apply_saved_task(
        ledger,
        task_path,
        deployment_path,
        public["native_sdk_id"],
        request["idempotency_key"],
        expected_request=request,
    )


def apply_saved_research_intent(ledger, intent_path, task_path, deployment_path):
    if not intent_path or not task_path:
        _reject("original_task_and_ledger_required")
    intent = read_inspection_json(intent_path)
    if set(intent) != {"kind", "sdk_id", "idempotency_key"} or intent.get("kind") != KIND:
        _reject("original_intent_invalid")
    return _apply_saved_task(
        ledger, task_path, deployment_path, intent["sdk_id"], intent["idempotency_key"]
    )


def _archived_publication(reader, bundle, sdk_id):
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
        receipt = _publication_receipt(
            request,
            ordered,
            [stored[wid][1] for wid in ordered],
            proof.get("grant", {}).get("confirmation_id"),
        )
        return {"request": request, "task": task, "members": members, "receipt": receipt}


def _apply_saved_task(
    ledger, task_path, deployment_path, sdk_id, action_key, *, expected_request=None
):
    if not ledger.is_file():
        _reject("original_task_and_ledger_required")
    return _publish_native_source(
        ReadOnlyWorkView(ledger),
        task_path.read_bytes(),
        sdk_id,
        action_key,
        task_path=task_path,
        deployment_path=deployment_path,
        expected_request=expected_request,
    )


def _publish_native_source(
    reader,
    bundle,
    sdk_id,
    action_key,
    *,
    task_path=None,
    deployment_path=None,
    authority_file=None,
    expected_request=None,
    writer=None,
):
    from .quick_scan_work_store import QuickScanWorkStore

    value = _read_publication(
        reader,
        bundle,
        sdk_id,
        action_key,
        expected_request=expected_request,
        deployment=deployment_path,
    )
    authority = _original_c06_authority(
        value["task"], authority_file=authority_file, task_path=task_path
    )
    if "receipt" in value:
        return value["receipt"]
    if writer is None:
        writer = QuickScanWorkStore(reader.path, create=False)
    return _publish_original(writer, bundle, value, authority, None)


def _read_publication(
    reader, bundle, sdk_id, action_key, *, expected_request=None, deployment=None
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
    archive = _archived_publication(reader, bundle, sdk_id)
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
    before = derive_publication(
        reader, bundle, sdk_id=sdk_id, idempotency_key=action_key, reuse_saved=True
    )
    if expected_request is not None and expected_request != {
        **before["request"],
        "idempotency_key": action_key,
    }:
        _reject("executor_original_request_mismatch")
    return archive if archive is not None else before


def publish_saved_research(
    store, bundle, *, sdk_id, idempotency_key, owner_authority=None, c06_authority=None
):
    if owner_authority is None:
        return _publish_native_source(
            store, bundle, sdk_id, idempotency_key, authority_file=c06_authority, writer=store
        )
    before = derive_publication(store, bundle, sdk_id=sdk_id, idempotency_key=idempotency_key)
    return _publish_original(store, bundle, before, c06_authority, owner_authority)


def _publication_receipt(request, work_item_ids, package_ids, confirmation_id):
    return dict(
        package_ids=package_ids,
        protocol="stockqa.saved_research_publication_receipt/1.0.0",
        work_item_ids=work_item_ids,
        request_sha256=canonical_sha256(request),
        confirmation_id=confirmation_id,
        API_requests=0,
        formal_search_checkpoint_created=False,
    )


def _publish_original(store, bundle, before, c06_authority, owner_authority):
    request = before["request"]
    if (
        not isinstance(c06_authority, dict)
        or c06_authority.get("authority_sha256")
        != before["request"]["publication"]["c06_authority_sha256"]
    ):
        _reject("original_c06_authority_required")
    now = store.now()
    grant = _authorize(owner_authority, request, now) if owner_authority is not None else None
    publication = (
        {"request": request, "grant": grant}
        if grant is not None
        else research_checkpoint_repo.native_publication_proof(request)
    )
    with store.transaction() as con:
        current = _derive(
            store,
            con,
            bundle,
            request["publication"]["native_sdk_id"],
            request["idempotency_key"],
            reuse_saved=owner_authority is None,
        )
        if current["request"] != request:
            # A concurrent publication of these identical inputs owns the first action key.
            if grant is not None or current["request"] != {
                **request,
                "idempotency_key": current["request"]["idempotency_key"],
            }:
                _reject("source_changed_before_commit")
            request = current["request"]
            publication = research_checkpoint_repo.native_publication_proof(request)
        if grant is not None and _authorize(owner_authority, request, store.now()) != grant:
            _reject("publisher_changed_before_commit")
        saved = []
        confirmation_id = grant["confirmation_id"] if grant is not None else None
        for m in current["members"]:
            item = m["item"]
            wid = item["work_item_id"]
            existing = con.execute(
                "SELECT * FROM answer_checkpoint WHERE work_item_id=?", (wid,)
            ).fetchone()
            if existing is not None:
                old = json.loads(existing["payload_json"])
                original = old["publication"]
                if original.get("request") != request or (
                    grant is not None and original != publication
                ):
                    _reject("immutable_publication_conflict")
                if "grant" in original:
                    confirmation_id = original["grant"]["confirmation_id"]
                saved.append(wid)
                continue
            response = read_final_checkpoint_response(
                con, m["attempt"], m["physical"]["receipt_sha256"]
            )
            payload = dict(
                checkpoint_schema="quick-scan-answer",
                checkpoint_schema_version=3,
                work_item_id=wid,
                attempt_id=m["attempt"]["attempt_id"],
                work={k: item[k] for k in WORK_KEYS},
                answer=m["normalized_answer"],
                provenance=_provenance(m, current["native_receipt"], response),
                checkpointed_at=now,
                publication=publication,
            )
            side = store.prepare_standard_inputs(
                question_id=item["question_id"],
                normalized_answer=m["normalized_answer"],
                source_urls=m["source_urls"],
                observation_context=m["context"]["context"],
                standard_answer=m["standard_answer"],
                research_only=True,
            )
            store.store_side_tables(con, work_item_id=wid, item=item, now=now, **side)
            store.record_frozen_run_refs(
                con, work_item_id=wid, context_encoded=side["context_encoded"], now=now
            )
            encoded = json.dumps(payload, sort_keys=True, separators=(",", ":"), ensure_ascii=True)
            con.execute(
                "INSERT INTO answer_checkpoint VALUES (?,?,?,?,?,?,?)",
                (
                    "CHECKPOINT_" + uuid.uuid4().hex,
                    wid,
                    m["attempt"]["attempt_id"],
                    3,
                    encoded,
                    hashlib.sha256(encoded.encode()).hexdigest(),
                    now,
                ),
            )
            if (
                con.execute(
                    "UPDATE work_item SET status='result_ready',lease_token=NULL,lease_expires_at=NULL,uncertain_attempt_id=NULL,updated_at=? WHERE work_item_id=? AND status=? AND lease_epoch=?",
                    (now, wid, item["status"], item["lease_epoch"]),
                ).rowcount
                != 1
            ):
                _reject("work_changed_before_commit")
            store.record_event(
                con,
                wid,
                "saved_research_published",
                item["lease_epoch"],
                now,
                attempt_id=m["attempt"]["attempt_id"],
                old=item["status"],
                new="result_ready",
            )
            saved.append(wid)
        # Native checkpoints and sealed outbox items commit as one group.
        view = ReadOnlyWorkView.from_transaction(store.path, con)
        packages = []
        for wid in saved:
            package, missing = build_complete_checkpoint_package(view, wid, c06_authority)
            if missing or package is None:
                _reject("complete_publication_package_unavailable")
            delivered = store.get_result_delivery(wid)
            if delivered is not None and delivered.get("package") is not None:
                if delivered["package"] != package:
                    _reject("published_delivery_conflict")
                packages.append(delivered["package_id"])
                continue
            outbox = store.prepare_result_delivery(
                wid,
                package,
                publisher_authority=owner_authority,
                preauthorized_grant=grant,
            )
            if grant is not None:
                store.bind_result_delivery_consumer(
                    wid,
                    dict(
                        component="StockWiki",
                        namespace="quick_scan",
                        store_id=grant["owner_store_id"],
                    ),
                    source_ref="native-owner-confirmation:" + grant["confirmation_id"],
                )
            packages.append(outbox["package_id"])
        return _publication_receipt(current["request"], saved, packages, confirmation_id)


def require_publisher(store, connection, work_item_id, authority, *, preauthorized_grant=None):
    """Compatibility entry for callers using the original ledger facade."""
    return require_checkpoint_publisher(
        connection,
        work_item_id,
        authority,
        clock=store.now,
        preauthorized_grant=preauthorized_grant,
    )


def derive_publication_inspection(path, intent, *, policy, task_path, deployment):
    value = _read_publication(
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
    value = _read_publication(
        ReadOnlyWorkView(path),
        task_bundle,
        request["publication"]["native_sdk_id"],
        request["idempotency_key"],
        expected_request=request,
        deployment=deployment,
    )
    return _publication_inspection(value, request)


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


def _supports_declared_public_facade(module, family, minimum_version, operations):
    """Require every invoked operation to be both declared and callable."""
    return supports_public_api_operations(module, family, minimum_version, operations)


def native_dependencies(deployment):
    """Only two fixed original component roles; no factory or global install."""
    import stat
    import sys
    from importlib import import_module
    from pathlib import Path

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
