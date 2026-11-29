"""Fixed readonly work-decision proof using original journal preflight.

This read derives evidence, not authority. Only the separately configured owner
confirmation port can authorize a mutation. It reserves no fees and sends no HTTP.
"""

import copy
import time
from datetime import datetime, timezone
from pathlib import Path

from src.storage.budget_ledger_repo import validate_original_decision_policy
from src.storage.work_decision_evidence_repo import SQLiteWorkDecisionEvidenceSource

from .quick_scan_result_outbox import canonical_sha256

RESOLUTION_INTENT = {
    "kind",
    "work_item_id",
    "attempt_id",
    "idempotency_key",
    "reason",
    "diagnostic",
}
RETRY_INTENT = {
    "kind",
    "work_item_id",
    "idempotency_key",
    "purpose",
    "retry_after_seconds",
    "comparison_controls",
}
RESOLUTION_REQUEST = RESOLUTION_INTENT | {"physical"}
RETRY_REQUEST = RETRY_INTENT | {
    "physical",
    "attempt_id",
    "source_resolution_id",
    "source_checkpoint_sha256",
    "target_generation",
    "requires_prior_delivery",
}


def _inspect(path, value, *, policy, clock, derive, comparison_target=None):
    if not isinstance(value, dict) or value.get("kind") not in {
        "known_response_resolution",
        "retry_decision",
    }:
        raise ValueError("owner_work_read_request_invalid")
    resolution = value["kind"] == "known_response_resolution"
    fields = (
        (RESOLUTION_INTENT if resolution else RETRY_INTENT)
        if derive
        else (RESOLUTION_REQUEST if resolution else RETRY_REQUEST)
    )
    if not resolution and value.get("purpose") == "retry_unusable_checkpoint" and not derive:
        fields = fields | {"unusable_checkpoint"}
    if set(value) != fields:
        raise ValueError("owner_work_read_request_invalid")
    source = SQLiteWorkDecisionEvidenceSource(path)
    now = (clock or time.time)()
    evidence = source.read(
        value, policy=policy, now=now, derive=derive, comparison_target=comparison_target
    )
    request = evidence.request
    result = dict(
        protocol="stockqa.work_decision_inspection/"
        + (
            "1.2.0"
            if request.get("purpose") == "retry_unusable_checkpoint"
            else "1.1.0" if comparison_target is not None else "1.0.0"
        ),
        request=copy.deepcopy(request),
        request_sha256=canonical_sha256(request),
        subject_dispatch_receipt=evidence.subject_dispatch_receipt,
        observed_at=datetime.fromtimestamp(now, timezone.utc).isoformat().replace("+00:00", "Z"),
        API_requests=0,
        database_writes=0,
    )
    if comparison_target is not None:
        result["target_route"] = copy.deepcopy(comparison_target)
    return result


def inspect_work_decision(
    path,
    request,
    *,
    policy,
    clock=None,
    comparison_target=None,
    saved_research_task=None,
    saved_research_deployment=None,
):
    if request.get("kind") == "publish_saved_research":
        if comparison_target is not None or saved_research_task is None:
            raise ValueError("saved_research_fixed_task_required")
        from .quick_scan_saved_research_publication import inspect_publication

        return inspect_publication(
            path,
            request,
            policy=policy,
            task_bundle=Path(saved_research_task).read_bytes(),
            deployment=saved_research_deployment,
        )
    if saved_research_task is not None:
        raise ValueError("saved_research_task_not_applicable_to_legacy_action")
    return _inspect(
        path,
        request,
        policy=policy,
        clock=clock,
        derive=False,
        comparison_target=comparison_target,
    )


def derive_work_decision(
    path, intent, *, policy, clock=None, saved_research_task=None, saved_research_deployment=None
):
    if intent.get("kind") == "publish_saved_research":
        if set(intent) != {"kind", "sdk_id", "idempotency_key"} or saved_research_task is None:
            raise ValueError("saved_research_exact_intent_required")
        from .quick_scan_saved_research_publication import derive_publication_inspection

        return derive_publication_inspection(
            path,
            intent,
            policy=policy,
            task_path=Path(saved_research_task),
            deployment=saved_research_deployment,
        )
    if saved_research_task is not None:
        raise ValueError("saved_research_task_not_applicable_to_legacy_action")
    return _inspect(path, intent, policy=policy, clock=clock, derive=True)


# Additive, versioned owner exports for cross-module consumers.
MODULE_API_PROTOCOL = "stockqa.utils-quick_scan_work_decision_inspect-module/1.0.0"
api_work_decision_inspect_policy_matches = validate_original_decision_policy
MODULE_API_EXPORTS = frozenset(
    set(globals().get("MODULE_API_EXPORTS", ())) | {"api_work_decision_inspect_policy_matches"}
)
