"""Versioned validation helpers for immutable quick-scan result delivery.

The owner project validates the complete C06 Observation schema on import.
StockQA independently verifies package addressing, checkpoint bindings, and
the exact allowlisted ACK fields; it never synthesizes missing Observation
fields from the compact answer checkpoint.
"""

from __future__ import annotations

import copy
import hashlib
import json
import math
import re
from datetime import datetime
from typing import Any

OUTBOX_SCHEMA = "quick-scan-result-outbox"
OUTBOX_SCHEMA_VERSION = 1
ACK_SCHEMA_VERSION = "1.0.0"

_HEX_256 = re.compile(r"^[a-f0-9]{64}$")
_PACKAGE_ID = re.compile(r"^pkg_[a-f0-9]{64}$")
_ITEM_ID = re.compile(r"^itm_[a-f0-9]{64}$")
_OBSERVATION_ID = re.compile(r"^obs_[a-f0-9]{64}$")
_SAFE_TOKEN = re.compile(r"^[A-Za-z0-9_.:-]{1,160}$")
_ACK_ID = re.compile(r"^ack_[A-Za-z0-9_-]{8,160}$")
_FORBIDDEN_KEYS = {
    "accepted_ids",
    "document_body",
    "document_payload",
    "document_text",
    "evidence_span",
    "evidence_span_id",
    "evidence_span_ids",
    "raw_document",
    "raw_html",
    "source_manifest",
    "source_manifest_id",
    "source_manifest_ids",
}
_CAPABILITIES = {
    "entity_security_identity_v1",
    "standard_observation_v1",
    "score_v1",
    "fact_v1",
}
_CONTRACT_VERSION_KEYS = {
    "identity_schema",
    "answer_schema",
    "observation_schema",
    "question_catalog",
    "model_policy_schema",
}
_ACK_ERRORS = {
    "immutable_key_hash_conflict",
    "unsupported_schema",
    "missing_entity",
    "unknown_question",
    "invalid_payload",
    "lineage_violation",
}


def canonical_bytes(value: object) -> bytes:
    """Serialize values using the C06 UTF-8 canonical JSON rule."""
    return json.dumps(
        value,
        sort_keys=True,
        ensure_ascii=False,
        separators=(",", ":"),
        allow_nan=False,
    ).encode("utf-8")


def canonical_sha256(value: object) -> str:
    return hashlib.sha256(canonical_bytes(value)).hexdigest()


def strict_json_loads(text: str | bytes | bytearray) -> Any:
    """RFC 8259 strict load: unique keys at EVERY level, finite numbers only.

    Shares the duplicate-key hook with the response parser (one shared capability,
    never a second omission-prone copy) and refuses ``NaN`` / ``Infinity``
    tokens AND numerically overflowing literals (``1e400`` silently becomes
    ``inf`` under plain ``json.loads``) at every nesting level. Callers at the
    authority-loader and standard-answer-body entries must never silently take
    the last value of an ambiguous key or a non-finite number.
    """
    from src.interfaces.json_fields import reject_duplicate_json_keys

    def _reject_constant(value: str) -> None:
        raise ValueError(f"non-finite JSON number is not allowed: {value}")

    def _finite_float(value: str) -> float:
        number = float(value)
        if not math.isfinite(number):
            raise ValueError(f"non-finite JSON number is not allowed: {value}")
        return number

    return json.loads(
        text,
        object_pairs_hook=reject_duplicate_json_keys,
        parse_constant=_reject_constant,
        parse_float=_finite_float,
    )


def _text(
    value: Any,
    label: str,
    *,
    pattern: re.Pattern[str] | None = None,
    maximum: int = 500,
) -> str:
    if not isinstance(value, str) or not value.strip() or len(value) > maximum:
        raise ValueError(f"invalid {label}")
    if pattern is not None and not pattern.fullmatch(value):
        raise ValueError(f"invalid {label}")
    return value


def _utc_timestamp(value: Any, label: str) -> str:
    text = _text(value, label)
    try:
        parsed = datetime.fromisoformat(text[:-1] + "+00:00" if text.endswith("Z") else text)
    except ValueError as source_error:
        raise ValueError(f"invalid {label}") from source_error
    if parsed.tzinfo is None or parsed.utcoffset() is None:
        raise ValueError(f"invalid {label}")
    return text


def _contains_forbidden_key(value: object) -> bool:
    if isinstance(value, dict):
        return any(
            str(key).casefold() in _FORBIDDEN_KEYS or _contains_forbidden_key(child)
            for key, child in value.items()
        )
    if isinstance(value, list):
        return any(_contains_forbidden_key(child) for child in value)
    return False


def validate_exchange_package(package: object) -> dict:
    """Validate one complete C06 v1 package's envelope and content addresses.

    The receiving owner remains responsible for full JSON Schema and semantic
    validation. A work item gets one package/item so ACK and retry are atomic.
    """
    if not isinstance(package, dict):
        raise ValueError("exchange package must be an object")
    required = {
        "schema_version",
        "producer",
        "consumer",
        "created_at",
        "data_class",
        "required_capabilities",
        "contract_versions",
        "document_payloads_included",
        "items",
        "extensions",
        "package_sha256",
        "package_id",
    }
    if not required.issubset(set(package)):
        raise ValueError("exchange package envelope fields mismatch")
    if package["schema_version"] != ACK_SCHEMA_VERSION:
        raise ValueError("unsupported exchange package version")
    producer = package["producer"]
    consumer = package["consumer"]
    if (
        not isinstance(producer, dict)
        or not {"component", "component_version", "build_id"}.issubset(set(producer))
        or producer.get("component") != "StockQAbyLLM"
        or not isinstance(consumer, dict)
        or not {"component", "namespace", "minimum_schema_version"}.issubset(set(consumer))
        or consumer.get("component") != "StockWiki"
        or consumer.get("namespace") != "quick_scan"
    ):
        raise ValueError("exchange package producer or consumer mismatch")
    _text(producer["component_version"], "producer component_version", maximum=80)
    _text(producer["build_id"], "producer build_id", maximum=160)
    _text(
        consumer["minimum_schema_version"],
        "consumer minimum_schema_version",
        pattern=re.compile(r"^\d+\.\d+\.\d+$"),
    )
    _utc_timestamp(package["created_at"], "package created_at")
    capabilities = package["required_capabilities"]
    contract_versions = package["contract_versions"]
    if not isinstance(capabilities, list) or any(
        not isinstance(capability, str) or not capability.strip() for capability in capabilities
    ):
        raise ValueError("exchange package capabilities are invalid")
    if len(set(capabilities)) != len(capabilities):
        raise ValueError("exchange package capabilities must be unique")
    if not isinstance(contract_versions, dict) or not _CONTRACT_VERSION_KEYS.issubset(
        set(contract_versions)
    ):
        raise ValueError("exchange package contract versions are incomplete")
    for key in _CONTRACT_VERSION_KEYS:
        value = contract_versions[key]
        if key == "answer_schema" or key == "question_catalog":
            _text(value, f"contract version {key}", maximum=80)
        else:
            _text(value, f"contract version {key}", pattern=re.compile(r"^\d+\.\d+\.\d+$"))
    if (
        package["data_class"] != "lightweight_screening"
        or package["document_payloads_included"] is not False
        or not isinstance(package["extensions"], list)
        or "standard_observation_v1" not in capabilities
        or not isinstance(package["items"], list)
        or len(package["items"]) != 1
    ):
        raise ValueError("exchange package is incomplete or outside the Q10 envelope")
    item = package["items"][0]
    if not isinstance(item, dict) or not {
        "item_id",
        "observation_id",
        "payload_sha256",
        "observation",
    }.issubset(set(item)):
        raise ValueError("exchange package item fields mismatch")
    observation = item["observation"]
    if not isinstance(observation, dict) or _contains_forbidden_key(observation):
        raise ValueError("exchange package contains forbidden document payload fields")
    observation_id = _text(item["observation_id"], "observation_id", pattern=_OBSERVATION_ID)
    if observation.get("observation_id") != observation_id:
        raise ValueError("exchange item observation id mismatch")
    payload_sha256 = _text(item["payload_sha256"], "payload_sha256", pattern=_HEX_256)
    if canonical_sha256(observation) != payload_sha256:
        raise ValueError("exchange item payload hash mismatch")
    expected_item_id = "itm_" + canonical_sha256(
        {"observation_id": observation_id, "payload_sha256": payload_sha256}
    )
    if _text(item["item_id"], "item_id", pattern=_ITEM_ID) != expected_item_id:
        raise ValueError("exchange item id mismatch")
    package_sha256 = _text(package["package_sha256"], "package_sha256", pattern=_HEX_256)
    package_body = {
        key: value for key, value in package.items() if key not in {"package_id", "package_sha256"}
    }
    if canonical_sha256(package_body) != package_sha256:
        raise ValueError("exchange package hash mismatch")
    if _text(package["package_id"], "package_id", pattern=_PACKAGE_ID) != "pkg_" + package_sha256:
        raise ValueError("exchange package id mismatch")
    return copy.deepcopy(package)


def validate_checkpoint_binding(
    package: dict, checkpoint: dict, *, verified_provided_source_urls: tuple[str, ...] = ()
) -> None:
    """Bind Q07 fields; extra sources must be revalidated by the store first.

    A caller-supplied checkpoint summary alone never expands the default URL set.
    The store supplies the explicit extra set only after re-reading its original
    intent/receipt bindings inside the same sealing transaction.
    """
    payload = checkpoint.get("payload")
    if not isinstance(payload, dict):
        raise ValueError("checkpoint payload is missing")
    work = payload.get("work")
    saved_answer = payload.get("answer")
    provenance = payload.get("provenance")
    observation = package["items"][0]["observation"]
    if (
        payload.get("checkpoint_schema") != "quick-scan-answer"
        or type(payload.get("checkpoint_schema_version")) is not int
        or payload.get("checkpoint_schema_version") not in {1, 2, 3}
        or not isinstance(work, dict)
        or not isinstance(saved_answer, dict)
        or not isinstance(provenance, dict)
    ):
        raise ValueError("checkpoint binding fields are missing")
    research_only = payload["checkpoint_schema_version"] == 3
    if research_only and (
        provenance.get("execution_kind") != "research_no_verified_search"
        or provenance.get("search_status") != "unverified"
        or provenance.get("search_receipt_id") is not None
        or saved_answer.get("status") in {"scored", "answered"}
        or saved_answer.get("score") is not None
    ):
        raise ValueError("research checkpoint cannot acquire search or score qualification")
    if payload["checkpoint_schema_version"] == 2:
        # The store re-reads durable retrieval and answer rows before exposing
        # this checkpoint. Here bind that projection without rewriting the
        # original native-search receipt or claiming to authenticate a hash.
        proof = provenance.get("external_context_use")
        if (
            provenance.get("search_binding") != "external-context-use-v1_1"
            or not isinstance(proof, dict)
            or proof.get("schema") != "stockqa.external_context_use/1.1.0"
            or proof.get("state") != "request_and_response_bound"
            or proof.get("work_item_id") != payload.get("work_item_id")
            or proof.get("work_attempt_id") != payload.get("attempt_id")
            or proof.get("provider") != provenance.get("actual_provider")
            or proof.get("actual_model") != provenance.get("actual_model")
            or proof.get("llm_receipt_sha256") != provenance.get("receipt_sha256")
            or proof.get("request_prompt_sha256") != provenance.get("work_prompt_sha256")
            or proof.get("use_id") != provenance.get("search_receipt_id")
            or provenance.get("search_status") != "executed"
            or proof.get("proof_sha256")
            != canonical_sha256(
                {key: value for key, value in proof.items() if key != "proof_sha256"}
            )
        ):
            raise ValueError("external checkpoint use projection mismatch")
        external_urls = proof.get("source_urls")
        native_urls = provenance.get("native_source_urls") or []
        if (
            not isinstance(external_urls, list)
            or not external_urls
            or not isinstance(native_urls, list)
            or any(
                not isinstance(url, str) or not url.strip() for url in external_urls + native_urls
            )
            or provenance.get("source_urls") != list(dict.fromkeys(native_urls + external_urls))
        ):
            raise ValueError("external checkpoint source projection mismatch")
        mode = proof.get("answer_search_mode")
        if mode == "external_context_only":
            if (
                provenance.get("native_search_status") != "unverified"
                or provenance.get("native_search_receipt_id") is not None
                or native_urls
            ):
                raise ValueError("external-only checkpoint invents native search")
        elif mode == "native_with_external_context":
            if (
                provenance.get("native_search_status") != "executed"
                or not isinstance(provenance.get("native_search_receipt_id"), str)
                or not provenance["native_search_receipt_id"].strip()
            ):
                raise ValueError("hybrid checkpoint lacks native search binding")
        else:
            raise ValueError("unsupported external checkpoint search mode")
    if (
        observation.get("entity_id") != saved_answer.get("entity_id")
        or observation.get("question_id") != work.get("question_id")
        or saved_answer.get("question_id") != work.get("question_id")
        or observation.get("scope") != work.get("scope")
    ):
        raise ValueError("exchange package identity/question does not match checkpoint")
    expected_security = work.get("scope_id") if work.get("scope") == "security" else None
    expected_segment = work.get("scope_id") if work.get("scope") == "segment" else None
    if (
        observation.get("security_id") != expected_security
        or observation.get("segment_id") != expected_segment
    ):
        raise ValueError("exchange package scope does not match checkpoint")
    answer = observation.get("answer")
    if not isinstance(answer, dict) or (
        answer.get("question_id") != saved_answer.get("question_id")
        or answer.get("response_kind") not in {"score", "fact"}
        or (answer.get("response_kind") == "fact" and answer.get("score") is not None)
        or (answer.get("response_kind") == "score" and answer.get("status") == "answered")
        or answer.get("score") != saved_answer.get("score")
        or answer.get("summary") != saved_answer.get("description")
    ):
        raise ValueError("exchange package answer does not match checkpoint")
    if saved_answer.get("status") == "scored" and (
        type(answer.get("score")) is not int or not 1 <= answer["score"] <= 10
    ):
        raise ValueError("exchange package score does not match checkpoint contract")
    status_map = {
        "scored": "scored",
        "answered": "answered",
        "insufficient_evidence": "insufficient_evidence",
        "not_applicable": "not_applicable",
    }
    saved_status: Any = saved_answer.get("status")
    expected_status = status_map.get(saved_status)
    if expected_status is None or answer.get("status") != expected_status:
        raise ValueError("checkpoint answer status requires a verified adapter")
    source_urls = provenance.get("source_urls")
    evidence = answer.get("evidence")
    if not isinstance(source_urls, list) or not isinstance(evidence, list):
        raise ValueError("checkpoint evidence provenance is missing")
    if (
        saved_answer.get("status") in {"scored", "answered"}
        and provenance.get("search_status") != "unverified"
        and not evidence
    ):
        raise ValueError(f"{saved_status} exchange answer requires evidence")
    if any(not isinstance(source_url, str) or not source_url.strip() for source_url in source_urls):
        raise ValueError("checkpoint evidence provenance is invalid")
    allowed_source_urls = list(source_urls)
    if verified_provided_source_urls:
        provided = provenance.get("provided_context_sources")
        if (
            not isinstance(verified_provided_source_urls, tuple)
            or not isinstance(provided, list)
            or any(not isinstance(row, dict) for row in provided)
            or any(row.get("origin") != "provided_context" for row in provided)
            or verified_provided_source_urls != tuple(row.get("source_url") for row in provided)
            or any(
                not isinstance(url, str) or not url.strip() for url in verified_provided_source_urls
            )
            or provenance.get("search_status") != "executed"
            or not source_urls
        ):
            raise ValueError("verified provided answer source projection mismatch")
        allowed_source_urls.extend(verified_provided_source_urls)
    for entry in evidence:
        if (
            not isinstance(entry, dict)
            or not isinstance(entry.get("url"), str)
            or entry["url"] not in allowed_source_urls
        ):
            raise ValueError("exchange package evidence URL is not bound to checkpoint")
    execution = observation.get("execution")
    expected_execution = {
        "provider": provenance.get("actual_provider"),
        "model_requested": provenance.get("model_requested"),
        "model_resolved": provenance.get("actual_model"),
        "request_id": provenance.get("request_id"),
        "attempt_id": provenance.get("provider_attempt_id"),
        "search_status": provenance.get("search_status"),
        "search_receipt_id": provenance.get("search_receipt_id"),
        "prompt_sha256": provenance.get("provider_prompt_sha256"),
        "answered_at": provenance.get("response_completed_at"),
    }
    vendor12 = observation.get("schema_version") == "1.2.0"
    if vendor12:
        if (
            provenance.get("model_resolution_binding") != "durable-response-v1"
            or "request_id" not in provenance
            or not isinstance(execution, dict)
            or "request_id" not in execution
        ):
            raise ValueError("vendor observation requires the captured durable response binding")
        expected_execution.update(
            response_id=provenance.get("response_id"),
            response_sha256=provenance.get("response_sha256"),
            receipt_sha256=provenance.get("receipt_sha256"),
        )
    if not isinstance(execution, dict) or any(
        not (
            (
                key == "request_id"
                or (
                    (research_only or provenance.get("search_status") == "unverified")
                    and key == "search_receipt_id"
                )
            )
            and value is None
        )
        and (not isinstance(value, str) or not value.strip())
        for key, value in expected_execution.items()
    ):
        raise ValueError("checkpoint lacks required C06 execution metadata")
    if any(execution.get(key) != value for key, value in expected_execution.items()):
        raise ValueError("exchange package execution does not match checkpoint")


def validate_delivery_consumer(consumer: object) -> dict:
    """Validate a trusted target or the consumer in public ACK 1.0 (tolerating extensions)."""
    if (
        not isinstance(consumer, dict)
        or not {"component", "namespace", "store_id"}.issubset(set(consumer))
        or consumer.get("component") != "StockWiki"
        or consumer.get("namespace") != "quick_scan"
    ):
        raise ValueError("import ACK consumer mismatch")
    _text(consumer.get("store_id"), "consumer store_id", maximum=160)
    return copy.deepcopy(consumer)


def validate_import_ack(ack: object, outbox: dict, *, expected_consumer: object = None) -> dict:
    """Validate C06 ACK 1.0 and, when supplied, its independently trusted target.

    The shape-only mode permits validation of historical terminal ACKs whose
    schema predates target binding. It never authorizes a new state transition;
    the work store requires its durable pre-send binding for that operation.
    """
    if not isinstance(outbox, dict):
        raise ValueError("outbox item must be an object")
    required_ack = {
        "schema_version",
        "ack_id",
        "package_id",
        "item_id",
        "observation_id",
        "payload_sha256",
        "status",
        "error_code",
        "received_at",
        "consumer",
    }
    if not isinstance(ack, dict) or not required_ack.issubset(set(ack)):
        raise ValueError("import ACK fields mismatch")
    if ack["schema_version"] != ACK_SCHEMA_VERSION:
        raise ValueError("unsupported import ACK version")
    for field in ("package_id", "item_id", "observation_id", "payload_sha256"):
        if ack[field] != outbox[field]:
            raise ValueError(f"import ACK {field} does not match outbox")
    _text(ack["ack_id"], "ack_id", pattern=_ACK_ID)
    _utc_timestamp(ack["received_at"], "ACK received_at")
    if not isinstance(ack["status"], str):
        raise ValueError("invalid import ACK status")
    if ack["status"] not in {"accepted", "already_present", "conflict", "rejected"}:
        raise ValueError("invalid import ACK status")
    error_code = ack["error_code"]
    if ack["status"] in {"accepted", "already_present"}:
        if error_code is not None:
            raise ValueError("successful import ACK cannot have an error code")
    else:
        if not isinstance(error_code, str) or error_code not in _ACK_ERRORS:
            raise ValueError("invalid import ACK error code")
        if ack["status"] == "conflict" and error_code != "immutable_key_hash_conflict":
            raise ValueError("conflict ACK has an invalid error code")
        if ack["status"] == "rejected" and error_code not in {
            "unsupported_schema",
            "missing_entity",
            "unknown_question",
            "invalid_payload",
            "lineage_violation",
        }:
            raise ValueError("rejected ACK has an invalid error code")
    consumer = validate_delivery_consumer(ack["consumer"])
    if expected_consumer is not None:
        target = validate_delivery_consumer(expected_consumer)
        if consumer != target:
            raise ValueError("import ACK consumer does not match pre-send binding")
    return copy.deepcopy(ack)


def delivery_key(package_id: str, item_id: str, payload_sha256: str) -> str:
    """Stable idempotency key for all deliveries of the same immutable item."""
    return hashlib.sha256(f"{package_id}\n{item_id}\n{payload_sha256}".encode("utf-8")).hexdigest()


# Versioned cross-module contract. Consumers use these exports, never owner internals.
MODULE_API_PROTOCOL = "stockqa.result-outbox-module/1.1.0"
MODULE_API_EXPORTS = frozenset(["CAPABILITIES", "CONTRACT_VERSION_KEYS"])
CAPABILITIES = _CAPABILITIES
CONTRACT_VERSION_KEYS = _CONTRACT_VERSION_KEYS


# Additive, versioned owner exports for cross-module consumers.
MODULE_API_PROTOCOL = "stockqa.result-outbox-module/1.1.0"
api_result_outbox_safe_token = _SAFE_TOKEN
MODULE_API_EXPORTS = frozenset(
    set(globals().get("MODULE_API_EXPORTS", ())) | {"api_result_outbox_safe_token"}
)
