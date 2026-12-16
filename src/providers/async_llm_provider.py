#!/usr/bin/env python3
# -*- coding: utf-8 -*-
"""异步 LLM 提供者。

基于 httpx 的异步 LLM API 提供者，支持并发请求。
"""

import asyncio
import hashlib
import logging
from typing import Any, Callable, Dict, List, Optional, Tuple

import httpx

from src.config.settings import DISPLAY_TITLE_TRUNCATE
from src.core.models import Question, SearchResult
from src.interfaces.dispatch_context import DispatchContext
from src.interfaces.search_controls import (
    validate_search_generation_controls as _validate_search_generation_controls,
)
from src.utils.async_entrypoint import run_owned_async
from src.utils.logger import (
    execution_scope,
    get_logger,
    log_caught_failure,
    record_execution_failure,
)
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
    AsyncLLMClient,
    LLMTransportAttemptError,
    SearchCapabilityUnavailable,
)
from .llm_response_parser import ParsedLLMAnswer

logger = get_logger(__name__)


class AsyncLLMProvider(BaseLLMProvider):
    """异步 LLM 提供者类。"""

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
        self.client = AsyncLLMClient(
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
        """同步搜索方法（兼容接口）。"""
        return run_owned_async(
            lambda: self.search_async(query, dispatch_context=dispatch_context),
            active_loop_message="Use search_async() inside a running event loop",
        )

    async def search_async(
        self, query: str, *, dispatch_context: Optional[DispatchContext] = None
    ) -> List[SearchResult]:
        """异步搜索方法。"""
        return await self._search_async(query, question_id=None, dispatch_context=dispatch_context)

    async def search_question_async(
        self, question: Question, *, dispatch_context: Optional[DispatchContext] = None
    ) -> List[SearchResult]:
        """Async execution for an identified quick-scan question."""
        kind = question.metadata.get("response_kind")
        if kind == "fact":
            return await self._search_async(
                question.text,
                question_id=question.question_id,
                response_kind=kind,
                dispatch_context=dispatch_context,
            )
        return await self._search_async(
            question.text, question_id=question.question_id, dispatch_context=dispatch_context
        )

    def search_question(
        self, question: Question, *, dispatch_context: Optional[DispatchContext] = None
    ) -> List[SearchResult]:
        """Synchronous compatibility wrapper for identified questions."""
        return run_owned_async(
            lambda: self.search_question_async(question, dispatch_context=dispatch_context),
            active_loop_message="Use search_question_async() inside a running event loop",
        )

    async def _search_async(
        self,
        query: str,
        question_id: Optional[str],
        *,
        response_kind: str = "score",
        dispatch_context: Optional[DispatchContext] = None,
    ) -> List[SearchResult]:
        with execution_scope("provider.async.search"):
            references = {
                "question_id": question_id
                or "query-sha256-" + hashlib.sha256(query.encode()).hexdigest(),
            }
            retained = False

            def retain_failure(error, *, stage="provider.async.search", refusal_code=None):
                nonlocal retained
                attempt = (
                    error.attempt_receipt if isinstance(error, LLMTransportAttemptError) else {}
                )
                record_execution_failure(
                    logger,
                    error,
                    stage=stage,
                    references={
                        **references,
                        "request_id": attempt.get("request_id"),
                        "provider_attempt_id": attempt.get("attempt_id"),
                    },
                    refusal_code=refusal_code,
                    explains_invocation=False,
                )
                retained = True

            try:
                results = await self._search_result_async(
                    query,
                    question_id,
                    response_kind=response_kind,
                    retain_failure=retain_failure,
                    dispatch_context=dispatch_context,
                )
            except asyncio.CancelledError as error:
                retain_failure(error, stage="provider.async.cancelled")
                raise
            except Exception as error:
                retain_failure(error)
                raise
            if not retained and results and results[0].status == "error":
                retain_failure(None, refusal_code="async_provider_returned_error")
            return results

    async def _search_result_async(
        self,
        query: str,
        question_id: Optional[str],
        *,
        response_kind: str,
        retain_failure: Callable[[BaseException], None],
        dispatch_context: Optional[DispatchContext] = None,
    ) -> List[SearchResult]:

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
        parsed, execution_metadata = await self._call_llm_api_async(
            prompt,
            expected_question_id=question_id,
            expected_entity_id=self.entity_id if self.require_search else None,
            expected_company_name=self.company_name if self.require_search else None,
            retain_failure=retain_failure,
            dispatch_context=dispatch_context,
        )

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

        search_projection = project_quick_scan_search(
            execution_metadata, dispatch_context=dispatch_context
        )
        result = SearchResult(
            title=f"关于 '{query[:DISPLAY_TITLE_TRUNCATE]}...' 的评估",
            snippet=parsed.description,
            source="llm_api_async",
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
                "execution": execution_metadata,
                "attempts": execution_metadata.get("attempts", []),
                "format_repair": execution_metadata.get("format_repair"),
            },
        )

        logger.info("异步 LLM 答案生成完成 (状态: %s)", parsed.status)
        return [result]

    async def _repair_invalid_answer_async(
        self,
        original_prompt: str,
        malformed_response: str,
        expected_question_id: Optional[str],
        expected_entity_id: Optional[str],
        expected_company_name: Optional[str],
        initial_metadata: Dict[str, Any],
        *,
        retain_failure: Callable[[BaseException], None],
        dispatch_context: Optional[DispatchContext] = None,
    ) -> Tuple[ParsedLLMAnswer, Dict[str, Any]]:
        """Perform at most one explicitly budgeted async format repair."""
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
                if dispatch_context is not None:
                    response = await self.client.send_search_request_async(
                        repair_prompt, dispatch_context=dispatch_context.for_format_repair()
                    )
                else:
                    response = await self.client.send_search_request_async(repair_prompt)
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
                repaired_content = await self.client.send_request_async(repair_prompt)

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
            retain_failure(error)
            log_caught_failure(
                logger, error, logging.WARNING, "异步格式修复失败（%s）", type(error).__name__
            )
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

    async def _call_llm_api_async(
        self,
        prompt: str,
        expected_question_id: Optional[str] = None,
        expected_entity_id: Optional[str] = None,
        expected_company_name: Optional[str] = None,
        *,
        retain_failure: Callable[[BaseException], None],
        dispatch_context: Optional[DispatchContext] = None,
    ) -> Tuple[ParsedLLMAnswer, Dict[str, Any]]:
        """异步调用 LLM API，带重试。"""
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
                {"provider": self.provider_name, "search_status": "unavailable"},
            )

        transport_attempts: List[Dict[str, Any]] = []
        for retry in range(self.max_retries):
            try:
                logger.info(
                    "正在异步调用 %s API... (尝试 %d/%d)",
                    self.provider_name,
                    retry + 1,
                    self.max_retries,
                )

                execution_metadata: Dict[str, Any] = {}
                if self.require_search:
                    if dispatch_context is not None:
                        search_response = await self.client.send_search_request_async(
                            prompt, dispatch_context=dispatch_context
                        )
                    else:
                        search_response = await self.client.send_search_request_async(prompt)
                    execution_metadata = dict(search_response.execution_metadata)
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
                    content = await self.client.send_request_async(prompt)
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
                        return await self._repair_invalid_answer_async(
                            prompt,
                            content,
                            expected_question_id,
                            expected_entity_id,
                            expected_company_name,
                            execution_metadata,
                            retain_failure=retain_failure,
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
                    return await self._repair_invalid_answer_async(
                        prompt,
                        content,
                        expected_question_id,
                        expected_entity_id,
                        expected_company_name,
                        execution_metadata,
                        retain_failure=retain_failure,
                        dispatch_context=dispatch_context,
                    )

                if retry < self.max_retries - 1:
                    wait_time = self.retry_strategy.get_wait_time(retry)
                    logger.warning("解析失败，%.1f 秒后重试...", wait_time)
                    await asyncio.sleep(wait_time)
                else:
                    logger.error("重试 %d 次后仍然无法解析JSON", self.max_retries)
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
                if retry < self.max_retries - 1 and not quick_scan_retry_cost_pending(
                    error.attempt_receipt, dispatch_context=dispatch_context
                ):
                    wait_time = self.retry_strategy.get_wait_time(retry)
                    log_caught_failure(
                        logger,
                        error,
                        logging.WARNING,
                        "异步API请求失败（%s），%.1f 秒后重试...",
                        error.failure_type,
                        wait_time,
                    )
                    await asyncio.sleep(wait_time)
                else:
                    retain_failure(error)
                    log_caught_failure(
                        logger,
                        error,
                        logging.ERROR,
                        "%s 异步API请求失败，已尝试 %d 次（%s）",
                        self.provider_name,
                        len(transport_attempts),
                        error.failure_type,
                    )
                    return (
                        ParsedLLMAnswer(None, f"联网请求失败（{error.failure_type}）。", "error"),
                        {
                            "provider": self.provider_name,
                            "search_status": "unverified",
                            "attempts": transport_attempts,
                            "failure_type": error.failure_type,
                        },
                    )

            except SearchCapabilityUnavailable as e:
                return (
                    ParsedLLMAnswer(None, str(e), "insufficient_evidence"),
                    {"provider": self.provider_name, "search_status": "unavailable"},
                )
            except (httpx.HTTPStatusError, httpx.RequestError) as e:
                if retry < self.max_retries - 1:
                    wait_time = self.retry_strategy.get_wait_time(retry)
                    log_caught_failure(
                        logger,
                        e,
                        logging.WARNING,
                        "异步 API请求失败（%s），%.1f 秒后重试...",
                        type(e).__name__,
                        wait_time,
                    )
                    await asyncio.sleep(wait_time)
                else:
                    log_caught_failure(
                        logger,
                        e,
                        logging.ERROR,
                        "%s 异步 API请求失败，已重试 %d 次（%s）",
                        self.provider_name,
                        self.max_retries,
                        type(e).__name__,
                    )
                    raise RuntimeError(
                        f"异步 API请求失败，已重试 {self.max_retries} 次（{type(e).__name__}）"
                    ) from e

            except (TypeError, KeyError, AttributeError, NameError, SyntaxError, ImportError):
                raise

            except Exception as e:
                if retry < self.max_retries - 1:
                    wait_time = self.retry_strategy.get_wait_time(retry)
                    log_caught_failure(
                        logger,
                        e,
                        logging.WARNING,
                        "异步发生未知错误（%s），%.1f 秒后重试...",
                        type(e).__name__,
                        wait_time,
                    )
                    await asyncio.sleep(wait_time)
                else:
                    retain_failure(e)
                    log_caught_failure(
                        logger,
                        e,
                        logging.ERROR,
                        "经过 %d 次尝试后仍发生错误（%s）",
                        self.max_retries,
                        type(e).__name__,
                    )
                    return ParsedLLMAnswer(None, f"处理失败（{type(e).__name__}）", "error"), {}

        raise RuntimeError("异步 API调用失败：未知错误")

    async def batch_search_async(
        self, queries: List[str], *, dispatch_context: Optional[DispatchContext] = None
    ) -> List[List[SearchResult]]:
        """批量异步搜索。"""
        with execution_scope("provider.async.batch"):
            tasks = [
                (
                    self.search_async(query)
                    if dispatch_context is None
                    else self.search_async(query, dispatch_context=dispatch_context)
                )
                for query in queries
            ]
            results = await asyncio.gather(*tasks, return_exceptions=True)

        processed_results: List[List[SearchResult]] = []
        for idx, result in enumerate(results):
            if isinstance(result, (asyncio.CancelledError, KeyboardInterrupt, SystemExit)):
                raise result
            if isinstance(result, BaseException):
                log_caught_failure(
                    logger,
                    result,
                    logging.ERROR,
                    "异步批量搜索失败 provider=%s index=%d/%d (%s)",
                    self.provider_name,
                    idx + 1,
                    len(queries),
                    type(result).__name__,
                )
                processed_results.append([])
            else:
                processed_results.append(result)

        return processed_results
