"""Provider-neutral transport outcome contracts consumed by the Q&A core."""

from __future__ import annotations

import copy
import sys
import types
from collections import deque
from typing import Any, Dict, Iterator, Optional, Tuple


def _loaded_sqlite_module() -> Optional[types.ModuleType]:
    """Return the native stdlib sqlite3 module ONLY if already loaded in this process."""
    module = sys.modules.get("sqlite3")
    if module is not None and type(module) is types.ModuleType:
        return module
    return None


def is_sqlite_error(error: object) -> bool:
    """True when error is an instance of stdlib sqlite3.Error without importing sqlite3."""
    if not isinstance(error, BaseException):
        return False
    if not any(cls.__module__ in {"sqlite3", "_sqlite3"} for cls in type(error).__mro__):
        return False
    sqlite_mod = _loaded_sqlite_module()
    error_cls = getattr(sqlite_mod, "Error", None) if sqlite_mod is not None else None
    return isinstance(error_cls, type) and isinstance(error, error_cls)


def validate_sqlite_error_code(code: Any, name: Any) -> Tuple[Optional[int], Optional[str]]:
    """Validate an already-recorded SQLite error code/name pair without importing sqlite3."""
    if type(code) is not int or type(name) is not str or not name.startswith("SQLITE_"):
        return None, None
    sqlite_mod = _loaded_sqlite_module()
    if sqlite_mod is None or getattr(sqlite_mod, name, None) != code:
        return None, None
    return code, name


def iter_exception_chain(error: object) -> Iterator[BaseException]:
    """Visit each native cause/context exception once, including suppressed context."""
    pending = deque([error])
    seen: set[int] = set()
    while pending:
        current = pending.popleft()
        if not isinstance(current, BaseException) or id(current) in seen:
            continue
        seen.add(id(current))
        yield current
        pending.extend(
            (
                BaseException.__dict__["__cause__"].__get__(current),
                BaseException.__dict__["__context__"].__get__(current),
            )
        )


class UncertainTransportOutcome(RuntimeError):
    """A transport outcome that may have reached a provider.

    Concrete transports must pass an already-sanitized receipt. The core only
    reads this stable contract and never imports a storage or provider adapter.
    """

    def __init__(self, attempt_id: str, sanitized_receipt: Dict[str, Any] | None = None):
        if not isinstance(attempt_id, str) or not attempt_id or len(attempt_id) > 160:
            raise ValueError("uncertain_transport_attempt_id_invalid")
        if sanitized_receipt is not None and not isinstance(sanitized_receipt, dict):
            raise ValueError("uncertain_transport_receipt_invalid")
        self.attempt_id = attempt_id
        self._sanitized_attempt_receipt = copy.deepcopy(sanitized_receipt or {})
        super().__init__("transport outcome is uncertain")

    @property
    def attempt_receipt(self) -> Dict[str, Any]:
        """Return a detached receipt so consumers cannot mutate its safe snapshot."""
        return copy.deepcopy(self._sanitized_attempt_receipt)


__all__ = [
    "UncertainTransportOutcome",
    "is_sqlite_error",
    "iter_exception_chain",
    "validate_sqlite_error_code",
]
