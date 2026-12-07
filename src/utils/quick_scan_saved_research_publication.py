"""Publish an existing native safe research response; never send or settle HTTP.

Recover the original task, SDK response, subject and work from their owner.
Legacy confirmed publications retain their existing receipt and consumer.
"""

from __future__ import annotations

import json
import stat
from pathlib import Path

from src.interfaces.owner_work_decision_authority import authorize_owner_work_decision
from src.storage import research_checkpoint_repo
from src.storage.attempt_repo import read_final_checkpoint_response
from src.storage.refresh_admission_inputs import read_inspection_json
from src.storage.research_delivery_authority import (
    require_checkpoint_publisher,
)
from src.storage.research_delivery_authority import (
    require_saved_publication_authority as require_saved_publication_authority,
)
from src.storage.work_ledger_queries import ReadOnlyWorkView
from src.utils.quick_scan_c06_authority import load_c06_authority
from src.utils.quick_scan_component_api import supports_public_api_operations
from src.utils.quick_scan_delivery_package import build_complete_checkpoint_package

from .quick_scan_result_outbox import strict_json_loads
from .quick_scan_saved_publication_inspect import KIND as KIND
from .quick_scan_saved_publication_inspect import PURPOSE as PURPOSE
from .quick_scan_saved_publication_inspect import WORK_KEYS as WORK_KEYS
from .quick_scan_saved_publication_inspect import (
    derive_publication as derive_publication,
)
from .quick_scan_saved_publication_inspect import (
    derive_publication_in_transaction,
)
from .quick_scan_saved_publication_inspect import (
    derive_publication_inspection as derive_publication_inspection,
)
from .quick_scan_saved_publication_inspect import (
    inspect_publication as inspect_publication,
)
from .quick_scan_saved_publication_inspect import (
    native_dependencies as native_dependencies,
)
from .quick_scan_saved_publication_inspect import (
    publication_receipt,
    read_publication,
)
from .quick_scan_saved_publication_inspect import (
    validate_checkpoint as validate_checkpoint,
)
from .quick_scan_work_store import QuickScanWorkStore

_reject = research_checkpoint_repo.reject_saved_research
_provenance = research_checkpoint_repo.saved_research_provenance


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
    value = read_publication(
        reader,
        bundle,
        sdk_id,
        action_key,
        expected_request=expected_request,
        deployment=deployment_path,
        derive_fn=derive_publication,
    )
    authority = _original_c06_authority(
        value["task"], authority_file=authority_file, task_path=task_path
    )
    if "receipt" in value:
        return value["receipt"]
    if writer is None:
        writer = QuickScanWorkStore(reader.path, create=False)
    return _publish_original(writer, bundle, value, authority, None)


def publish_saved_research(
    store, bundle, *, sdk_id, idempotency_key, owner_authority=None, c06_authority=None
):
    if owner_authority is None:
        return _publish_native_source(
            store, bundle, sdk_id, idempotency_key, authority_file=c06_authority, writer=store
        )
    before = derive_publication(store, bundle, sdk_id=sdk_id, idempotency_key=idempotency_key)
    return _publish_original(store, bundle, before, c06_authority, owner_authority)


def _publish_original(store, bundle, before, c06_authority, owner_authority):
    request = before["request"]
    if (
        not isinstance(c06_authority, dict)
        or c06_authority.get("authority_sha256")
        != before["request"]["publication"]["c06_authority_sha256"]
    ):
        _reject("original_c06_authority_required")
    now = store.now()
    grant = (
        authorize_owner_work_decision(owner_authority, request, now)
        if owner_authority is not None
        else None
    )
    publication = (
        {"request": request, "grant": grant}
        if grant is not None
        else research_checkpoint_repo.native_publication_proof(request)
    )

    def _commit(con):
        nonlocal request, publication
        current = derive_publication_in_transaction(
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
        if (
            grant is not None
            and authorize_owner_work_decision(owner_authority, request, store.now()) != grant
        ):
            _reject("publisher_changed_before_commit")
        saved = []
        confirmation_id = grant["confirmation_id"] if grant is not None else None
        for m in current["members"]:
            item = m["item"]
            wid = item["work_item_id"]
            existing = research_checkpoint_repo.read_existing_answer_checkpoint(con, wid)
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
            research_checkpoint_repo.insert_saved_research_checkpoint(
                con,
                work_item_id=wid,
                attempt_id=m["attempt"]["attempt_id"],
                expected_status=item["status"],
                expected_lease_epoch=item["lease_epoch"],
                encoded_payload=encoded,
                now=now,
            )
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
        return publication_receipt(current["request"], saved, packages, confirmation_id)

    return research_checkpoint_repo.run_publication_write_transaction(store, _commit)


def _supports_declared_public_facade(module, family, minimum_version, operations):
    """Require every invoked operation to be both declared and callable."""
    return supports_public_api_operations(module, family, minimum_version, operations)


def require_publisher(store, connection, work_item_id, authority, *, preauthorized_grant=None):
    """Compatibility entry for callers using the original ledger facade."""
    return require_checkpoint_publisher(
        connection,
        work_item_id,
        authority,
        clock=store.now,
        preauthorized_grant=preauthorized_grant,
    )
