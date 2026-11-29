"""Read-side port for reconstructing a C06 execution proof."""

from contextlib import AbstractContextManager
from dataclasses import dataclass
from typing import Protocol


@dataclass(frozen=True)
class DurableExecution:
    item: dict
    checkpoint: dict
    delivery: dict
    original: dict
    pre_dispatch: dict
    response: dict


class ExecutionEvidenceSnapshot(Protocol):
    def read(self, work_item_id: str) -> DurableExecution: ...


class ExecutionEvidenceSource(Protocol):
    @property
    def ledger_ref(self) -> str: ...

    def snapshot(self) -> AbstractContextManager[ExecutionEvidenceSnapshot]: ...
