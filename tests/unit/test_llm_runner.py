#!/usr/bin/env python3
# -*- coding: utf-8 -*-
"""测试 LLM 运行器。"""

from unittest.mock import Mock, patch

import pytest

from src.runners.llm_runner import (
    LLMRunner,
    load_stock_list,
    log_final_results,
    process_batch_stocks,
)


class TestLLMRunner:
    """测试 LLMRunner 类。"""

    @pytest.fixture
    def runner(self):
        return LLMRunner(verbose=False)

    @patch("src.runners.llm_runner.JSONConfigManager")
    @patch("src.runners.llm_runner.LLMProvider")
    @patch("src.runners.llm_runner.QAEngine")
    def test_run_single_company(self, mock_qa_engine, mock_llm_provider, mock_json_config, runner):
        """测试单公司运行模式。"""
        # 模拟配置加载
        mock_config_instance = mock_json_config.return_value
        mock_config_instance.load_questions.return_value = ["问题1"]

        # 模拟 QA 引擎结果
        mock_engine_instance = mock_qa_engine.return_value
        mock_batch_result = Mock()
        mock_batch_result.results = []
        mock_engine_instance.process_questions.return_value = mock_batch_result
        mock_engine_instance.get_statistics.return_value = {
            "total_questions": 0,
            "success_count": 0,
        }

        result = runner.run(company="海康威视", provider="deepseek")

        assert result == 0
        mock_llm_provider.assert_called_once()
        mock_engine_instance.process_questions.assert_called_once()

    @patch("src.runners.llm_runner.load_stock_list")
    @patch("src.runners.llm_runner.process_batch_stocks")
    def test_run_batch_mode(self, mock_process_batch, mock_load_stocks, runner):
        """测试批量运行模式。"""
        mock_load_stocks.return_value = ["公司1", "公司2"]
        mock_process_batch.return_value = {"total_stocks": 2, "success_count": 2, "failed_count": 0}

        result = runner.run(batch_file="stocks.txt", provider="deepseek")

        assert result == 0
        mock_load_stocks.assert_called_once_with("stocks.txt")
        mock_process_batch.assert_called_once()

    @patch("src.runners.llm_runner.JSONConfigManager")
    def test_run_single_company_exception(self, mock_json_config, runner):
        """测试单公司运行异常处理。"""
        mock_config_instance = mock_json_config.return_value
        mock_config_instance.load_questions.side_effect = OSError("File error")

        result = runner.run(company="公司", provider="deepseek")
        assert result == 1

    @patch("src.runners.llm_runner.load_stock_list")
    def test_run_batch_mode_exception(self, mock_load_stocks, runner):
        """测试批量模式异常处理。"""
        mock_load_stocks.side_effect = OSError("File error")

        result = runner.run(batch_file="stocks.txt", provider="deepseek")
        assert result == 1

    def test_run_validation_error(self, runner):
        """测试参数验证错误。"""
        # 同时提供 company 和 batch_file
        with pytest.raises(ValueError, match="不能同时使用"):
            runner.run(company="公司", batch_file="stocks.txt")

        # 都不提供
        with pytest.raises(ValueError, match="必须指定"):
            runner.run()

    @patch("src.runners.llm_runner.JSONConfigManager")
    @patch("src.runners.llm_runner.LLMProvider")
    @patch("src.runners.llm_runner.QAEngine")
    def test_run_single_company_with_results(
        self, mock_qa_engine, mock_llm_provider, mock_json_config, runner
    ):
        """测试带结果的单公司运行。"""
        # 模拟配置加载
        mock_config_instance = mock_json_config.return_value
        mock_config_instance.load_questions.return_value = ["问题1", "问题2"]

        # 模拟 QA 引擎结果
        mock_engine_instance = mock_qa_engine.return_value
        mock_batch_result = Mock()
        mock_q1_result = Mock()
        mock_q1_result.question.text = "这是一个测试问题"
        mock_q1_result.answer.score = 8
        mock_q1_result.answer.text = "这是详细答案内容" * 30  # 超过200字符
        mock_q2_result = Mock()
        mock_q2_result.question.text = "短问题"
        mock_q2_result.answer.score = 7
        mock_q2_result.answer.text = "短答案"

        mock_batch_result.results = [mock_q1_result, mock_q2_result]
        mock_engine_instance.process_questions.return_value = mock_batch_result
        mock_engine_instance.get_statistics.return_value = {
            "total_questions": 2,
            "success_count": 2,
        }

        result = runner.run(company="海康威视", provider="deepseek")

        assert result == 0
        mock_engine_instance.output_results.assert_called_once()

    @patch("src.runners.llm_runner.ConfigManager")
    @patch("src.runners.llm_runner.LLMProvider")
    @patch("src.runners.llm_runner.QAEngine")
    def test_run_single_company_txt_format(
        self, mock_qa_engine, mock_llm_provider, mock_config_manager, runner
    ):
        """测试使用txt格式的单公司运行。"""
        mock_config_instance = mock_config_manager.return_value
        mock_config_instance.load_questions.return_value = ["问题1"]

        mock_engine_instance = mock_qa_engine.return_value
        mock_batch_result = Mock()
        mock_batch_result.results = []
        mock_engine_instance.process_questions.return_value = mock_batch_result
        mock_engine_instance.get_statistics.return_value = {
            "total_questions": 0,
            "success_count": 0,
        }

        result = runner.run(company="海康威视", provider="deepseek", config_format="txt")

        assert result == 0
        mock_config_manager.assert_called_once()

    def test_run_single_company_provider_none(self, runner, tmp_path):
        """测试provider为None时抛出错误。"""
        # 使用临时配置文件，避免依赖工作区的 config.json
        config_file = tmp_path / "config.json"
        config_file.write_text('{"questions": ["问题1"]}', encoding="utf-8")

        # 当provider为None时，代码在加载问题后会抛出ValueError
        # 这不应该被except块捕获，因为ValueError不是ConnectionError/TimeoutError/OSError
        with pytest.raises(ValueError, match="provider 参数不能为 None"):
            runner.run(company="海康威视", provider=None, config=str(config_file))

    @patch("src.runners.llm_runner.JSONConfigManager")
    @patch("src.runners.llm_runner.LLMProvider")
    @patch("src.runners.llm_runner.QAEngine")
    def test_run_single_company_connection_error(
        self, mock_qa_engine, mock_llm_provider, mock_json_config, runner
    ):
        """测试连接错误处理。"""
        mock_config_instance = mock_json_config.return_value
        mock_config_instance.load_questions.side_effect = ConnectionError("Network error")

        result = runner.run(company="海康威视", provider="deepseek")

        assert result == 1

    @patch("src.runners.llm_runner.load_stock_list")
    @patch("src.runners.llm_runner.process_batch_stocks")
    def test_run_batch_mode_with_failures(self, mock_process_batch, mock_load_stocks, runner):
        """测试批量模式有失败的情况。"""
        mock_load_stocks.return_value = ["公司1", "公司2"]
        mock_process_batch.return_value = {
            "total_stocks": 2,
            "success_count": 1,
            "failed_count": 1,
            "failed_stocks": [{"stock": "公司2", "error": "API错误"}],
        }

        result = runner.run(batch_file="stocks.txt", provider="deepseek")

        assert result == 1  # 有失败返回1

    @patch("src.runners.llm_runner.load_stock_list")
    @patch("src.runners.llm_runner.process_batch_stocks")
    def test_run_batch_mode_value_error(self, mock_process_batch, mock_load_stocks, runner):
        """测试批量模式ValueError处理。"""
        mock_load_stocks.side_effect = ValueError("Invalid format")

        result = runner.run(batch_file="stocks.txt", provider="deepseek")

        assert result == 1

    @patch("src.runners.llm_runner.load_stock_list")
    @patch("src.runners.llm_runner.process_batch_stocks")
    def test_run_batch_mode_with_override(self, mock_process_batch, mock_load_stocks, runner):
        """测试批量模式with override参数。"""
        mock_load_stocks.return_value = ["公司1"]
        mock_process_batch.return_value = {
            "total_stocks": 1,
            "success_count": 1,
            "failed_count": 0,
            "failed_stocks": [],
        }

        result = runner.run(batch_file="stocks.txt", provider="deepseek", override=True)

        assert result == 0
        # 验证override参数被传递
        call_args = mock_process_batch.call_args
        assert call_args.kwargs.get("override") is True

    def test_verbose_mode(self):
        """测试verbose模式。"""
        runner_verbose = LLMRunner(verbose=True)
        assert runner_verbose.logger is not None


def test_load_stock_list(tmp_path):
    """测试加载股票列表函数。"""
    stock_file = tmp_path / "stocks.txt"
    stock_file.write_text("公司1\n  公司2  \n\n公司3", encoding="utf-8")

    stocks = load_stock_list(str(stock_file))
    assert stocks == ["公司1", "公司2", "公司3"]


def test_load_stock_list_not_found():
    """测试文件未找到。"""
    with pytest.raises(FileNotFoundError):
        load_stock_list("non_existent.txt")


def test_load_stock_list_empty_file(tmp_path):
    """测试空股票列表文件。"""
    stock_file = tmp_path / "empty_stocks.txt"
    stock_file.write_text("", encoding="utf-8")

    with pytest.raises(ValueError, match="股票列表文件为空"):
        load_stock_list(str(stock_file))


def test_load_stock_list_os_error(tmp_path):
    """测试OSError处理。"""
    # 使用mock来模拟OSError
    with patch("builtins.open", side_effect=OSError("Permission denied")):
        with pytest.raises(OSError):
            load_stock_list("some_file.txt")


class TestProcessBatchStocks:
    """测试批量处理股票函数。"""

    @patch("src.runners.llm_runner.load_questions")
    @patch("src.runners.llm_runner.calculate_questions_to_process")
    @patch("src.runners.llm_runner.validate_and_repair_existing_file")
    @patch("src.runners.llm_runner.process_single_stock_with_retry")
    @patch("src.runners.llm_runner.load_existing_answers")
    def test_process_batch_all_success(
        self, mock_load_answers, mock_process_single, mock_validate, mock_calc, mock_load_questions
    ):
        """测试所有股票成功处理。"""
        mock_load_questions.return_value = ["q1", "q2"]
        mock_load_answers.return_value = {}
        mock_calc.return_value = (["q1", "q2"], [], True)
        mock_process_single.return_value = (True, None)

        results = process_batch_stocks(
            stocks=["公司1", "公司2"],
            config_file="config.json",
            provider_name="deepseek",
            output_dir="outputs",
        )

        assert results["success_count"] == 2
        assert results["failed_count"] == 0
        assert results["total_stocks"] == 2

    @patch("src.runners.llm_runner.load_questions")
    @patch("src.runners.llm_runner.calculate_questions_to_process")
    @patch("src.runners.llm_runner.process_single_stock_with_retry")
    @patch("src.runners.llm_runner.load_existing_answers")
    def test_process_batch_with_failure(
        self, mock_load_answers, mock_process_single, mock_calc, mock_load_questions
    ):
        """测试部分股票处理失败。"""
        mock_load_questions.return_value = ["q1"]
        mock_load_answers.return_value = {}
        mock_calc.return_value = (["q1"], [], True)
        # 第一次成功，第二次失败
        mock_process_single.side_effect = [(True, None), (False, "API错误")]

        results = process_batch_stocks(
            stocks=["公司1", "公司2"],
            config_file="config.json",
            provider_name="deepseek",
            output_dir="outputs",
        )

        assert results["success_count"] == 1
        assert results["failed_count"] == 1
        assert len(results["failed_stocks"]) == 1

    @patch("src.runners.llm_runner.load_questions")
    @patch("src.runners.llm_runner.calculate_questions_to_process")
    @patch("src.runners.llm_runner.validate_and_repair_existing_file")
    @patch("src.runners.llm_runner.load_existing_answers")
    def test_process_batch_skip_existing(
        self, mock_load_answers, mock_validate, mock_calc, mock_load_questions
    ):
        """测试跳过已存在的输出文件。"""
        mock_load_questions.return_value = ["q1"]
        mock_load_answers.return_value = {"q1": {"text": "答案"}}
        mock_calc.return_value = ([], ["q1"], False)

        results = process_batch_stocks(
            stocks=["公司1"],
            config_file="config.json",
            provider_name="deepseek",
            output_dir="outputs",
        )

        assert results["skipped_count"] == 1
        assert results["success_count"] == 0
        mock_validate.assert_called_once()

    @patch("src.runners.llm_runner.load_questions")
    @patch("src.runners.llm_runner.load_existing_answers")
    def test_process_batch_provider_none(self, mock_load_answers, mock_load_questions):
        """测试provider为None的情况。"""
        mock_load_questions.return_value = ["q1"]
        mock_load_answers.return_value = {}

        results = process_batch_stocks(
            stocks=["公司1"],
            config_file="config.json",
            provider_name=None,
            output_dir="outputs",
        )

        assert results["failed_count"] == 1
        assert results["failed_stocks"][0]["error"] == "provider_name is None"


class TestLogFinalResults:
    """测试最终结果日志。"""

    @patch("src.runners.llm_runner.logger")
    def test_log_final_results_basic(self, mock_logger):
        """测试基本结果日志。"""
        results = {
            "total_stocks": 10,
            "success_count": 8,
            "failed_count": 2,
            "failed_stocks": [{"stock": "公司1", "error": "API错误"}],
        }
        log_final_results(results, 100.0, "outputs")

        # 验证日志被调用
        assert mock_logger.info.called

    @patch("src.runners.llm_runner.logger")
    def test_log_final_results_with_skipped(self, mock_logger):
        """测试包含跳过数量的结果日志。"""
        results = {
            "total_stocks": 10,
            "success_count": 5,
            "failed_count": 2,
            "skipped_count": 3,
            "failed_stocks": [],
        }
        log_final_results(results, 100.0, "outputs")

        # 验证skipped_count被记录
        calls = [str(call) for call in mock_logger.info.call_args_list]
        assert any("skipped_count" in str(c) or "已跳过" in str(c) for c in calls)


def test_company_provider_assembly_binds_the_original_policy_once(tmp_path):
    from types import SimpleNamespace
    from unittest.mock import Mock

    from src.runners.company_provider_setup import (
        CompanyProviderDependencies,
        CompanyProviderOptions,
        build_company_provider_plan,
    )

    route = {
        "provider_config_ref": "original-account",
        "model": "original-model",
        "eligible": True,
    }
    policy = {
        "configured": True,
        "routes": [route],
        "policy_version": "test-version",
        "max_attempts_per_dispatch_round": 2,
        "quota_groups": {},
        "cost_policy": {"pricing_basis": "estimated"},
    }
    config_path = tmp_path / "provider.json"
    ledger = SimpleNamespace(path=tmp_path / "original.sqlite")
    client = SimpleNamespace(retry_strategy=SimpleNamespace())
    setup = CompanyProviderDependencies(
        read_config=Mock(
            return_value=SimpleNamespace(
                config_file=config_path,
                get_quick_scan_model_policy=Mock(return_value=policy),
            )
        ),
        make_provider=Mock(return_value=client),
        open_ledger=Mock(side_effect=AssertionError("cannot create another owner ledger")),
        make_health=Mock(),
        make_cost_resolver=Mock(),
        make_cascade=Mock(),
        build_route_providers=Mock(),
        read_effective_mode=Mock(),
        logger=Mock(),
    )
    authority = SimpleNamespace(
        assert_executor_policy=Mock(), execution_routes=Mock(return_value=[route])
    )

    plan = build_company_provider_plan(
        CompanyProviderOptions(
            company="Synthetic",
            entity_id="ENT_1",
            selected_provider=None,
            require_search=True,
            question_pack_size=1,
            generation_options={},
            routing_authority=authority,
            registered_protocol="iqs.refresh_request/1.6.0",
            original_ledger=ledger,
        ),
        setup,
    )
    authority.assert_executor_policy.assert_called_once()
    args = authority.assert_executor_policy.call_args
    assert args.args == (config_path, policy)
    assert args.kwargs["executor_store"] is ledger
    assert args.kwargs["policy_reader"]() is policy
    assert plan.ledger is ledger
    assert plan.routes == [route] and plan.route_providers == [client]
    assert client.max_retries == client.retry_strategy.max_retries == 1
    assert client.format_repair_budget == 0
    assert setup.make_cascade.call_args.kwargs["providers"] == [client]


def test_company_provider_setup_allows_registered_work_selection_and_applies_per_route_controls(
    tmp_path,
):
    from types import SimpleNamespace
    from unittest.mock import Mock

    from src.runners.company_provider_setup import (
        CompanyProviderDependencies,
        CompanyProviderOptions,
        build_company_provider_plan,
    )

    config_path = tmp_path / "llm_apis.json"
    minimax_route = {
        "id": "minimax-flash-primary",
        "provider_config_ref": "minimax",
        "model": "MiniMax-M3.1-Flash",
        "eligible": True,
        "reasoning_effort": "low",
    }
    mimo_route = {
        "id": "mimo-flash-tertiary",
        "provider_config_ref": "mimo",
        "model": "mimo-v2.6-flash",
        "eligible": True,
        "thinking": False,
    }
    policy = {
        "configured": True,
        "policy_version": "u25-flash-v1@1",
        "max_attempts_per_dispatch_round": 3,
        "cost_policy": {"pricing_basis": "none"},
        "quota_groups": [],
        "routes": [minimax_route, mimo_route],
    }
    ledger = SimpleNamespace(path=tmp_path / "work.sqlite")
    make_provider = Mock(
        side_effect=lambda **kwargs: SimpleNamespace(
            max_retries=0,
            retry_strategy=SimpleNamespace(max_retries=0),
            format_repair_budget=1,
            init_kwargs=kwargs,
        )
    )
    setup = CompanyProviderDependencies(
        read_config=Mock(
            return_value=SimpleNamespace(
                config_file=config_path,
                get_quick_scan_model_policy=Mock(return_value=policy),
            )
        ),
        make_provider=make_provider,
        open_ledger=Mock(side_effect=AssertionError("cannot create another owner ledger")),
        make_health=Mock(),
        make_cost_resolver=Mock(),
        make_cascade=Mock(),
        build_route_providers=Mock(),
        read_effective_mode=Mock(),
        logger=Mock(),
    )
    authority = SimpleNamespace(
        assert_executor_policy=Mock(),
        execution_routes=Mock(return_value=[minimax_route, mimo_route]),
    )

    plan = build_company_provider_plan(
        CompanyProviderOptions(
            company="Synthetic",
            entity_id="ENT_1",
            selected_provider=None,
            require_search=True,
            question_pack_size=1,
            generation_options={"thinking_enabled": False, "max_output_tokens": 8192},
            routing_authority=authority,
            registered_protocol=None,
            original_ledger=ledger,
        ),
        setup,
    )
    assert len(plan.route_providers) == 2
    first_kwargs = plan.route_providers[0].init_kwargs
    second_kwargs = plan.route_providers[1].init_kwargs
    assert first_kwargs["reasoning_effort"] == "low"
    assert "thinking_enabled" not in first_kwargs
    assert second_kwargs["thinking_enabled"] is False
    assert "reasoning_effort" not in second_kwargs
    assert setup.make_cascade.call_args.kwargs["policy_source"] is not None


def test_work_observation_context_allows_resume_with_external_retrieval(monkeypatch):
    from unittest.mock import Mock

    from src.runners.llm_runner import QuickScanWorkLifecycle
    from src.utils.quick_scan_result_outbox import canonical_sha256
    from src.utils.quick_scan_work_store import QuickScanWorkStore

    original = {
        "schema": "stockqa.quick_scan_observation_context/2.0.0",
        "questions": {"IQS_01": {"metadata": {"run_id": "run-1"}}},
    }
    current = {
        "schema": "stockqa.quick_scan_observation_context/2.0.0",
        "questions": {"IQS_01": {"metadata": {"run_id": "run-2"}}},
    }
    store = Mock(spec=QuickScanWorkStore)
    store.get_observation_context.return_value = {
        "context": original,
        "context_sha256": canonical_sha256(original),
    }
    store.get_item.return_value = {"work_item_id": "WORK_1", "question_id": "IQS_01"}
    lifecycle = QuickScanWorkLifecycle.__new__(QuickScanWorkLifecycle)
    lifecycle._observation_context = current
    lifecycle._store = store
    lifecycle._c06_authority = {"schema_version": "3.0.0"}
    lifecycle._transport_managed = True
    lifecycle._external_retrieval = {"policy": object()}
    compat = Mock()
    bind = Mock()
    monkeypatch.setattr("src.runners.llm_runner.validate_resumed_context_compatibility", compat)
    monkeypatch.setattr("src.runners.llm_runner.bind_context_to_work_item", bind)
    result = lifecycle._work_observation_context("WORK_1")
    assert result is original
    compat.assert_called_once()
    assert bind.call_count == 2


def test_company_run_preflight_stops_before_sources_without_stable_question_file():
    from unittest.mock import Mock

    from src.runners.company_run_io import prepare_company_run_inputs

    sources = Mock(side_effect=AssertionError("source files must not be opened"))
    with pytest.raises(ValueError, match="question_id"):
        prepare_company_run_inputs(
            config_path="questions.yaml",
            config_format="yaml",
            require_search=True,
            identity_payload=None,
            authority_path=None,
            make_json_config=sources,
            make_plain_config=sources,
            read_bound_manifest=sources,
            read_authority=sources,
            logger=Mock(),
        )
    sources.assert_not_called()


def test_company_run_preflight_passes_the_loaded_question_objects_to_manifest(tmp_path):
    import json
    import logging

    from src.config.json_config_manager import JSONConfigManager
    from src.runners.company_run_io import prepare_company_run_inputs

    inputs = tmp_path / "questions.json"
    inputs.write_text(
        json.dumps({"questions": [{"question_id": "Q1", "text": "Revenue source"}]}),
        encoding="utf-8",
    )
    manifest = {"question_count": 1, "manifest_sha256": "a" * 64}
    loaded = []

    def read_manifest(questions):
        loaded.extend(questions)
        return manifest

    prepared = prepare_company_run_inputs(
        config_path=str(inputs),
        config_format="json",
        require_search=True,
        identity_payload={"identity_snapshot_sha256": "b" * 64},
        authority_path=None,
        make_json_config=JSONConfigManager,
        make_plain_config=Mock(
            side_effect=AssertionError("manifest asks for structured questions")
        ),
        read_bound_manifest=read_manifest,
        read_authority=lambda *_args, **_kwargs: None,
        logger=logging.getLogger(__name__),
    )
    assert prepared.manifest is manifest
    assert loaded[0] is prepared.questions[0]
    assert loaded[0].question_id == "Q1"


def test_partial_company_result_publishes_original_scope_and_returns_failed_status(tmp_path):
    import json
    from unittest.mock import Mock

    from src.core.models import QABatchResult
    from src.runners.company_run_io import CompanyResultContext, publish_company_result

    report = QABatchResult()
    engine = Mock()
    engine.get_statistics.return_value = {
        "total_questions": 1,
        "success_count": 0,
        "error_count": 1,
    }
    owner = Mock()
    owner.dispatch_scope_report.return_value = {"state": "partial"}
    output = tmp_path / "company.json"
    logger = Mock()

    status = publish_company_result(
        engine,
        report,
        CompanyResultContext(
            company="Synthetic",
            total_questions=1,
            output=str(output),
            require_search=True,
            entity_id="ENT_1",
            preferred_route={"provider_config_ref": "original-account", "model": "original-model"},
            owner_session=owner,
            approved_session=owner,
            result_proof=None,
        ),
        logger,
    )
    assert status == 1
    engine.output_results.assert_called_once()
    assert engine.output_results.call_args.args == (report, str(output))
    assert engine.output_results.call_args.kwargs["owner_refresh_session"] is owner
    assert (
        engine.output_results.call_args.kwargs["quick_scan_context"]["requested_model"]
        == "original-model"
    )
    assert json.loads(output.with_suffix(".json.scope.json").read_text(encoding="utf-8")) == {
        "state": "partial"
    }
    owner.dispatch_scope_report.assert_called_once_with(report)
    logger.error.assert_called_once()
