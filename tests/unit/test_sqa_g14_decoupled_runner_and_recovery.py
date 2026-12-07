"""Regression tests for SQA-G14: decoupled runner flags, batch+search, and SQLite-direct recovery."""

from __future__ import annotations

import hashlib
import json
import sys
from pathlib import Path
from unittest.mock import Mock

import main_with_llm
from src.interfaces.model_resolution import model_resolution_sha256
from src.interfaces.quick_scan_work_values import quick_scan_receipt_sha256
from src.interfaces.research_visible_output import (
    canonical_visible_json,
    visible_json_sha256,
)
from src.providers.llm_client import LLMSearchResponse
from src.runners.llm_runner import LLMRunner
from src.storage.research_output_repo import persist_visible_output
from src.utils.quick_scan_refresh_execution import recover_paid_answers_from_sqlite
from src.utils.quick_scan_work_store import QuickScanWorkStore


def _write_llm_apis(tmp_path: Path) -> Path:
    cfg = tmp_path / "llm_apis.json"
    cfg.write_text(
        json.dumps(
            {
                "default_provider": "mimo",
                "providers": {
                    "mimo": {
                        "enabled": True,
                        "api_key": "test-key",
                        "model": "mimo-v2.6-pro",
                        "base_url": "https://api.xiaomimimo.com/v1",
                        "max_retries": 1,
                        "format_repair_budget": 0,
                    }
                },
            }
        ),
        encoding="utf-8",
    )
    return cfg


def _write_questions_json(tmp_path: Path, count: int = 5, *, with_ids: bool = False) -> Path:
    path = tmp_path / ("questions_id.json" if with_ids else "questions.json")
    if with_ids:
        payload = {
            "questions": [
                {"question_id": f"Q{i}", "text": f"测试问题 {i}"} for i in range(1, count + 1)
            ]
        }
    else:
        payload = {"questions": [f"测试问题 {i}" for i in range(1, count + 1)]}
    path.write_text(json.dumps(payload, ensure_ascii=False), encoding="utf-8")
    return path


def _pack_answer_payload(company_name: str, count: int = 5, *, entity_id: str | None = None) -> str:
    answers = []
    for i in range(1, count + 1):
        qid = f"Q{i}"
        item = {
            "question_id": qid,
            "company_name": company_name,
            "status": "scored",
            "score": 8,
            "description": f"{company_name} 问题{i}结论清晰。",
        }
        if entity_id is not None:
            item["entity_id"] = entity_id
        answers.append(item)
    return json.dumps({"answers": answers}, ensure_ascii=False)


def test_sqa_g14_standalone_pack_and_max_output_tokens_without_governance_files(
    tmp_path, monkeypatch
):
    """--question-pack-size 5 --max-output-tokens 16384 runs without any governance files."""
    monkeypatch.chdir(tmp_path)
    _write_llm_apis(tmp_path)
    q_path = _write_questions_json(tmp_path, count=5)
    out_path = tmp_path / "out.json"

    captured_calls = []

    def fake_send_request(
        self, prompt, system_prompt="", *, thinking_enabled=None, max_output_tokens=None
    ):
        captured_calls.append(
            {
                "thinking_enabled": thinking_enabled,
                "max_output_tokens": max_output_tokens,
                "prompt": prompt,
            }
        )
        return _pack_answer_payload("海康威视", count=5)

    monkeypatch.setattr("src.providers.llm_client.LLMClient.send_request", fake_send_request)
    monkeypatch.setattr(
        sys,
        "argv",
        [
            "main_with_llm.py",
            "--company",
            "海康威视",
            "--provider",
            "mimo",
            "--config",
            str(q_path),
            "--output",
            str(out_path),
            "--question-pack-size",
            "5",
            "--max-output-tokens",
            "16384",
        ],
    )
    assert main_with_llm.main() == 0
    assert len(captured_calls) == 1
    assert captured_calls[0]["max_output_tokens"] == 16384
    assert captured_calls[0]["thinking_enabled"] is True
    saved = json.loads(out_path.read_text(encoding="utf-8"))
    raw_answers = saved["answers"] if "answers" in saved else saved
    answers = list(raw_answers.values()) if isinstance(raw_answers, dict) else raw_answers
    assert len(answers) == 5
    assert all(entry["score"] == 8 for entry in answers)


def test_sqa_g14_standalone_pack_with_require_search_without_governance_files(
    tmp_path, monkeypatch
):
    """--require-search + --question-pack-size 5 + --max-output-tokens 16384 works standalone."""
    monkeypatch.chdir(tmp_path)
    _write_llm_apis(tmp_path)
    q_path = _write_questions_json(tmp_path, count=5, with_ids=True)
    out_path = tmp_path / "out_search.json"

    captured = []

    def fake_send_search_request(
        self,
        prompt,
        system_prompt="",
        *,
        thinking_enabled=None,
        max_output_tokens=None,
        json_mode=False,
        research_final_json=False,
        dispatch_context=None,
    ):
        captured.append(
            {
                "thinking_enabled": thinking_enabled,
                "max_output_tokens": max_output_tokens,
                "json_mode": json_mode,
            }
        )
        raw = _pack_answer_payload("海康威视", count=5, entity_id="ENT_HIK")
        return LLMSearchResponse(
            content=raw,
            request_id="req-standalone-pack",
            response_id="resp-standalone-pack",
            actual_model="mimo-v2.6-pro",
            source_urls=("https://example.org/hik",),
            execution_metadata={
                "provider": "mimo",
                "actual_model": "mimo-v2.6-pro",
                "request_id": "req-standalone-pack",
                "response_id": "resp-standalone-pack",
                "search_status": "executed",
                "search_receipt_id": "resp-standalone-pack",
                "source_urls": ["https://example.org/hik"],
                "response_status": "completed",
                "http_status_code": 200,
            },
        )

    monkeypatch.setattr(
        "src.providers.llm_client.LLMClient.send_search_request", fake_send_search_request
    )
    runner = LLMRunner()
    exit_code = runner.run(
        company="海康威视",
        provider="mimo",
        config=str(q_path),
        output=str(out_path),
        require_search=True,
        entity_id="ENT_HIK",
        question_pack_size=5,
        max_output_tokens=16384,
    )
    assert exit_code == 0
    assert len(captured) == 1
    assert captured[0]["max_output_tokens"] == 16384
    saved = json.loads(out_path.read_text(encoding="utf-8"))
    raw_answers = saved["answers"] if "answers" in saved else saved
    answers = list(raw_answers.values()) if isinstance(raw_answers, dict) else raw_answers
    assert len(answers) == 5
    assert all(entry["score"] == 8 for entry in answers)


def test_sqa_g14_batch_file_with_require_search_runs_cleanly(tmp_path, monkeypatch):
    """--batch-file + --require-search + --question-pack-size + --max-output-tokens succeeds."""
    monkeypatch.chdir(tmp_path)
    _write_llm_apis(tmp_path)
    q_path = _write_questions_json(tmp_path, count=2)
    batch_file = tmp_path / "stocks.txt"
    batch_file.write_text("公司甲\n公司乙\n", encoding="utf-8")
    out_dir = tmp_path / "outputs"
    out_dir.mkdir()

    seen_companies = []

    def fake_send_search_request(
        self,
        prompt,
        system_prompt="",
        *,
        thinking_enabled=None,
        max_output_tokens=None,
        json_mode=False,
        research_final_json=False,
        dispatch_context=None,
    ):
        company = "公司甲" if "公司甲" in prompt else "公司乙"
        seen_companies.append((company, max_output_tokens))
        raw = _pack_answer_payload(company, count=2)
        return LLMSearchResponse(
            content=raw,
            request_id=f"req-{company}",
            response_id=f"resp-{company}",
            actual_model="mimo-v2.6-pro",
            source_urls=("https://example.org/batch",),
            execution_metadata={
                "provider": "mimo",
                "actual_model": "mimo-v2.6-pro",
                "request_id": f"req-{company}",
                "response_id": f"resp-{company}",
                "search_status": "executed",
                "search_receipt_id": f"resp-{company}",
                "source_urls": ["https://example.org/batch"],
                "response_status": "completed",
                "http_status_code": 200,
            },
        )

    monkeypatch.setattr(
        "src.providers.llm_client.LLMClient.send_search_request", fake_send_search_request
    )
    runner = LLMRunner()
    exit_code = runner.run(
        batch_file=str(batch_file),
        provider="mimo",
        config=str(q_path),
        output=str(out_dir / "summary.json"),
        require_search=True,
        question_pack_size=2,
        max_output_tokens=16384,
    )
    assert exit_code == 0
    assert seen_companies == [("公司甲", 16384), ("公司乙", 16384)]
    for name in ("公司甲", "公司乙"):
        data = json.loads((out_dir / f"QALLM_{name}.json").read_text(encoding="utf-8"))
        assert len(data) == 2
        assert all(entry["score"] == 8 for entry in data.values())


def test_sqa_g14_cold_recovery_from_sqlite_without_final_json(tmp_path, monkeypatch):
    """Paid answers persisted in SQLite recover after crash/lease-expiry with 0 .final.json files."""
    monkeypatch.chdir(tmp_path)
    _write_llm_apis(tmp_path)
    now = [1_700_000_000.0]
    store = QuickScanWorkStore(tmp_path / "quick_scan_work.sqlite", clock=lambda: now[0])

    item = store.create_or_attach(
        entity_id="ENT_CRASH_TEST",
        run_id="run-crash-1",
        scan_id="scan-crash-1",
        question_id="Q1",
        question_fingerprint="c" * 64,
        generation=1,
        scope="entity",
        scope_id="ENT_CRASH_TEST",
        identity_snapshot_sha256="a" * 64,
        identity_revision=1,
        identity_state="verified",
        source_binding_version=1,
        source_binding_ref="BND_1",
        source_binding_refs=["BND_1"],
        routing_fingerprint="b" * 64,
    )
    lease = store.claim(item["work_item_id"], lease_seconds=30.0)
    assert lease is not None
    attempt = store.prepare_attempt(
        item["work_item_id"],
        lease,
        route_id="route-mimo",
        provider="mimo",
        model_requested="mimo-v2.6-pro",
        request_cache_key="REQ_" + "d" * 64,
        prompt_sha256="e" * 64,
    )
    store.mark_send_intent(item["work_item_id"], lease, attempt["attempt_id"])
    answer_text = json.dumps(
        {
            "entity_id": "ENT_CRASH_TEST",
            "company_name": "崩溃恢复测试公司",
            "question_id": "Q1",
            "status": "scored",
            "score": 9,
            "description": "已付费回答已在崩溃前写入SQLite。",
        },
        ensure_ascii=False,
    )
    visible_output = {
        "content": answer_text,
        "tool_calls": [],
        "finish_reason": "stop",
    }
    visible_sha = visible_json_sha256(canonical_visible_json(visible_output))
    req_sha = hashlib.sha256(b"request-payload").hexdigest()
    resp_sha = hashlib.sha256(answer_text.encode("utf-8")).hexdigest()
    receipt = {
        "attempt_id": attempt["attempt_id"],
        "provider": "mimo",
        "requested_model": "mimo-v2.6-pro",
        "actual_model": "mimo-v2.6-pro",
        "model_resolution_sha256": model_resolution_sha256(None),
        "request_id": "req-crash-1",
        "response_id": "resp-crash-1",
        "search_protocol": "mimo_chat_completions",
        "search_status": "executed",
        "search_receipt_id": "resp-crash-1",
        "response_status": "completed",
        "http_status_code": 200,
        "completed_at": "2026-12-05T12:00:00Z",
        "prompt_sha256": "e" * 64,
        "request_payload_sha256": req_sha,
        "response_sha256": resp_sha,
        "response_json_basis": "strict_http_json",
        "research_visible_output_sha256": visible_sha,
        "source_urls": ["https://example.org/crash"],
    }
    store.record_attempt_outcome(
        item["work_item_id"],
        lease,
        attempt["attempt_id"],
        outcome="response_available",
        http_status_code=200,
        receipt_sha256=quick_scan_receipt_sha256(receipt),
        request_id="req-crash-1",
        execution_receipt=receipt,
    )
    with store.transaction() as con:
        persist_visible_output(con, attempt["attempt_id"], visible_output, now=now[0])
    # Simulate process crash BEFORE save_answer_checkpoint and AFTER lease expires!
    now[0] += 3600.0
    assert list(tmp_path.rglob("*.final.json")) == []
    assert store.get_answer_checkpoint(item["work_item_id"]) is None

    # Ensure zero HTTP calls are made during recovery
    http_guard = Mock(side_effect=AssertionError("HTTP must not be called during recovery"))
    monkeypatch.setattr("src.providers.llm_client.LLMClient.send_search_request", http_guard)
    monkeypatch.setattr("src.providers.llm_client.LLMClient.send_request", http_guard)

    result = recover_paid_answers_from_sqlite(
        store, entity_id="ENT_CRASH_TEST", company_name="崩溃恢复测试公司"
    )
    assert result["API_requests"] == 0
    assert result["model_calls"] == 0
    assert result["new_attempts"] == 0
    assert result["recovered_work_item_ids"] == [item["work_item_id"]]
    assert result["status"] == "completed"
    checkpoint = store.get_answer_checkpoint(item["work_item_id"])
    assert checkpoint is not None
    assert checkpoint["payload"]["answer"]["score"] == 9
    assert checkpoint["payload"]["answer"]["description"] == "已付费回答已在崩溃前写入SQLite。"

    # Also verify CLI --seal-deliveries --recover-checkpoints works standalone without governance
    out_file = tmp_path / "recover_cli.json"
    runner = LLMRunner()
    assert (
        runner.run(
            company="崩溃恢复测试公司",
            entity_id="ENT_CRASH_TEST",
            seal_deliveries=True,
            recover_checkpoints=True,
            output=str(out_file),
        )
        == 0
    )
    cli_report = json.loads(out_file.read_text(encoding="utf-8"))
    assert cli_report["recovery_mode"] == "sqlite_persisted_response"
    assert cli_report["attached_work_item_ids"] == [item["work_item_id"]]
    assert cli_report["API_requests"] == 0
    http_guard.assert_not_called()
