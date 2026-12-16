"""Q&A 引擎核心编排器。

该模块是系统的核心，负责协调问题处理的整个流程。
"""

import inspect
import json
import logging
from contextlib import nullcontext
from datetime import datetime
from pathlib import Path
from typing import Any, Callable, Dict, List, Mapping, Optional, cast

from src.config.settings import (
    DEFAULT_MAX_OUTPUT_TOKENS,
    DISPLAY_QUESTION_TRUNCATE,
    DISPLAY_TITLE_TRUNCATE,
)
from src.core.exceptions import ProcessingError, ValidationError
from src.core.models import Answer, QABatchResult, QAResult, Question
from src.interfaces.dispatch_context import DispatchContext, merge_dispatch_contexts
from src.interfaces.progress_reporter import ProgressReporter
from src.interfaces.quick_scan_lifecycle import (
    CheckpointUnavailable,
    QuestionExecutionPort,
)
from src.interfaces.quick_scan_owner_refresh import OwnerRefreshResultPort
from src.interfaces.search_controls import validate_search_generation_controls
from src.interfaces.search_provider import QuestionPackSearchResult, SearchProvider
from src.interfaces.transport_outcome import (
    UncertainTransportOutcome,
    iter_exception_chain,
    validate_sqlite_error_code,
)
from src.services.answer_generator import AnswerGenerator
from src.storage.atomic_output import atomic_write_text
from src.utils.console_reporter import ConsoleReporter
from src.utils.logger import get_logger, log_caught_failure, record_execution_failure

logger = get_logger(__name__)


def _accepts_kwarg(func: Any, name: str) -> bool:
    try:
        parameters = inspect.signature(func).parameters
    except (TypeError, ValueError):
        return False
    return name in parameters or any(
        parameter.kind == inspect.Parameter.VAR_KEYWORD for parameter in parameters.values()
    )


def _failure_diagnostic(error, stage, question=None, handle=None, refusal_code=None):
    refs = dict(handle) if isinstance(handle, dict) else {}
    if isinstance(question, Question) and question.question_id:
        refs["question_id"] = question.question_id
    return record_execution_failure(
        logger, error, stage=stage, references=refs, refusal_code=refusal_code
    )


def _claim_refusal(question, handle, *, original_terminal=False):
    # Real store failures keep their already-recorded exception. A returned
    # denial carries its public status rather than a fabricated traceback.
    if isinstance(handle, dict) and isinstance(handle.get("failure_diagnostic"), dict):
        return handle["failure_diagnostic"]
    stage = "question.original_terminal" if original_terminal else "question.claim"
    reason = handle.get("reason") if isinstance(handle, dict) else None
    # The lifecycle contract names the disposition; a third-party reason may
    # also include a path or message. Only a machine code can leave this layer.
    code = reason.partition(":")[0] if type(reason) is str else ""
    code = (
        code
        if code and code.isascii() and code.islower() and code.replace("_", "").isalnum()
        else "work_claim_refused"
    )
    return _failure_diagnostic(None, stage, question, handle, refusal_code=code)


def _checkpoint_created_at(provenance: Dict[str, Any]) -> Optional[datetime]:
    """Original execution time from checkpoint provenance (r1 P1-2: hydrated
    answers must never forge answer.created_at with the hydration wall
    clock). None keeps the dataclass default when provenance lacks a
    parseable timestamp."""
    raw = provenance.get("response_completed_at")
    if not isinstance(raw, str) or not raw:
        return None
    try:
        return datetime.fromisoformat(raw.replace("Z", "+00:00"))
    except ValueError:
        return None


def _provenance_metadata(provenance: Dict[str, Any]) -> Dict[str, Any]:
    """Answer-level metadata reconstructed from checkpoint provenance so the
    output envelope keeps the ORIGINAL execution receipt for hydrated answers
    (r1 P1-2: provider / search_status / answered_at must survive
    hydration instead of collapsing to null / not_attempted)."""
    actual_provider = provenance.get("actual_provider")
    return {
        "actual_model": provenance.get("actual_model"),
        "model_requested": provenance.get("model_requested"),
        "request_id": provenance.get("request_id"),
        "response_id": provenance.get("response_id"),
        "search_status": provenance.get("search_status"),
        "source_urls": provenance.get("source_urls") or [],
        "execution": {
            "provider": actual_provider,
            "response_status": provenance.get("response_status"),
            "http_status_code": provenance.get("http_status_code"),
            "completed_at": provenance.get("response_completed_at"),
            "attempt_id": provenance.get("provider_attempt_id"),
            "prompt_sha256": provenance.get("provider_prompt_sha256")
            or provenance.get("work_prompt_sha256"),
            "search_receipt_id": provenance.get("search_receipt_id"),
        },
        "attempts": [
            {
                "provider": actual_provider,
                "response_id": provenance.get("response_id"),
                "http_status_code": provenance.get("http_status_code"),
                "requested_model": provenance.get("model_requested"),
            }
        ],
    }


def _uncertain_transport_metadata(error: BaseException) -> Dict[str, Any]:
    """Retain an original uncertain receipt, without making a checkpoint answer."""
    for current in iter_exception_chain(error):
        if isinstance(current, UncertainTransportOutcome):
            attempt_id = current.attempt_id
            if not isinstance(attempt_id, str) or not attempt_id or len(attempt_id) > 160:
                return {}
            receipt = dict(current.attempt_receipt)
            outcome = {
                "scope": "provider_dispatch",
                "state": "uncertain",
                "wait_reason": "provider_response_unknown",
                "resume_condition": "reconcile_same_attempt_before_retry",
                "uncertain_attempt_id": attempt_id,
            }
            return {
                "failure_type": "outcome_uncertain",
                "model_requested": receipt.get("requested_model"),
                "actual_model": receipt.get("actual_model"),
                "request_id": receipt.get("request_id"),
                "response_id": receipt.get("response_id"),
                "search_status": receipt.get("search_status") or "unverified",
                "execution": {
                    **receipt,
                    "attempt_id": attempt_id,
                    "dispatch_outcome": outcome,
                },
                "attempts": [{**receipt, "attempt_id": attempt_id}],
            }
    return {}


def _safe_quick_scan_diagnostic(error: BaseException) -> Dict[str, Any]:
    """Read bounded failure codes without importing a storage/provider adapter."""
    try:
        return _project_quick_scan_diagnostic(error)
    except Exception as error:
        log_caught_failure(logger, error, logging.WARNING, "可选失败诊断无法读取")
        return {}  # Optional diagnostic properties cannot block lifecycle cleanup.


def _project_quick_scan_diagnostic(error: BaseException) -> Dict[str, Any]:
    for current in iter_exception_chain(error):
        value = getattr(current, "diagnostic", None)
        if (
            isinstance(value, dict)
            and isinstance(value.get("stage"), str)
            and value["stage"]
            in {
                "validation",
                "prepare",
                "subject_dispatch",
                "owner_guard",
                "send_intent",
                "permit",
            }
            and isinstance(value.get("reason"), str)
            and value["reason"]
            in {
                "sqlite_busy",
                "sqlite_locked",
                "sqlite_error",
                "lease_fenced",
                "work_conflict",
                "budget_admission_denied",
                "owner_guard_rejected",
                "admission_failed",
                "transport_outcome_uncertain",
            }
            and type(value.get("released_unsent")) is bool
        ):
            source = value.get("source_type")
            if not isinstance(source, str) or source not in {
                "OperationalError",
                "IntegrityError",
                "DatabaseError",
                "InterfaceError",
                "ProgrammingError",
                "NotSupportedError",
                "DataError",
                "LeaseFencedError",
                "WorkConflictError",
                "BudgetAdmissionError",
                "QuickScanWorkPersistenceError",
                "QuickScanWorkUncertainError",
                "ValueError",
                "TypeError",
                "RuntimeError",
                "TimeoutError",
                "OSError",
                "KeyError",
                "PermissionError",
                "Exception",
            }:
                source = "Exception"
            release_reason = value.get("release_reason")
            if not isinstance(release_reason, str) or release_reason not in {
                "pack_not_created",
                "original_pack_not_prepared",
                "member_or_lease_changed",
                "durable_evidence_present",
                "released_unsent",
                "release_check_failed",
                "transport_outcome_uncertain",
            }:
                release_reason = "release_check_failed"
            code, name = validate_sqlite_error_code(
                value.get("sqlite_errorcode"), value.get("sqlite_errorname")
            )
            return dict(
                stage=value["stage"],
                reason=value["reason"],
                source_type=source,
                sqlite_errorcode=code,
                sqlite_errorname=name,
                released_unsent=value["released_unsent"],
                release_reason=release_reason,
            )
    return {}


class QAEngine:
    """Q&A 处理引擎。

    负责协调整个问题-答案处理流程：
    1. 接收问题列表
    2. 使用搜索服务获取信息
    3. 使用答案生成器生成答案
    4. 返回结果
    """

    def __init__(
        self,
        search_provider: SearchProvider,
        answer_generator: Optional[AnswerGenerator] = None,
        progress_reporter: Optional[ProgressReporter] = None,
        work_item_lifecycle: Optional[QuestionExecutionPort] = None,
    ):
        """初始化 Q&A 引擎。

        Args:
            search_provider: 搜索提供者实例
            answer_generator: 答案生成器实例（可选）
            progress_reporter: 进度报告器实例（可选）
            work_item_lifecycle: 可选的逐题 work-item 生命周期钩子（Q06）。
                契约：before_question(question)→handle（claimed/reason）、
                after_question(handle, result)、after_question_failed(handle, error)。
                缺省 None 时行为与本钩子引入前逐字节一致（Q06 选项 1）。
        """
        self.search_provider = search_provider
        self.answer_generator = answer_generator or AnswerGenerator()
        self.progress_reporter = progress_reporter or ConsoleReporter()
        self.work_item_lifecycle = work_item_lifecycle
        logger.info("QAEngine 初始化完成（搜索提供者: %s）", search_provider.get_provider_name())

    def process_question(
        self,
        question_text: Any,
        *,
        dispatch_context: Optional[DispatchContext] = None,
    ) -> QAResult:
        """处理单个问题。

        Args:
            question_text: 问题文本

        Returns:
            问答结果对象

        Raises:
            ValidationError: 问题验证失败
            ProcessingError: 问题处理失败
        """
        display_text = question_text.text if isinstance(question_text, Question) else question_text
        logger.debug("处理单个问题: %s...", display_text[:DISPLAY_QUESTION_TRUNCATE])

        # 验证并创建问题对象
        try:
            question = (
                question_text
                if isinstance(question_text, Question)
                else Question(text=question_text)
            )
        except ValueError as e:
            raise ValidationError(message=f"问题验证失败: {str(e)}", field="question") from e

        # 执行搜索
        try:
            search_question = getattr(self.search_provider, "search_question", None)
            if callable(search_question):
                if dispatch_context is not None and _accepts_kwarg(
                    search_question, "dispatch_context"
                ):
                    search_results = search_question(question, dispatch_context=dispatch_context)
                else:
                    search_results = search_question(question)
            elif dispatch_context is not None and _accepts_kwarg(
                self.search_provider.search, "dispatch_context"
            ):
                search_fn: Any = self.search_provider.search
                search_results = search_fn(question.text, dispatch_context=dispatch_context)
            else:
                search_results = self.search_provider.search(question.text)
            logger.debug("搜索完成，返回 %d 个结果", len(search_results))
        except ProcessingError:
            raise
        except Exception as e:
            log_caught_failure(logger, e, logging.ERROR, "搜索失败（%s）", type(e).__name__)
            raise ProcessingError(
                message=f"搜索执行失败（{type(e).__name__}）", question=question.text
            ) from e

        # 生成答案
        try:
            answer = self.answer_generator.generate_answer(question, search_results)
        except ProcessingError:
            raise
        except Exception as e:
            log_caught_failure(logger, e, logging.ERROR, "答案生成失败（%s）", type(e).__name__)
            raise ProcessingError(
                message=f"答案生成失败（{type(e).__name__}）", question=question.text
            ) from e

        # 创建结果对象
        result = QAResult(question=question, answer=answer)
        logger.debug("问题处理完成: %s...", question.text[:DISPLAY_TITLE_TRUNCATE])

        return result

    def process_questions(
        self,
        question_texts: List[Any],
        *,
        question_pack_size: int = 1,
        thinking_enabled: Optional[bool] = None,
        max_output_tokens: Optional[int] = None,
        dispatch_context: Optional[DispatchContext] = None,
    ) -> QABatchResult:
        """批量处理问题。

        Args:
            question_texts: 问题文本列表

        Returns:
            批次结果对象

        Raises:
            ValidationError: 问题列表验证失败
        """
        if type(question_pack_size) is not int or question_pack_size < 1:
            raise ValueError("question_pack_size must be a positive integer")
        validate_search_generation_controls(thinking_enabled, max_output_tokens)
        if not question_texts:
            raise ValidationError(message="问题列表不能为空")
        if question_pack_size > 1:
            provider_has_generation_policy = (
                getattr(self.search_provider, "reasoning_effort", None) is not None
                or getattr(self.search_provider, "thinking_enabled", None) is not None
                or hasattr(self.search_provider, "providers")
            )
            effective_pack_thinking = (
                thinking_enabled
                if thinking_enabled is not None
                else (None if provider_has_generation_policy else True)
            )
            return self._process_question_packs(
                question_texts,
                question_pack_size=question_pack_size,
                thinking_enabled=effective_pack_thinking,
                max_output_tokens=(
                    DEFAULT_MAX_OUTPUT_TOKENS if max_output_tokens is None else max_output_tokens
                ),
                dispatch_context=dispatch_context,
            )

        batch_result = QABatchResult(total_questions=len(question_texts))
        logger.info("开始批量处理 %d 个问题", len(question_texts))

        # 使用进度报告器
        self.progress_reporter.start_batch(len(question_texts))
        refused_count = 0

        for i, question_text in enumerate(question_texts, 1):
            display_text = (
                question_text.text if isinstance(question_text, Question) else question_text
            )
            # 更新进度
            msg = f"正在处理: {display_text[:DISPLAY_QUESTION_TRUNCATE]}..."
            self.progress_reporter.update_progress(i, len(question_texts), msg)

            # Q06: work-item 生命周期（可选；claim 拒绝→不派发，记 error 结果）
            lifecycle_handle: Optional[dict] = None
            if self.work_item_lifecycle is not None:
                try:
                    hook_question = (
                        question_text
                        if isinstance(question_text, Question)
                        else Question(text=question_text)
                    )
                except ValueError:
                    hook_question = None
                if hook_question is not None:
                    saved = self._read_saved_question(hook_question, self.work_item_lifecycle)
                    if saved is not None:
                        batch_result.add_result(saved)
                        if saved.answer.status == "error":
                            refused_count += 1
                        continue
                    lifecycle_handle = self.work_item_lifecycle.before_question(hook_question)
                if lifecycle_handle is None or not lifecycle_handle.get("claimed"):
                    reason = (lifecycle_handle or {}).get("reason") or "lifecycle_refused"
                    logger.warning(
                        "[%d/%d] work claim 拒绝（%s），不派发",
                        i,
                        len(question_texts),
                        reason,
                    )
                    refuse_question = hook_question or (
                        question_text
                        if isinstance(question_text, Question)
                        else Question(text=question_text)
                    )
                    refuse_answer = Answer(
                        text=f"work claim 拒绝（{reason}），本题未派发",
                        score=None,
                        status="error",
                        source="work_store",
                    )
                    refuse_result = QAResult(
                        question=refuse_question,
                        answer=refuse_answer,
                        metadata={
                            "work_claim_refused": True,
                            "work_claim_reason": reason,
                            "failure_diagnostic": _claim_refusal(refuse_question, lifecycle_handle),
                            **(
                                {"work_item_id": lifecycle_handle["work_item_id"]}
                                if lifecycle_handle and lifecycle_handle.get("work_item_id")
                                else {}
                            ),
                        },
                    )
                    refused_count += 1
                    batch_result.add_result(refuse_result)
                    fail_msg = f"[SKIP] 未派发: {display_text[:DISPLAY_QUESTION_TRUNCATE]}...  "
                    self.progress_reporter.update_progress(i, len(question_texts), fail_msg)
                    continue

            try:
                context_factory = getattr(self.work_item_lifecycle, "dispatch_context", None)
                context = (
                    context_factory(lifecycle_handle)
                    if callable(context_factory) and lifecycle_handle is not None
                    else nullcontext()
                )
                with context as item_dispatch:
                    active_dispatch = merge_dispatch_contexts(
                        dispatch_context,
                        item_dispatch if isinstance(item_dispatch, DispatchContext) else None,
                    )
                    if active_dispatch is not None:
                        result = self.process_question(
                            question_text, dispatch_context=active_dispatch
                        )
                    else:
                        result = self.process_question(question_text)
                if self.work_item_lifecycle is not None and lifecycle_handle is not None:
                    self.work_item_lifecycle.after_question(lifecycle_handle, result)
                batch_result.add_result(result)
                logger.info("[%d/%d] 处理成功", i, len(question_texts))

                # 更新进度（成功）
                done_msg = f"[OK] 完成: {display_text[:DISPLAY_QUESTION_TRUNCATE]}...  "
                self.progress_reporter.update_progress(i, len(question_texts), done_msg)

            except (ValidationError, ProcessingError) as e:
                diagnostic = _failure_diagnostic(
                    e, "question.dispatch", question_text, lifecycle_handle
                )
                finalization = {}
                if self.work_item_lifecycle is not None and lifecycle_handle is not None:
                    try:
                        self.work_item_lifecycle.after_question_failed(lifecycle_handle, e)
                    except Exception as secondary:
                        log_caught_failure(
                            logger,
                            secondary,
                            logging.WARNING,
                            "工作项失败收尾异常: %s",
                            type(secondary).__name__,
                        )
                        finalization = {
                            "work_state_finalization_failed": True,
                            "finalization_diagnostic": _failure_diagnostic(
                                secondary,
                                "question.failure_finalize",
                                question_text,
                                lifecycle_handle,
                            ),
                        }

                # 更新进度（失败）
                fail_msg = f"[FAIL] 失败: {display_text[:DISPLAY_QUESTION_TRUNCATE]}...  "
                self.progress_reporter.update_progress(i, len(question_texts), fail_msg)

                # 添加错误结果，继续处理下一个问题
                try:
                    error_question = (
                        question_text
                        if isinstance(question_text, Question)
                        else Question(text=question_text)
                    )
                    error_answer = Answer(
                        text="处理失败（" + diagnostic["root_type"] + "）",
                        score=None,
                        status="error",
                        source="error",
                        metadata=_uncertain_transport_metadata(e),
                    )
                    error_result = QAResult(
                        question=error_question,
                        answer=error_answer,
                        metadata={
                            "error": type(e).__name__,
                            "failure_diagnostic": diagnostic,
                            **finalization,
                        },
                    )
                    batch_result.add_result(error_result)
                except (ConnectionError, TimeoutError) as source_error:
                    # 如果连错误结果都无法创建，跳过此问题
                    log_caught_failure(
                        logger,
                        source_error,
                        logging.ERROR,
                        "[%d/%d] 无法创建错误结果，跳过",
                        i,
                        len(question_texts),
                    )

        # P2-2 (r1): claim refusals are not dispatched work — report them
        # separately instead of inflating the "成功 N/N" summary.
        success = batch_result.processed_count - refused_count
        summary = f"批量处理完成，成功: {success}/{len(question_texts)}"
        if refused_count:
            summary += f"（work拒绝未派发 {refused_count}）"
        self.progress_reporter.finish_batch(summary)
        return batch_result

    def hydrate_questions(self, questions: List[Question]) -> QABatchResult:
        """Original complete hydration; missing answers never trigger a send."""
        return self.hydrate_saved_questions(questions, self.work_item_lifecycle)

    @staticmethod
    def hydrate_saved_questions(
        questions: List[Question], lifecycle: Any, *, allow_partial=False
    ) -> QABatchResult:
        """Read saved answers without a search/provider instance.

        Partial preservation retains the original denominator and original
        answer timestamps; absent answers are never replaced or requested.
        """
        ids = [q.question_id for q in questions if isinstance(q, Question)]
        if (
            not questions
            or len(ids) != len(questions)
            or any(not qid for qid in ids)
            or len(set(ids)) != len(ids)
            or lifecycle is None
        ):
            raise ValueError("hydrate_only_identified_original_questions_required")
        batch = QABatchResult(total_questions=len(questions))
        for question in questions:
            result = QAEngine._read_saved_question(question, lifecycle)
            if result is None and allow_partial:
                continue
            if result is None:
                raise ValueError("hydrate_only_checkpoint_missing:" + str(question.question_id))
            batch.add_result(result)
        return batch

    @staticmethod
    def _read_saved_question(question: Question, lifecycle: Any) -> Optional[QAResult]:
        try:
            reference = getattr(lifecycle, "reference_question", None)
            original = reference(question) if callable(reference) else None
            if original is not None:
                return cast(QAResult, original)
            hydrate = getattr(lifecycle, "hydrate_question", None)
            checkpoint = hydrate(question) if callable(hydrate) else None
            return (
                None
                if checkpoint is None
                else QAEngine._hydrate_pack_checkpoint(question, checkpoint)
            )
        except CheckpointUnavailable as error:
            return QAResult(
                question=question,
                answer=Answer(
                    text="原检查点无法读取，保留原作业，本题未重发。",
                    score=None,
                    status="error",
                    source="answer_checkpoint",
                ),
                metadata={"failure_diagnostic": error.diagnostic},
            )

    @staticmethod
    def _hydrate_pack_checkpoint(question: Question, checkpoint: Dict[str, Any]) -> QAResult:
        # Same original checkpoint projection as the single path; no new timestamp.
        payload = checkpoint.get("payload") or {}
        stored = payload.get("answer") or {}
        provenance = payload.get("provenance") or {}
        original_time = _checkpoint_created_at(provenance)
        metadata = _provenance_metadata(provenance)
        external_execution = checkpoint.get("external_execution_metadata")
        if isinstance(external_execution, dict):
            metadata["execution"] = external_execution
            metadata["attempts"] = [external_execution["work_transport"]["final_receipt"]]
        return QAResult(
            question=question,
            answer=Answer(
                text=str(stored.get("description") or ""),
                score=stored.get("score"),
                status=str(stored.get("status") or "scored"),
                source="answer_checkpoint",
                metadata=metadata,
                **({"created_at": original_time} if original_time else {}),
            ),
            metadata={
                "answer_checkpoint": {
                    "hydrated": True,
                    "provenance": payload.get("provenance"),
                    "attempt_id": checkpoint.get("attempt_id"),
                    "work_item_id": checkpoint.get("work_item_id"),
                    "checkpointed_at": checkpoint.get("checkpointed_at"),
                }
            },
        )

    def _process_standalone_question_packs(
        self,
        questions: List[Any],
        *,
        question_pack_size: int,
        thinking_enabled: Optional[bool],
        max_output_tokens: int,
        pack_result_type: type[Any],
        dispatch_context: Optional[DispatchContext] = None,
    ) -> QABatchResult:
        search_pack = getattr(self.search_provider, "search_question_pack", None)
        if not callable(search_pack):
            raise ValueError("question packs require a provider supporting search_question_pack")
        normalized: List[Question] = []
        used_ids: set[str] = set()
        for index, raw in enumerate(questions):
            if isinstance(raw, Question):
                qid = raw.question_id
                if not qid:
                    candidate = f"Q{index + 1}"
                    while candidate in used_ids:
                        candidate = f"Q{index + 1}_{len(used_ids) + 1}"
                    qid = candidate
                q = Question(
                    text=raw.text,
                    created_at=raw.created_at,
                    question_id=qid,
                    metadata=dict(raw.metadata),
                )
            else:
                qid = f"Q{index + 1}"
                while qid in used_ids:
                    qid = f"Q{index + 1}_{len(used_ids) + 1}"
                q = Question(text=str(raw), question_id=qid)
            if q.question_id in used_ids:
                raise ValueError("question pack IDs must be unique across the batch")
            used_ids.add(cast(str, q.question_id))
            normalized.append(q)

        supports_standalone = False
        try:
            sig = inspect.signature(search_pack)
            supports_standalone = "standalone" in sig.parameters or any(
                p.kind == inspect.Parameter.VAR_KEYWORD for p in sig.parameters.values()
            )
        except (TypeError, ValueError):
            supports_standalone = False

        batch = QABatchResult(total_questions=len(normalized))
        self.progress_reporter.start_batch(len(normalized))
        processed = 0
        for start in range(0, len(normalized), question_pack_size):
            chunk = normalized[start : start + question_pack_size]
            pack_kwargs: Dict[str, Any] = {
                "max_output_tokens": max_output_tokens,
            }
            if thinking_enabled is not None:
                pack_kwargs["thinking_enabled"] = thinking_enabled
            if supports_standalone:
                pack_kwargs["standalone"] = True
            if dispatch_context is not None and _accepts_kwarg(search_pack, "dispatch_context"):
                pack_kwargs["dispatch_context"] = dispatch_context
            try:
                response = search_pack(chunk, **pack_kwargs)
                if not isinstance(response, pack_result_type):
                    raise ValueError("invalid question-pack provider result contract")
            except Exception as error:
                log_caught_failure(
                    logger,
                    error,
                    logging.ERROR,
                    "独立题包处理失败: %s",
                    type(error).__name__,
                )
                for q in chunk:
                    processed += 1
                    res = QAResult(
                        question=q,
                        answer=Answer(
                            text=f"题包处理失败: {type(error).__name__}",
                            score=None,
                            status="error",
                            source="error",
                        ),
                        metadata={"question_pack_error": type(error).__name__},
                    )
                    batch.add_result(res)
                    self.progress_reporter.update_progress(processed, len(normalized), q.text)
                continue
            by_id = {r.metadata.get("question_id"): r for r in response.results}
            for q in chunk:
                processed += 1
                search_result = by_id.get(q.question_id)
                if search_result is None:
                    reason = (
                        "missing_question"
                        if q.question_id in response.missing_question_ids
                        else "invalid_question"
                    )
                    res = QAResult(
                        question=q,
                        answer=Answer(
                            text=f"题包本题未形成可保存答案: {reason}",
                            score=None,
                            status="error",
                            source="error",
                        ),
                        metadata={"question_pack_error": reason},
                    )
                else:
                    answer = self.answer_generator.generate_answer(q, [search_result])
                    res = QAResult(question=q, answer=answer)
                batch.add_result(res)
                self.progress_reporter.update_progress(processed, len(normalized), q.text)
        success = sum(x.answer.status != "error" for x in batch.results)
        self.progress_reporter.finish_batch(f"批量处理完成，成功: {success}/{len(normalized)}")
        return batch

    def _process_question_packs(
        self,
        questions: List[Any],
        *,
        question_pack_size: int,
        thinking_enabled: Optional[bool],
        max_output_tokens: int,
        dispatch_context: Optional[DispatchContext] = None,
    ) -> QABatchResult:
        lifecycle = self.work_item_lifecycle
        if lifecycle is None:
            return self._process_standalone_question_packs(
                questions,
                question_pack_size=question_pack_size,
                thinking_enabled=thinking_enabled,
                max_output_tokens=max_output_tokens,
                pack_result_type=QuestionPackSearchResult,
                dispatch_context=dispatch_context,
            )
        search_pack = getattr(self.search_provider, "search_question_pack", None)
        ready = getattr(lifecycle, "assert_question_pack_ready", None)
        group_key = getattr(lifecycle, "question_pack_group_key", None)
        context_factory = getattr(lifecycle, "dispatch_question_pack_context", None)
        if (
            getattr(self.search_provider, "require_search", False) is not True
            or not callable(search_pack)
            or not callable(ready)
            or not callable(group_key)
            or not callable(context_factory)
        ):
            raise ValueError("question packs require a native owner-bound transport lifecycle")
        if any(not isinstance(q, Question) or not q.question_id for q in questions):
            raise ValueError("question packs require explicit stable Question IDs")
        ids = [q.question_id for q in questions]
        if len(ids) != len(set(ids)):
            raise ValueError("question pack IDs must be unique across the batch")
        ready(questions)  # No claim, reservation or HTTP before complete admission.
        keys = [group_key(q) for q in questions]
        batch = QABatchResult(total_questions=len(questions))
        output: Dict[int, QAResult] = {}
        pending: list[tuple[int, Question, dict]] = []
        self.progress_reporter.start_batch(len(questions))
        stopped_reason: Optional[str] = None

        def not_dispatched(index: int, question: Question) -> None:
            # Do not claim, create an attempt, invent a checkpoint or change
            # original work state after an unresolved member. Recovery is an
            # explicit original-owner action, never an automatic next POST.
            output[index] = QAResult(
                question=question,
                answer=Answer(
                    text="前一题包尚需恢复，本题未派发；原工作状态保持不变。",
                    score=None,
                    status="error",
                    source="work_store",
                    metadata={"failure_type": "not_dispatched"},
                ),
                metadata={
                    "question_pack_not_dispatched": True,
                    "question_pack_stop_reason": stopped_reason,
                    "automatic_retry_allowed": False,
                },
            )

        def failed(
            index: int,
            question: Question,
            handle: dict,
            error: BaseException,
            execution: Optional[dict] = None,
            reason: Optional[str] = None,
            transport_metadata: Optional[dict] = None,
        ) -> bool:
            nonlocal stopped_reason
            stopped_reason = stopped_reason or reason or type(error).__name__
            failure_detail = _failure_diagnostic(error, "question_pack.dispatch", question, handle)
            metadata = _uncertain_transport_metadata(error)
            if not metadata and isinstance(execution, dict):
                metadata = {"execution": execution, **(transport_metadata or {})}
            diagnostic = _safe_quick_scan_diagnostic(error)
            if diagnostic:
                metadata["quick_scan_diagnostic"] = diagnostic
                logger.warning("Question-pack admission failed (%s)", diagnostic)
            output[index] = QAResult(
                question=question,
                answer=Answer(
                    text="题包本题未形成可保存答案: " + (reason or type(error).__name__),
                    score=None,
                    status="error",
                    source="error",
                    metadata=metadata,
                ),
                metadata={
                    "question_pack_error": reason or type(error).__name__,
                    "failure_diagnostic": failure_detail,
                    **({"quick_scan_diagnostic": diagnostic} if diagnostic else {}),
                },
            )
            try:
                # Only the explicit parse-member reason reaches the original
                # deterministic-failure branch. Generic DB/transport errors
                # retain native received/uncertain state for reconciliation.
                lifecycle.after_question_failed(handle, reason or error)
                return True
            except Exception as finalize_error:
                output[index].metadata["work_state_finalization_failed"] = True
                output[index].metadata["finalization_diagnostic"] = _failure_diagnostic(
                    finalize_error, "question_pack.failure_finalize", question, handle
                )
                log_caught_failure(
                    logger,
                    finalize_error,
                    logging.WARNING,
                    "Question-pack failure state needs native recovery (%s)",
                    type(finalize_error).__name__,
                )
                return False

        def flush() -> None:
            nonlocal stopped_reason
            if not pending:
                return
            members = list(pending)
            pending.clear()
            pack_questions = [q for _, q, _ in members]
            handles = [h for _, _, h in members]
            failure_transport_metadata: dict = {}
            member_failures: dict[str, str] = {}
            finalized = True
            safe_member_failure = True
            try:
                with context_factory(handles) as pack_dispatch:
                    active_dispatch = merge_dispatch_contexts(
                        dispatch_context,
                        pack_dispatch if isinstance(pack_dispatch, DispatchContext) else None,
                    )
                    pack_call_kwargs: Dict[str, Any] = {
                        "max_output_tokens": max_output_tokens,
                    }
                    if thinking_enabled is not None:
                        pack_call_kwargs["thinking_enabled"] = thinking_enabled
                    if active_dispatch is not None and _accepts_kwarg(
                        search_pack, "dispatch_context"
                    ):
                        pack_call_kwargs["dispatch_context"] = active_dispatch
                    response = search_pack(pack_questions, **pack_call_kwargs)
                    if isinstance(response, QuestionPackSearchResult) and isinstance(
                        response.execution_metadata, dict
                    ):
                        execution = response.execution_metadata
                        if "question_pack_transport" in execution:
                            # A rejected member is not an answer, but the actual
                            # physical request still happened. Re-read its owner
                            # while the original pack binding is active; an
                            # arbitrary nested model field cannot certify it.
                            projector = getattr(lifecycle, "project_question_pack_failure", None)
                            if not callable(projector):
                                raise ValueError("question-pack transport projector is unsupported")
                            if active_dispatch is not None and _accepts_kwarg(
                                projector, "dispatch_context"
                            ):
                                failure_transport_metadata = projector(
                                    execution, dispatch_context=active_dispatch
                                )
                            else:
                                failure_transport_metadata = projector(execution)
                            if not isinstance(failure_transport_metadata, dict):
                                raise ValueError("question-pack transport projection is invalid")
                        elif execution.get("search_status") in {
                            "unverified",
                            "unavailable",
                            "not_attempted",
                        }:
                            # A missing positive proof cannot become executed.
                            # Keep negative transport outcomes visible without
                            # promoting their model fields or source URLs.
                            failure_transport_metadata = {
                                "search_status": execution["search_status"]
                            }
                if not isinstance(response, QuestionPackSearchResult):
                    raise ValueError("invalid question-pack provider result contract")
                expected = {q.question_id for q in pack_questions}
                valid_ids = [r.metadata.get("question_id") for r in response.results]
                missing = list(response.missing_question_ids)
                invalid = list(response.invalid_question_ids)
                all_ids = valid_ids + missing + invalid
                if len(all_ids) != len(set(all_ids)) or set(all_ids) != expected:
                    raise ValueError("question-pack result membership is inconsistent")
                by_id = dict(zip(valid_ids, response.results))
                pack_meta = response.execution_metadata.get("question_pack", {})
                stage = pack_meta.get("status") if isinstance(pack_meta, dict) else None
                if stage is not None and not isinstance(stage, str):
                    raise ValueError("invalid question-pack provider status contract")
            except Exception as error:
                log_caught_failure(
                    logger,
                    error,
                    logging.ERROR,
                    "受管题包调用失败: %s",
                    type(error).__name__,
                )
                for index, question, handle in members:
                    failed(index, question, handle, error)
                return
            if stage is not None and stage not in {"complete", "partial", "rejected"}:
                # Missing IDs in an unparsed/unverified/transport failure are
                # membership diagnostics, not proof of a deterministic miss.
                reason = (
                    stage
                    if stage in {"search_unverified", "transport_failed", "unavailable"}
                    else "question_pack_response_unverified"
                )
                for index, question, handle in members:
                    failed(
                        index,
                        question,
                        handle,
                        ValueError(reason),
                        response.execution_metadata,
                        reason,
                        transport_metadata=failure_transport_metadata,
                    )
                return
            for index, question, handle in members:
                search_result = by_id.get(question.question_id)
                if search_result is None:
                    reason = (
                        "missing_question"
                        if question.question_id in missing
                        else "invalid_question"
                    )
                    finalized = (
                        failed(
                            index,
                            question,
                            handle,
                            ValueError(reason),
                            response.execution_metadata,
                            reason,
                            transport_metadata=failure_transport_metadata,
                        )
                        and finalized
                    )
                    member_failures[cast(str, question.question_id)] = reason
                    continue
                try:
                    answer = self.answer_generator.generate_answer(question, [search_result])
                    if answer.status == "error":
                        finalized = (
                            failed(
                                index,
                                question,
                                handle,
                                ValueError("answer_generator_rejected_member"),
                                response.execution_metadata,
                                "answer_generator_rejected_member",
                                transport_metadata=failure_transport_metadata,
                            )
                            and finalized
                        )
                        member_failures[cast(str, question.question_id)] = (
                            "answer_generator_rejected_member"
                        )
                        continue
                    result = QAResult(question=question, answer=answer)
                    lifecycle.after_question(handle, result)
                    output[index] = result
                    if answer.metadata.get("search_status") == "unverified":
                        stopped_reason = stopped_reason or "search_unverified"
                except Exception as error:
                    log_caught_failure(
                        logger,
                        error,
                        logging.ERROR,
                        "题包成员结果落盘失败: %s",
                        type(error).__name__,
                    )
                    safe_member_failure = False
                    failed(
                        index,
                        question,
                        handle,
                        error,
                        response.execution_metadata,
                        transport_metadata=failure_transport_metadata,
                    )

            # Opt-in native proof only: a received parse failure is not a
            # request to retry it. Keep its error/partial result; only later,
            # separately admitted pending questions may continue.
            prove_terminal = getattr(lifecycle, "assert_question_pack_terminal", None)
            if (
                member_failures
                and finalized
                and safe_member_failure
                and stage in {"complete", "partial"}
                and callable(prove_terminal)
            ):
                try:
                    if prove_terminal(handles, member_failures) is not True:
                        raise ValueError("question_pack_terminal_proof_not_positive")
                except Exception as proof_error:
                    log_caught_failure(
                        logger,
                        proof_error,
                        logging.WARNING,
                        "题包终态证明校验失败: %s",
                        type(proof_error).__name__,
                    )
                    # A failed durable proof cannot authorize a later paid pack.
                    # Keep all future questions undispatched until the owner can
                    # reconcile this original physical response.
                    stopped_reason = stopped_reason or (
                        "question_pack_terminal_proof_failed:" + type(proof_error).__name__
                    )
                    for index, question, _ in members:
                        if question.question_id in member_failures:
                            output[index].metadata["question_pack_continuation_blocked"] = type(
                                proof_error
                            ).__name__
                else:
                    stopped_reason = None
                    for index, question, _ in members:
                        if question.question_id in member_failures:
                            output[index].metadata[
                                "question_pack_continued_after_terminal_failure"
                            ] = True

        previous_key = None
        for index, (question, key) in enumerate(zip(questions, keys)):
            self.progress_reporter.update_progress(
                index + 1, len(questions), "正在处理题包: " + question.question_id
            )
            if stopped_reason is not None:
                not_dispatched(index, question)
                continue
            if pending and (key != previous_key or key[2] == "security"):
                flush()
                if stopped_reason is not None:
                    not_dispatched(index, question)
                    continue
            previous_key = key
            try:
                saved = self._read_saved_question(question, lifecycle)
                if saved is not None:
                    flush()
                    output[index] = saved
                    continue
                handle = lifecycle.before_question(question)
                if not isinstance(handle, dict) or not handle.get("claimed"):
                    flush()
                    reason = (handle or {}).get("reason") or "lifecycle_refused"
                    # Refusal is never retry permission. Only an optional
                    # original native read assertion may skip pre-existing,
                    # fully closed FAILED work; a prior fatal flush still stops.
                    skipped_terminal = False
                    skip_terminal = getattr(lifecycle, "assert_question_skip_terminal", None)
                    if stopped_reason is None and callable(skip_terminal):
                        try:
                            skipped_terminal = skip_terminal(question, handle) is True
                        except Exception as skip_error:
                            log_caught_failure(
                                logger,
                                skip_error,
                                logging.WARNING,
                                "历史FAILED工作跳过校验失败: %s",
                                type(skip_error).__name__,
                            )
                            skipped_terminal = False
                    if not skipped_terminal:
                        stopped_reason = stopped_reason or "work_claim_refused"
                    output[index] = QAResult(
                        question=question,
                        answer=Answer(
                            text=(
                                "原FAILED工作已确认收口；保留失败记录，本次跳过且未重发。"
                                if skipped_terminal
                                else "work claim 拒绝（" + reason + "），本题未派发"
                            ),
                            score=None,
                            status="error",
                            source="work_store",
                        ),
                        metadata={
                            "work_claim_refused": True,
                            "work_claim_reason": reason,
                            "failure_diagnostic": _claim_refusal(
                                question, handle, original_terminal=skipped_terminal
                            ),
                            "original_terminal_work_skipped": skipped_terminal,
                            **(
                                {"work_item_id": handle["work_item_id"]}
                                if handle and handle.get("work_item_id")
                                else {}
                            ),
                        },
                    )
                    continue
                pending.append((index, question, handle))
                if len(pending) == question_pack_size or key[2] == "security":
                    flush()
            except Exception as error:
                log_caught_failure(
                    logger,
                    error,
                    logging.ERROR,
                    "题包准入失败: %s",
                    type(error).__name__,
                )
                flush()
                stopped_reason = stopped_reason or type(error).__name__
                output[index] = QAResult(
                    question=question,
                    answer=Answer(
                        text="题包准入失败: " + type(error).__name__,
                        score=None,
                        status="error",
                        source="error",
                        metadata=_uncertain_transport_metadata(error),
                    ),
                    metadata={
                        "question_pack_error": type(error).__name__,
                        "failure_diagnostic": _failure_diagnostic(
                            error, "question_pack.claim", question
                        ),
                    },
                )
        flush()
        for index in range(len(questions)):
            batch.add_result(output[index])
        success = sum(x.answer.status != "error" for x in batch.results)
        self.progress_reporter.finish_batch(f"批量处理完成，成功: {success}/{len(questions)}")
        return batch

    @staticmethod
    def output_results(
        batch_result: QABatchResult,
        output_file: Optional[str] = None,
        quick_scan_context: Optional[Dict[str, Any]] = None,
        owner_refresh_session: Optional[Any] = None,
        refresh_result_builder: Optional[
            Callable[[QABatchResult, Any, Mapping[str, Any]], Dict[str, Any]]
        ] = None,
    ) -> None:
        """输出结果。

        Args:
            batch_result: 批次结果对象
            output_file: 输出文件路径（可选，默认输出到控制台）
        """
        if owner_refresh_session is not None:
            if quick_scan_context is None:
                raise ValueError("owner refresh output requires its quick-scan run context")
            if refresh_result_builder is not None:
                result_dict = refresh_result_builder(
                    batch_result, owner_refresh_session, quick_scan_context
                )
            elif isinstance(owner_refresh_session, OwnerRefreshResultPort):
                result_dict = owner_refresh_session.build_refresh_result(
                    batch_result, quick_scan_context
                )
            else:
                raise ValueError("owner_refresh_port_required")
        else:
            result_dict = (
                batch_result.to_quick_scan_dict(**quick_scan_context)
                if quick_scan_context is not None
                else batch_result.to_dict()
            )
        json_output = json.dumps(result_dict, ensure_ascii=False, indent=4)

        if output_file:
            output_path = Path(output_file)
            output_path.parent.mkdir(parents=True, exist_ok=True)
            atomic_write_text(output_path, json_output)
            logger.info("[OK] 结果已保存到: %s", output_file)
        else:
            print(json_output)
            logger.info("[OK] 结果已输出到控制台")

    def get_statistics(self, batch_result: QABatchResult) -> Dict[str, Any]:
        """获取统计信息。

        Args:
            batch_result: 批次结果对象

        Returns:
            包含统计信息的字典
        """
        error_count = sum(
            1
            for r in batch_result.results
            if r.metadata.get("error")
            or r.answer.status == "error"
            or (
                isinstance(r.answer.metadata.get("format_repair"), dict)
                and r.answer.metadata["format_repair"].get("status")
                in {"failed", "unverified", "not_enabled"}
            )
        )

        return {
            "total_questions": batch_result.total_questions,
            "processed_count": batch_result.processed_count,
            "success_count": batch_result.processed_count - error_count,
            "error_count": error_count,
            "is_complete": batch_result.is_complete(),
            "created_at": batch_result.created_at.isoformat(),
        }
