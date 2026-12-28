"""Regression test: successful_scan cache_valid_until precision parity with StockWiki ttl_valid_until."""
from __future__ import annotations

import base64
import json
from datetime import datetime, timedelta, timezone

import pytest

from src.core.models import Question
from src.utils.quick_scan_owner_refresh import (
    OwnerRefreshRejected,
    OwnerRefreshSession,
)
from src.utils.quick_scan_result_outbox import canonical_sha256


def _make_session(
    *,
    observed_at: str,
    cache_valid_until: str,
    ttl_hours: int = 2160,
) -> OwnerRefreshSession:
    qid = "IQS_01"
    entity_id = "ENT_TEST_CLOCK"
    cutoff = "2026-12-28"
    semantic_sha = "sem_" + "a" * 60
    def_sha = "def_" + "b" * 60
    prompt_sha = "prm_" + "c" * 60
    provider = "glm"
    model = "glm-5.4"
    payload = {
        "question_id": qid,
        "entity_id": entity_id,
        "identity_revision": 1,
        "analysis_subject": {"subject_key": "SUBJ_1"},
        "scope": "entity",
        "information_cutoff": cutoff,
        "question_semantic_sha256": semantic_sha,
        "question_definition_sha256": def_sha,
        "question_version": "1.0.0",
        "security_id": None,
        "segment_id": None,
        "observed_at": observed_at,
        "answer": {
            "status": "scored",
            "score": 7,
            "summary": "Verified business model evidence.",
            "information_as_of": cutoff,
        },
        "execution": {
            "provider": provider,
            "model_resolved": model,
            "answered_at": observed_at,
            "search_status": "executed",
            "search_receipt_id": "EXTUSE_clock_test_01",
            "prompt_sha256": prompt_sha,
        },
    }
    obs_id = "OBS_clock_test_01"
    orig_payload_sha = canonical_sha256(payload)
    manifest_b64 = base64.b64encode(
        json.dumps(
            {
                "questions": [
                    {
                        "id": qid,
                        "semantic_sha256": semantic_sha,
                        "definition_sha256": def_sha,
                        "rubric_version": "1.0.0",
                    }
                ]
            },
            ensure_ascii=False,
        ).encode("utf-8")
    ).decode("ascii")

    session = object.__new__(OwnerRefreshSession)
    session.validate_session = lambda: None  # type: ignore[method-assign]
    session.plan = {
        "subject_key": "SUBJ_1",
        "information_cutoff": cutoff,
        "provider": provider,
        "model": model,
        "cache_clock": "successful_scan",
        "ttl_hours": ttl_hours,
        "reused_observations": {
            obs_id: {
                "observation_id": obs_id,
                "payload": payload,
                "payload_sha256": orig_payload_sha,
            }
        },
    }
    session.identity = {"entity_id": entity_id, "identity_revision": 1}
    session.current = {
        "snapshot": {
            "subject_binding": {"subject": {"subject_key": "SUBJ_1"}},
            "manifest_raw_base64": manifest_b64,
        }
    }
    session.observation_context = None
    session.ordered_route_targets = [{"provider": provider, "model": model}]
    session.fields = {
        qid: {
            "decision": "reuse",
            "reuse_observation_id": obs_id,
            "cache_clock": "successful_scan",
            "cache_started_at": observed_at,
            "cache_valid_until": cache_valid_until,
        }
    }
    session.scope_bindings = {qid: {"scope": "entity", "scope_id": entity_id}}
    return session


def test_successful_scan_reuse_accepts_subsecond_and_whole_second_valid_until() -> None:
    now = datetime.now(timezone.utc) - timedelta(hours=2)
    observed = now.replace(microsecond=70749)
    observed_iso = observed.strftime("%Y-%m-%dT%H:%M:%S.%fZ")
    valid_exact = (observed + timedelta(hours=2160)).strftime("%Y-%m-%dT%H:%M:%S.%fZ")
    valid_trunc = (observed + timedelta(hours=2160)).strftime("%Y-%m-%dT%H:%M:%SZ")
    q = Question(text="Test question", question_id="IQS_01")

    # 1. Exact microsecond match passes
    res_exact = _make_session(observed_at=observed_iso, cache_valid_until=valid_exact).reference(q)
    assert res_exact is not None and res_exact.answer.score == 7

    # 2. Legacy whole-second truncated valid_until from StockWiki passes
    res_trunc = _make_session(observed_at=observed_iso, cache_valid_until=valid_trunc).reference(q)
    assert res_trunc is not None and res_trunc.answer.score == 7

    # 3. Drifted valid_until (+1 hour) is still strictly rejected!
    valid_drift = (observed + timedelta(hours=2161)).strftime("%Y-%m-%dT%H:%M:%SZ")
    with pytest.raises(OwnerRefreshRejected, match="owner_refresh_reuse_scan_clock_invalid"):
        _make_session(observed_at=observed_iso, cache_valid_until=valid_drift).reference(q)
