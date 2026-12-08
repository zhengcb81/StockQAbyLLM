"""Ordered company scans on the original owner, clients and durable ledger.

Only explicit v1.6 approvals may select several models. Each model receives
its own immutable task; completed work and unknown sends stay original work.
"""

from __future__ import annotations

import copy

from src.config.settings import DEFAULT_MAX_OUTPUT_TOKENS
from src.core.models import Question
from src.interfaces.quick_scan_lifecycle import CompanyRoutingPort
from src.providers import llm_research_client
from src.utils import quick_scan_shared_company
from src.utils.quick_scan_component_api import company_agent_public_api

KNOWN_FAILURES = frozenset(
    {"authentication_rejected", "model_or_endpoint_unavailable", "quota_exhausted", "rate_limited"}
)


def next_route_questions(rows, targets, index):
    selected = []
    for row in rows:
        if row["checkpoint_id"] is not None:
            continue
        attempt = row["latest_attempt"]
        if attempt is None:
            selected.append(row["question_id"])
            continue
        matches = [
            i
            for i, t in enumerate(targets)
            if (t["route_id"], t["provider_config_ref"], t["model"])
            == (attempt["route_id"], attempt["provider"], attempt["model_requested"])
        ]
        if len(matches) != 1:
            raise ValueError("shared_company_original_route_mismatch")
        if attempt["phase"] == "abandoned_unsent":
            if index >= matches[0]:
                selected.append(row["question_id"])
            continue
        if attempt["phase"] == "prepared" and index == matches[0]:
            selected.append(row["question_id"])
            continue
        if (
            attempt["phase"] != "confirmed_failure"
            or attempt.get("failure_category") not in KNOWN_FAILURES
            or attempt.get("settled") is not True
        ):
            raise ValueError("shared_company_original_work_unresolved")
        if index > matches[0]:
            selected.append(row["question_id"])
    return selected


def _company_task_snapshot(task):
    """Read an opaque Company Agent task only through its public JSON projection."""
    snapshot = company_agent_public_api("task_snapshot").task_snapshot(task)
    if not isinstance(snapshot, dict):
        raise ValueError("shared_company_original_task_snapshot_invalid")
    return snapshot


def routed_lifecycle(lifecycle, route, client):
    if not isinstance(lifecycle, CompanyRoutingPort):
        raise ValueError("shared_company_original_owner_required")
    return lifecycle.for_approved_company_route(route, client)


def _saved_scope_summary(lifecycle):
    owner = lifecycle.registered_research_work().owner
    snapshot = owner.snapshot()
    scope = [
        qid for qid in snapshot.requested_question_ids if snapshot.entries[qid]["kind"] == "work"
    ]
    progress = lifecycle.company_scan_progress(scope)
    saved = [row["question_id"] for row in progress["rows"] if row["checkpoint_id"] is not None]
    remaining = [row["question_id"] for row in progress["rows"] if row["checkpoint_id"] is None]
    if not saved:
        raise ValueError("shared_company_original_saved_response_required")
    return dict(
        status="partial" if remaining else "completed",
        saved_question_ids=saved,
        remaining_question_ids=remaining,
        API_requests=0,
        dispatch_started=False,
    )


def run_ordered_company_scan(lifecycle, route_clients, *, config, questions, **options):
    work = lifecycle.registered_research_work()
    owner = work.owner
    owner_snapshot = owner.snapshot()
    targets = owner_snapshot.ordered_route_targets
    if targets is None:
        matching = [
            client
            for route, client in route_clients
            if route["id"] == work.route_id
            and client is not None
            and route["model"] == work.model_requested
        ]
        if len(matching) != 1:
            raise ValueError("shared_company_original_route_client_required")
        try:
            outcome = quick_scan_shared_company.run_shared_company_scan(
                lifecycle, matching[0], config=config, questions=questions, **options
            )
        except quick_scan_shared_company.SharedCompanyIncomplete:
            if not options.get("recovery_only"):
                raise
        else:
            if not options.get("recovery_only"):
                return outcome
        return _saved_scope_summary(lifecycle)
    owner.check()
    scope = [
        qid
        for qid in owner_snapshot.requested_question_ids
        if owner_snapshot.entries[qid]["kind"] == "work"
    ]
    requested = {q.question_id for q in questions}
    if not options.get("recovery_only") and not set(scope) <= requested:
        raise ValueError("shared_company_complete_original_scope_required")
    if not scope:
        return None
    work_ids = [owner_snapshot.entries[q]["work_item_id"] for q in scope]
    # Recover the original resource ceiling even if current UI config changed.
    cap = None
    for target in targets:
        root = quick_scan_shared_company.ordered_task_root(config, owner, scope, target["route_id"])
        checkpoint = quick_scan_shared_company.original_task_checkpoint(root)
        if checkpoint is not None:
            snapshot = _company_task_snapshot(
                quick_scan_shared_company.load_original_company_task(checkpoint)
            )
            # The first task holds the original company cap; later tasks only
            # consume its remaining quota, never create another full allowance.
            cap = snapshot["limits"]["max_model_requests_per_session"]
            break
    # A received answer must first return to its ORIGINAL immutable task and
    # zero-send recovery path, including when its route is a fallback target.
    progress = lifecycle.company_scan_progress(scope)
    recovery_routes = {
        row["latest_attempt"]["route_id"]
        for row in progress["rows"]
        if row["question_id"] in requested
        and row["checkpoint_id"] is None
        and row["latest_attempt"] is not None
        and row["latest_attempt"]["phase"] in {"response_available", "send_intent", "uncertain"}
    }
    for target in targets:
        if target["route_id"] not in recovery_routes:
            continue
        matched = [
            (r, c) for r, c in route_clients if r["id"] == target["route_id"] and c is not None
        ]
        if len(matched) != 1:
            raise ValueError("shared_recovery_original_route_unavailable")
        route, client = matched[0]
        current = routed_lifecycle(lifecycle, route, client)
        checkpoint = quick_scan_shared_company.original_task_checkpoint(
            quick_scan_shared_company.ordered_task_root(config, owner, scope, route["id"])
        )
        if checkpoint is None:
            raise ValueError("shared_company_original_checkpoint_required")
        snapshot = _company_task_snapshot(
            quick_scan_shared_company.load_original_company_task(checkpoint)
        )
        original_questions = [
            Question(q["question"]["prompt"], question_id=q["question_id"])
            for q in snapshot["questions"]
        ]
        recovery_options = {**options, "recovery_only": True}
        try:
            quick_scan_shared_company.run_shared_company_scan(
                current,
                client,
                config=config,
                questions=original_questions,
                ordered_scope=scope,
                **recovery_options,
            )
        except quick_scan_shared_company.SharedCompanyIncomplete:
            # The original engine can stop after exporting completed safe slots;
            # unasked members remain in the same task and receive no new request.
            pass
    if options.get("recovery_only"):
        return _saved_scope_summary(lifecycle)
    for index, target in enumerate(targets):
        progress = lifecycle.company_scan_progress(scope)
        if all(row["checkpoint_id"] is not None for row in progress["rows"]):
            return None
        selected = next_route_questions(progress["rows"], targets, index)
        if not selected:
            continue
        if cap is not None and progress["model_requests"] >= cap:
            raise ValueError("shared_company_model_request_cap_reached")
        matched = [(r, c) for r, c in route_clients if r["id"] == target["route_id"]]
        if len(matched) != 1 or matched[0][1] is None or matched[0][0].get("eligible") is not True:
            # Missing local credentials/capabilities have not sent anything.
            # They never turn an unresolved existing send into another request.
            continue
        route, client = matched[0]
        native_search = lifecycle.company_scan_uses_native_search()
        capabilities = llm_research_client.research_channel_capabilities(client)
        # Every shared scan, including one question, needs the final_json
        # channel. Generic vendor search alone is insufficient.
        if (
            not capabilities["native_final_json" if native_search else "external_final_json"]
            or options.get("max_output_tokens", DEFAULT_MAX_OUTPUT_TOKENS)
            > capabilities["final_json_max_output_tokens"]
        ):
            continue  # Pure pre-send incompatibility, not a paid failure or reask.
        current = routed_lifecycle(lifecycle, route, client)
        route_config = copy.deepcopy(config)
        if cap is not None:
            route_config.setdefault("limits", {})["max_model_requests_per_session"] = cap
        try:
            quick_scan_shared_company.run_shared_company_scan(
                current,
                client,
                config=route_config,
                questions=[q for q in questions if q.question_id in selected],
                ordered_scope=scope,
                request_scope=(work_ids, cap),
                **options,
            )
        except quick_scan_shared_company.SharedCompanyIncomplete:
            # The native ledger, not a model answer or broad exception, decides
            # whether another approved model can continue the remaining scope.
            pass
        root = quick_scan_shared_company.ordered_task_root(config, owner, scope, route["id"])
        checkpoint = quick_scan_shared_company.original_task_checkpoint(root)
        if cap is None and checkpoint is not None:
            snapshot = _company_task_snapshot(
                quick_scan_shared_company.load_original_company_task(checkpoint)
            )
            cap = snapshot["limits"]["max_model_requests_per_session"]
    progress = lifecycle.company_scan_progress(scope)
    if any(row["checkpoint_id"] is None for row in progress["rows"]):
        # Also surface an uncertain/received failure at the final route.
        next_route_questions(progress["rows"], targets, len(targets))
        raise ValueError("shared_company_approved_routes_exhausted")
    return None
