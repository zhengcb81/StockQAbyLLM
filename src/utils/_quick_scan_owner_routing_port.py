"""Live original policy, route identity and source-bound dispatch assertions."""

from __future__ import annotations

import copy
from typing import Any, Mapping

from src.interfaces.quick_scan_work_values import budget_policy_projection
from src.utils.quick_scan_result_outbox import canonical_bytes, canonical_sha256


class OwnerRoutingPolicy:
    """Expose the actual original policy without storage or dispatch operations."""

    __slots__ = ("__owner", "__approved")

    def __init__(self, owner: Any, *, approved: bool):
        self.__owner = owner
        self.__approved = approved

    def __reduce__(self):
        raise TypeError("owner routing capability cannot be serialized")

    def assert_budget_policy(self, policy: Mapping[str, Any]) -> None:
        owner = self.__owner
        if not self.__approved:
            raise ValueError("owner_refresh_approved_budget_policy_required")
        if canonical_bytes(budget_policy_projection(policy)) != canonical_bytes(
            budget_policy_projection(owner.service.budget)
        ):
            raise ValueError("approved_budget_policy_required")

    def routing_fingerprints(self) -> dict[str, str]:
        plan = getattr(self.__owner, "plan", {})
        fields = getattr(self.__owner, "fields", {})
        return {
            question_id: canonical_sha256(
                {
                    "subject_key": plan["subject_key"],
                    "request_identity_key": row["request_identity_key"],
                }
            )
            for question_id, row in fields.items()
            if row.get("request_identity_key")
        }

    def assert_provider_model(self, provider, model) -> None:
        if not self.__approved:
            raise AttributeError("native refresh session has no approved execution controls")
        self.__owner.assert_provider_model(provider, model)

    def execution_routes(self, policy=None):
        owner = self.__owner
        operation = getattr(owner, "execution_routes", None)
        if not callable(operation):
            raise ValueError("approved_owner_execution_routes_required")
        return copy.deepcopy(operation(policy))

    def assert_executor_policy(self, config_file, policy, **kwargs):
        operation = getattr(self.__owner, "assert_executor_policy", None)
        if not callable(operation):
            raise ValueError("approved_owner_executor_policy_required")
        return operation(config_file, policy, **kwargs)
