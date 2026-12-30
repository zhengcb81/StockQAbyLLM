"""Resolve a native execution from its deployed inputs and original SQLite work."""

from __future__ import annotations

import hashlib
import uuid
from datetime import datetime, timezone
from pathlib import Path

from src.config.llm_config import LLMConfig
from src.providers import llm_client
from src.storage.refresh_admission_inputs import read_admission_snapshot
from src.utils.quick_scan_owner_refresh_journal import (
    api_owner_refresh_journal_ordered_targets,
)
from src.utils.quick_scan_refresh_admission import (
    AdmissionRejected,
    RefreshAdmissionService,
    locate_execution_inputs,
    match_question,
    safe_read,
)
from src.utils.quick_scan_refresh_batch import attach_owner_refresh_batch
from src.utils.quick_scan_result_outbox import canonical_sha256
from src.utils.quick_scan_work_control import project_owner_control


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


def _registered_selection(store, bundle, subject, registration):
    # read_registration has already checked the original inputs, work rows and receipt.
    manifest = bundle["manifest"]
    questions = {row["id"] for row in manifest["questions"]}
    works, references = {}, {}
    for spec, row in zip(
        registration["inputs"]["specifications"], registration["receipt"]["items"]
    ):
        binding = spec["owner_refresh_binding"]
        if (
            spec["entity_id"] != subject["entity_id"]
            or binding["subject_key"] != bundle["owner"].config["subject_key"]
        ):
            continue
        qid = spec["question_id"]
        if (
            qid not in questions
            or qid in works
            or binding["manifest_raw_sha256"] != manifest["manifest_sha256"]
        ):
            raise AdmissionRejected("original_registration_scope_mismatch")
        works[qid] = store.get_item(row["work_item_id"])
    for ref in registration["inputs"].get("references", []):
        if ref["subject_ref"] != subject:
            continue
        qid = ref["question_id"]
        if qid not in questions or qid in works or qid in references:
            raise AdmissionRejected("original_registration_scope_mismatch")
        item = _question(bundle, qid)
        if item["subject_ref"] != subject or ref["field_id"] != item["field_id"]:
            raise AdmissionRejected("original_registration_reference_mismatch")
        references[qid] = dict(kind="reference", item=item, reference=ref)
    if not works and not references:
        raise AdmissionRejected("original_registration_scope_mismatch")
    return works, references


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


def _new_route(budget, model_config, provider, *, original=None, recorded_routes=()):
    config = model_config or LLMConfig()
    targets = []
    for route in budget["routes"]:
        if route.get("eligible", True) is not True or route.get("external_metering") is not None:
            continue
        alias = route["provider_config_ref"]
        if original is not None and route["model"] != original["model"]:
            continue
        if recorded_routes and (route["id"], alias, route["model"]) not in recorded_routes:
            continue
        actual = config.get_provider_config(alias)
        if actual is None:
            continue
        try:
            _, vendor, _ = llm_client.resolve_search_endpoint(
                actual["base_url"],
                route["model"],
                alias,
                external_context_only=True,
                protocol=actual.get("protocol"),
                capabilities=actual.get("capabilities"),
            )
        except llm_client.SearchCapabilityUnavailable:
            continue
        if provider is not None and provider not in {alias, vendor}:
            continue
        if original is not None and vendor != original["provider"]:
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


def _selection_values(path, *, registration):
    value = read_admission_snapshot(path)[0]
    allowed = {
        "question_ids",
        "provider",
        "ordered_route_targets",
        "work_decision_refs",
        "cache_clock",
    }
    if (
        not isinstance(value, dict)
        or ("question_ids" not in value)
        or (
            not set(value) <= allowed
            if registration
            else set(value) != {"question_ids", "work_item_ids"}
        )
    ):
        raise AdmissionRejected("native_work_selection_invalid")

    def coordinates(name):
        ids = value.get(name)
        if (
            not isinstance(ids, list)
            or not ids
            or any(not isinstance(item, str) or not item or item != item.strip() for item in ids)
            or len(set(ids)) != len(ids)
        ):
            raise AdmissionRejected("native_work_selection_" + name + "_invalid")
        return ids

    qids = coordinates("question_ids")
    if not registration:
        if len(coordinates("work_item_ids")) != len(qids):
            raise AdmissionRejected("native_work_selection_not_bijective")
        return value
    provider = value.get("provider")
    if provider is not None and (
        not isinstance(provider, str) or not provider or provider != provider.strip()
    ):
        raise AdmissionRejected("native_work_selection_provider_invalid")
    if value.get("ordered_route_targets") is not None:
        value["ordered_route_targets"] = api_owner_refresh_journal_ordered_targets(
            value["ordered_route_targets"]
        )
    if value.get("cache_clock", "information_as_of") not in (
        "information_as_of",
        "successful_scan",
    ):
        raise AdmissionRejected("native_work_selection_cache_clock_invalid")
    refs = value.get("work_decision_refs", [])
    if (
        not isinstance(refs, list)
        or any(
            not isinstance(ref, dict)
            or set(ref) != {"work_item_id", "decision_id"}
            or any(
                not isinstance(item, str) or not item or item != item.strip()
                for item in ref.values()
            )
            for ref in refs
        )
        or len({ref["work_item_id"] for ref in refs}) != len(refs)
    ):
        raise AdmissionRejected("native_work_selection_work_decision_refs_invalid")
    return value


def _pinned_selection(store, selection):
    by_question = {}
    for qid, work_id in zip(selection["question_ids"], selection["work_item_ids"]):
        try:
            work = store.get_item(work_id)
        except KeyError as error:
            raise AdmissionRejected("original_work_scope_mismatch") from error
        if work["question_id"] != qid:
            raise AdmissionRejected("original_work_scope_mismatch")
        by_question[qid] = work
    return by_question


def _selected_decisions(store, bundle, items, refs):
    if not refs:
        return {}
    records = {}
    for ref in refs:
        try:
            source = store.get_item(ref["work_item_id"])
        except KeyError as error:
            raise AdmissionRejected("native_work_decision_scope_mismatch") from error
        qid = source["question_id"]
        if (
            qid not in items
            or qid in records
            or _work_entry(store, bundle, items[qid], source) is None
        ):
            raise AdmissionRejected("native_work_decision_scope_mismatch")
        decision = store.get_owner_retry_decision(**ref)
        if decision is None:
            raise AdmissionRejected("native_work_decision_unavailable")
        records[qid] = (source, decision)
    return records


def _selected_routes(budget, model_config, selection, provider, decisions):
    requested = selection.get("ordered_route_targets") if selection else None
    provider = selection.get("provider", provider) if selection else provider
    configured = _new_route(budget, model_config, None if requested or decisions else provider)
    if requested:
        if any(target not in configured for target in requested):
            raise AdmissionRejected("native_execution_route_unavailable")
        configured = requested
    if decisions:
        targets = []
        for _, document in decisions.values():
            physical = document["request"]["physical"]
            comparison = document["grant"].get("comparison_target")
            address = (
                (comparison["route_id"], comparison["provider_config_ref"], comparison["model"])
                if comparison is not None
                else (physical["route_id"], physical["route_provider"], physical["model_requested"])
            )
            if comparison is not None and comparison["policy_id"] != budget["policy_id"]:
                raise AdmissionRejected("native_work_decision_route_mismatch")
            matches = [
                target
                for target in configured
                if (target["route_id"], target["provider_config_ref"], target["model"]) == address
            ]
            if len(matches) != 1:
                raise AdmissionRejected("native_work_decision_route_mismatch")
            targets.append(matches[0])
        if any(target != targets[0] for target in targets):
            raise AdmissionRejected("native_work_decision_route_mismatch")
        configured = targets[:1]
    if provider is not None and provider not in {
        configured[0]["provider"],
        configured[0]["provider_config_ref"],
    }:
        raise AdmissionRejected("native_execution_route_unavailable")
    return configured


def prepare_original_execution(
    config_path,
    confirmation_id,
    *,
    session_factory,
    input_paths=None,
    task_bundle=None,
    process_env=None,
    recovery_only=False,
    allow_unknown_only=False,
    model_config=None,
    provider=None,
    located=None,
    native_work_selection=None,
    selection_registration=False,
):
    selection = None
    if native_work_selection is not None:
        if task_bundle is not None or not (input_paths or {}).get("manifest.json"):
            raise AdmissionRejected("native_work_selection_manifest_required")
        selection = _selection_values(native_work_selection, registration=selection_registration)
        confirmation_id = None
    exact = selection is not None and not selection_registration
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
    bundle = service.bundle(subject, originals=originals)
    if input_paths:
        for name, supplied in input_paths.items():
            if (
                supplied is not None
                and name in paths
                and paths[name].resolve() != Path(supplied).resolve()
            ):
                if read_admission_snapshot(supplied)[1] != originals[name]:
                    raise AdmissionRejected("original_execution_input_mismatch")
    store = service.store
    task_sha = task["task_sha256"] if task else None
    original_ids = store.research_intents().work_ids_for_task(task_sha) if task_sha else ()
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
        manifest_qids = {row["id"] for row in bundle["manifest"]["questions"]}
        qids = (
            selection["question_ids"]
            if selection is not None
            else [row["id"] for row in bundle["manifest"]["questions"]]
        )
        if not set(qids) <= manifest_qids:
            raise AdmissionRejected("native_work_selection_question_not_in_manifest")
    if exact:
        by_question = _pinned_selection(store, selection)
    # A historical identifier can locate an actual subset in old IQS calls.
    # A task with its own coordinates always selects its own members.
    registration = None
    references = {}
    if confirmation_id and task is None:
        registration = service.read_registration(confirmation_id)
        if registration is None:
            raise AdmissionRejected("original_registration_missing")
        by_question, references = _registered_selection(store, bundle, subject, registration)
        qids = [qid for qid in qids if qid in by_question or qid in references]
    items = {qid: _question(bundle, qid) for qid in qids}
    if selection is not None and any(item["subject_ref"] != subject for item in items.values()):
        raise AdmissionRejected("native_work_selection_subject_mismatch")
    decisions = _selected_decisions(
        store,
        bundle,
        items,
        selection.get("work_decision_refs", []) if selection else [],
    )
    if task and any(
        item["subject_ref"] != subject
        or bundle["authority"]["observation_context"]["questions"][qid]["metadata"][
            "information_cutoff"
        ]
        != task["raw"]["information_cutoff"]
        for qid, item in items.items()
    ):
        raise AdmissionRejected("original_task_subject_or_period_mismatch")
    if not by_question and registration is None and not exact:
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
        elif original_ids or recovery_only or registration is not None or exact:
            raise AdmissionRejected("original_work_input_mismatch")
    if registration is None:
        run_id, scan_id = _run_identity(store, entries, task)
    else:
        run_id, scan_id = registration["inputs"]["run_id"], registration["inputs"]["scan_id"]
    spent_only = (
        bool(entries)
        and (task is None or bool(original_ids))
        and set(entries) == set(qids) - references.keys()
        and all(
            by_question[qid]["status"] not in {"pending", "leased"}
            or (
                by_question[qid]["status"] == "leased"
                and bool(store.list_attempts(by_question[qid]["work_item_id"]))
            )
            or (
                by_question[qid]["status"] == "pending"
                and any(
                    attempt["phase"] not in {"confirmed_failure", "abandoned_unsent"}
                    for attempt in store.list_attempts(by_question[qid]["work_item_id"])
                )
            )
            for qid in entries
        )
    )
    if spent_only and selection is not None and selection_registration:
        selected_provider = selection.get("provider")
        selected_targets = selection.get("ordered_route_targets")
        if decisions or any(
            (selected_provider is not None and binding["provider"] != selected_provider)
            or (
                selected_targets is not None
                and binding.get("ordered_route_targets") != selected_targets
            )
            for binding in (
                entry["specification"]["owner_refresh_binding"] for entry in entries.values()
            )
        ):
            spent_only = False
    cold = recovery_only or spent_only
    current_time = datetime.now(timezone.utc)
    now = current_time.isoformat().replace("+00:00", "Z")
    if cold and not entries:
        raise AdmissionRejected("paid_recovery_original_response_required")
    if not cold:
        service.budget = safe_read(service.config["budget_policy_file"])
    original_route = None
    if cold or ((registration is not None or exact) and entries):
        first = next(iter(entries.values()))["specification"]["owner_refresh_binding"]
        vendor, model = first["provider"], first["model"]
        targets = first.get("ordered_route_targets")
        if targets is None:
            recorded_routes = {
                (attempt["route_id"], attempt["provider"], attempt["model_requested"])
                for entry in entries.values()
                for attempt in store.list_attempts(entry["work_item_id"])
                if attempt["phase"] in {"send_intent", "uncertain", "response_available"}
            }
            if not cold:
                targets = _new_route(
                    service.budget,
                    model_config,
                    provider,
                    original=first,
                    recorded_routes=recorded_routes,
                )
            elif len(recorded_routes) == 1:
                rid, alias, requested = next(iter(recorded_routes))
                original_route = dict(
                    route_id=rid, provider_config_ref=alias, model=requested, provider=vendor
                )
    else:
        targets = _selected_routes(service.budget, model_config, selection, provider, decisions)
        vendor, model = targets[0]["provider"], targets[0]["model"]
    native = bundle["owner"].prepare(
        bundle["manifest"],
        store,
        identity=bundle["identity"],
        provider=vendor,
        model=model,
        now=now,
        observation_context=bundle["authority"]["observation_context"],
        ordered_route_targets=None if decisions else targets,
        **({"recovery_entries": entries} if cold else {}),
        **(
            {"cache_clock": selection["cache_clock"]}
            if selection and "cache_clock" in selection
            else {}
        ),
    )
    if registration is not None and not cold:
        entries.update(references)
    elif not cold and not exact:
        specs = []
        for qid, item in items.items():
            planned = native.fields[qid]
            if qid in decisions:
                source_work, document = decisions[qid]
                control = project_owner_control(
                    document,
                    source_work=source_work,
                    subject_ref=item["subject_ref"],
                    provider=vendor,
                    model=model,
                    now=current_time.timestamp(),
                    cohort_id="native-" + canonical_sha256(selection),
                )
                if control["decision"] != "dispatch_new_generation":
                    raise AdmissionRejected(control["decision"])
                specs.append(
                    _specification(
                        bundle, qid, native.binding(qid, owner_control=control["owner_control"])
                    )
                )
            elif planned["decision"] == "reuse":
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
    if selection is not None:
        entries = {qid: entries[qid] for qid in qids}
    work_entries = [entry for entry in entries.values() if entry["kind"] == "work"]
    record = {
        "inputs": {
            "run_id": run_id,
            "scan_id": scan_id,
            "specifications": [entry["specification"] for entry in work_entries],
            "original_route": original_route,
        },
        "receipt": {"items": [{"work_item_id": entry["work_item_id"]} for entry in work_entries]},
    }
    if registration is not None:
        record["inputs"]["references"] = [entry["reference"] for entry in references.values()]
    session = session_factory(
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
    if registration is not None:
        session.original_registered_question_count = len(qids)
    return session
