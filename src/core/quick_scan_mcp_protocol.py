"""Value-only MCP control request, response and readiness rules."""

from __future__ import annotations

from typing import Any

from src.config.quick_scan_external_values import validate_external_hash
from src.core.quick_scan_external_match import external_usage_accounted
from src.interfaces.json_fields import canonical_external_json, strict_search_json

PROTOCOL_VERSION = "2025-03-26"
SUPPORTED_PROTOCOLS = frozenset({"2025-03-26", "2024-11-05"})
APPROVED_SEARCH_TOOLS = frozenset({"webSearchPrime", "web_search_prime"})
STAGES = ("initialize", "initialized", "discovery")


def mcp_control_message(stage: str, stage_id: str) -> dict:
    if stage == "initialize":
        return {
            "jsonrpc": "2.0",
            "id": stage_id,
            "method": "initialize",
            "params": {
                "protocolVersion": PROTOCOL_VERSION,
                "capabilities": {},
                "clientInfo": {"name": "StockQAbyLLM", "version": "1.0.0"},
            },
        }
    if stage == "initialized":
        return {"jsonrpc": "2.0", "method": "notifications/initialized"}
    if stage == "discovery":
        return {"jsonrpc": "2.0", "id": stage_id, "method": "tools/list"}
    raise ValueError("unsupported MCP control stage")


def validate_control_response(value: Any, stage: str, receipt: dict) -> dict | None:
    success = receipt["outcome"] == "response_available" and receipt.get("parse_status") == "ok"
    if receipt.get("entries") or receipt.get("provider_result_count", 0) != 0:
        raise ValueError("MCP control cannot contain search evidence")
    if not success:
        if value is not None:
            raise ValueError("failed MCP control cannot bind a session")
        return None
    if not isinstance(value, dict):
        raise ValueError("MCP control binding missing")
    safe: dict = strict_search_json(canonical_external_json(value))
    if stage == "initialize":
        if (
            set(safe) != {"protocol_version", "session_id"}
            or not isinstance(safe["protocol_version"], str)
            or safe["protocol_version"] not in SUPPORTED_PROTOCOLS
        ):
            raise ValueError("MCP protocol binding mismatch")
        session = safe["session_id"]
        if session is not None and (
            not isinstance(session, str)
            or not 1 <= len(session) <= 2000
            or any(not 0x21 <= ord(char) <= 0x7E for char in session)
        ):
            raise ValueError("invalid private MCP session")
    elif stage == "initialized":
        if (
            set(safe) != {"initialized"}
            or safe["initialized"] is not True
            or receipt["http_status_code"] != 202
        ):
            raise ValueError("MCP initialized notification binding mismatch")
    elif stage == "discovery":
        if (
            set(safe) != {"tool_name", "input_schema_sha256"}
            or not isinstance(safe["tool_name"], str)
            or safe["tool_name"] not in APPROVED_SEARCH_TOOLS
        ):
            raise ValueError("MCP approved tool binding mismatch")
        validate_external_hash(safe["input_schema_sha256"])
    else:
        raise ValueError("unsupported MCP control stage")
    if len(canonical_external_json(safe).encode("utf-8")) > 2500:
        raise ValueError("MCP control size exceeded")
    return safe


def is_mcp_stage_ready(record: dict, now: float) -> bool:
    result = record["result"]
    return bool(
        external_usage_accounted(record)
        and result is not None
        and not result["late"]
        and result["control"] is not None
        and result["receipt"]["outcome"] == "response_available"
        and result["receipt"].get("parse_status") == "ok"
        and result["recorded_at"] <= now < result["recorded_at"] + record["plan"]["ttl_seconds"]
    )
