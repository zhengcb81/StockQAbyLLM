"""Original file preparation and result publication for one StockQA company run."""

from __future__ import annotations

import json
from collections.abc import Callable
from dataclasses import dataclass
from logging import Logger
from pathlib import Path
from typing import TYPE_CHECKING, Any, cast

from src.core.models import Question
from src.storage.atomic_output import atomic_write_text

if TYPE_CHECKING:
    from src.config.config_provider import ConfigProvider
    from src.config.json_config_manager import JSONConfigManager
    from src.core.models import QABatchResult
    from src.core.qa_engine import QAEngine
    from src.interfaces.quick_scan_owner_refresh import QuickScanOwnerRefreshPort
    from src.interfaces.quick_scan_result_proof import QuickScanResultProofPort


@dataclass(frozen=True, slots=True)
class CompanyRunInputs:
    questions: list[Question] | list[str]
    manifest: dict[str, Any] | None
    authority: dict[str, Any] | None
    identity_snapshot_sha256: str | None


def prepare_company_run_inputs(
    *,
    config_path: str,
    config_format: str,
    require_search: bool,
    identity_payload: dict[str, Any] | None,
    authority_path: str | None,
    make_json_config: Callable[[str], JSONConfigManager],
    make_plain_config: Callable[[str], ConfigProvider],
    read_bound_manifest: Callable[[list[Question]], dict[str, Any]] | None,
    read_authority: Callable[..., dict[str, Any] | None],
    logger: Logger,
) -> CompanyRunInputs:
    """Prove the original questionnaire and authority before provider setup."""
    questions: list[Question] | list[str]
    if require_search:
        if config_format != "json":
            raise ValueError("--require-search要求JSON题目文件中的显式question_id")
        questions = make_json_config(config_path).load_question_items()
        if any(
            not isinstance(question, Question) or not question.question_id for question in questions
        ):
            raise ValueError("--require-search要求每道题提供稳定question_id")
    else:
        config = (
            make_json_config(config_path)
            if config_format == "json"
            else make_plain_config(config_path)
        )
        questions = config.load_questions()

    manifest = None
    if read_bound_manifest is not None:
        manifest = read_bound_manifest(cast(list[Question], questions))
        logger.info(
            "冻结问卷已校验（%s 题，manifest %s）",
            manifest["question_count"],
            manifest["manifest_sha256"][:16],
        )

    identity_hash = identity_payload["identity_snapshot_sha256"] if identity_payload else None
    authority = read_authority(
        authority_path, manifest=manifest, identity_snapshot_sha256=identity_hash
    )
    if (
        authority is not None
        and authority.get("schema_version") in {"2.0.0", "3.0.0"}
        and (manifest is None or identity_hash is None)
    ):
        raise ValueError("complete authority requires identity and full manifest before any HTTP")
    return CompanyRunInputs(questions, manifest, authority, identity_hash)


@dataclass(frozen=True, slots=True)
class CompanyResultContext:
    company: str
    total_questions: int
    output: str
    require_search: bool
    entity_id: str | None
    preferred_route: dict | None
    owner_session: QuickScanOwnerRefreshPort | None
    approved_session: QuickScanOwnerRefreshPort | None
    result_proof: QuickScanResultProofPort | None


def publish_recovery_report(report: dict[str, Any], output: str) -> int:
    """Publish one original recovery report and its scope copy; zero dispatch."""
    destination = Path(output)
    destination.parent.mkdir(parents=True, exist_ok=True)
    encoded = json.dumps(report, ensure_ascii=False, allow_nan=False, indent=2) + "\n"
    atomic_write_text(destination, encoded)
    atomic_write_text(destination.with_suffix(destination.suffix + ".scope.json"), encoded)
    print(json.dumps(report, ensure_ascii=False, allow_nan=False))
    return 0


def publish_company_result(
    engine: QAEngine,
    batch_result: QABatchResult,
    context: CompanyResultContext,
    logger: Logger,
) -> int:
    """Publish the original result and preserve any question failure status."""
    print("\n" + "=" * 70)
    print(f"{context.company} 分析报告" if context.company else "分析报告")
    print("=" * 70)
    for i, result in enumerate(batch_result.results, 1):
        question = result.question.text
        display_question = question if len(question) <= 60 else question[:60] + "..."
        print(f"\n{'─' * 70}")
        print(f"[{i}/{context.total_questions}] {display_question}")
        print(f"{'─' * 70}")
        score_text = f"{result.answer.score}/10" if result.answer.score is not None else "—"
        print(f"Score: {score_text}")
        text = result.answer.text
        print(f"\n{text[:200] + '...' if len(text) > 200 else text}")

    if not context.require_search:
        engine.output_results(batch_result, context.output)
    else:
        route = context.preferred_route
        if route is None:
            raise RuntimeError("quick-scan output binding: model policy is not bound")
        scope = (
            None
            if context.approved_session is None
            else context.approved_session.dispatch_scope_report(batch_result)
        )
        engine.output_results(
            batch_result,
            context.output,
            quick_scan_context={
                "entity_id": cast(str, context.entity_id),
                "company_name": context.company,
                # Per-question receipts retain their actual route.
                "provider_name": route["provider_config_ref"],
                "requested_model": route["model"],
                "result_proof_port": context.result_proof,
            },
            owner_refresh_session=context.owner_session,
        )
        if scope is not None:
            destination = Path(context.output)
            atomic_write_text(
                destination.with_suffix(destination.suffix + ".scope.json"),
                json.dumps(scope, ensure_ascii=False, allow_nan=False, indent=2) + "\n",
            )

    stats = engine.get_statistics(batch_result)
    print("\n" + "=" * 70)
    print("分析完成统计")
    print("=" * 70)
    print(f"[OK] 处理问题数: {stats['total_questions']}")
    print(f"[OK] 成功处理: {stats['success_count']}")
    if context.require_search:
        unscored = sum(result.answer.score is None for result in batch_result.results)
        print(f"[INFO] 未评分问题: {unscored}")
    else:
        print("[OK] 处理成功率: 100%")
    print(f"[OK] 完整报告已保存到: {context.output}")

    scores = [item.answer.score for item in batch_result.results if item.answer.score is not None]
    if scores:
        print(f"[OK] 平均评分: {sum(scores) / len(scores):.1f}/10")
        distribution: dict[int, int] = {}
        for score in scores:
            distribution[score] = distribution.get(score, 0) + 1
        print(f"[OK] 评分分布: {dict(sorted(distribution.items()))}")

    if context.require_search and stats["error_count"]:
        logger.error(
            "Quick-scan contains %d failed question(s). Partial results were saved.",
            stats["error_count"],
        )
        return 1
    logger.info("\nQuestion processing completed.")
    return 0
