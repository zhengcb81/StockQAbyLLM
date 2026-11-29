"""Synchronous adapters own and close the asyncio runtime they create."""

from __future__ import annotations

import asyncio
from collections.abc import Callable, Coroutine
from typing import Any, TypeVar

_Result = TypeVar("_Result")


def run_owned_async(
    operation: Callable[[], Coroutine[Any, Any, _Result]],
    *,
    active_loop_message: str,
) -> _Result:
    """Run one operation without replacing the caller's default event loop."""
    try:
        asyncio.get_running_loop()
    except RuntimeError:
        pass
    else:
        raise RuntimeError(active_loop_message)

    loop = asyncio.new_event_loop()
    try:
        return loop.run_until_complete(operation())
    finally:
        try:
            pending = asyncio.all_tasks(loop)
            if pending:
                for task in pending:
                    task.cancel()
                loop.run_until_complete(asyncio.gather(*pending, return_exceptions=True))
            loop.run_until_complete(loop.shutdown_asyncgens())
            loop.run_until_complete(loop.shutdown_default_executor())
        finally:
            loop.close()
