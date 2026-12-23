"""Connect to the owning peer through its declared versioned API."""

from __future__ import annotations

import sys
from contextlib import contextmanager
from importlib.abc import MetaPathFinder
from importlib.machinery import PathFinder


class _RootScopedFinder(MetaPathFinder):
    """Resolve exact top-level package names from explicit roots only."""

    def __init__(self, roots: dict[str, str]) -> None:
        self.__roots = roots

    def find_spec(self, fullname, path=None, target=None):
        root = self.__roots.get(fullname)
        if root is None:
            return None
        return PathFinder.find_spec(fullname, [root], target=target)


@contextmanager
def companion_import_roots(roots):
    """Import configured companion packages from explicit roots.

    The finder is installed for the enclosed imports only and removed
    afterwards; neither ``sys.path`` nor any other interpreter state is
    modified beyond the modules cached by the imports themselves.
    """
    finder = _RootScopedFinder(dict(roots))
    sys.meta_path.insert(0, finder)
    try:
        yield finder
    finally:
        sys.meta_path.remove(finder)


def supports_public_api(value, family, minimum_version):
    """Return whether a declared public API meets a same-major minimum version."""
    if (
        not isinstance(value, str)
        or not isinstance(family, str)
        or type(minimum_version) is not tuple
        or len(minimum_version) != 3
        or any(type(part) is not int or part < 0 for part in minimum_version)
        or value.count("/") != 1
    ):
        return False
    declared_family, version = value.split("/", 1)
    parts = version.split(".")
    if declared_family != family or len(parts) != 3 or any(not p.isdigit() for p in parts):
        return False
    parsed = tuple(int(part) for part in parts)
    return parsed[0] == minimum_version[0] and parsed >= minimum_version


def supports_public_api_operations(module, family, minimum_version, operations):
    """Require a compatible facade to declare and implement each consumed operation."""
    if not supports_public_api(
        getattr(module, "PUBLIC_API_PROTOCOL", None), family, minimum_version
    ):
        return False
    if not isinstance(operations, (list, tuple)) or any(
        not isinstance(name, str) or not name for name in operations
    ):
        return False
    exports = getattr(module, "__all__", None)
    if not isinstance(exports, (list, tuple)) or any(
        not isinstance(name, str) or not name for name in exports
    ):
        return False
    return all(name in exports and callable(getattr(module, name, None)) for name in operations)
