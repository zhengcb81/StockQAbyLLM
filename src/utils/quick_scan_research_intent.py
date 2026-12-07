"""Original owner intent -> native physical send; no second dispatch ledger.

This immutable join makes the received-before-journal crash window inspectable.
It does not authorize work, settle costs, renew leases or replay private history.
"""

from __future__ import annotations

import re
from typing import Any, Optional

from src.interfaces.dispatch_context import ResearchIntentBinding
from src.interfaces.quick_scan_work_values import validate_sha256 as _sha256
from src.interfaces.research_intent_codec import NativeIntentScope
from src.interfaces.research_intent_codec import binding_from_row as binding_from_row
from src.interfaces.research_intent_codec import encode_intent, hash_intent
from src.storage.research_intent_repo import (
    RESEARCH_INTENT_SCHEMA as DDL_RESEARCH_INTENT,
)
from src.storage.research_intent_repo import (
    ResearchIntentLink,
)

_ENDPOINT_PROFILE_PREFIX = "stockqa.endpoint-profile/1.0.0:"
_ENDPOINT_PROFILE_RE = re.compile(r"^stockqa\.endpoint-profile/1\.0\.0:[a-f0-9]{64}$")


def endpoint_profile_id(endpoint, *, route_id, provider_config_ref, provider, model):
    """Return a versioned opaque identity for one exact endpoint/route tuple.

    The endpoint is an input to the digest only; callers persist only the
    resulting identifier, never a URL that could contain tenant details.
    """
    values = (endpoint, route_id, provider_config_ref, provider, model)
    if any(not isinstance(value, str) or not value.strip() for value in values):
        raise ValueError("native_endpoint_profile_binding_invalid")
    digest = hash_intent(
        {
            "protocol": "stockqa.endpoint-profile/1.0.0",
            "endpoint": endpoint,
            "route_id": route_id,
            "provider_config_ref": provider_config_ref,
            "provider": provider,
            "model": model,
        }
    )
    return _ENDPOINT_PROFILE_PREFIX + digest


def is_endpoint_profile_id(value):
    return isinstance(value, str) and _ENDPOINT_PROFILE_RE.fullmatch(value) is not None


def build_intent_binding(
    store,
    task_sha256,
    intent_sha256,
    work_item_ids,
    *,
    provided_context=None,
    endpoint_profile_id=None,
) -> ResearchIntentBinding:
    """Validate and construct an immutable ResearchIntentBinding (zero ContextVar)."""
    if (
        not isinstance(work_item_ids, (list, tuple))
        or len(work_item_ids) < 1
        or any(not isinstance(w, str) or not w for w in work_item_ids)
        or len(set(work_item_ids)) != len(work_item_ids)
    ):
        raise ValueError("native_research_intent_members_invalid")
    return ResearchIntentBinding(
        store=store,
        task_sha256=task_sha256,
        intent_sha256=intent_sha256,
        work_item_ids=tuple(sorted(work_item_ids)),
        provided_context=provided_context,
        endpoint_profile_id=endpoint_profile_id,
    )


def get_intent_response(store, task_sha256, intent_sha256):
    """Public compatibility for the original paid proof on the owner's read snapshot."""
    return store.research_intents().response(task_sha256, intent_sha256)


def prepare_native_send_intent(
    intent: Optional[ResearchIntentBinding],
    active: Optional[NativeIntentScope],
    *,
    prompt: str,
    request_payload_sha256: Optional[str],
) -> Optional[str]:
    """Validate active owner work/intent preconditions before native admission."""
    if intent is None:
        return None
    if active is None:
        raise ValueError("native_research_intent_original_owner_work_required")
    if active.store is not intent.store or active.work_item_ids != intent.work_item_ids:
        raise ValueError(f"native_research_intent_active_{active.kind}_mismatch")
    if get_intent_response(intent.store, intent.task_sha256, intent.intent_sha256) is not None:
        raise ValueError("native_research_intent_already_sent_inspect_original")
    if intent.provided_context is not None:
        from .quick_scan_provided_context import (
            api_provided_context_assert_sent as assert_sent_context,
        )

        assert_sent_context(intent.provided_context, prompt)
    return _sha256(request_payload_sha256, "research request hash")


def record_native_send_intent(
    intent: Optional[ResearchIntentBinding],
    attempt: Any,
    request_sha: Optional[str],
) -> None:
    """Attach the durable native intent join immediately after native admission."""
    if intent is None:
        return
    if (
        attempt is None
        or attempt.budget_binding is None
        or attempt.budget_binding.store is not intent.store
    ):
        raise ValueError("native_research_intent_original_budget_required")
    if attempt.binding is not None:
        actual = (attempt.binding.work_item_id,)
    elif attempt.question_pack_binding is not None:
        actual = tuple(sorted(work_id for work_id, _ in attempt.question_pack_binding.members))
    else:
        raise ValueError("native_research_intent_original_owner_work_required")
    if actual != intent.work_item_ids:
        raise ValueError("native_research_intent_original_members_mismatch")
    if request_sha is None:
        raise ValueError("research request hash invalid")
    binding: dict[str, Any] = dict(
        task_sha256=intent.task_sha256,
        intent_sha256=intent.intent_sha256,
        native_attempt_id=attempt.attempt_id,
        request_payload_sha256=request_sha,
        work_item_ids=list(intent.work_item_ids),
    )
    if intent.provided_context is not None:
        binding["provided_context_sha256"] = hash_intent(intent.provided_context)
    intent.store.record_research_intent(
        ResearchIntentLink(
            task_sha256=intent.task_sha256,
            intent_sha256=intent.intent_sha256,
            native_attempt_id=attempt.attempt_id,
            request_payload_sha256=request_sha,
            work_item_ids_json=encode_intent(list(intent.work_item_ids)),
            binding_sha256=hash_intent(binding),
            provided_context_json=(
                None if intent.provided_context is None else encode_intent(intent.provided_context)
            ),
        )
    )


def anchor_original_receipt(
    attempt: Any,
    receipt: Any,
    *,
    intent: Optional[ResearchIntentBinding] = None,
) -> None:
    """Anchor the actual intent association in the ORIGINAL immutable receipt."""
    bound = intent if intent is not None else getattr(attempt, "research_intent", None)
    if bound is None:
        return
    row = bound.store.research_intents().receipt_anchor(
        bound.task_sha256, bound.intent_sha256, attempt.attempt_id
    )
    if (
        row is None
        or not isinstance(receipt, dict)
        or receipt.get("request_payload_sha256") != row["request_payload_sha256"]
    ):
        raise ValueError("native_research_intent_receipt_anchor_missing")
    if (
        receipt.get("research_intent_binding_sha256", row["binding_sha256"])
        != row["binding_sha256"]
    ):
        raise ValueError("native_research_intent_receipt_anchor_conflict")
    if bound.endpoint_profile_id is not None:
        if not is_endpoint_profile_id(bound.endpoint_profile_id):
            raise ValueError("native_endpoint_profile_binding_invalid")
        existing_endpoint = receipt.get("endpoint_profile_id")
        if existing_endpoint not in (None, bound.endpoint_profile_id):
            raise ValueError("native_endpoint_profile_receipt_anchor_conflict")
        receipt["endpoint_profile_id"] = bound.endpoint_profile_id
    receipt["research_intent_binding_sha256"] = row["binding_sha256"]


# Additive, versioned owner exports for cross-module consumers.
MODULE_API_PROTOCOL = "stockqa.utils-quick_scan_research_intent-module/2.0.0"
api_research_intent_encode = encode_intent
api_research_intent_hash = hash_intent
api_research_intent_ddl_v23 = DDL_RESEARCH_INTENT
api_research_intent_build_binding = build_intent_binding
api_research_intent_binding_from_row = binding_from_row
api_research_intent_get_response = get_intent_response
api_research_intent_prepare_native_send = prepare_native_send_intent
api_research_intent_record_native_send = record_native_send_intent
api_research_intent_anchor_original_receipt = anchor_original_receipt
api_research_intent_endpoint_profile_id = endpoint_profile_id
api_research_intent_is_endpoint_profile_id = is_endpoint_profile_id
STORE_TABLE_DEPENDENCIES = frozenset({"quick_scan_budget_attempt", "quick_scan_research_intent"})
MODULE_API_EXPORTS = frozenset(
    set(globals().get("MODULE_API_EXPORTS", ()))
    | {
        "api_research_intent_encode",
        "api_research_intent_hash",
        "api_research_intent_ddl_v23",
        "api_research_intent_build_binding",
        "api_research_intent_binding_from_row",
        "api_research_intent_get_response",
        "api_research_intent_prepare_native_send",
        "api_research_intent_record_native_send",
        "api_research_intent_anchor_original_receipt",
        "api_research_intent_endpoint_profile_id",
        "api_research_intent_is_endpoint_profile_id",
        "STORE_TABLE_DEPENDENCIES",
    }
)
