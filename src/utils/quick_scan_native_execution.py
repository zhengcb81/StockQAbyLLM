"""Resolve a native execution from its deployed inputs and original SQLite work."""

from __future__ import annotations

import hashlib
import uuid
from contextlib import closing
from datetime import datetime, timezone
from pathlib import Path

from src.storage.research_intent_repo import original_task_work_ids
from src.utils.quick_scan_refresh_admission import (
    AdmissionRejected,
    RefreshAdmissionService,
    locate_execution_inputs,
    match_question,
    safe_read,
)
from src.utils.quick_scan_refresh_batch import attach_owner_refresh_batch
from src.utils.quick_scan_result_outbox import canonical_sha256


def _specification(bundle, qid, binding):
    identity = bundle["identity"]
    return dict(
        identity,
        scope=binding["scope"],
        scope_id=binding["scope_id"],
        question_id=qid,
        generation=binding["target_generation"],
        question_fingerprint=hashlib.sha256(
            bundle["questions"][qid].text.strip().encode("utf8")
        ).hexdigest(),
        routing_fingerprint=canonical_sha256(
            {
                "subject_key": binding["subject_key"],
                "request_identity_key": binding["request_identity_key"],
            }
        ),
        owner_refresh_binding=binding,
    )


def _question(bundle, qid):
    original = bundle["authority"]["observation_context"]["questions"][qid]
    item = {
        "question_id": qid,
        "subject_ref": original["subject_binding"]["subject_ref"],
        "field_id": original["metadata"]["field_id"],
    }
    match_question(item, bundle, information_cutoff=original["metadata"]["information_cutoff"])
    return item


def _work_entry(store, bundle, item, work):
    qid = item["question_id"]
    original = store.get_owner_refresh_binding(work["work_item_id"])
    ref = item["subject_ref"]
    if original is None:
        return None
    binding = original["binding"]
    context = bundle["authority"]["observation_context"]["questions"][qid]
    expected = {
        "manifest_raw_sha256": bundle["manifest"]["manifest_sha256"],
        "entity_id": ref["entity_id"],
        "subject_key": bundle["owner"].config["subject_key"],
        "scope": ref["scope"],
        "scope_id": ref["scope_id"],
        "perimeter_sha256": ref["perimeter_sha256"],
        "information_cutoff": context["metadata"]["information_cutoff"],
        "identity_revision": bundle["identity"]["identity_revision"],
        "question_id": qid,
    }
    if any(binding.get(k) != v for k, v in expected.items()):
        return None
    spec = _specification(bundle, qid, binding)
    if any(
        work.get(k) != v
        for k, v in spec.items()
        if k not in {"source_binding_refs", "owner_refresh_binding"}
    ):
        raise AdmissionRejected("original_work_input_mismatch")
    return dict(kind="work", item=item, work_item_id=work["work_item_id"], specification=spec)


def _run_identity(store, entries, task):
    common = None
    for entry in entries.values():
        refs = {
            (row["run_id"], row["scan_id"]): row["attached_at"]
            for row in store.list_run_refs(entry["work_item_id"])
        }
        common = (
            refs
            if common is None
            else {key: max(common[key], refs[key]) for key in common.keys() & refs.keys()}
        )
    if common:
        return min(common, key=lambda key: (common[key], key))
    token = uuid.uuid4().hex
    return (task["raw"]["run_id"] if task else "run-" + token), "scan-" + token


def _new_route(budget, model_config, provider):
    from src.config.llm_config import LLMConfig
    from src.providers import llm_client

    config = model_config or LLMConfig()
    targets = []
    for route in budget["routes"]:
        if route.get("eligible", True) is not True or route.get("external_metering") is not None:
            continue
        alias = route["provider_config_ref"]
        actual = config.get_provider_config(alias)
        if actual is None:
            continue
        _, vendor, _ = llm_client.resolve_search_endpoint(actual["base_url"], route["model"], alias)
        if provider is not None and provider not in {alias, vendor}:
            continue
        targets.append(
            dict(
                provider=vendor,
                provider_config_ref=alias,
                model=route["model"],
                route_id=route["id"],
                quota_group=route["quota_group"],
            )
        )
    if not targets:
        raise AdmissionRejected("native_execution_route_unavailable")
    return targets


def prepare_original_execution(
    config_path,
    confirmation_id,
    *,
    input_paths=None,
    task_bundle=None,
    process_env=None,
    recovery_only=False,
    allow_unknown_only=False,
    model_config=None,
    provider=None,
    located=None,
):
    from src.utils.quick_scan_refresh_execution import ApprovedRefreshSession

    service = RefreshAdmissionService(
        config_path, process_env=process_env, recovery_only=True, native_execution=True
    )
    if located is None:
        located = locate_execution_inputs(
            service.config,
            manifest=(input_paths or {}).get("manifest.json"),
            task_bundle=task_bundle,
        )
    subject, roles, originals, task = located
    paths = {path.name: path for path in roles.values()}
    bundle = service._bundle(subject, originals=originals)
    if input_paths:
        for name, supplied in input_paths.items():
            if (
                supplied is not None
                and name in paths
                and paths[name].resolve() != Path(supplied).resolve()
            ):
                from src.storage.refresh_admission_inputs import read_admission_snapshot

                if read_admission_snapshot(supplied)[1] != originals[name]:
                    raise AdmissionRejected("original_execution_input_mismatch")
    store = service.store
    task_sha = task["task_sha256"] if task else None
    original_ids: tuple[str, ...] = ()
    if task_sha:
        with closing(store.connect()) as connection:
            original_ids = original_task_work_ids(connection, task_sha)
    if task is not None and recovery_only and not original_ids:
        raise AdmissionRejected("original_task_work_missing")
    pinned = [store.get_item(wid) for wid in original_ids]
    by_question = {work["question_id"]: work for work in pinned}
    if len(by_question) != len(pinned):
        raise AdmissionRejected("original_task_multiple_generations")
    if task:
        refs = task["raw"]["question_refs"]
        qids = [ref["question_id"] for ref in refs]
        questions = {row["question_id"]: row for row in task["questions"]}
        if (
            not qids
            or len(set(qids)) != len(qids)
            or set(questions) != set(qids)
            or any(
                ref["sha256"] != bundle["manifest"]["manifest_sha256"]
                or questions[ref["question_id"]]["question_object_sha256"]
                != ref["question_object_sha256"]
                or canonical_sha256(questions[ref["question_id"]]["question"])
                != ref["question_object_sha256"]
                for ref in refs
            )
        ):
            raise AdmissionRejected("original_task_question_mismatch")
    else:
        qids = [row["id"] for row in bundle["manifest"]["questions"]]
    # A historical identifier can locate an actual subset in old IQS calls.
    # A task with its own coordinates always selects its own members.
    registration = (
        service.read_registration(confirmation_id) if confirmation_id and not task else None
    )
    if registration:
        specs = registration["inputs"]["specifications"]
        matching = {
            spec["question_id"]
            for spec in specs
            if spec["entity_id"] == subject["entity_id"]
            and spec["owner_refresh_binding"]["manifest_raw_sha256"]
            == bundle["manifest"]["manifest_sha256"]
        }
        if matching:
            qids = [qid for qid in qids if qid in matching]
            by_question = {
                row["question_id"]: store.get_item(row["work_item_id"])
                for row in registration["receipt"]["items"]
                if row["question_id"] in matching
            }
    items = {qid: _question(bundle, qid) for qid in qids}
    if task and any(
        item["subject_ref"] != subject
        or bundle["authority"]["observation_context"]["questions"][qid]["metadata"][
            "information_cutoff"
        ]
        != task["raw"]["information_cutoff"]
        for qid, item in items.items()
    ):
        raise AdmissionRejected("original_task_subject_or_period_mismatch")
    if not by_question:
        scopes = {
            qid: {key: item["subject_ref"][key] for key in ("scope", "scope_id")}
            for qid, item in items.items()
        }
        view = store.owner_refresh_projection(
            entity_id=subject["entity_id"], question_ids=qids, scope_bindings=scopes
        )
        by_question = {qid: store.get_item(value["work_item_id"]) for qid, value in view.items()}
    entries = {}
    for qid, work in by_question.items():
        if qid not in items:
            raise AdmissionRejected("original_work_scope_mismatch")
        entry = _work_entry(store, bundle, items[qid], work)
        if entry is not None:
            entries[qid] = entry
        elif original_ids or recovery_only:
            raise AdmissionRejected("original_work_input_mismatch")
    run_id, scan_id = _run_identity(store, entries, task)
    spent_only = (
        bool(entries)
        and (task is None or bool(original_ids))
        and set(entries) == set(qids)
        and all(
            by_question[qid]["status"] not in {"pending", "leased"}
            or store.list_attempts(by_question[qid]["work_item_id"])
            for qid in entries
        )
    )
    cold = recovery_only or spent_only
    now = datetime.now(timezone.utc).isoformat().replace("+00:00", "Z")
    if cold:
        if not entries:
            raise AdmissionRejected("paid_recovery_original_response_required")
        first = next(iter(entries.values()))["specification"]["owner_refresh_binding"]
        vendor, model = first["provider"], first["model"]
        targets = first.get("ordered_route_targets")
    else:
        service.budget = safe_read(service.config["budget_policy_file"])
        targets = _new_route(service.budget, model_config, provider)
        vendor, model = targets[0]["provider"], targets[0]["model"]
    native = bundle["owner"].prepare(
        bundle["manifest"],
        store,
        identity=bundle["identity"],
        provider=vendor,
        model=model,
        now=now,
        observation_context=bundle["authority"]["observation_context"],
        ordered_route_targets=targets,
        **({"recovery_entries": entries} if cold else {}),
    )
    if not cold:
        specs = []
        for qid, item in items.items():
            planned = native.fields[qid]
            if planned["decision"] == "reuse":
                original = native.reference(bundle["questions"][qid]).metadata[
                    "owner_observation_reference"
                ]
                entries[qid] = dict(kind="reference", item=item, reference=original)
            elif planned["decision"] in {"dispatch_new_work", "dispatch_new_generation"}:
                specs.append(_specification(bundle, qid, native.binding(qid)))
            elif qid not in entries:
                raise AdmissionRejected("native_question_work_unavailable")
        if specs:
            receipt = attach_owner_refresh_batch(
                store, specs, run_id=run_id, scan_id=scan_id, recheck=native.validate_session
            )
            for spec, row in zip(specs, receipt["items"]):
                qid = row["question_id"]
                entries[qid] = dict(
                    kind="work",
                    item=items[qid],
                    work_item_id=row["work_item_id"],
                    specification=spec,
                )
                native.projection[qid] = store.get_item(row["work_item_id"])
    work_entries = [entry for entry in entries.values() if entry["kind"] == "work"]
    original_route = None
    if cold and targets is None:
        historical_routes = {
            (attempt["route_id"], attempt["provider"], attempt["model_requested"])
            for entry in work_entries
            for attempt in store.list_attempts(entry["work_item_id"])
            if attempt["phase"] in {"send_intent", "uncertain", "response_available"}
        }
        if len(historical_routes) == 1:
            rid, alias, requested = next(iter(historical_routes))
            original_route = dict(
                route_id=rid, provider_config_ref=alias, model=requested, provider=vendor
            )
    record = {
        "inputs": {
            "run_id": run_id,
            "scan_id": scan_id,
            "specifications": [entry["specification"] for entry in work_entries],
            "original_route": original_route,
        },
        "receipt": {"items": [{"work_item_id": entry["work_item_id"]} for entry in work_entries]},
    }
    return ApprovedRefreshSession(
        service,
        None,
        {canonical_sha256(subject): bundle},
        bundle,
        record,
        entries,
        native,
        paths,
        originals,
        recovery_only=cold,
        allow_unknown_only=allow_unknown_only or cold,
    )
