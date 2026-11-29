"""Versioned public facade for company-scanning integrations.

Consumers must depend on this module rather than the implementation modules
that project an admitted lifecycle into detached scan inputs and runtime
operations. Those implementation details remain owned by StockQA.
"""

from __future__ import annotations

from importlib import import_module

from src.utils._quick_scan_company_task_factory import (
    create_company_scan_task,
    create_native_task,
)
from src.utils.quick_scan_component_api import (
    CompanyAgentPublicOperations as CompanyAgentPublicOperations,
)
from src.utils.quick_scan_component_api import (
    company_agent_public_api,
    supports_public_api,
    supports_public_api_operations,
)

PUBLIC_API_PROTOCOL = "stockqa.company-scan-public-api/1.8.0"


_EXPORTS = {
    "COMPANY_SCAN_CONTRACT_PROTOCOL": (
        "quick_scan_company_context",
        "COMPANY_SCAN_CONTRACT_PROTOCOL",
    ),
    "CompanyScanContract": ("quick_scan_company_context", "CompanyScanContract"),
    "COMPANY_SCAN_TASK_PORT_PROTOCOL": (
        "quick_scan_company_context",
        "COMPANY_SCAN_TASK_PORT_PROTOCOL",
    ),
    "CompanyScanTaskPort": ("quick_scan_company_context", "CompanyScanTaskPort"),
    "assert_company_scan_admission": (
        "quick_scan_company_context",
        "assert_company_scan_admission",
    ),
    "company_scan_inputs": ("quick_scan_company_context", "company_scan_inputs"),
    "company_scan_contract": ("quick_scan_company_context", "company_scan_contract"),
    "company_scan_capabilities": (
        "quick_scan_company_context",
        "company_scan_capabilities",
    ),
    "company_scan_pack_group_key": ("quick_scan_company_context", "company_scan_pack_group_key"),
    "validate_company_scan_task": ("quick_scan_company_context", "validate_company_scan_task"),
    "COMPANY_SCAN_RUNTIME_PORT_PROTOCOL": (
        "quick_scan_company_runtime",
        "COMPANY_SCAN_RUNTIME_PORT_PROTOCOL",
    ),
    "RUNTIME_SERVICES_PROTOCOL": ("quick_scan_company_runtime", "RUNTIME_SERVICES_PROTOCOL"),
    "create_company_research_runtime": (
        "quick_scan_company_runtime",
        "create_company_research_runtime",
    ),
}

__all__ = [
    "PUBLIC_API_PROTOCOL",
    "supports_public_api",
    "supports_public_api_operations",
    "company_agent_public_api",
    "create_native_task",
    "create_company_scan_task",
    *_EXPORTS,
]


def __getattr__(name: str):
    """Resolve only names explicitly included in the public contract."""
    target = _EXPORTS.get(name)
    if target is None:
        raise AttributeError(f"module {__name__!r} has no public attribute {name!r}")
    module_name, attribute = target
    value = getattr(import_module(f".{module_name}", __package__), attribute)
    globals()[name] = value
    return value


def __dir__():
    return sorted(set(globals()) | set(__all__))
