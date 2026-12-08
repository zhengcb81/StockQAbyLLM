#!/usr/bin/env python3
# -*- coding: utf-8 -*-
"""配置模块。"""

from __future__ import annotations

import importlib
from typing import TYPE_CHECKING, Any

if TYPE_CHECKING:
    from .config_manager import ConfigManager
    from .config_provider import ConfigProvider
    from .factory import create_config_provider
    from .json_config_manager import JSONConfigManager

_lazy_exports: dict[str, tuple[str, str]] = {
    "ConfigManager": (".config_manager", "ConfigManager"),
    "ConfigProvider": (".config_provider", "ConfigProvider"),
    "JSONConfigManager": (".json_config_manager", "JSONConfigManager"),
    "create_config_provider": (".factory", "create_config_provider"),
}

__all__ = [
    "ConfigProvider",
    "ConfigManager",
    "JSONConfigManager",
    "create_config_provider",
]


def __getattr__(name: str) -> Any:
    target = _lazy_exports.get(name)
    if target is None:
        raise AttributeError(f"module {__name__!r} has no attribute {name!r}")
    module_name, attr_name = target
    value = getattr(importlib.import_module(module_name, __name__), attr_name)
    globals()[name] = value
    return value


def __dir__() -> list[str]:
    return sorted(set(globals()) | set(__all__))
