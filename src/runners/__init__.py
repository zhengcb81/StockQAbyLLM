"""Published runner classes. An unused run mode has no startup dependency."""

from typing import TYPE_CHECKING

from src.runner_entries import BASIC_RUNNER, LLM_RUNNER

if TYPE_CHECKING:
    from .basic_runner import BasicRunner
    from .llm_runner import LLMRunner

__all__ = ["BasicRunner", "LLMRunner"]

_RUNNER_EXPORTS = {entry.export: entry for entry in (BASIC_RUNNER, LLM_RUNNER)}


def __getattr__(name: str) -> object:
    entry = _RUNNER_EXPORTS.get(name)
    if entry is None:
        raise AttributeError(f"module {__name__!r} has no attribute {name!r}")
    return entry.load_class()
