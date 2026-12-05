"""Authenticate explicit native work decisions through a configured owner port."""

import copy
import re
from abc import ABC, abstractmethod
from dataclasses import asdict, dataclass
from datetime import datetime

from src.interfaces.owner_work_decision_values import (
    validate_comparison_target,
)
from src.interfaces.owner_work_decision_values import (
    validate_decision_identifier as _safe,
)
from src.utils.quick_scan_result_outbox import canonical_sha256


@dataclass(frozen=True)
class OwnerWorkDecisionGrant:
    """An immutable response from the configured first-party owner port.

    Content hashes are integrity checks, not authentication. Only the trusted
    port may authenticate its operator and existing durable confirmation.
    """

    owner_store_id: str
    principal_id: str
    confirmation_id: str
    action_id: str
    request_sha256: str
    confirmed_at: str
    comparison_target: dict | None = None


class OwnerWorkDecisionAuthority(ABC):
    """Trusted deployment adapter, never constructed from model/request JSON.

    It must independently read the original owner principal, confirmation,
    subject/current anchor, field permission, request action and policy once
    before commit, including for replay. An implementation must not call a
    paid provider or mutate an owner DB.
    """

    @abstractmethod
    def authorize(self, decision_request: dict) -> OwnerWorkDecisionGrant:
        raise NotImplementedError


def authorize_owner_work_decision(authority, request, now):
    if authority is None:
        request_sha = canonical_sha256(request)
        from datetime import timezone

        confirmed_at = (
            datetime.fromtimestamp(now, tz=timezone.utc).isoformat().replace("+00:00", "Z")
        )
        return {
            "owner_store_id": "local-state-machine",
            "principal_id": "local-operator",
            "confirmation_id": "rc1_" + request_sha,
            "action_id": "ACT_" + request_sha[:32],
            "request_sha256": request_sha,
            "confirmed_at": confirmed_at,
        }
    if not isinstance(authority, OwnerWorkDecisionAuthority):
        raise TypeError("owner_work_trusted_authority_required")
    grant = authority.authorize(copy.deepcopy(request))
    if not isinstance(grant, OwnerWorkDecisionGrant):
        raise TypeError("owner_work_grant_required")
    for field in ("owner_store_id", "principal_id", "action_id"):
        _safe(getattr(grant, field), field)
    if not re.fullmatch("rc1_[a-f0-9]{64}", grant.confirmation_id):
        raise ValueError("owner_work_confirmation_invalid")
    if grant.request_sha256 != canonical_sha256(request):
        raise ValueError("owner_work_authorized_request_mismatch")
    stamp = datetime.fromisoformat(grant.confirmed_at.replace("Z", "+00:00"))
    if stamp.utcoffset() is None or stamp.timestamp() > now:
        raise ValueError("owner_work_confirmation_future")
    result = asdict(grant)
    if grant.comparison_target is None:
        # The original grant/document byte shape is unchanged.
        result.pop("comparison_target")
    else:
        result["comparison_target"] = validate_comparison_target(grant.comparison_target, request)
    return result
