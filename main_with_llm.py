#!/usr/bin/env python3
# -*- coding: utf-8 -*-
"""主程序：使用LLM API分析公司。

该程序使用LLM API来分析任意公司，支持命令行参数配置。
完全通用，不硬编码任何公司特定信息。
"""

import argparse
import logging
import math
import sys
import time
from pathlib import Path
from typing import Any, Dict, List

if __name__ == "__main__":
    from src.command_app import run_public_command

    sys.exit(run_public_command("main_with_llm", __file__))


from src.cli.batch_processor import (
    calculate_questions_to_process,
    load_existing_answers,
    load_questions,
    process_single_stock_with_retry,
    validate_and_repair_existing_file,
)

# pylint: disable=wrong-import-position
from src.config.quick_scan_search_policy import SearchPolicyRejected
from src.utils.logger import (
    ObservedArgumentParser,
    get_logger,
    log_caught_failure,
    observed_command,
    record_execution_failure,
)

logger = get_logger(__name__)


def load_stock_list(file_path: str) -> List[str]:
    """从文件加载股票列表。

    Args:
        file_path: 股票列表文件路径

    Returns:
        股票名称列表

    Raises:
        FileNotFoundError: 文件不存在
        ValueError: 文件为空或格式错误
    """
    logger.info("正在加载股票列表: %s", file_path)

    try:
        with open(file_path, "r", encoding="utf-8") as f:
            stocks = [line.strip() for line in f if line.strip()]

        if not stocks:
            raise ValueError(f"股票列表文件为空: {file_path}")

        logger.info("成功加载 %d 个股票: %s", len(stocks), ", ".join(stocks))
        return stocks

    except FileNotFoundError as source_error:
        log_caught_failure(logger, source_error, logging.ERROR, "股票列表文件不存在: %s", file_path)
        raise
    except OSError as e:
        log_caught_failure(logger, e, logging.ERROR, "加载股票列表失败: %s", e)
        raise


def process_batch_stocks(
    stocks: List[str],
    config_file: str,
    provider_name: str,
    output_dir: str,
    max_retries: int = 3,
    override: bool = False,
    config_format: str = "json",
) -> Dict[str, Any]:
    """批量处理多个股票（问题级别override）。

    Args:
        stocks: 股票名称列表
        config_file: 问题配置文件路径
        provider_name: LLM 提供商名称
        output_dir: 输出目录路径
        max_retries: 每个股票的最大重试次数
        override: 是否覆盖已存在的问题答案（默认：False，跳过已存在的问题）
        config_format: 配置文件格式（json 或 txt，默认：json）

    Returns:
        处理结果统计字典
    """
    start_time = time.time()
    results: Dict[str, Any] = {
        "total_stocks": len(stocks),
        "success_count": 0,
        "failed_count": 0,
        "failed_stocks": [],
        "output_files": [],
    }

    logger.info("\n%s", "=" * 70)
    logger.info("开始批量处理 %d 个股票", len(stocks))
    logger.info("%s\n", "=" * 70)

    # 加载问题（所有股票共享）
    questions = load_questions(config_file, config_format)

    # 依次处理每个股票
    for idx, stock in enumerate(stocks, 1):
        logger.info("\n%s", "=" * 70)
        logger.info("[%d/%d] 正在处理: %s", idx, len(stocks), stock)
        logger.info("%s", "=" * 70)

        # 检查输出文件是否已存在，读取现有答案
        output_filename = f"QALLM_{stock}.json"
        output_path = Path(output_dir) / output_filename
        existing_answers = load_existing_answers(output_path)

        # 计算需要处理的问题
        questions_to_process, _, needs_processing = calculate_questions_to_process(
            questions, existing_answers, override
        )

        if not needs_processing:
            results["skipped_count"] = results.get("skipped_count", 0) + 1
            # 验证现有文件
            validate_and_repair_existing_file(output_path, questions, stock, provider_name)
            continue

        # 处理股票（带重试）
        success, error = process_single_stock_with_retry(
            stock=stock,
            questions_to_process=questions_to_process,
            provider_name=provider_name,
            output_path=output_path,
            existing_answers=existing_answers,
            override=override,
            max_retries=max_retries,
            all_questions=questions,
        )

        if success:
            results["success_count"] += 1
            results["output_files"].append(str(output_path))
        else:
            results["failed_count"] += 1
            results["failed_stocks"].append(
                {"stock": stock, "error": str(error) if error else "Unknown error"}
            )

    # 显示最终统计
    log_final_results(results, start_time, output_dir)
    return results


def log_final_results(results: Dict[str, Any], start_time: float, output_dir: str) -> None:
    """记录最终结果统计。

    Args:
        results: 结果字典
        start_time: 开始时间
        output_dir: 输出目录
    """
    elapsed_time = time.time() - start_time
    logger.info("\n%s", "=" * 70)
    logger.info("批量处理完成")
    logger.info("%s", "=" * 70)
    logger.info("总股票数: %d", results["total_stocks"])
    logger.info("成功处理: %d", results["success_count"])
    logger.info("处理失败: %d", results["failed_count"])
    if "skipped_count" in results:
        logger.info("已跳过: %d", results["skipped_count"])
    logger.info("总耗时: %.1f 秒", elapsed_time)

    if results["failed_stocks"]:
        logger.warning("\n失败的股票:")
        for item in results["failed_stocks"]:
            logger.warning("  - %s: %s", item["stock"], item["error"])

    logger.info("\n输出文件位置: %s", output_dir)


@observed_command
def main():
    """主函数（兼容性包装器）。"""
    # 解析命令行参数
    parser = ObservedArgumentParser(
        description="使用LLM分析公司股票投资价值",
        formatter_class=argparse.RawDescriptionHelpFormatter,
        epilog="""
示例用法：
  # 分析海康威视（使用默认配置文件中的 API，JSON格式）
  python main_with_llm.py --company "海康威视"

  # 使用文本配置文件
  python main_with_llm.py --company "海康威视" --config config.txt --config-format txt

  # 分析其他公司
  python main_with_llm.py --company "腾讯控股" --config questions.txt --config-format txt --output tencent_analysis.json

  # 指定使用特定的 LLM 提供商
  python main_with_llm.py --company "阿里巴巴" --provider minimax

  # 批量处理股票列表（跳过已存在的输出文件，默认JSON配置）
  python main_with_llm.py --batch input_stocks.txt

  # 批量处理并覆盖已存在的输出文件，使用文本配置
  python main_with_llm.py --batch input_stocks.txt --override --config-format txt

配置文件：
  API 密钥请在 llm_apis.json 中配置
        """,
    )

    parser.add_argument(
        "--company", "-c", type=str, help="要分析的公司名称（如：海康威视、腾讯控股等）"
    )

    parser.add_argument(
        "--provider",
        "-p",
        type=str,
        default=None,
        help="指定使用的 LLM 提供商（如：deepseek, minimax, glm），默认使用配置文件中的默认提供商",
    )

    parser.add_argument(
        "--config",
        "-f",
        type=str,
        default="config.json",
        help="问题配置文件路径（默认：config.json）",
    )

    parser.add_argument(
        "--output",
        "-o",
        type=str,
        default="outputs/analysis_result.json",
        help="输出JSON文件路径（默认：outputs/analysis_result.json）",
    )

    parser.add_argument(
        "--batch",
        "-b",
        type=str,
        metavar="FILE",
        help="批量处理模式：从文件读取股票列表（每行一个股票名称）",
    )

    parser.add_argument(
        "--override",
        action="store_true",
        help="覆盖已存在的输出文件（默认：跳过已存在的文件）",
    )

    parser.add_argument(
        "--config-format",
        type=str,
        choices=["json", "txt"],
        default="json",
        help="指定配置文件格式（json 或 txt，默认：json）",
    )

    parser.add_argument(
        "--require-search",
        action="store_true",
        help="启用可验证的联网搜索并输出quick-scan结构化结果（当前为单公司模式）",
    )
    parser.add_argument(
        "--entity-id",
        type=str,
        default=None,
        help="稳定发行人ID；与--require-search同时使用时必填，不会从名称推断",
    )
    parser.add_argument(
        "--identity-snapshot",
        type=str,
        default=None,
        help="W04 identity-export-g2b 身份包 JSON 路径；提供后逐题 work-item 生命周期激活（Q06），需与 --require-search 同时使用",
    )
    parser.add_argument(
        "--spend-authorization",
        type=str,
        default=None,
        help="B01-a：花费授权快照 JSON 路径（currency/hard_cap/pricing_snapshot_ref/authorized_at）；quick-scan require-search 运行必带，缺失或无效即入口 blocked（BENCH-02）",
    )
    parser.add_argument(
        "--c06-authority",
        type=str,
        default=None,
        help="Q10：版本化 C06 交换包权威文档 JSON 路径（contract_versions/capabilities/producer）；缺失时检查点记 durable block，不猜补字段",
    )
    parser.add_argument(
        "--recover-checkpoints",
        action="store_true",
        help="与--seal-deliveries合用：仅恢复原owner已捕获的已付费响应，严格原确认/题义/来源校验，模型请求为0",
    )
    parser.add_argument(
        "--seal-deliveries",
        action="store_true",
        help="Q10：重启补封入口——只把已落定的检查点封存成 C06 包或记录阻断，模型请求为 0；不与 --company/--batch 同时使用",
    )
    parser.add_argument(
        "--question-manifest",
        type=str,
        default=None,
        help="Q13：IQS 已发布冻结问卷 manifest.json（或其目录）；与 --config 的 questions.json 双向绑定校验，篡改在任何 HTTP 之前拒绝",
    )
    parser.add_argument(
        "--security-scope-id",
        type=str,
        default=None,
        help="Q13：manifest 中 scope=security 题目绑定的权威挂牌 ID（SEC_...）；缺省时这些题不派发并记入增量计划",
    )
    parser.add_argument(
        "--search-policy",
        type=str,
        default=None,
        help="Q02：StockQA 版本化搜索策略 JSON 路径；导入即校验并打印准入回执，external 模式无已准入路由则在任何 HTTP 前失败关闭",
    )

    parser.add_argument("--verbose", "-v", action="store_true", help="启用详细日志输出")
    parser.add_argument(
        "--quick-scan-owner-config",
        type=str,
        default=None,
        help="W15：可信 StockWiki 公共 CLI/主体/当前路由配置；增量刷新和原 Observation 复用，不接受外来派发计划",
    )
    parser.add_argument(
        "--refresh-admission-config",
        default=None,
        help="本机部署的原任务输入、工作账本与费率配置",
    )
    parser.add_argument(
        "--native-task-bundle", help="已保存的原生任务包，用于选择原任务、主体及实际成员"
    )
    parser.add_argument("--native-work-selection", help="原问卷所选题目及其已登记的工作项 JSON")
    parser.add_argument(
        "--refresh-confirmation-id",
        default=None,
        help="原native owner confirmation ID；仅消费耐久登记的题目/主体范围",
    )

    def bounded_integer(raw: str, maximum: int) -> int:
        try:
            value = int(raw)
        except ValueError as error:
            raise argparse.ArgumentTypeError("必须为整数") from error
        if not 1 <= value <= maximum:
            raise argparse.ArgumentTypeError(f"必须介于1和{maximum}之间")
        return value

    def bounded_work_lease(raw: str) -> float:
        try:
            value = float(raw)
        except (TypeError, ValueError, OverflowError) as error:
            raise argparse.ArgumentTypeError("新工作租约必须是正有限秒数") from error
        if not math.isfinite(value) or not 0 < value <= 86400:
            raise argparse.ArgumentTypeError("新工作租约必须大于0且不超过86400秒")
        return value

    parser.add_argument(
        "--work-lease-seconds",
        type=bounded_work_lease,
        default=600.0,
        help="仅后续新claim的工作租约秒数（默认600，上限86400）；不延长既有租约或授权",
    )
    parser.add_argument(
        "--question-pack-size",
        type=lambda raw: bounded_integer(raw, 30),
        default=1,
        help="显式题包大小（1保留逐题模式，2-30仅原生搜索且可信owner完整绑定）",
    )
    parser.add_argument(
        "--thinking-enabled",
        choices=("true", "false"),
        default=None,
        help="显式开启/关闭思考；省略保留逐题原配置，题包省略时开启",
    )
    parser.add_argument(
        "--max-output-tokens",
        type=lambda raw: bounded_integer(raw, 32768),
        default=None,
        help="显式输出token上限；题包省略时8192（应用上限32768）",
    )
    parser.add_argument(
        "--shared-company-config",
        default=None,
        help="可选共享公司引擎配置；复用原准入、客户端和预算，不回退重问",
    )
    args = parser.parse_args()

    # 验证参数互斥性
    if args.recover_checkpoints and not args.seal_deliveries:
        parser.error("--recover-checkpoints requires --seal-deliveries")
    if args.seal_deliveries:
        if args.batch or (args.company and not args.recover_checkpoints):
            parser.error("--seal-deliveries 不能与 --company/--batch 同时使用")
    elif not args.company and not args.batch:
        parser.error("必须指定 --company 或 --batch 参数")
    elif args.company and args.batch:
        parser.error("不能同时使用 --company 和 --batch 参数")

    # 使用新的 LLMRunner
    try:
        from src.runners.llm_runner import LLMRunner

        runner = LLMRunner(verbose=args.verbose)
        return runner.run(
            company=args.company,
            batch_file=args.batch,
            provider=args.provider,
            config=args.config,
            output=args.output,
            override=args.override,
            config_format=args.config_format,
            entity_id=args.entity_id,
            require_search=args.require_search,
            identity_snapshot=args.identity_snapshot,
            spend_authorization=args.spend_authorization,
            c06_authority=args.c06_authority,
            seal_deliveries=args.seal_deliveries,
            **({"recover_checkpoints": True} if args.recover_checkpoints else {}),
            question_manifest=args.question_manifest,
            security_scope_id=args.security_scope_id,
            search_policy=args.search_policy,
            owner_refresh_config=args.quick_scan_owner_config,
            refresh_admission_config=args.refresh_admission_config,
            **(
                {"native_task_bundle": args.native_task_bundle}
                if args.native_task_bundle is not None
                else {}
            ),
            refresh_confirmation_id=args.refresh_confirmation_id,
            **(
                {"native_work_selection": args.native_work_selection}
                if args.native_work_selection is not None
                else {}
            ),
            **(
                {"shared_company_config": args.shared_company_config}
                if args.shared_company_config is not None
                else {}
            ),
            **(
                {"work_lease_seconds": args.work_lease_seconds}
                if args.work_lease_seconds != 600.0
                else {}
            ),
            **(
                {"question_pack_size": args.question_pack_size}
                if args.question_pack_size != 1
                else {}
            ),
            **(
                {"thinking_enabled": args.thinking_enabled == "true"}
                if args.thinking_enabled is not None
                else {}
            ),
            **(
                {"max_output_tokens": args.max_output_tokens}
                if args.max_output_tokens is not None
                else {}
            ),
        )
    except SearchPolicyRejected as error:
        record_execution_failure(
            logger, error, stage="cli.search_policy", refusal_code=error.reason
        )
        return 1
    except Exception as e:  # pylint: disable=broad-exception-caught
        record_execution_failure(None, e, stage="cli.run")
        log_caught_failure(logger, e, logging.ERROR, "运行失败: %s", type(e).__name__)
        return 1
