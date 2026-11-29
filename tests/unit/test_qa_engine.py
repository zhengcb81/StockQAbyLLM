"""测试 QAEngine。

该模块测试 QAEngine 类的功能。
"""

from unittest.mock import MagicMock, Mock

import pytest

from src.core.exceptions import ProcessingError, ValidationError
from src.core.models import Answer, Question, SearchResult
from src.core.qa_engine import QAEngine
from src.interfaces.search_provider import SearchProvider
from src.services.answer_generator import AnswerGenerator
from tests.helpers.mocks import (
    FailingSearchProvider,
    MockSearchProvider,
    PartialFailingSearchProvider,
)


class TestQAEngine:
    """测试 QAEngine 类。"""

    def test_init(self):
        """测试初始化。"""
        search_provider = MockSearchProvider()
        answer_generator = AnswerGenerator()
        engine = QAEngine(search_provider, answer_generator)

        assert engine.search_provider == search_provider
        assert engine.answer_generator == answer_generator

    def test_init_with_default_answer_generator(self):
        """测试使用默认答案生成器初始化。"""
        search_provider = MockSearchProvider()
        engine = QAEngine(search_provider)

        assert engine.answer_generator is not None
        assert isinstance(engine.answer_generator, AnswerGenerator)

    def test_process_single_question(self):
        """测试处理单个问题。"""
        search_provider = MockSearchProvider()
        answer_generator = AnswerGenerator()
        engine = QAEngine(search_provider, answer_generator)

        result = engine.process_question("测试问题")

        assert result.question.text == "测试问题"
        assert result.answer.text is not None
        assert result.answer.source == "mock"

    def test_process_identified_question_uses_provider_question_id_path(self):
        provider = Mock()
        provider.get_provider_name.return_value = "fixture"
        provider.search_question.return_value = [
            SearchResult(
                title="fixture",
                snippet="evidence",
                source="llm_api",
                score=8,
                status="scored",
                metadata={"question_id": "IQS_05", "parsed_score": 8},
            )
        ]
        provider.search.side_effect = AssertionError("identified question used legacy path")
        question = Question("竞争优势如何？", question_id="IQS_05")
        engine = QAEngine(provider)

        result = engine.process_question(question)

        provider.search_question.assert_called_once_with(question)
        assert result.question.question_id == "IQS_05"
        assert result.answer.score == 8

    def test_process_question_sanitizes_provider_exception_details(self):
        provider = Mock()
        provider.get_provider_name.return_value = "fixture"
        provider.search_question.side_effect = ValueError("private credential response body")
        engine = QAEngine(provider)

        with pytest.raises(ProcessingError) as error:
            engine.process_question("Issuer quality")

        assert "private credential response body" not in str(error.value)
        assert "ValueError" in str(error.value)

    def test_process_empty_question_raises_error(self):
        """测试处理空问题抛出异常。"""
        search_provider = MockSearchProvider()
        answer_generator = AnswerGenerator()
        engine = QAEngine(search_provider, answer_generator)

        with pytest.raises(ValidationError):
            engine.process_question("")

    def test_process_whitespace_only_question_raises_error(self):
        """测试处理纯空格问题抛出异常。"""
        search_provider = MockSearchProvider()
        answer_generator = AnswerGenerator()
        engine = QAEngine(search_provider, answer_generator)

        with pytest.raises(ValidationError):
            engine.process_question("   ")

    def test_process_questions_batch(self):
        """测试批量处理问题。"""
        search_provider = MockSearchProvider()
        answer_generator = AnswerGenerator()
        engine = QAEngine(search_provider, answer_generator)

        questions = ["问题1", "问题2", "问题3"]
        batch_result = engine.process_questions(questions)

        assert batch_result.total_questions == 3
        assert batch_result.processed_count == 3
        assert batch_result.is_complete()
        assert len(batch_result.results) == 3

    def test_process_empty_questions_list_raises_error(self):
        """测试处理空问题列表抛出异常。"""
        search_provider = MockSearchProvider()
        answer_generator = AnswerGenerator()
        engine = QAEngine(search_provider, answer_generator)

        with pytest.raises(ValidationError):
            engine.process_questions([])

    def test_process_questions_with_search_failure(self):
        """测试搜索失败时的处理。"""
        search_provider = FailingSearchProvider()
        answer_generator = AnswerGenerator()
        engine = QAEngine(search_provider, answer_generator)

        questions = ["问题1", "问题2"]
        batch_result = engine.process_questions(questions)

        # 应该继续处理，即使某些问题失败
        assert batch_result.processed_count == 2
        # 至少有一个应该有错误标记
        error_count = sum(1 for r in batch_result.results if r.metadata.get("error"))
        assert error_count > 0

    def test_get_statistics(self):
        """测试获取统计信息。"""
        search_provider = MockSearchProvider()
        answer_generator = AnswerGenerator()
        engine = QAEngine(search_provider, answer_generator)

        questions = ["问题1", "问题2", "问题3"]
        batch_result = engine.process_questions(questions)

        stats = engine.get_statistics(batch_result)

        assert stats["total_questions"] == 3
        assert stats["processed_count"] == 3
        assert stats["success_count"] == 3
        assert stats["error_count"] == 0
        assert stats["is_complete"] is True
        assert "created_at" in stats

    def test_get_statistics_with_errors(self):
        """测试包含错误的统计信息。"""
        search_provider = PartialFailingSearchProvider(failing_queries=["问题2"])
        answer_generator = AnswerGenerator()
        engine = QAEngine(search_provider, answer_generator)

        questions = ["问题1", "问题2", "问题3"]
        batch_result = engine.process_questions(questions)

        stats = engine.get_statistics(batch_result)

        assert stats["total_questions"] == 3
        assert stats["processed_count"] == 3
        assert stats["error_count"] == 1
        assert stats["success_count"] == 2


@pytest.mark.parametrize("status", [400, 429, 503])
def test_error_result_keeps_typed_uncertain_receipt_without_checkpoint_or_retry(status):
    from src.utils.quick_scan_work_transport import QuickScanWorkUncertainError

    receipt = {
        "provider": "openai",
        "requested_model": "fixture-model",
        "http_status_code": status,
        "request_id": "fixture-request",
        "failure_type": "http_error",
        "search_status": "unavailable",
    }
    error = QuickScanWorkUncertainError("fixture-attempt", receipt)
    error.attempt_receipt["raw_body"] = "must-not-export-private-body"
    provider = Mock()
    provider.search_question.side_effect = error
    lifecycle = Mock()
    lifecycle.before_question.return_value = {"claimed": True, "work_item_id": "fixture-work"}
    lifecycle.reference_question.return_value = None
    lifecycle.hydrate_question.return_value = None
    from contextlib import nullcontext

    lifecycle.dispatch_context.return_value = nullcontext()
    generator = Mock()
    engine = QAEngine(provider, generator, work_item_lifecycle=lifecycle)
    result = engine.process_questions([Question("fixture quality", question_id="IQS_05")])
    answer = result.results[0].answer
    assert answer.status == "error" and answer.score is None
    generator.generate_answer.assert_not_called()
    lifecycle.after_question.assert_not_called()
    lifecycle.after_question_failed.assert_called_once()
    provider.search_question.assert_called_once()
    public = result.to_quick_scan_dict(
        entity_id="issuer:fixture",
        company_name="Fixture",
        provider_name="openai",
        requested_model="fixture-model",
    )
    execution = public["execution_receipts"]["IQS_05"]
    assert execution["http_status_code"] == status
    assert execution["attempts"] == [{**receipt, "attempt_id": "fixture-attempt"}]
    assert execution["dispatch_outcome"]["state"] == "uncertain"
    assert (
        execution["dispatch_outcome"]["resume_condition"] == "reconcile_same_attempt_before_retry"
    )
    assert "raw_body" not in str(public) and "must-not-export" not in str(public)


@pytest.mark.parametrize("kind", ["lookalike", "cycle"])
def test_uncertain_projection_rejects_untyped_or_circular_exception_chains(kind):
    from src.core.qa_engine import _uncertain_transport_metadata

    class LookalikeError(ValueError):
        attempt_id = "fixture-attempt"
        attempt_receipt = {"http_status_code": 503}

    error: BaseException = ValueError("fixture")
    if kind == "lookalike":
        error = LookalikeError("fixture")
    else:
        error.__cause__ = error
    assert _uncertain_transport_metadata(error) == {}


def test_uncertain_projection_recovers_typed_outcome_through_deep_native_cause_chain():
    from src.core.qa_engine import _uncertain_transport_metadata
    from src.utils.quick_scan_work_transport import QuickScanWorkUncertainError

    error: BaseException = QuickScanWorkUncertainError("fixture-attempt", {})
    for _ in range(16):
        wrapper = ValueError("synthetic wrapper")
        wrapper.__cause__ = error
        error = wrapper
    execution = _uncertain_transport_metadata(error)["execution"]
    assert execution["attempt_id"] == "fixture-attempt"
    assert (
        execution["dispatch_outcome"]["resume_condition"] == "reconcile_same_attempt_before_retry"
    )


def test_hydrate_only_reuses_original_reference_checkpoint_and_timestamp_without_claim_or_send():
    from datetime import datetime, timezone
    from types import SimpleNamespace

    from src.core.models import QAResult

    questions = [Question("Frozen one", question_id="Q1"), Question("Frozen two", question_id="Q2")]
    old_time = datetime(2025, 1, 2, 3, 4, 5, tzinfo=timezone.utc)
    reference = QAResult(
        question=questions[0],
        answer=Answer(
            "Original reference", score=8, status="scored", source="original", created_at=old_time
        ),
    )
    checkpoint = {
        "payload": {
            "answer": {"description": "Original checkpoint", "score": 7, "status": "scored"},
            "provenance": {
                "response_completed_at": "2025-01-02T03:04:05Z",
                "actual_model": "original-model",
            },
        },
        "attempt_id": "ORIGINAL_ATTEMPT",
        "work_item_id": "ORIGINAL_WORK",
    }
    lifecycle = SimpleNamespace(
        reference_question=Mock(side_effect=lambda q: reference if q.question_id == "Q1" else None),
        hydrate_question=Mock(return_value=checkpoint),
        before_question=Mock(side_effect=AssertionError("Must not claim")),
    )
    provider = Mock()
    engine = QAEngine(provider, work_item_lifecycle=lifecycle)
    result = engine.hydrate_questions(questions)
    assert result.processed_count == 2 and result.results[0] is reference
    assert result.results[1].answer.created_at == old_time
    assert result.results[1].answer.metadata["actual_model"] == "original-model"
    assert result.results[1].metadata["answer_checkpoint"]["attempt_id"] == "ORIGINAL_ATTEMPT"
    lifecycle.before_question.assert_not_called()
    provider.search.assert_not_called()
    provider.search_question.assert_not_called()


@pytest.mark.parametrize("fault", ["missing", "restore_error", "duplicate", "no_id"])
def test_hydrate_only_never_falls_through_to_a_new_question_when_restore_is_incomplete(fault):
    from types import SimpleNamespace

    questions = [Question("Frozen one", question_id="Q1")]
    if fault == "duplicate":
        questions *= 2
    elif fault == "no_id":
        questions = [Question("Unidentified")]
    hydrate = Mock(return_value=None)
    if fault == "restore_error":
        hydrate.side_effect = ValueError("Original checkpoint restore rejected")
    lifecycle = SimpleNamespace(
        reference_question=Mock(return_value=None),
        hydrate_question=hydrate,
        before_question=Mock(side_effect=AssertionError("Must not claim")),
    )
    provider = Mock()
    engine = QAEngine(provider, work_item_lifecycle=lifecycle)
    with pytest.raises(ValueError):
        engine.hydrate_questions(questions)
    lifecycle.before_question.assert_not_called()
    provider.search.assert_not_called()
    provider.search_question.assert_not_called()


def test_published_result_survives_failed_native_flush(tmp_path, monkeypatch):
    import os

    from src.core.models import QABatchResult
    from src.core.qa_engine import QAEngine

    destination = tmp_path / "published-answer.json"
    original = b'{"state":"previously-published"}\n'
    destination.write_bytes(original)

    def fail_flush(_file_descriptor):
        raise OSError("synthetic disk flush failure")

    with monkeypatch.context() as scoped:
        scoped.setattr(os, "fsync", fail_flush)
        with pytest.raises(OSError, match="synthetic disk flush failure"):
            QAEngine.output_results(QABatchResult(), str(destination))

    assert destination.read_bytes() == original
    assert [entry.name for entry in tmp_path.iterdir()] == [destination.name]
