"""Versioned adapter used by the released StockQA result-proof interface."""

from src.core.quick_scan_result_evidence import (
    QuickScanResultProofAdapter,
    result_proof_port,
    result_proof_port_for_store,
)
from src.interfaces.quick_scan_result_proof import QUICK_SCAN_RESULT_PROOF_PROTOCOL

MODULE_API_PROTOCOL = "stockqa.quick-scan-result-proof-module/1.1.0"
MODULE_API_EXPORTS = frozenset(
    {
        "QUICK_SCAN_RESULT_PROOF_PROTOCOL",
        "QuickScanResultProofAdapter",
        "result_proof_port",
        "result_proof_port_for_store",
    }
)

__all__ = [
    "MODULE_API_EXPORTS",
    "MODULE_API_PROTOCOL",
    "QUICK_SCAN_RESULT_PROOF_PROTOCOL",
    "QuickScanResultProofAdapter",
    "result_proof_port",
    "result_proof_port_for_store",
]
