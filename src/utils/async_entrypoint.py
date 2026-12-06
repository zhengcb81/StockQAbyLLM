"""Synchronous adapters own and close the asyncio runtime they create."""

from __future__ import annotations

import asyncio
import logging
from collections.abc import Callable, Coroutine
from typing import Any, TypeVar

from src.utils.logger import get_package_logger, log_caught_failure

_logger = get_package_logger(__name__)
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
                gathered = loop.run_until_complete(asyncio.gather(*pending, return_exceptions=True))
                for item in gathered:
                    if isinstance(item, BaseException) and not isinstance(
                        item, asyncio.CancelledError
                    ):
                        log_caught_failure(
                            _logger,
                            item,
                            logging.WARNING,
                            "异步事件循环清理期间待决任务异常: %s",
                            type(item).__name__,
                        )
            loop.run_until_complete(loop.shutdown_asyncgens())
            loop.run_until_complete(loop.shutdown_default_executor())
        finally:
            loop.close()
