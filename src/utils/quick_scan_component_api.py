"""Connect to the owning peer through its declared versioned API."""

from __future__ import annotations

import inspect
import sys
from contextlib import contextmanager
from importlib import import_module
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


class CompanyAgentPublicOperations:
    """Limited projection of the Company Agent public operations used here.

    The caller receives exactly the names it asked for. The owner module
    object, its implementation modules and its private helpers stay inside the
    Company Agent package.
    """

    __slots__ = ("_requested", "_values")

    def __init__(self, values):
        self._requested = frozenset(values)
        self._values = dict(values)

    def __getattr__(self, name):
        try:
            values = object.__getattribute__(self, "_values")
        except AttributeError as source_error:
            raise AttributeError(name) from source_error
        try:
            return values[name]
        except KeyError as source_error:
            raise AttributeError(
                f"company agent public operation {name!r} was not requested"
            ) from source_error

    def __dir__(self):
        return sorted(self._requested)

    def __repr__(self):
        return f"<company_agent_public_operations {sorted(self._requested)}>"


def company_agent_public_api(*operations):
    """Load only the versioned Company Agent operations used by this integration.

    The result is a limited projection of the requested public names; the
    owner module object never crosses the package boundary.
    """
    try:
        api = import_module("iqs_company_agent_lab.api")
    except ImportError as error:
        raise ImportError("company_agent_public_api_unavailable") from error
    if not supports_public_api(
        getattr(api, "PUBLIC_API_PROTOCOL", None),
        "iqs.company-agent-public-api",
        (2, 3, 0),
    ):
        raise ImportError("company_agent_public_api_version_unsupported")
    if not operations or any(not isinstance(name, str) or not name for name in operations):
        raise ValueError("company_agent_public_api_operations_required")
    advertised = getattr(api, "__all__", None)
    if not isinstance(advertised, (list, tuple)) or any(
        not isinstance(name, str) or not name for name in advertised
    ):
        raise ImportError("company_agent_public_api_exports_invalid")
    if any(name not in advertised for name in operations):
        raise ImportError("company_agent_public_api_operation_not_exported")
    missing = object()
    resolved = {}
    for name in operations:
        value = getattr(api, name, missing)
        # A declared public name must resolve to a public value or operation.
        # A module object would hand the owner implementation back to callers.
        if value is missing or inspect.ismodule(value):
            raise ImportError("company_agent_public_api_operation_missing")
        resolved[name] = value
    return CompanyAgentPublicOperations(resolved)
