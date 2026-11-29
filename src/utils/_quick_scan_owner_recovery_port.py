"""Native authority to read or recover an original registered paid answer."""

from __future__ import annotations

import copy
from typing import Any


class OwnerRecoveryAuthority:
    """Expose the original recovery actions without offering route selection or a send."""

    __slots__ = ("__owner", "__approved")

    def __init__(self, owner: Any, *, approved: bool):
        self.__owner = owner
        self.__approved = approved

    def __reduce__(self):
        raise TypeError("owner recovery capability cannot be serialized")

    def __approved_owner(self):
        if not self.__approved:
            raise AttributeError("native refresh session has no approved execution controls")
        return self.__owner

    def assert_reactivated_original_binding(self, question_id, work, binding, *, store):
        owner = self.__owner
        if not self.__approved:
            raise ValueError("approved_refresh_original_binding_required")
        return owner.assert_reactivated_original_binding(
            question_id, copy.deepcopy(work), copy.deepcopy(binding), store=store
        )

    def assert_received_checkpoint_recovery(self, work_item_id, attempt_id, *, store):
        owner = self.__owner
        if not self.__approved:
            raise ValueError("approved_refresh_checkpoint_recovery_required")
        return owner.assert_received_checkpoint_recovery(work_item_id, attempt_id, store=store)

    def restore_registered_checkpoint(self, question, *, store):
        return self.__approved_owner().restore_registered_checkpoint(question, store=store)

    def recover_received_checkpoints(self, **kwargs):
        return copy.deepcopy(self.__approved_owner().recover_received_checkpoints(**kwargs))

    def recovery_report(self):
        owner = self.__owner
        operation = getattr(owner, "recovery_report", None)
        return {} if not callable(operation) else copy.deepcopy(operation())
