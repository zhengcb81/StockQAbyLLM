#!/usr/bin/env python3
# -*- coding: utf-8 -*-
"""同步 LLM 提供者。

使用 LLM API 分析公司并返回评分和描述。
"""

import hashlib
import json
import os
import re
import time
from pathlib import Path
from typing import Any, Dict, List, Optional, Tuple, cast

import requests

from src.config.settings import (
    DEFAULT_MAX_IN_MEMORY_RESPONSE_BYTES,
    DEFAULT_MAX_OUTPUT_TOKENS,
    DISPLAY_QUERY_TRUNCATE,
    DISPLAY_TITLE_TRUNCATE,
)
from src.core.models import Question, SearchResult
from src.interfaces.dispatch_context import DispatchContext
from src.interfaces.json_fields import loads_strict_json
from src.interfaces.search_provider import (
    QuestionPackSearchResult as QuestionPackSearchResult,
)
from src.utils import quick_scan_work_transport
from src.utils.logger import get_logger, log_caught_failure
from src.utils.quick_scan_work_transport import (
    QuickScanBudgetDeferredError,
    QuickScanWorkPersistenceError,
    QuickScanWorkUncertainError,
    external_answer_search_mode,
    project_quick_scan_search,
    quick_scan_retry_cost_pending,
)

from .base_llm_provider import BaseLLMProvider
from .llm_client import (
    LLMClient,
    LLMTransportAttemptError,
    SearchCapabilityUnavailable,
    api_llm_client_validate_search_generation_controls as _validate_search_generation_controls,
)
from .llm_response_parser import (
    FINAL_PRIVATE_FIELDS,
    FINAL_PRIVATE_TAG_PATTERN,
    ParsedLLMAnswer,
    ParsedQuestionPack,
    load_visible_answer_json,
)

logger = get_logger(__name__)
_UNSET: Any = object()


class LLMProviderError(RuntimeError):
    """Raised when the synchronous LLM provider exhausts retries or fails unexpectedly."""


def final_answer_diagnostic_policy(config_file: Any, *, recovery_only=False) -> Optional[dict]:
    """Explicit owner-local opt-in; never accepts an arbitrary output path."""
    runtime = Path(config_file).resolve().parent
    if recovery_only:
        # Existing owner-local data is independent of today's opt-in for
        # collecting NEW answers. The original reader still verifies each
        # body against the original response hash/receipt, within the original
        # transport's absolute byte ceiling.
        directory = runtime / "final-answer-diagnostics"
        if not directory.exists():
            return None
        # This is only a fallback location, not a prerequisite for the native
        # journal. Its safety is checked if a particular old body needs it.
        return {
            "directory": directory,
            "max_final_answer_bytes": DEFAULT_MAX_IN_MEMORY_RESPONSE_BYTES,
        }
    control = runtime / "quick_scan_final_answer_diagnostics.json"
    try:
        if control.is_symlink():
            raise ValueError()
        if not control.exists():
            return None
        if (
            not control.is_file()
            or control.resolve() != control.absolute()
            or control.stat().st_size > 8192
        ):
            raise ValueError()

        value = loads_strict_json(control.read_text(encoding="utf-8"))
        if (
            not isinstance(value, dict)
            or not {"schema_version", "enabled"}.issubset(value)
            or set(value) - {"schema_version", "enabled", "max_final_answer_bytes"}
            or value["schema_version"] != "1.0.0"
            or type(value["enabled"]) is not bool
        ):
            raise ValueError()
        maximum = value.get("max_final_answer_bytes", DEFAULT_MAX_IN_MEMORY_RESPONSE_BYTES)
        if type(maximum) is not int or maximum < 1:
            raise ValueError()
        if value["enabled"] is False:
            return None
        directory = runtime / "final-answer-diagnostics"
        if (
            directory.is_symlink()
            or directory.resolve() != directory.absolute()
            or (directory.exists() and not directory.is_dir())
        ):
            raise ValueError()
        return {"directory": directory, "max_final_answer_bytes": maximum}
    except (OSError, ValueError, UnicodeError) as source_error:
        raise ValueError("final_answer_diagnostics_configuration_invalid") from source_error


def _safe_pack_diagnostics(value: dict) -> dict:
    """A diagnostic cannot smuggle answer values, prompts or private channels."""
    if (
        not isinstance(value, dict)
        or set(value) != {"schema_version", "status", "rejections"}
        or value["schema_version"] != "1.0.0"
        or value["status"] not in {"rejected", "partial", "complete", "not_parsed"}
        or not isinstance(value["rejections"], list)
    ):
        raise ValueError("invalid_parser_diagnostic")
    for row in value["rejections"]:
        if (
            not isinstance(row, dict)
            or not {"code", "pointer"}.issubset(row)
            or set(row) - {"code", "pointer", "question_id"}
            or not isinstance(row["code"], str)
            or re.fullmatch(r"[a-z][a-z0-9_]{0,79}", row["code"]) is None
            or not isinstance(row["pointer"], str)
            or len(row["pointer"]) > 256
            or re.fullmatch(r"(?:/[A-Za-z0-9_]+)*", row["pointer"]) is None
            or (
                "question_id" in row
                and (
                    not isinstance(row["question_id"], str)
                    or re.fullmatch(r"[A-Z0-9_]{1,160}", row["question_id"]) is None
                )
            )
        ):
            raise ValueError("invalid_parser_diagnostic")
    return value


def _final_answer_retention_rejection(content: str) -> Optional[str]:
    """Inspect only explicit private channels in the complete visible JSON.

    Ordinary business analysis and strings beginning with braces/quotes are
    visible narrative, not hidden channels. The shared visible parser handles
    harmless fences/repeated fields; actual private fields/tags remain hash-only.
    This function never admits an answer or creates sending permission.
    """
    try:
        decoded = load_visible_answer_json(content)
        if not isinstance(decoded, (dict, list)):
            return "non_json_final_channel"
        stack = [(decoded, 0, 0, False)]
        nodes, characters = 0, 0
        while stack:
            value, depth, decodes, is_key = stack.pop()
            nodes += 1
            if nodes > 2_000_000 or depth > 256 or decodes > 16:
                return "final_answer_inspection_limit"
            if isinstance(value, dict):
                for key, item in value.items():
                    if key.casefold() in FINAL_PRIVATE_FIELDS:
                        return "private_reasoning_marker"
                    stack.extend(
                        ((key, depth + 1, decodes, True), (item, depth + 1, decodes, False))
                    )
            elif isinstance(value, list):
                stack.extend((item, depth + 1, decodes, False) for item in value)
            elif isinstance(value, str):
                characters += len(value)
                if characters > max(1_048_576, len(content) * 32):
                    return "final_answer_inspection_limit"
                if (
                    is_key and value.casefold() in FINAL_PRIVATE_FIELDS
                ) or FINAL_PRIVATE_TAG_PATTERN.search(value):
                    return "private_reasoning_marker"
                # Preserve escaped private-channel detection. This is an
                # inspection only: never replace the original final text.
                unescaped = re.sub(
                    r"(?:\\u[0-9a-fA-F]{4})+",
                    lambda match: json.loads('"' + match.group(0) + '"'),
                    value,
                )
                if unescaped != value:
                    stack.append((unescaped, depth + 1, decodes + 1, is_key))
                visible = value.strip()
                if visible.startswith(("{", "[", '"', "```")):
                    try:
                        nested = load_visible_answer_json(visible)
                    except json.JSONDecodeError:
                        # A brace/quote in ordinary prose is not a claim that
                        # this entire string must be a second JSON document.
                        continue
                    stack.append((nested, depth + 1, decodes + 1, False))
        return None
    except ValueError as error:
        if str(error) in {
            "private_channel_field_in_visible_answer",
            "private_thought_tag_in_visible_answer",
        }:
            return "private_reasoning_marker"
        return "non_json_final_channel"
    except (TypeError, RecursionError, UnicodeError):
        return "non_json_final_channel"


def _capture_final_answer_diagnostic(
    policy: Optional[dict],
    content: str,
    metadata: dict,
    trusted: dict,
    *,
    diagnostics: Optional[dict] = None,
) -> Optional[dict]:
    """Retain only final-channel text, not a provider response/prompt/reasoning.

    The immutable artifact is diagnostic data, never owner permission, a replay
    command or an import ACK. Transport remains the only billing authority.
    Optional capture I/O cannot trigger retries or discard a valid answer.
    """
    if policy is None:
        return None
    digest = metadata.get("response_sha256")
    if not isinstance(digest, str) or re.fullmatch(r"[0-9a-f]{64}", digest) is None:
        return {"status": "unavailable", "reason": "original_response_digest_unavailable"}
    try:
        raw = content.encode("utf-8")
        final_digest = hashlib.sha256(raw).hexdigest()
        retained = len(raw) <= policy["max_final_answer_bytes"]
        retention_reason = None if retained else "final_answer_size_limit"
        if retained:
            retention_reason = _final_answer_retention_rejection(content)
            retained = retention_reason is None
        allowed = {
            key: metadata.get(key)
            for key in ("provider", "actual_model", "response_id", "response_status")
            if isinstance(metadata.get(key), str)
            and len(metadata[key]) <= 300
            and not any(ord(ch) < 32 for ch in metadata[key])
        }
        transport = {
            "question_pack_id": trusted["pack_id"],
            "execution_attempt_id": trusted["execution_attempt_id"],
            "physical_budget_attempt_id": trusted["budget_attempt_id"],
            "members": [
                {key: member[key] for key in ("question_id", "work_item_id", "work_attempt_id")}
                for member in trusted["members"]
            ],
        }
        # Filename is a hash of original references, never caller path material.
        identity = {
            "response_sha256": digest,
            "final_answer_sha256": final_digest,
            "question_pack_id": transport["question_pack_id"],
            "physical_budget_attempt_id": transport["physical_budget_attempt_id"],
        }
        name = hashlib.sha256(
            json.dumps(identity, sort_keys=True, separators=(",", ":")).encode()
        ).hexdigest()
        artifact_name, parser_name = name + ".final.json", name + ".parser.json"
        record = {
            "schema_version": "1.0.0",
            "record_kind": "final_answer_diagnostic",
            **allowed,
            "response_sha256": digest,
            "original_transport": transport,
            "final_answer_sha256": final_digest,
            "final_answer_bytes": len(raw),
            "final_answer_retained": retained,
            "retention_reason": retention_reason,
            "final_answer": content if retained else None,
            "parser_artifact_name": parser_name,
            "replay_or_delivery_authorized": False,
        }
        directory = policy["directory"]
        if directory.is_symlink() or directory.resolve() != directory.absolute():
            raise ValueError("diagnostic_directory_changed")
        directory.mkdir(exist_ok=True)

        def save_once(filename, value):
            path = directory / filename
            if path.is_symlink() or path.resolve() != path.absolute():
                raise ValueError("diagnostic_path_changed")
            encoded = (
                json.dumps(
                    value,
                    ensure_ascii=False,
                    sort_keys=True,
                    separators=(",", ":"),
                    allow_nan=False,
                )
                + "\n"
            ).encode("utf-8")
            try:
                with path.open("xb") as stream:
                    stream.write(encoded)
                    stream.flush()
                    os.fsync(stream.fileno())
            except FileExistsError as source_error:
                if path.stat().st_size != len(encoded) or path.read_bytes() != encoded:
                    raise ValueError("diagnostic_artifact_collision") from source_error

        save_once(artifact_name, record)
        if diagnostics is not None:
            safe = _safe_pack_diagnostics(diagnostics)
            save_once(
                parser_name,
                {
                    "schema_version": "1.0.0",
                    "final_answer_sha256": final_digest,
                    "response_sha256": digest,
                    "original_transport": transport,
                    "parser_diagnostics": safe,
                    "replay_or_delivery_authorized": False,
                },
            )
        return {
            "status": "recorded",
            "artifact_name": artifact_name,
            "parser_artifact_name": parser_name,
            "final_answer_sha256": final_digest,
            "final_answer_retained": retained,
            "parser_diagnostic_saved": diagnostics is not None,
            "replay_or_delivery_authorized": False,
        }
    except (OSError, ValueError, KeyError, TypeError, UnicodeError):
        return {"status": "unavailable", "reason": "final_answer_diagnostic_unavailable"}


class LLMProvider(BaseLLMProvider):
    """同步 LLM 提供者类。"""

    def __init__(
        self,
        *args: Any,
        thinking_enabled: Optional[bool] = None,
        max_output_tokens: Optional[int] = None,
        reasoning_effort: Optional[str] = None,
        **kwargs: Any,
    ) -> None:
        _validate_search_generation_controls(thinking_enabled, max_output_tokens, reasoning_effort)
        super().__init__(*args, **kwargs)
        if reasoning_effort is not None:
            self.reasoning_effort = reasoning_effort
            self.thinking_enabled = None
        elif thinking_enabled is not None:
            self.thinking_enabled = thinking_enabled
            self.reasoning_effort = None
        self.max_output_tokens = max_output_tokens
        # 确保api_key和model不为None
        api_key = self.api_key or ""
        model = self.model or ""
        self.client = LLMClient(
            api_key=api_key,
            model=model,
            base_url=self.base_url,
            timeout=self.timeout,
            provider_name=self.provider_name,
            model_resolution=self.model_resolution,
            protocol=self.protocol,
            capabilities=self.capabilities,
            thinking_enabled=self.thinking_enabled,
            reasoning_effort=self.reasoning_effort,
        )

    @staticmethod
    def _evidenced_search_provider(execution_metadata: Dict[str, Any]) -> Optional[str]:
        """Name a transport only after a provider response or HTTP status exists."""
        candidates = [execution_metadata]
        attempts = execution_metadata.get("attempts")
        if isinstance(attempts, list):
            candidates.extend(reversed(attempts))
        for candidate in candidates:
            if not isinstance(candidate, dict):
                continue
            provider = candidate.get("provider")
            if not isinstance(provider, str) or not provider.strip():
                continue
            if candidate.get("response_id") or type(candidate.get("http_status_code")) is int:
                return provider.strip()
        return None

    def search(
        self, query: str, *, dispatch_context: Optional[DispatchContext] = None
    ) -> List[SearchResult]:
        """执行同步搜索。"""
        return self._search(query, question_id=None, dispatch_context=dispatch_context)

    def search_question(
        self, question: Question, *, dispatch_context: Optional[DispatchContext] = None
    ) -> List[SearchResult]:
        """Execute one identified quick-scan question without inferring its ID."""
        kind = question.metadata.get("response_kind")
        if kind == "fact":
            return self._search(
                question.text,
                question_id=question.question_id,
                response_kind=kind,
                dispatch_context=dispatch_context,
            )
        return self._search(
            question.text, question_id=question.question_id, dispatch_context=dispatch_context
        )

    def _search(
        self,
        query: str,
        question_id: Optional[str],
        *,
        response_kind: str = "score",
        dispatch_context: Optional[DispatchContext] = None,
    ) -> List[SearchResult]:
        logger.info("LLM处理问题: %s...", query[:DISPLAY_QUERY_TRUNCATE])

        prompt = (
            self._build_prompt(
                query,
                question_id=question_id,
                response_kind=response_kind,
                dispatch_context=dispatch_context,
            )
            if response_kind == "fact"
            else self._build_prompt(
                query, question_id=question_id, dispatch_context=dispatch_context
            )
        )
        parsed, execution_metadata = self._call_llm_api(
            prompt,
            expected_question_id=question_id,
            expected_entity_id=self.entity_id if self.require_search else None,
            expected_company_name=self.company_name if self.require_search else None,
            dispatch_context=dispatch_context,
        )
        reasoning_content = None
        if isinstance(execution_metadata, dict) and "_reasoning_content" in execution_metadata:
            execution_metadata = dict(execution_metadata)
            reasoning_content = execution_metadata.pop("_reasoning_content")
        if self.require_search:
            execution_metadata = dict(execution_metadata)
            execution_metadata["provider_config_ref"] = self.provider_name
            attempts = execution_metadata.get("attempts")
            if isinstance(attempts, list):
                execution_metadata["attempts"] = [
                    (
                        {**attempt, "provider_config_ref": self.provider_name}
                        if isinstance(attempt, dict)
                        else attempt
                    )
                    for attempt in attempts
                ]

        result = self._result_from_parsed(
            query,
            parsed,
            execution_metadata,
            reasoning_content=reasoning_content,
            dispatch_context=dispatch_context,
        )

        logger.info("LLM答案生成完成 (状态: %s)", parsed.status)
        return [result]

    def _result_from_parsed(
        self,
        query: str,
        parsed: ParsedLLMAnswer,
        execution_metadata: Dict[str, Any],
        *,
        reasoning_content: Optional[str] = None,
        dispatch_context: Optional[DispatchContext] = None,
    ) -> SearchResult:
        search_projection = project_quick_scan_search(
            execution_metadata, dispatch_context=dispatch_context
        )
        effective_reasoning = reasoning_content or execution_metadata.get("reasoning_content")

        return SearchResult(
            title=f"关于 '{query[:DISPLAY_TITLE_TRUNCATE]}...' 的评估",
            snippet=parsed.description,
            source="llm_api",
            url="",
            rank=0,
            score=parsed.score,
            status=parsed.status,
            metadata={
                "question_id": parsed.question_id,
                "entity_id": parsed.entity_id,
                "company_name": parsed.company_name,
                "parsed_score": parsed.score,
                "information_as_of": getattr(parsed, "information_as_of", None),
                "provider": (
                    self._evidenced_search_provider(execution_metadata)
                    if self.require_search
                    else self.provider_name
                ),
                "provider_config_ref": self.provider_name,
                "model_requested": self.model,
                "request_id": execution_metadata.get("request_id"),
                "response_id": execution_metadata.get("response_id"),
                "actual_model": execution_metadata.get("actual_model"),
                "search_status": search_projection.get("search_status"),
                "search_receipt_id": search_projection.get("search_receipt_id"),
                "source_urls": search_projection.get("source_urls", []),
                "failure_type": execution_metadata.get("failure_type"),
                "execution": execution_metadata,
                "attempts": execution_metadata.get("attempts", []),
                "format_repair": execution_metadata.get("format_repair"),
                **(
                    {"reasoning_content": effective_reasoning}
                    if isinstance(effective_reasoning, str) and effective_reasoning
                    else {}
                ),
                **(
                    {"local_request_id": execution_metadata["local_request_id"]}
                    if isinstance(execution_metadata.get("local_request_id"), str)
                    and execution_metadata["local_request_id"]
                    else {}
                ),
            },
        )

    def _build_question_pack_prompt(
        self,
        questions: List[Question],
        *,
        dispatch_context: Optional[DispatchContext] = None,
    ) -> str:
        prompt = super()._build_question_pack_prompt(questions, dispatch_context=dispatch_context)
        if dispatch_context is not None and dispatch_context.prompt.complete_standard_transport:
            metric_statuses = (
                "scored or answered"
                if any(q.metadata.get("response_kind") == "fact" for q in questions)
                else "scored"
            )
            prompt += (
                "\nSTANDARD PERIOD RULE: Top-level period_start/period_end describe the evidence or financial coverage period "
                "confirmable on or before the information cutoff, not the future forecast window, even when top-level basis=forward. "
                "Unknown top-level periods stay null. Put a future forecast window only in the relevant metric's own period_start/period_end with basis=forward; "
                "describe qualitative future windows in summary. Do not invent a numeric metric just to describe a forecast window. "
                "Without numeric evidence, keep metrics=[] and explain the limitation in summary/coverage. "
                "information_as_of and every evidence.published_at must be on or before the information cutoff; unknown dates stay null. "
                "A forecast window is not an information or source publication date."
                "\nFULL-STANDARD SELF-CHECK: For every original question_id, emit its own complete standard answer object. "
                "Never merge answers or omit a requested question_id. Partial evidence for one score question may support its own provisional status=scored judgment with confidence=low, explicit missing_fields and coverage.status=partial; only no meaningful judgment basis requires insufficient_evidence with score=null. "
                "Use status=not_applicable only when the question is genuinely inapplicable; "
                "use status=search_unavailable only when search is actually unavailable; both also require score=null. "
                "Unknown means missing knowledge, never a permitted answer status: never emit status=unknown. "
                "Keep every schema-required key, including coverage and missing_fields, even for insufficient_evidence, not_applicable or search_unavailable answers. "
                "Obey every schema maxLength before emission: standard-1 summary is at most 800 characters and coverage.reason at most 350 characters. "
                "Draft summary within 400 characters and coverage.reason within 200 characters to leave counting headroom under those hard limits. "
                "Keep the complete standard object even when evidence is insufficient: missing_fields must remain an array and coverage must remain an object with status and a non-empty reason. "
                f"Never omit required fields to shorten an answer; keep supported details traceable in evidence (and metrics only for status={metric_statuses}) rather than overflowing summary. "
                "If the question schema sets a stricter limit, obey the stricter limit."
            )
        return prompt

    def _search_generation_options(self) -> Dict[str, Any]:
        options: Dict[str, Any] = {}
        thinking_enabled = getattr(self, "thinking_enabled", None)
        max_output_tokens = getattr(self, "max_output_tokens", None)
        reasoning_effort = getattr(self, "reasoning_effort", None)
        if reasoning_effort is not None:
            options["reasoning_effort"] = reasoning_effort
        elif thinking_enabled is not None:
            options["thinking_enabled"] = thinking_enabled
        if max_output_tokens is not None:
            options["max_output_tokens"] = max_output_tokens
        return options

    def search_question_pack(
        self,
        questions: List[Question],
        *,
        thinking_enabled: Any = _UNSET,
        max_output_tokens: int = DEFAULT_MAX_OUTPUT_TOKENS,
        reasoning_effort: Any = _UNSET,
        standalone: bool = False,
        dispatch_context: Optional[DispatchContext] = None,
    ) -> QuestionPackSearchResult:
        """Send one question pack, with no retries or format repair.

        When ``standalone=False`` (default), enforces the original owner-bound
        native transport lifecycle. When ``standalone=True``, executes directly
        with or without web search and without requiring external governance files.
        """
        if not standalone and not self.require_search:
            raise ValueError("question packs require verified search")
        if type(max_output_tokens) is not int:
            raise ValueError("question pack generation controls must be explicit bool/int")
        effective_thinking: Optional[bool]
        effective_reasoning_effort: Optional[str]
        if thinking_enabled is not _UNSET and reasoning_effort is not _UNSET:
            if thinking_enabled is not None and reasoning_effort is not None:
                raise ValueError("thinking_enabled and reasoning_effort are mutually exclusive")
        if thinking_enabled is not _UNSET:
            if type(thinking_enabled) is not bool:
                raise ValueError("question pack generation controls must be explicit bool/int")
            effective_thinking = thinking_enabled
            effective_reasoning_effort = None
        elif reasoning_effort is not _UNSET:
            if reasoning_effort is None or type(reasoning_effort) is not str:
                raise ValueError("question pack reasoning_effort must be a valid effort string")
            effective_thinking = None
            effective_reasoning_effort = reasoning_effort
        else:
            provider_effort = getattr(self, "reasoning_effort", None)
            provider_thinking = getattr(self, "thinking_enabled", None)
            if provider_effort is not None:
                effective_thinking = None
                effective_reasoning_effort = provider_effort
            elif provider_thinking is not None:
                effective_thinking = provider_thinking
                effective_reasoning_effort = None
            else:
                effective_thinking = True
                effective_reasoning_effort = None
        _validate_search_generation_controls(
            effective_thinking, max_output_tokens, effective_reasoning_effort
        )
        if not standalone:
            if (
                not isinstance(self.entity_id, str)
                or not self.entity_id.strip()
                or self.entity_id != self.entity_id.strip()
                or not isinstance(self.company_name, str)
                or not self.company_name.strip()
                or self.company_name != self.company_name.strip()
            ):
                raise ValueError("question pack requires exact entity and company identity")
        else:
            if (
                not isinstance(self.company_name, str)
                or not self.company_name.strip()
                or self.company_name != self.company_name.strip()
            ):
                raise ValueError("question pack requires exact company identity")
            if self.entity_id is not None and (
                not isinstance(self.entity_id, str)
                or not self.entity_id.strip()
                or self.entity_id != self.entity_id.strip()
            ):
                raise ValueError("question pack entity_id must be a clean non-empty string")
        if not isinstance(questions, list) or len(questions) < 1:
            raise ValueError("questions must be a non-empty list of identified questions")
        if any(
            not isinstance(question, Question)
            or not isinstance(question.text, str)
            or not question.text.strip()
            or not isinstance(question.question_id, str)
            or not 1 <= len(question.question_id) <= 160
            or re.fullmatch(r"[A-Z0-9_]+", question.question_id) is None
            for question in questions
        ):
            raise ValueError("question pack members need stable uppercase question IDs")
        question_ids = tuple(cast(str, question.question_id) for question in questions)
        if len(set(question_ids)) != len(question_ids):
            raise ValueError("question pack IDs must be unique")
        if external_answer_search_mode(dispatch_context) is not None:
            raise QuickScanWorkPersistenceError(
                "question packs currently require native search; external evidence needs independent member proofs"
            )
        if not standalone:
            quick_scan_work_transport.assert_question_pack_binding(
                question_ids, cast(str, self.entity_id), dispatch_context=dispatch_context
            )
        full_standard_transport = (
            bool(dispatch_context.prompt.complete_standard_transport)
            if dispatch_context is not None
            else False
        )
        diagnostic_policy = final_answer_diagnostic_policy(self.config_manager.config_file)
        prompt = self._build_prompt("", question_pack=questions, dispatch_context=dispatch_context)

        def reply(
            metadata: Dict[str, Any],
            status: str,
            results: Tuple[SearchResult, ...] = (),
            missing: Tuple[str, ...] = (),
            invalid: Tuple[str, ...] = (),
        ) -> QuestionPackSearchResult:
            returned = dict(metadata)
            returned["question_pack"] = {
                "status": status,
                "answer_status": "unknown" if not results else "independent_member_statuses",
                "question_ids": list(question_ids),
                "missing_question_ids": list(missing),
                "invalid_question_ids": list(invalid),
                "format_repair_attempted": False,
            }
            return QuestionPackSearchResult(results, missing, invalid, returned)

        if not self.api_key:
            return reply(
                {"search_status": "unavailable", "failure_type": "missing_api_key"},
                "unavailable",
                missing=question_ids,
            )
        if self.require_search and not self.client.supports_web_search:
            return reply(
                {"search_status": "unavailable", "failure_type": "unsupported_search"},
                "unavailable",
                missing=question_ids,
            )
        raw_content: str
        metadata: Dict[str, Any]
        if standalone and not self.require_search:
            try:
                standalone_controls: Dict[str, Any] = {
                    "max_output_tokens": max_output_tokens,
                }
                if effective_reasoning_effort is not None:
                    standalone_controls["reasoning_effort"] = effective_reasoning_effort
                elif effective_thinking is not None:
                    standalone_controls["thinking_enabled"] = effective_thinking
                raw_content = self.client.send_request(prompt, **standalone_controls)
            except Exception as error:
                log_caught_failure(
                    logger,
                    error,
                    40,
                    "独立题包请求失败 provider=%s（%s）",
                    self.provider_name,
                    type(error).__name__,
                )
                return reply(
                    {
                        "provider": self.provider_name,
                        "search_status": "not_attempted",
                        "failure_type": type(error).__name__,
                    },
                    "transport_failed",
                    missing=question_ids,
                )
            metadata = {
                "provider": self.provider_name,
                "provider_config_ref": self.provider_name,
                "actual_model": self.model,
                "search_status": "not_attempted",
            }
            parse_controls = {"standard_answer_objects": True} if full_standard_transport else {}
            parsed, diagnostic = self.parser.parse_question_pack_response_with_diagnostics(
                raw_content,
                question_ids,
                expected_entity_id=self.entity_id,
                expected_company_name=self.company_name,
                **parse_controls,
            )
            metadata["question_pack_parse_diagnostics"] = diagnostic
            if parsed is None:
                return reply(metadata, "rejected", invalid=question_ids)
            questions_by_id = {question.question_id: question for question in questions}
            results = [
                self._result_from_parsed(
                    questions_by_id[answer.question_id].text, answer, dict(metadata)
                )
                for answer in parsed.answers
            ]
            status = (
                "partial"
                if parsed.missing_question_ids or parsed.invalid_question_ids
                else "complete"
            )
            return reply(
                metadata,
                status,
                tuple(results),
                parsed.missing_question_ids,
                parsed.invalid_question_ids,
            )

        try:
            controls: Dict[str, Any] = {
                "max_output_tokens": max_output_tokens,
            }
            if effective_reasoning_effort is not None:
                controls["reasoning_effort"] = effective_reasoning_effort
            elif effective_thinking is not None:
                controls["thinking_enabled"] = effective_thinking
            if getattr(self.client, "supports_search_json_mode", False) is True:
                controls["json_mode"] = True
            if dispatch_context is not None:
                controls["dispatch_context"] = dispatch_context
            response = self.client.send_search_request(prompt, **controls)
        except SearchCapabilityUnavailable as error:
            return reply(
                {"search_status": "unavailable", "failure_type": type(error).__name__},
                "unavailable",
                missing=question_ids,
            )
        except LLMTransportAttemptError as error:
            return reply(
                {
                    **error.attempt_receipt,
                    "attempts": [error.attempt_receipt],
                    "search_status": "unverified",
                    "failure_type": error.failure_type,
                },
                "transport_failed",
                missing=question_ids,
            )

        trusted: Optional[Dict[str, Any]] = None
        members: Optional[List[Dict[str, Any]]] = None
        if not standalone:
            # Never accept the model/provider response's member map as authority.
            # The projector re-reads the active immutable group and final owner receipt.
            trusted = quick_scan_work_transport.project_question_pack_transport(
                response.execution_metadata, dispatch_context=dispatch_context
            )
            members = trusted.get("members")
            if not isinstance(members, list) or [
                member.get("question_id") for member in members
            ] != list(question_ids):
                raise QuickScanWorkPersistenceError(
                    "question pack owner membership differs from supplied order"
                )
        metadata = dict(response.execution_metadata)
        metadata["provider_config_ref"] = self.provider_name
        # Capture is before parsing, so an unexpected parser failure cannot
        # erase a known paid final response. Private response channels are never
        # passed to this helper; only the SDK's final content is eligible.
        captured = (
            _capture_final_answer_diagnostic(diagnostic_policy, response.content, metadata, trusted)
            if trusted is not None
            else None
        )
        if not response.search_verified:
            metadata["search_status"] = "unverified"
            incomplete_status = (
                "response_status" in metadata and metadata.get("response_status") != "completed"
            )
            model_rejected = getattr(response, "model_resolution_rejected", False) is True
            if incomplete_status or model_rejected or not response.content.strip():
                diagnostic = {
                    "schema_version": "1.0.0",
                    "status": "not_parsed",
                    "rejections": [
                        {
                            "code": (
                                "provider_response_incomplete"
                                if incomplete_status
                                else (
                                    "model_resolution_rejected"
                                    if model_rejected
                                    else "search_unverified"
                                )
                            ),
                            "pointer": "",
                        }
                    ],
                }
                if trusted is not None:
                    captured = _capture_final_answer_diagnostic(
                        diagnostic_policy,
                        response.content,
                        metadata,
                        trusted,
                        diagnostics=diagnostic,
                    )
                if captured is not None:
                    metadata["final_answer_diagnostic"] = captured
                metadata["question_pack_parse_diagnostics"] = diagnostic
                return reply(metadata, "search_unverified", missing=question_ids)
        parse_controls = {"standard_answer_objects": True} if full_standard_transport else {}
        try:
            parsed, diagnostic = self.parser.parse_question_pack_response_with_diagnostics(
                response.content,
                question_ids,
                expected_entity_id=self.entity_id,
                expected_company_name=self.company_name,
                **parse_controls,
            )
        except Exception:
            if trusted is not None:
                _capture_final_answer_diagnostic(
                    diagnostic_policy,
                    response.content,
                    metadata,
                    trusted,
                    diagnostics={
                        "schema_version": "1.0.0",
                        "status": "not_parsed",
                        "rejections": [{"code": "parser_internal_error", "pointer": ""}],
                    },
                )
            raise
        if trusted is not None:
            captured = _capture_final_answer_diagnostic(
                diagnostic_policy, response.content, metadata, trusted, diagnostics=diagnostic
            )
        if captured is not None:
            metadata["final_answer_diagnostic"] = captured
        metadata["question_pack_parse_diagnostics"] = diagnostic
        if parsed is None:
            return reply(metadata, "rejected", invalid=question_ids)
        if full_standard_transport and not standalone:
            standard_invalid = quick_scan_work_transport.validate_question_pack_standard_answers(
                metadata,
                [
                    {
                        "question_id": answer.question_id,
                        "entity_id": answer.entity_id,
                        "status": answer.status,
                        "score": answer.score,
                        "description": answer.description,
                        "information_as_of": answer.information_as_of,
                    }
                    for answer in parsed.answers
                ],
                dispatch_context=dispatch_context,
            )
            all_rejections = {
                **{qid: "pack_member_missing" for qid in parsed.missing_question_ids},
                **{qid: "pack_member_invalid" for qid in parsed.invalid_question_ids},
                **standard_invalid,
            }
            valid_count = sum(
                answer.question_id not in standard_invalid for answer in parsed.answers
            )
            metadata["question_pack_standard_diagnostics"] = {
                "schema_version": "1.0.0",
                "status": (
                    "rejected" if not valid_count else ("partial" if all_rejections else "complete")
                ),
                "rejections": [
                    {"question_id": qid, "code": all_rejections[qid]}
                    for qid in question_ids
                    if qid in all_rejections
                ],
            }
            if standard_invalid:
                invalid = set(parsed.invalid_question_ids) | set(standard_invalid)
                parsed = ParsedQuestionPack(
                    tuple(
                        answer
                        for answer in parsed.answers
                        if answer.question_id not in standard_invalid
                    ),
                    parsed.missing_question_ids,
                    tuple(qid for qid in question_ids if qid in invalid),
                )
        questions_by_id = {question.question_id: question for question in questions}
        if standalone:
            results = [
                self._result_from_parsed(
                    questions_by_id[answer.question_id].text,
                    answer,
                    dict(metadata),
                    reasoning_content=response.reasoning_content,
                )
                for answer in parsed.answers
            ]
            status = (
                "partial"
                if parsed.missing_question_ids or parsed.invalid_question_ids
                else "complete"
            )
            return reply(
                metadata,
                status,
                tuple(results),
                parsed.missing_question_ids,
                parsed.invalid_question_ids,
            )
        if members is None or trusted is None:
            raise QuickScanWorkPersistenceError("question pack members unavailable")
        by_id = {member["question_id"]: member for member in members}
        physical = metadata.get("work_transport")
        if not isinstance(physical, dict):
            raise QuickScanWorkPersistenceError("question pack has no actual physical transport")
        results = []
        for answer in parsed.answers:
            member = by_id[answer.question_id]
            execution = dict(metadata)
            execution["work_transport"] = {
                **physical,
                "work_attempt_id": member["work_attempt_id"],
                "work_item_id": member["work_item_id"],
                "physical_budget_attempt_id": trusted["budget_attempt_id"],
                "question_pack_id": trusted["pack_id"],
            }
            execution["question_pack_member"] = {
                "pack_id": trusted["pack_id"],
                "question_id": answer.question_id,
                "work_item_id": member["work_item_id"],
                "work_attempt_id": member["work_attempt_id"],
                "execution_attempt_id": trusted["execution_attempt_id"],
                "usage_basis": "shared_physical_request_not_apportioned",
            }
            results.append(
                self._result_from_parsed(
                    questions_by_id[answer.question_id].text,
                    answer,
                    execution,
                    reasoning_content=response.reasoning_content,
                )
            )
        status = (
            "partial" if parsed.missing_question_ids or parsed.invalid_question_ids else "complete"
        )
        return reply(
            metadata,
            status,
            tuple(results),
            parsed.missing_question_ids,
            parsed.invalid_question_ids,
        )

    def _repair_invalid_answer(
        self,
        original_prompt: str,
        malformed_response: str,
        expected_question_id: Optional[str],
        expected_entity_id: Optional[str],
        expected_company_name: Optional[str],
        initial_metadata: Dict[str, Any],
        *,
        dispatch_context: Optional[DispatchContext] = None,
    ) -> Tuple[ParsedLLMAnswer, Dict[str, Any]]:
        """Perform at most one explicitly budgeted format repair."""
        repair_prompt = self._build_format_repair_prompt(
            original_prompt,
            malformed_response,
            expected_question_id,
            expected_entity_id,
            expected_company_name,
        )
        repair_metadata: Dict[str, Any] = {}
        try:
            if self.require_search:
                repair_options = self._search_generation_options()
                if dispatch_context is not None:
                    repair_options["dispatch_context"] = dispatch_context.for_format_repair()
                response = self.client.send_search_request(repair_prompt, **repair_options)
                repair_metadata = dict(response.execution_metadata)
                if not response.search_verified:
                    repair_metadata["search_status"] = "unverified"
                    if (
                        getattr(response, "model_resolution_rejected", False) is True
                        or not response.content.strip()
                    ):
                        metadata = self._merge_format_repair_metadata(
                            initial_metadata, repair_metadata, status="unverified"
                        )
                        return (
                            ParsedLLMAnswer(
                                None, "格式修复响应未通过联网搜索执行验证。", "unknown"
                            ),
                            metadata,
                        )
                repaired_content = response.content
            else:
                repaired_content = self.client.send_request(repair_prompt)

            repaired = self.parser.parse_structured_response(
                repaired_content,
                expected_question_id=expected_question_id,
                expected_entity_id=expected_entity_id,
                expected_company_name=expected_company_name,
                strict_json_only=self.require_search,
            )
            metadata = self._merge_format_repair_metadata(
                initial_metadata,
                repair_metadata,
                status="repaired" if repaired is not None else "failed",
            )
            if repaired is None:
                return (
                    ParsedLLMAnswer(None, "一次格式修复后仍无法验证结构化回答。", "unknown"),
                    metadata,
                )
            return repaired, metadata
        except Exception as error:
            if isinstance(
                error,
                (
                    QuickScanBudgetDeferredError,
                    QuickScanWorkPersistenceError,
                    QuickScanWorkUncertainError,
                ),
            ):
                raise
            log_caught_failure(logger, error, 30, "格式修复失败（%s）", type(error).__name__)
            if isinstance(error, LLMTransportAttemptError):
                repair_metadata = {
                    **error.attempt_receipt,
                    "attempts": [error.attempt_receipt],
                    "search_status": "unverified",
                }
            metadata = self._merge_format_repair_metadata(
                initial_metadata,
                repair_metadata,
                status="failed",
                failure_type=type(error).__name__,
            )
            if self.require_search and not metadata.get("search_status"):
                metadata["search_status"] = "unavailable"
            return ParsedLLMAnswer(None, "格式修复请求失败。", "unknown"), metadata

    def _call_llm_api(
        self,
        prompt: str,
        max_retries: Optional[int] = None,
        expected_question_id: Optional[str] = None,
        expected_entity_id: Optional[str] = None,
        expected_company_name: Optional[str] = None,
        *,
        dispatch_context: Optional[DispatchContext] = None,
    ) -> Tuple[ParsedLLMAnswer, Dict[str, Any]]:
        """调用 LLM API，带重试。"""
        if not self.api_key:
            logger.warning("LLM API未配置，返回占位符结果")
            return ParsedLLMAnswer(None, "LLM API未配置。请配置 API密钥。", "error"), {}

        if (
            self.require_search
            and not self.client.supports_web_search
            and external_answer_search_mode(dispatch_context) != "external_context_only"
        ):
            return (
                ParsedLLMAnswer(
                    None, "当前提供商或端点不支持可验证的联网搜索。", "insufficient_evidence"
                ),
                {"provider": None, "search_status": "unavailable"},
            )

        # 使用提供的 max_retries 或默认值
        num_retries = max_retries if max_retries is not None else self.max_retries
        transport_attempts: List[Dict[str, Any]] = []

        for retry in range(num_retries):
            try:
                logger.info(
                    "正在调用 %s API... (尝试 %d/%d)",
                    self.provider_name,
                    retry + 1,
                    num_retries,
                )

                execution_metadata: Dict[str, Any] = {}
                if self.require_search:
                    search_options = self._search_generation_options()
                    if dispatch_context is not None:
                        search_options["dispatch_context"] = dispatch_context
                    search_response = self.client.send_search_request(prompt, **search_options)
                    execution_metadata = dict(search_response.execution_metadata)
                    if search_response.reasoning_content:
                        execution_metadata["_reasoning_content"] = search_response.reasoning_content
                    if transport_attempts:
                        execution_metadata = self._prepend_attempt_history(
                            execution_metadata, transport_attempts
                        )
                    content = search_response.content
                    if not search_response.search_verified:
                        execution_metadata["search_status"] = "unverified"
                        if getattr(search_response, "model_resolution_rejected", False) is True:
                            return (
                                ParsedLLMAnswer(
                                    None,
                                    "返回模型与请求模型及已登记别名不一致。",
                                    "insufficient_evidence",
                                ),
                                execution_metadata,
                            )
                        if not content.strip():
                            return (
                                ParsedLLMAnswer(
                                    None,
                                    "无法验证本次请求实际完成了联网搜索及来源返回。",
                                    "insufficient_evidence",
                                ),
                                execution_metadata,
                            )
                else:
                    gen_opts = self._search_generation_options()
                    content = (
                        self.client.send_request(prompt, **gen_opts)
                        if gen_opts
                        else self.client.send_request(prompt)
                    )
                result = self.parser.parse_structured_response(
                    content,
                    expected_question_id=expected_question_id,
                    expected_entity_id=expected_entity_id,
                    expected_company_name=expected_company_name,
                    strict_json_only=self.require_search,
                )

                if result is not None:
                    return result, execution_metadata
                if self.require_search:
                    if self.format_repair_budget:
                        return self._repair_invalid_answer(
                            prompt,
                            content,
                            expected_question_id,
                            expected_entity_id,
                            expected_company_name,
                            execution_metadata,
                            dispatch_context=dispatch_context,
                        )
                    execution_metadata = dict(execution_metadata)
                    execution_metadata["format_repair"] = {
                        "attempted": False,
                        "status": "not_enabled",
                        "failure_type": "invalid_answer",
                    }
                    return (
                        ParsedLLMAnswer(None, "无法验证结构化评分回答及目标公司身份。", "unknown"),
                        execution_metadata,
                    )
                if self.format_repair_budget:
                    return self._repair_invalid_answer(
                        prompt,
                        content,
                        expected_question_id,
                        expected_entity_id,
                        expected_company_name,
                        execution_metadata,
                        dispatch_context=dispatch_context,
                    )

                if retry < num_retries - 1:
                    wait_time = self.retry_strategy.get_wait_time(retry)
                    logger.warning("解析失败，%.1f 秒后重试...", wait_time)
                    time.sleep(wait_time)
                else:
                    logger.error("重试 %d 次后仍然无法解析JSON", num_retries)
                    return (
                        ParsedLLMAnswer(None, "无法解析结构化评分回答。", "error"),
                        execution_metadata,
                    )

            except QuickScanBudgetDeferredError as error:
                error.attempts[:0] = transport_attempts
                raise
            except (
                QuickScanWorkPersistenceError,
                QuickScanWorkUncertainError,
            ):
                raise
            except LLMTransportAttemptError as error:
                transport_attempts.append(error.attempt_receipt)
                if retry < num_retries - 1 and not quick_scan_retry_cost_pending(
                    error.attempt_receipt, dispatch_context=dispatch_context
                ):
                    wait_time = self.retry_strategy.get_wait_time(retry)
                    log_caught_failure(
                        logger,
                        error,
                        30,
                        "API请求失败（%s），%.1f 秒后重试...",
                        error.failure_type,
                        wait_time,
                    )
                    time.sleep(wait_time)
                else:
                    log_caught_failure(
                        logger,
                        error,
                        40,
                        "%s API请求失败，已尝试 %d 次（%s）",
                        self.provider_name,
                        len(transport_attempts),
                        error.failure_type,
                    )
                    return (
                        ParsedLLMAnswer(None, f"联网请求失败（{error.failure_type}）。", "error"),
                        {
                            "provider": None,
                            "search_status": "unverified",
                            "attempts": transport_attempts,
                            "failure_type": error.failure_type,
                        },
                    )

            except SearchCapabilityUnavailable as e:
                return (
                    ParsedLLMAnswer(None, str(e), "insufficient_evidence"),
                    {"provider": None, "search_status": "unavailable"},
                )
            except requests.RequestException as e:
                if retry < num_retries - 1:
                    wait_time = self.retry_strategy.get_wait_time(retry)
                    logger.warning(
                        "API请求失败（%s），%.1f 秒后重试...",
                        type(e).__name__,
                        wait_time,
                        exc_info=True,
                    )
                    time.sleep(wait_time)
                else:
                    logger.error(
                        "%s API请求失败，已重试 %d 次（%s）",
                        self.provider_name,
                        num_retries,
                        type(e).__name__,
                        exc_info=True,
                    )
                    raise LLMProviderError(
                        f"API请求失败，已重试 {num_retries} 次（{type(e).__name__}）"
                    ) from e

            except (TypeError, KeyError, AttributeError, NameError, SyntaxError, ImportError) as e:
                logger.error(
                    "%s 调用发生内部编程错误（%s），停止重试",
                    self.provider_name,
                    type(e).__name__,
                    exc_info=True,
                )
                raise

            except Exception as e:
                if retry < num_retries - 1:
                    wait_time = self.retry_strategy.get_wait_time(retry)
                    logger.warning(
                        "发生未知错误（%s），%.1f 秒后重试...",
                        type(e).__name__,
                        wait_time,
                        exc_info=True,
                    )
                    time.sleep(wait_time)
                else:
                    logger.error(
                        "经过 %d 次尝试后仍发生错误（%s）",
                        num_retries,
                        type(e).__name__,
                        exc_info=True,
                    )
                    return ParsedLLMAnswer(None, f"处理失败（{type(e).__name__}）", "error"), {}

        raise LLMProviderError("API调用失败：未知错误")


# Versioned cross-module contract. Consumers use these exports, never owner internals.
MODULE_API_PROTOCOL = "stockqa.llm-provider-module/1.0.0"
MODULE_API_EXPORTS = frozenset(["final_answer_diagnostic_policy"])
