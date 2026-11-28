"""运行器模块。

该模块包含不同运行模式的运行器实现。
包括基础模式和LLM模式。
"""

from typing import TYPE_CHECKING

if TYPE_CHECKING:
    from .basic_runner import BasicRunner
    from .llm_runner import LLMRunner

__all__ = ["BasicRunner", "LLMRunner"]


def __getattr__(name: str) -> object:
    # Running one mode must not load optional dependencies of the other mode.
    if name == "BasicRunner":
        from .basic_runner import BasicRunner

        return BasicRunner
    if name == "LLMRunner":
        from .llm_runner import LLMRunner

        return LLMRunner
    raise AttributeError(f"module {__name__!r} has no attribute {name!r}")
