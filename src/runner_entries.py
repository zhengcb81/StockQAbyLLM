"""Canonical optional run modes shared by package imports and actual CLI startup."""

from importlib import import_module
from typing import NamedTuple, cast


class RunnerEntry(NamedTuple):
    module: str
    export: str

    def load_class(self) -> type:
        return cast(type, getattr(import_module(self.module), self.export))


BASIC_RUNNER = RunnerEntry("src.runners.basic_runner", "BasicRunner")
LLM_RUNNER = RunnerEntry("src.runners.llm_runner", "LLMRunner")
