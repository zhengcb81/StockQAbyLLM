"""Request-local approved refresh shared by transport and native budget admission."""

import contextvars
from contextlib import contextmanager
from typing import Iterator

from src.interfaces.quick_scan_owner_refresh import QuickScanOwnerRefreshPort

_OWNER_REFRESH_GUARD: contextvars.ContextVar[QuickScanOwnerRefreshPort | None] = (
    contextvars.ContextVar("quick_scan_owner_refresh_guard", default=None)
)


@contextmanager
def bound_refresh_owner(owner: QuickScanOwnerRefreshPort) -> Iterator[None]:
    token = _OWNER_REFRESH_GUARD.set(owner)
    try:
        yield
    finally:
        _OWNER_REFRESH_GUARD.reset(token)


def current_refresh_owner() -> QuickScanOwnerRefreshPort | None:
    return _OWNER_REFRESH_GUARD.get()
