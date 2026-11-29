#!/usr/bin/env python3
# -*- coding: utf-8 -*-
"""LLM运行器。

提供LLM模式的运行逻辑，使用LLM API进行分析。
"""

import argparse
import copy
import hashlib
import json
import logging
import math
import re
import sys
import time
import uuid
from dataclasses import dataclass
from pathlib import Path
from sqlite3 import Error as SQLiteError
from typing import TYPE_CHECKING, Any, Dict, List, Optional, TypedDict, cast

from src.interfaces.model_resolution import (
    model_resolution_allowed,
    normalize_model_resolution,
)
from src.runner_entries import LLM_RUNNER

if __name__ == "__main__":
    from src.command_app import run_public_command

    sys.exit(run_public_command(LLM_RUNNER.module, __file__))


from src.cli.batch_processor import (
    calculate_questions_to_process,
    load_existing_answers,
    load_questions,
    process_single_stock_with_retry,
    validate_and_repair_existing_file,
)
from src.config.config_manager import ConfigManager
from src.config.config_provider import ConfigProvider
from src.config.json_config_manager import JSONConfigManager
from src.config.llm_config import LLMConfig
from src.core.exceptions import ProcessingError
from src.core.models import REUSABLE_ANSWER_STATUSES, Question
from src.core.qa_engine import QAEngine
from src.interfaces.quick_scan_lifecycle import CheckpointUnavailable
from src.interfaces.quick_scan_work_values import (
    NativeCheckpointReadError,
    WorkBudgetAuthority,
)
from src.interfaces.search_provider import SearchProvider
from src.interfaces.transport_outcome import (
    UncertainTransportOutcome,
    iter_exception_chain,
)
from src.providers.llm_provider import LLMProvider
from src.services.answer_generator import AnswerGenerator
from src.storage.atomic_output import atomic_write_text
from src.utils.llm_integration import OrderedSearchProviderCascade
from src.utils.logger import (
    ObservedArgumentParser,
    current_execution_references,
    get_logger,
    log_caught_failure,
    observed_command,
    record_execution_failure,
)
from src.utils.quick_scan_cost_resolver import QuickScanCostResolver
from src.utils.quick_scan_owner_refresh_api import (
    owner_input_sources,
    owner_recovery_authority,
    owner_routing_policy,
    runtime_projection,
    validate_owner_refresh_session,
)
from src.utils.quick_scan_provider_health import QuickScanProviderHealth
from src.utils.quick_scan_result_proof import result_proof_port_for_store
from src.utils.quick_scan_work_store import QuickScanWorkStore, WorkConflictError
from src.utils.quick_scan_work_transport import bind_quick_scan_budget

if TYPE_CHECKING:
    from src.interfaces.quick_scan_owner_refresh import QuickScanOwnerRefreshPort
    from src.interfaces.quick_scan_result_proof import (
        QuickScanRecoveryLedger,
        QuickScanResultProofPort,
    )
    from src.utils.quick_scan_company_context import CompanyScanTaskPort


class _SearchGenerationOptions(TypedDict, total=False):
    thinking_enabled: bool
    max_output_tokens: int


class _QuestionProcessingOptions(_SearchGenerationOptions, total=False):
    question_pack_size: int


class _SingleCompanyOptions(_QuestionProcessingOptions, total=False):
    shared_company_config: str
    work_lease_seconds: float


def validate_work_lease_seconds(value: Any) -> float:
    """A finite policy for future claims only; never an existing-lease renewal."""
    if type(value) not in (int, float):
        raise ValueError("work_lease_seconds must be a positive finite number <= 86400")
    try:
        seconds = float(value)
    except (ValueError, OverflowError) as error:
        raise ValueError("work_lease_seconds must be a positive finite number <= 86400") from error
    if not math.isfinite(seconds) or not 0 < seconds <= 86400:
        raise ValueError("work_lease_seconds must be a positive finite number <= 86400")
    return seconds


logger = get_logger(__name__)


def _record_checkpoint_failure(error: Exception, **references: Any) -> dict[str, Any]:
    if isinstance(error, NativeCheckpointReadError):
        references.update(work_item_id=error.work_item_id, work_attempt_id=error.attempt_id)
    diagnostic: dict[str, Any] = record_execution_failure(
        logger,
        error,
        stage="recovery.checkpoint_read",
        references=references,
        refusal_code="checkpoint_unavailable",
    )
    return diagnostic


def _owner_analysis_scope(owner):
    """Keep prompt scope from the checked original session, not browser/model metadata."""
    from contextlib import nullcontext

    from src.providers.base_llm_provider import analysis_subject_scope

    subject = owner.analysis_subject()
    return analysis_subject_scope(subject) if isinstance(subject, dict) else nullcontext()


def routing_fingerprint_for(questions: List[Any]) -> str:
    """64-hex routing fingerprint derived from question TEXTS.

    P0-1 (r1 review): never ``json.dumps`` Question objects — that raised
    ``TypeError: Object of type Question is not JSON serializable`` and the
    production activation path crashed before the first question.
    """
    texts = [q.text if isinstance(q, Question) else str(q) for q in questions]
    return hashlib.sha256(
        json.dumps(texts, ensure_ascii=False, separators=(",", ":")).encode("utf-8")
    ).hexdigest()


def load_identity_snapshot(
    path: str, *, expected_entity_id: Optional[str] = None
) -> Dict[str, Any]:
    """Load a W04 ``identity-export-g2b`` package into work-store identity
    fields (Q06 option 1 production activation).

    The snapshot SHA-256 is computed over the exact file bytes so the work
    item's ``identity_snapshot_sha256`` pins the identity as-of that export.
    ``expected_entity_id`` (the ``--entity-id`` argument) is cross-checked
    against the package payload — a mismatch fails fast (r1 P1-2).
    """
    raw = Path(path).read_bytes()
    package = json.loads(raw.decode("utf-8"))
    if package.get("object_type") != "entity" or package.get("schema_version") != "2.2.0":
        raise ValueError("identity snapshot: unsupported package type/version")
    payload = package.get("payload")
    if not isinstance(payload, dict):
        raise ValueError("identity snapshot: missing payload")
    entity_id = payload.get("entity_id")
    if not isinstance(entity_id, str) or not entity_id.strip():
        raise ValueError("identity snapshot: missing payload entity_id")
    if expected_entity_id is not None and entity_id != expected_entity_id:
        raise ValueError(
            f"identity snapshot entity {entity_id} does not match --entity-id {expected_entity_id}"
        )
    listings = payload.get("listings") or []
    refs: List[str] = []
    for listing in listings:
        ref = listing.get("source_binding_ref")
        if isinstance(ref, str) and ref and ref not in refs:
            refs.append(ref)
    if not refs:
        raise ValueError("identity snapshot: no source binding refs")
    identity_revision = payload.get("identity_revision")
    identity_state = payload.get("identity_state")
    if type(identity_revision) is not int or identity_revision < 1:
        raise ValueError("identity snapshot: invalid identity_revision")
    if identity_state not in {"provisional", "verified"}:
        raise ValueError("identity snapshot: invalid identity_state")
    if identity_state == "provisional" and len(refs) != 1:
        # r1 P1-3: fail fast here instead of per-question refusals at the store
        # (provisional identity requires exactly one source binding).
        raise ValueError(
            "identity snapshot: provisional identity requires exactly one source binding"
        )
    return {
        "entity_id": entity_id,
        "identity_revision": identity_revision,
        "source_binding_version": 1,
        "identity_state": identity_state,
        "source_binding_ref": refs[0],
        "source_binding_refs": refs,
        "identity_snapshot_sha256": hashlib.sha256(raw).hexdigest(),
    }


@dataclass(frozen=True)
class RegisteredResearchWork:
    """StockQA composition contract for the live approval and detached runtime inputs."""

    owner: "QuickScanOwnerRefreshPort"
    store: QuickScanWorkStore
    transport_managed: bool
    route_id: str
    provider_config_ref: str
    model_requested: str
    model_resolution: Optional[Dict[str, Any]]
    budget_policy: Optional[Dict[str, Any]]
    budget_route: Optional[Dict[str, Any]]
    observation_context: Optional[Dict[str, Any]]

    def provider_actual(self) -> str:
        from src.utils.quick_scan_owner_refresh_api import runtime_projection

        projection = runtime_projection(self.owner)
        if projection.request_protocol is None:
            raise ValueError("original_refresh_proof_required")
        if projection.request_protocol != "iqs.refresh_request/1.6.0":
            return cast(str, projection.plan_bindings["provider"])
        targets = projection.ordered_route_targets or ()
        matches = [
            target["provider"]
            for target in targets
            if (target["route_id"], target["provider_config_ref"], target["model"])
            == (self.route_id, self.provider_config_ref, self.model_requested)
        ]
        if len(matches) != 1:
            raise ValueError("approved_client_route_mismatch")
        return cast(str, matches[0])


def _claim_refusal_reason(prefix, diagnostic):
    reason = prefix + ":" + diagnostic["error_type"]
    for node in diagnostic["chain"]:
        if node.get("code"):
            return reason + ":" + node["code"]
    return reason


class QuickScanWorkLifecycle:
    """Q06：把公共题路径绑定到 QuickScanWorkStore 的逐题生命周期。

    契约（QAEngine 注入用）：
    * ``before_question(question) -> dict``——按九元逻辑键 create_or_attach
      并 claim（租约）+ prepare_attempt + mark_send_intent（transport 语义：
      prepare→intent 在派发前提交）；成功返回 ``{"claimed": True,
      "work_item_id", "lease", "attempt_id"}``，拒绝/非 pending 返回
      ``{"claimed": False, "reason", ...}``（调用方不派发该题）。
      **不得抛出**：store 错误一律降级为拒绝（reason=store_error:...）。
    * ``after_question(handle, result)`` / ``after_question_failed(handle, msg)``
      ——record **outcome="unknown"**（r1 P0-3：引擎缝隙无 transport 回执，
      response_available 需真 2xx+回执、confirmed_failure 需可识别 provider
      拒绝，均不得臆造）→ attempt=uncertain、work_item=uncertain 清租约：
      claim 永不可再领（JOB-10 不重派发）、C04 视 uncertain 为 resume 而非
      重问；Q07 answer checkpoint 落地后可升级为 result_ready+内容寻址证据。
      记录失败静默记日志（store 对账兜底）。

    身份字段由调用方注入（生产路径 ``--identity-snapshot``=W04 公开导出；
    ``source_binding_version`` 取 1——W04 导出不含该字段，此处显式披露
    （r1 P1-3），待权威版本随导出提供后替换）。``scope``/``scope_id`` 默认
    entity 级（scope_id 回落 entity_id），listing 级由调用方显式传入。
    ``prompt_sha256`` = sha256(``identity_snapshot_sha256|题面文本``)——
    **渲染前代理**，渲染后真实哈希属 transport 层。``run_id`` 为 UTC 时间戳
    派生、``scan_id`` 调用方给定（当前生产构造传 "scan-l02"）。
    """

    def __init__(
        self,
        store: QuickScanWorkStore,
        *,
        entity_id: str,
        run_id: str,
        scan_id: str,
        identity: Dict[str, Any],
        generation: int = 1,
        lease_seconds: float = 600.0,
        routing_fingerprint: str = "d" * 64,
        route_id: str = "cli",
        provider_name: str = "quick-scan-cli",
        model_requested: str = "quick-scan",
        scope: str = "entity",
        scope_id: Optional[str] = None,
        budget_policy: Optional[Dict[str, Any]] = None,
        budget_route: Optional[Dict[str, Any]] = None,
        deadline: Optional[float] = None,
        c06_authority: Optional[Dict[str, Any]] = None,
        scope_by_question: Optional[Dict[str, Dict[str, str]]] = None,
        generation_by_question: Optional[Dict[str, int]] = None,
        routing_fingerprint_by_question: Optional[Dict[str, str]] = None,
        transport_managed: bool = False,
        observation_context: Optional[Dict[str, Any]] = None,
        model_resolution: Optional[Dict[str, Any]] = None,
        external_retrieval: Optional[Dict[str, Any]] = None,
        owner_refresh_session: Optional[Any] = None,
    ) -> None:
        if (budget_policy is None) != (budget_route is None):
            raise ValueError("budget_policy and budget_route must be supplied together")
        self._store = store
        if owner_refresh_session is None:
            self._owner_refresh = None
        else:
            from src.utils.quick_scan_owner_refresh_api import adapt_owner_refresh

            self._owner_refresh = adapt_owner_refresh(owner_refresh_session)
        self._transport_managed = transport_managed
        self._entity_id = entity_id
        self._run_id = run_id
        self._scan_id = scan_id
        self._identity = copy.deepcopy(identity)
        self._generation = generation
        self._lease_seconds = validate_work_lease_seconds(lease_seconds)
        self._routing_fingerprint = routing_fingerprint
        self._route_id = route_id
        self._provider_name = provider_name
        self._model_requested = model_requested

        self._model_resolution = normalize_model_resolution(model_resolution)
        self._scope = scope
        self._scope_id = scope_id or entity_id
        self._budget_policy = copy.deepcopy(budget_policy)
        self._budget_route = copy.deepcopy(budget_route)
        self._deadline = deadline
        self._c06_authority = copy.deepcopy(c06_authority)
        # Q10 complete path: the frozen owner context travels with the run so a
        # durable standard answer can be bound to it before anything is saved.
        self._observation_context = copy.deepcopy(observation_context)
        # Q13: the frozen manifest may bind a question to a different scope or
        # a newer generation than the run default; both stay per-question and
        # never rebind an already-frozen work item.
        self._scope_by_question = copy.deepcopy(scope_by_question or {})
        self._generation_by_question = dict(generation_by_question or {})
        self._routing_fingerprint_by_question = dict(routing_fingerprint_by_question or {})
        self._external_retrieval: dict[str, Any] | None
        if external_retrieval is not None:
            required = {
                "policy",
                "model_policy",
                "question_manifest_sha256",
                "health_store",
                "unknown_reset_cooldown_seconds",
                "rate_limit_cooldown_seconds",
            }
            if (
                not transport_managed
                or not isinstance(external_retrieval, dict)
                or set(external_retrieval) != required
            ):
                raise ValueError(
                    "external retrieval requires the complete transport-managed runtime binding"
                )
            self._external_retrieval = {
                **external_retrieval,
                "model_policy": copy.deepcopy(external_retrieval["model_policy"]),
            }
        else:
            self._external_retrieval = None

    def _registered_research_owner(self) -> "QuickScanOwnerRefreshPort":
        from src.utils.quick_scan_owner_refresh_api import (
            is_owner_refresh_port,
            runtime_projection,
        )

        owner = self._owner_refresh
        if owner is None or not is_owner_refresh_port(owner):
            raise ValueError("original_registered_owner_required")
        if runtime_projection(owner).kind != "approved" or not owner.is_bound_to(self._store):
            raise ValueError("original_registered_owner_required")
        return cast("QuickScanOwnerRefreshPort", owner)

    def registered_research_work(self) -> RegisteredResearchWork:
        """Return the original native approval and a detached route/context snapshot."""
        return RegisteredResearchWork(
            owner=self._registered_research_owner(),
            store=self._store,
            transport_managed=self._transport_managed,
            route_id=self._route_id,
            provider_config_ref=self._provider_name,
            model_requested=self._model_requested,
            model_resolution=copy.deepcopy(self._model_resolution),
            budget_policy=copy.deepcopy(self._budget_policy),
            budget_route=copy.deepcopy(self._budget_route),
            observation_context=copy.deepcopy(self._observation_context),
        )

    def company_scan_task_port(self) -> "CompanyScanTaskPort":
        """Pass the original task-input operations without passing a native work object."""
        from src.utils.quick_scan_company_context import CompanyScanTaskPort

        return CompanyScanTaskPort(self)

    def company_scan_uses_native_search(self, *, recovery_only: bool = False) -> bool:
        """Read current search wiring or the original paid attempt's search provenance."""
        if not recovery_only:
            return self._external_retrieval is None
        owner = self._registered_research_owner()
        from src.utils.quick_scan_owner_refresh_api import runtime_projection

        for entry in runtime_projection(owner).entries.values():
            if entry["kind"] != "work":
                continue
            attempts = self._store.list_attempts(entry["work_item_id"])
            if (
                attempts
                and attempts[-1]["phase"] == "response_available"
                and attempts[-1]["route_id"] == self._route_id
            ):
                return self._store.get_external_context_use(attempts[-1]["attempt_id"]) is None
        return False

    def company_scan_progress(self, question_ids: List[str]) -> dict:
        """Read original registered work for the selected questions in caller order."""
        owner = self._registered_research_owner()
        from src.utils.quick_scan_owner_refresh_api import runtime_projection

        entries = runtime_projection(owner).entries
        work_ids = [entries[qid]["work_item_id"] for qid in question_ids]
        return cast(dict, self._store.company_scan_progress(work_ids))

    def for_approved_company_route(self, route, client):
        """Bind a new facade to an approved ordered route without changing the original."""

        try:
            owner = self._registered_research_owner()
        except ValueError as error:
            raise ValueError("shared_company_original_owner_required") from error
        from src.utils.quick_scan_owner_refresh_api import runtime_projection

        owner_projection = runtime_projection(owner)
        targets = owner_projection.ordered_route_targets
        if targets is None:
            raise ValueError("shared_company_ordered_approval_required")
        binding = (route.get("id"), route.get("provider_config_ref"), route.get("model"))
        target_matches = [
            row
            for row in targets
            if (row["route_id"], row["provider_config_ref"], row["model"]) == binding
        ]
        if len(target_matches) != 1:
            raise ValueError("shared_company_unapproved_route")
        if not owner_projection.recovery_only:
            routing = owner_routing_policy(owner)
            if route not in routing.execution_routes(self._budget_policy):
                raise ValueError("shared_company_unapproved_route")
            routing.assert_provider_model(client.provider_name, client.model)
        target = target_matches[0]
        if (client.provider_name, client.model) != (target["provider"], target["model"]):
            raise ValueError("shared_company_original_client_mismatch")
        route_budget = {
            "route_id": route["id"],
            "provider": route["provider_config_ref"],
            "model_requested": route["model"],
            "quota_group": route["quota_group"],
        }
        bound = QuickScanWorkLifecycle(
            self._store,
            entity_id=self._entity_id,
            run_id=self._run_id,
            scan_id=self._scan_id,
            identity=self._identity,
            generation=self._generation,
            lease_seconds=self._lease_seconds,
            routing_fingerprint=self._routing_fingerprint,
            route_id=route["id"],
            provider_name=route["provider_config_ref"],
            model_requested=route["model"],
            scope=self._scope,
            scope_id=self._scope_id,
            budget_policy=self._budget_policy,
            budget_route=route_budget if self._budget_policy is not None else None,
            deadline=self._deadline,
            c06_authority=self._c06_authority,
            scope_by_question=self._scope_by_question,
            generation_by_question=self._generation_by_question,
            routing_fingerprint_by_question=self._routing_fingerprint_by_question,
            transport_managed=self._transport_managed,
            observation_context=self._observation_context,
            model_resolution=route.get("model_resolution"),
            external_retrieval=self._external_retrieval,
            owner_refresh_session=owner,
        )
        if self._budget_policy is None:
            # A recovery-only owner can identify its original route without
            # obtaining another budget or permission to send.
            bound._budget_route = route_budget
        return bound

    def _dispatch_binding(self, question_id: str) -> tuple[str, str, int]:
        """Resolve one question's frozen scope and generation (Q13).

        A manifest question whose scope cannot be bound (no authoritative
        listing/segment ID) is a bounded refusal — never a silent fall-back to
        entity scope, which would export the wrong scope in the C06 package.
        """
        binding = self._scope_by_question.get(question_id)
        generation = self._generation_by_question.get(question_id, self._generation)
        if binding is None:
            return self._scope, self._scope_id, generation
        scope = binding.get("scope")
        scope_id = binding.get("scope_id")
        if (
            scope not in {"entity", "security", "segment"}
            or not isinstance(scope_id, str)
            or not scope_id
        ):
            raise ValueError(f"question scope binding is unresolved for {question_id}")
        if scope == "entity" and scope_id != self._entity_id:
            raise ValueError("entity scope_id must equal the run entity")
        return scope, scope_id, generation

    def reference_question(self, question: Question):
        return self._owner_refresh.reference(question) if self._owner_refresh is not None else None

    def _owner_work(self, question_id: str) -> tuple[Optional[dict], Optional[dict], Optional[str]]:
        """Gate every action BEFORE attach/hydrate/claim, with old work intact."""
        if self._owner_refresh is None:
            return None, None, None
        session = self._owner_refresh
        snapshot = session.snapshot()
        # This method selects existing local work; it never obtains a POST
        # permit. Current authority is checked by native send admission.
        validate_owner_refresh_session(session)
        action = snapshot.fields[question_id]["decision"]
        if action in {"dispatch_new_work", "dispatch_new_generation"}:
            return None, session.binding(question_id), None
        if action == "resume_existing_work":
            old = session.existing_work(question_id)
            bound = self._store.get_owner_refresh_binding(old["work_item_id"])
            if (
                bound is None
                or bound["binding"]["manifest_raw_sha256"] != snapshot.plan["manifest_raw_sha256"]
                or bound["binding"]["decision_id"] != snapshot.plan["decision_id"]
                or bound["binding"]["subject_key"] != snapshot.plan["subject_key"]
                or bound["binding"]["provider"] != snapshot.plan["provider"]
                or bound["binding"]["model"] != snapshot.plan["model"]
            ):
                return old, None, "resume_original_work_context_required"
            if bound["binding"]["anchor_version"] != snapshot.plan["anchor_version"]:
                try:
                    owner_recovery_authority(session).assert_reactivated_original_binding(
                        question_id, old, bound["binding"], store=self._store
                    )
                except (ValueError, TypeError, KeyError):
                    return old, None, "resume_original_work_context_required"
            if old["status"] == "leased":
                # Exact original owner binding only. Unsent expired leases may
                # become pending; send intent becomes uncertain, never replay.
                self._store.recover_expired(old["work_item_id"])
                old = self._store.get_item(old["work_item_id"])
            if old["status"] != "pending":
                return (
                    old,
                    None,
                    "resume_original_work_delivery_or_reconciliation_required",
                )
            return old, bound["binding"], None
        return None, None, "owner_refresh_" + action

    def before_registered_questions(self, questions):
        """Explicit approved-action batch path; the singleton API is unchanged."""
        from src.utils.quick_scan_owner_refresh_api import is_owner_refresh_port
        from src.utils.quick_scan_result_outbox import canonical_bytes

        owner = self._owner_refresh
        if (
            not self._transport_managed
            or owner is None
            or not is_owner_refresh_port(owner)
            or owner.snapshot().kind != "approved"
            or not owner.is_bound_to(self._store)
        ):
            raise ValueError("owner_batch_original_approved_transport_required")
        if (
            not isinstance(questions, (list, tuple))
            or not 1 <= len(questions) <= 30
            or any(not isinstance(q, Question) or not q.question_id for q in questions)
            or len({q.question_id for q in questions}) != len(questions)
        ):
            raise ValueError("owner_batch_exact_questions_required")
        if self._deadline is not None and time.monotonic() > self._deadline:
            raise ValueError("owner_batch_dispatch_deadline_reached")
        keys = [self.question_pack_group_key(q) for q in questions]
        if len(set(keys)) != 1 or (keys[0][2] == "security" and len(keys) > 1):
            raise ValueError("owner_batch_subject_scope_mismatch")
        entries = owner.snapshot().entries
        for question in questions:
            entry = entries.get(question.question_id)
            if entry is None or entry["kind"] != "work":
                raise ValueError("owner_batch_registered_question_required")
            spec = entry["specification"]
            scope, scope_id, generation = self._dispatch_binding(question.question_id)
            if (
                spec["entity_id"] != self._entity_id
                or (scope, scope_id, generation)
                != (spec["scope"], spec["scope_id"], spec["generation"])
                or spec["question_fingerprint"]
                != hashlib.sha256(question.text.strip().encode("utf-8")).hexdigest()
                or any(
                    canonical_bytes(spec[k]) != canonical_bytes(v)
                    for k, v in self._identity.items()
                    if k in spec
                )
            ):
                raise ValueError("owner_batch_frozen_work_scope_mismatch")
        return owner.claim_registered_question_batch(
            [q.question_id for q in questions],
            run_id=self._run_id,
            scan_id=self._scan_id,
            lease_seconds=self._lease_seconds,
            dispatch_deadline=self._deadline,
        )

    def before_question(self, question: Question) -> Dict[str, Any]:
        # Q09 step3: the time cap stops NEW dispatch only — no claim, no
        # request, and the work item stays pending (already-claimed work
        # keeps settling through its normal after_* path).
        if self._deadline is not None and time.monotonic() > self._deadline:
            logger.warning("时间上限已到，停止新派发")
            return {"claimed": False, "reason": "time_cap_reached"}

        text = question.text.strip()
        question_id = question.question_id or (
            "Q_" + hashlib.sha256(text.encode("utf-8")).hexdigest()[:12].upper()
        )
        fingerprint = hashlib.sha256(text.encode("utf-8")).hexdigest()
        try:
            owner_old, owner_binding, owner_reason = self._owner_work(question_id)
            if owner_reason:
                return {
                    "claimed": False,
                    "reason": owner_reason,
                    **({"work_item_id": owner_old["work_item_id"]} if owner_old else {}),
                }
            scope, scope_id, generation = self._dispatch_binding(question_id)
            if owner_old is not None:
                scope, scope_id, generation = (
                    owner_old["scope"],
                    owner_old["scope_id"],
                    owner_old["generation"],
                )
            row = self._store.create_or_attach(
                entity_id=self._entity_id,
                question_id=question_id,
                generation=generation,
                scope=scope,
                scope_id=scope_id,
                identity_revision=self._identity["identity_revision"],
                source_binding_version=self._identity["source_binding_version"],
                identity_state=self._identity["identity_state"],
                source_binding_ref=self._identity["source_binding_ref"],
                source_binding_refs=list(self._identity["source_binding_refs"]),
                identity_snapshot_sha256=self._identity["identity_snapshot_sha256"],
                question_fingerprint=fingerprint,
                routing_fingerprint=(
                    self._routing_fingerprint_by_question.get(
                        question_id, self._routing_fingerprint
                    )
                    if owner_old is None
                    else owner_old["routing_fingerprint"]
                ),
                run_id=self._run_id,
                scan_id=self._scan_id,
                owner_refresh_binding=owner_binding,
            )
            work_item_id = row["work_item_id"]
            if row["status"] == "leased":
                # Recover only the exact immutable work identity we attached.
                # The store atomically leaves a live lease untouched and turns
                # a prior send intent into uncertain, never a replay permit.
                # External paid/unknown HTTPs are rechecked by their journal
                # before any later model/search dispatch.
                self._store.recover_expired(work_item_id)
            lease = self._store.claim(work_item_id, lease_seconds=self._lease_seconds)
        except Exception as exc:  # noqa: BLE001 - store refusals degrade to skip
            diagnostic = record_execution_failure(
                logger,
                exc,
                stage="question.claim",
                references={"question_id": question_id},
                refusal_code="work_claim_refused",
            )
            return {
                "claimed": False,
                "reason": _claim_refusal_reason("store_error", diagnostic),
                "failure_diagnostic": diagnostic,
            }
        if lease is None:
            logger.warning("work item %s 非 pending，本题不派发", work_item_id)
            return {
                "claimed": False,
                "reason": "work_item_not_pending",
                "work_item_id": work_item_id,
            }
        if self._transport_managed:
            return {
                "claimed": True,
                "reason": "claimed",
                "work_item_id": work_item_id,
                "lease": lease,
            }
        prompt_sha = hashlib.sha256(
            (self._identity.get("identity_snapshot_sha256", "") + "|" + text).encode("utf-8")
        ).hexdigest()
        # Mirror the transport's request-identity derivation exactly: the key
        # must be unique per (work_item + frozen request inputs) — the store
        # rejects a key already used by another work item (r1 fix: scope must
        # be part of uniqueness, so include work_item_id like the transport).
        request_cache_key = (
            "REQ_"
            + hashlib.sha256(
                json.dumps(
                    {
                        "work_item_id": work_item_id,
                        "route_id": self._route_id,
                        "provider": self._provider_name,
                        "model_requested": self._model_requested,
                        "prompt_sha256": prompt_sha,
                    },
                    sort_keys=True,
                    separators=(",", ":"),
                ).encode("utf-8")
            ).hexdigest()
        )
        try:
            attempt = self._store.prepare_attempt(
                work_item_id,
                lease,
                route_id=self._route_id,
                provider=self._provider_name,
                model_requested=self._model_requested,
                request_cache_key=request_cache_key,
                prompt_sha256=prompt_sha,
                model_resolution=self._model_resolution,
            )
            # P0-3: commit send intent before dispatch (transport semantics:
            # prepare -> mark_send_intent -> record outcome). Budget policy and
            # route are supplied together (Q09 wiring seam); both None keeps
            # the Q06 probe semantics (no work-side reserve at mark time —
            # bind_quick_scan_budget's dispatch-time reserve still covers the
            # actual HTTP call).
            self._store.mark_send_intent(
                work_item_id,
                lease,
                attempt["attempt_id"],
                budget_policy=self._budget_policy,
                budget_route=self._budget_route,
            )
        except Exception as exc:  # noqa: BLE001
            diagnostic = record_execution_failure(
                logger,
                exc,
                stage="question.prepare_intent",
                references={"question_id": question_id, "work_item_id": work_item_id},
                refusal_code="attempt_intent_failed",
            )
            return {
                "claimed": False,
                "reason": _claim_refusal_reason("attempt_intent_failed", diagnostic),
                "failure_diagnostic": diagnostic,
                "work_item_id": work_item_id,
            }
        return {
            "claimed": True,
            "reason": "claimed",
            "work_item_id": work_item_id,
            "lease": lease,
            "attempt_id": attempt["attempt_id"],
        }

    def hydrate_question(self, question: Question) -> Optional[Dict[str, Any]]:
        """Restore the exact saved answer. Only absence permits the engine to claim."""
        text = question.text.strip()
        question_id = question.question_id or (
            "Q_" + hashlib.sha256(text.encode("utf-8")).hexdigest()[:12].upper()
        )
        fingerprint = hashlib.sha256(text.encode("utf-8")).hexdigest()
        references = {"question_id": question_id, "run_id": self._run_id}
        try:
            if self._owner_refresh is not None:
                if runtime_projection(self._owner_refresh).kind == "approved":
                    recovery = owner_recovery_authority(self._owner_refresh)
                    checkpoint = recovery.restore_registered_checkpoint(question, store=self._store)
                    if checkpoint is None:
                        return None
                    references.update(
                        work_item_id=checkpoint["work_item_id"],
                        work_attempt_id=checkpoint["attempt_id"],
                    )
                    row = self._store.get_item(checkpoint["work_item_id"])
                else:
                    return None
            else:
                checkpoint = None
            if self._owner_refresh is None:
                scope, scope_id, generation = self._dispatch_binding(question_id)
                row = self._store.create_or_attach(
                    entity_id=self._entity_id,
                    question_id=question_id,
                    generation=generation,
                    scope=scope,
                    scope_id=scope_id,
                    identity_revision=self._identity["identity_revision"],
                    source_binding_version=self._identity["source_binding_version"],
                    identity_state=self._identity["identity_state"],
                    source_binding_ref=self._identity["source_binding_ref"],
                    source_binding_refs=list(self._identity["source_binding_refs"]),
                    identity_snapshot_sha256=self._identity["identity_snapshot_sha256"],
                    question_fingerprint=fingerprint,
                    routing_fingerprint=self._routing_fingerprint_by_question.get(
                        question_id, self._routing_fingerprint
                    ),
                    run_id=self._run_id,
                    scan_id=self._scan_id,
                )
                references["work_item_id"] = row["work_item_id"]
                checkpoint = self._store.get_answer_checkpoint(
                    row["work_item_id"], for_recovery=True
                )
            if checkpoint is None:
                return None
            references["work_attempt_id"] = checkpoint["attempt_id"]
            if checkpoint.get("checkpoint_schema_version") == 2:
                # Restore from the actual response owner, not the compact
                # generic search fields that deliberately differ from native.
                import copy

                from src.utils.quick_scan_work_transport import (
                    project_quick_scan_search,
                )

                original = self._store.get_attempt_response(checkpoint["attempt_id"])
                use = self._store.get_external_context_use(checkpoint["attempt_id"])
                if original is None or use is None:
                    raise ProcessingError(message="external_checkpoint_runtime_owner_missing")
                execution = copy.deepcopy(original["receipt"])
                if "native_search_events" not in original:
                    raise ProcessingError(message="external_checkpoint_native_events_missing")
                execution["web_search_calls"] = copy.deepcopy(original["native_search_events"])
                execution["external_context_use"] = use["proof"]
                execution["work_transport"] = {
                    "work_attempt_id": checkpoint["attempt_id"],
                    "final_receipt": copy.deepcopy(original["receipt"]),
                }
                project_quick_scan_search(
                    execution, work_store=self._store, work_item_id=row["work_item_id"]
                )
                checkpoint = {**checkpoint, "external_execution_metadata": execution}
        except (NativeCheckpointReadError, SQLiteError, ProcessingError) as error:
            diagnostic = _record_checkpoint_failure(error, **references)
            raise CheckpointUnavailable(diagnostic) from error
        logger.info("Q07 水合已存检查点（%s）", question_id)
        return dict(checkpoint)

    def _seal_delivery(self, work_item_id: str) -> None:
        """Q10: settle a freshly persisted checkpoint into a sealed C06 package
        or a durable block (authority/fields the adapter refuses to invent).

        Never raises: the checkpoint stays ``result_ready`` either way and the
        public ``--seal-deliveries`` entry re-runs this with zero model calls.
        """
        try:
            from src.utils.quick_scan_delivery_seal import seal_result_delivery

            outcome = seal_result_delivery(self._store, work_item_id, authority=self._c06_authority)
            logger.info("Q10 检查点落定 → %s（%s）", outcome["action"], work_item_id)
        except Exception as exc:  # noqa: BLE001 - a seal gap must not lose the answer
            log_caught_failure(
                logger,
                exc,
                logging.ERROR,
                "检查点封存未完成（%s）——交由 --seal-deliveries 补封",
                exc,
            )

    def seal_saved_delivery(self, work_item_id: str) -> None:
        """Resume sealing a saved original answer without dispatch or a new lease."""
        owner = self._registered_research_owner()
        if not any(
            entry["kind"] == "work" and entry["work_item_id"] == work_item_id
            for entry in owner.snapshot().entries.values()
        ):
            raise ValueError("original_registered_work_required")
        self._seal_delivery(work_item_id)

    def dispatch_context(self, handle: Dict[str, Any], *, research_budget_managed: bool = False):
        """Bind the claimed logical item; each actual POST owns its own attempt."""
        from contextlib import ExitStack, nullcontext

        from src.utils.quick_scan_work_transport import (
            bind_quick_scan_route,
            bind_quick_scan_work,
        )

        if type(research_budget_managed) is not bool:
            raise ValueError("research_budget_managed must be a boolean")
        if research_budget_managed:
            try:
                self._registered_research_owner()
            except ValueError as error:
                raise ValueError("research_dispatch_original_owner_budget_required") from error
            if (
                not self._transport_managed
                or self._budget_policy is None
                or self._budget_route is None
            ):
                raise ValueError("research_dispatch_original_owner_budget_required")
        if not self._transport_managed:
            return nullcontext()
        context = ExitStack()
        try:
            if (
                self._observation_context is not None
                and self._observation_context.get("schema")
                == "stockqa.quick_scan_observation_context/2.0.0"
            ):
                self._store.freeze_observation_context_before_send(
                    handle["work_item_id"],
                    handle["lease"],
                    cast(Dict[str, Any], self._work_observation_context(handle["work_item_id"])),
                )
                if self._owner_refresh is None:
                    raise ProcessingError(message="subject_dispatch_owner_session_required")
                from src.utils.quick_scan_work_transport import (
                    bind_subject_dispatch_registrar,
                )

                context.enter_context(
                    bind_subject_dispatch_registrar(self._owner_refresh.register_subject_dispatch)
                )
            if self._owner_refresh is not None:
                from src.utils.quick_scan_work_transport import bind_owner_refresh_guard

                # Context binding does not consume a physical permit. Models,
                # external search and MCP still authenticate at native intent.
                validate_owner_refresh_session(self._owner_refresh)
                context.enter_context(bind_owner_refresh_guard(self._owner_refresh))
                context.enter_context(
                    _owner_analysis_scope(owner_input_sources(self._owner_refresh))
                )
            budget_authority = (
                WorkBudgetAuthority.LEASE
                if self._budget_policy is not None and not research_budget_managed
                else WorkBudgetAuthority.TRANSPORT
            )
            context.enter_context(
                bind_quick_scan_work(
                    self._store,
                    handle["work_item_id"],
                    handle["lease"],
                    budget_authority=budget_authority,
                )
            )
            context.enter_context(
                bind_quick_scan_route(
                    route_id=self._route_id,
                    provider=self._provider_name,
                    model_requested=self._model_requested,
                    model_resolution=self._model_resolution,
                    quota_group=(
                        (self._budget_route or {}).get("quota_group")
                        if research_budget_managed
                        else None
                    ),
                )
            )
            if self._external_retrieval is not None:
                from src.utils.quick_scan_external_context import (
                    retrieve_external_question_context,
                )
                from src.utils.quick_scan_work_transport import (
                    bind_external_question_context,
                )

                runtime = self._external_retrieval
                retrieved = retrieve_external_question_context(
                    self._store, handle["work_item_id"], handle["lease"], **runtime
                )
                context.enter_context(
                    bind_external_question_context(
                        self._store,
                        handle["work_item_id"],
                        handle["lease"],
                        runtime["policy"],
                        [record["operation_id"] for record in retrieved["retrievals"]],
                        question_manifest_sha256=runtime["question_manifest_sha256"],
                    )
                )
            return context
        except Exception as error:
            # Construction can fail before QAEngine enters the returned stack.
            # Always restore the work/route context and report a bounded error.
            context.close()
            if self._external_retrieval is not None:
                from src.utils.quick_scan_external_context import (
                    ExternalRetrievalBlocked,
                )

                reason = (
                    error.reason
                    if isinstance(error, ExternalRetrievalBlocked)
                    else type(error).__name__
                )
                raise ProcessingError(message="external_retrieval_blocked:" + reason) from error
            raise

    def assert_question_pack_ready(self, questions: List[Question]) -> None:
        """Admit original native session or its existing approved-action composition."""
        from src.utils.quick_scan_owner_refresh_api import is_owner_refresh_port
        from src.utils.quick_scan_result_outbox import canonical_sha256

        owner = self._owner_refresh
        context = self._observation_context
        snapshot = owner.snapshot() if owner is not None and is_owner_refresh_port(owner) else None
        if (
            not self._transport_managed
            or not isinstance(self._store, QuickScanWorkStore)
            or snapshot is None
            or owner is None
            or not owner.is_bound_to(self._store)
            or not isinstance(context, dict)
            or context.get("schema") != "stockqa.quick_scan_observation_context/2.0.0"
            or not isinstance(snapshot.observation_context, dict)
            or canonical_sha256(context) != canonical_sha256(snapshot.observation_context)
            or self._external_retrieval is not None
        ):
            raise ValueError("question_pack_native_owner_transport_required")
        # Readiness validates frozen scope and question identity only. The
        # transport authenticates current permission before its atomic intent.
        validate_owner_refresh_session(owner)
        for question in questions:
            self.question_pack_group_key(question)

    def question_pack_group_key(self, question: Question) -> tuple:
        """Use frozen original subject identity; never infer scope from the company name."""
        if not isinstance(question, Question) or not question.question_id:
            raise ValueError("question_pack_stable_question_required")
        context = self._observation_context or {}
        row = context.get("questions", {}).get(question.question_id) or {}
        binding = row.get("subject_binding") or {}
        subject = binding.get("subject_ref") or {}
        scope, scope_id, _ = self._dispatch_binding(question.question_id)
        perimeter = subject.get("perimeter_sha256")
        if (
            binding.get("protocol") != "stockqa.subject_context/1.0.0"
            or subject.get("entity_id") != self._entity_id
            or subject.get("scope") != scope
            or subject.get("scope_id") != scope_id
            or not isinstance(perimeter, str)
            or re.fullmatch(r"[0-9a-f]{64}", perimeter) is None
            or self._owner_refresh is None
            or perimeter != self._owner_refresh.snapshot().plan.get("perimeter_sha256")
            or question.question_id not in self._owner_refresh.snapshot().fields
            or hashlib.sha256(question.text.strip().encode("utf-8")).hexdigest()
            != row.get("work_prompt_sha256")
        ):
            raise ValueError("question_pack_frozen_subject_mismatch")
        return (
            self._entity_id,
            question.metadata.get("company_name"),
            scope,
            scope_id,
            perimeter,
        )

    def _work_observation_context(self, work_item_id: str) -> Optional[Dict[str, Any]]:
        """Keep a resumed work's immutable context; only run attribution may differ.

        A new execution envelope is not a new logical question. Subject,
        contract and context validators still apply before any reuse. Current
        owner permission stays at the original pre-dispatch/POST boundaries,
        not after an authorized response when persisting its valid receipt.
        Never overwrite the old binding or use this to retry an unresolved send.
        """
        current = self._observation_context
        if current is None or not isinstance(self._store, QuickScanWorkStore):
            return current
        frozen = self._store.get_observation_context(work_item_id)
        if frozen is None:
            return current
        from src.utils.quick_scan_result_outbox import canonical_sha256

        original = cast(Dict[str, Any], frozen["context"])
        if canonical_sha256(current) == frozen["context_sha256"]:
            return original
        complete = isinstance(self._c06_authority, dict) and self._c06_authority.get(
            "schema_version"
        ) in {"2.0.0", "3.0.0"}
        if (
            not complete
            or not self._transport_managed
            or self._external_retrieval is not None
            or current.get("schema") != "stockqa.quick_scan_observation_context/2.0.0"
            or original.get("schema") != "stockqa.quick_scan_observation_context/2.0.0"
        ):
            raise ValueError("resume_original_context_requires_native_c06")
        from src.utils.quick_scan_observation_context import (
            bind_context_to_work_item,
            validate_resumed_context_compatibility,
        )

        item = self._store.get_item(work_item_id)
        question_id = item["question_id"]
        validate_resumed_context_compatibility(
            original,
            current,
            original_sha256=frozen["context_sha256"],
            current_sha256=canonical_sha256(current),
        )
        for document in (original, current):
            bind_context_to_work_item(document, work_item=item, question_id=question_id)
        return original

    def dispatch_question_pack_context(self, handles: List[Dict[str, Any]]):
        """Freeze every original question, then bind one group with no single-work binding."""
        from contextlib import ExitStack

        from src.utils.quick_scan_work_transport import (
            bind_owner_refresh_guard,
            bind_quick_scan_question_pack,
            bind_quick_scan_route,
            bind_subject_dispatch_registrar,
        )

        if not isinstance(handles, list) or not 1 <= len(handles) <= 30:
            raise ValueError("question_pack_handles_count_invalid")
        if any(not isinstance(h, dict) or h.get("claimed") is not True for h in handles):
            raise ValueError("question_pack_claimed_handles_required")
        questions = []
        for handle in handles:
            item = self._store.get_item(handle["work_item_id"])
            qid = item["question_id"]
            row = (self._observation_context or {}).get("questions", {}).get(qid) or {}
            contract = (row.get("subject_binding") or {}).get("question_contract") or {}
            questions.append(Question(text=contract.get("prompt") or "", question_id=qid))
        self.assert_question_pack_ready(questions)
        keys = [self.question_pack_group_key(q) for q in questions]
        if len(set(keys)) != 1 or (keys[0][2] == "security" and len(keys) > 1):
            raise ValueError("question_pack_subject_scope_mismatch")
        # assert_question_pack_ready above verifies these exact owner/context values.
        owner_refresh = self._owner_refresh
        if owner_refresh is None:
            raise ValueError("question_pack_native_owner_transport_required")
        context = ExitStack()
        try:
            for handle in handles:
                self._store.freeze_observation_context_before_send(
                    handle["work_item_id"],
                    handle["lease"],
                    cast(Dict[str, Any], self._work_observation_context(handle["work_item_id"])),
                )
            # Binding context does not reserve or send a request. Every actual
            # model permit still checks current permission before send intent.
            validate_owner_refresh_session(owner_refresh)
            context.enter_context(bind_owner_refresh_guard(owner_refresh))
            context.enter_context(_owner_analysis_scope(owner_input_sources(owner_refresh)))
            context.enter_context(
                bind_subject_dispatch_registrar(owner_refresh.register_subject_dispatch)
            )
            context.enter_context(
                bind_quick_scan_question_pack(
                    self._store, tuple((h["work_item_id"], h["lease"]) for h in handles)
                )
            )
            context.enter_context(
                bind_quick_scan_route(
                    route_id=self._route_id,
                    provider=self._provider_name,
                    model_requested=self._model_requested,
                    model_resolution=self._model_resolution,
                    quota_group=(self._budget_route or {}).get("quota_group"),
                )
            )
            return context
        except Exception:
            context.close()
            raise

    def project_question_pack_failure(self, execution: Dict[str, Any]) -> Dict[str, Any]:
        """Project verified transport facts for rejected members of a real pack."""
        from src.utils.quick_scan_work_transport import (
            project_question_pack_transport,
            project_quick_scan_search,
        )

        project_question_pack_transport(execution)
        original = execution["work_transport"]["final_receipt"]
        search = project_quick_scan_search(original)
        return {
            "model_requested": original.get("requested_model"),
            "actual_model": original.get("actual_model"),
            "request_id": original.get("request_id"),
            "response_id": original.get("response_id"),
            "search_status": search.get("search_status"),
            "search_receipt_id": search.get("search_receipt_id"),
        }

    def assert_question_skip_terminal(self, question: Question, handle: Dict[str, Any]) -> bool:
        """Skip an original FAILED item only; never claim, renew or reclassify it."""
        from src.utils.quick_scan_result_outbox import canonical_sha256
        from src.utils.quick_scan_work_store import WorkConflictError

        if (
            not isinstance(self._c06_authority, dict)
            or self._c06_authority.get("schema_version") not in {"2.0.0", "3.0.0"}
            or not isinstance(question, Question)
            or not question.question_id
            or not isinstance(handle, dict)
            or handle.get("claimed") is not False
            or not isinstance(handle.get("work_item_id"), str)
        ):
            raise ValueError("question_skip_terminal_not_supported")
        self.assert_question_pack_ready([question])
        owner = self._owner_refresh
        if owner is None:
            raise ValueError("question_skip_terminal_owner_required")
        qid = question.question_id
        wid = handle["work_item_id"]
        # Pure reads only: _owner_work is not called because its normal
        # dispatch path can recover another projected expired lease.
        owner_snapshot = owner.snapshot()
        resuming = owner_snapshot.fields[qid]["decision"] == "resume_existing_work"
        expected_binding = None
        if resuming:
            selected = owner.existing_work(qid)
            if (
                selected is None
                or selected["work_item_id"] != wid
                or selected["status"] != "failed"
            ):
                raise WorkConflictError("question_skip_terminal_owner_selection_mismatch")
        else:
            expected_binding = owner.binding(qid)
            if expected_binding is None:
                raise WorkConflictError("question_skip_terminal_registered_work_required")
        scope, scope_id, generation = self._dispatch_binding(qid)
        subject_binding = (
            (self._observation_context or {}).get("questions", {}).get(qid, {}) or {}
        ).get("subject_binding")
        evidence = self._store.inspect_question_skip_terminal(
            wid,
            question_id=qid,
            entity_id=self._entity_id,
            scope=scope,
            scope_id=scope_id,
            generation=generation,
            identity=self._identity,
            question_fingerprint=hashlib.sha256(question.text.strip().encode("utf-8")).hexdigest(),
            subject_binding=subject_binding if isinstance(subject_binding, dict) else {},
        )
        item = evidence["item"]
        bound = evidence["owner_binding"]
        if expected_binding is not None and canonical_sha256(bound["binding"]) != canonical_sha256(
            expected_binding
        ):
            raise WorkConflictError("question_skip_terminal_registered_binding_mismatch")
        if resuming:
            if any(
                bound["binding"].get(key) != owner_snapshot.plan.get(key)
                for key in (
                    "manifest_raw_sha256",
                    "decision_id",
                    "subject_key",
                    "provider",
                    "model",
                    "perimeter_sha256",
                    "information_cutoff",
                )
            ):
                raise WorkConflictError("question_skip_terminal_original_owner_context_changed")
            if bound["binding"]["anchor_version"] != owner_snapshot.plan["anchor_version"]:
                owner_recovery_authority(owner).assert_reactivated_original_binding(
                    qid, dict(item), bound["binding"], store=self._store
                )
        self.assert_question_pack_ready([question])
        return True

    def assert_question_pack_terminal(
        self, handles: List[Dict[str, Any]], failures: Dict[str, str]
    ) -> bool:
        """Validate a durable pack through the WorkStore's public operation."""
        allowed = {"invalid_question", "missing_question", "answer_generator_rejected_member"}
        if (
            not isinstance(self._c06_authority, dict)
            or self._c06_authority.get("schema_version") not in {"2.0.0", "3.0.0"}
            or not isinstance(handles, list)
            or not handles
            or not failures
            or not set(failures.values()) <= allowed
        ):
            raise ValueError("question_pack_terminal_proof_not_supported")
        context_questions = (self._observation_context or {}).get("questions", {})
        question_ids = set(context_questions)
        question_ids.update(self._scope_by_question)
        question_ids.update(self._generation_by_question)
        expected_bindings = {
            question_id: self._dispatch_binding(question_id) for question_id in question_ids
        }
        verified_question_ids = self._store.assert_question_pack_terminal_persistence(
            handles,
            failures,
            entity_id=self._entity_id,
            expected_bindings=expected_bindings,
        )
        questions = []
        for question_id in verified_question_ids:
            row = context_questions.get(question_id) or {}
            questions.append(
                Question(
                    text=(row.get("subject_binding") or {})
                    .get("question_contract", {})
                    .get("prompt")
                    or "",
                    question_id=question_id,
                )
            )
        self.assert_question_pack_ready(questions)  # original live owner/context check
        return True

    def _standard_transport(self, description: str) -> tuple[str, Optional[Dict[str, Any]]]:
        """Split one model description into (compact description, standard body).

        Explicit standard-answer transport: while the run carries the frozen
        observation context, a description shaped like a standard answer MUST
        be a complete body — the caller persists it verbatim (never truncated)
        and the compact checkpoint keeps only its summary. Prose that is not a
        standard body keeps historical compact handling only for generic QA.
        Complete C06 authority 2/3 rejects it during preflight before saving.
        """
        from src.utils.quick_scan_observation_context import (
            split_standard_answer_transport,
        )

        if self._observation_context is None:
            return description, None
        return split_standard_answer_transport(description)

    def _preflight_standard_answer(
        self,
        payload: Dict[str, Any],
        receipt: Dict[str, Any],
        standard_body: Optional[Dict[str, Any]],
        *,
        search_projection: Optional[Dict[str, Any]] = None,
        observation_context: Optional[Dict[str, Any]] = None,
    ) -> None:
        """Run the complete standard-answer contract BEFORE any state is written."""
        complete_transport = isinstance(self._c06_authority, dict) and self._c06_authority.get(
            "schema_version"
        ) in {"2.0.0", "3.0.0"}
        if self._observation_context is None:
            if complete_transport:
                raise ValueError("complete C06 execution requires its frozen observation context")
            return
        from src.utils.quick_scan_observation_context import (
            frozen_question_contract,
            validate_context_document,
            validate_standard_answer,
        )
        from src.utils.quick_scan_result_outbox import canonical_sha256

        document = self._observation_context if observation_context is None else observation_context
        context = validate_context_document(
            document,
            expected_sha256=canonical_sha256(document),
        )
        question_id = payload.get("question_id")
        if question_id not in context["questions"]:
            raise ValueError("standard answer question is absent from the frozen context")
        if standard_body is None:
            if complete_transport:
                raise ValueError("complete C06 execution requires a full standard answer")
            return
        validate_standard_answer(
            standard_body,
            metadata=context["questions"][question_id]["metadata"],
            question_contract=frozen_question_contract(context["questions"][question_id]),
            normalized_answer=payload,
            source_urls=list(
                (receipt if search_projection is None else search_projection).get("source_urls")
                or []
            ),
        )

    def _save_transport_checkpoint(self, handle: Dict[str, Any], result: Any) -> None:
        """Save only the transport's final successful attempt; never record it twice."""
        try:
            from src.core.models import execution_receipt_for_checkpoint

            answer = getattr(result, "answer", None)
            metadata = getattr(answer, "metadata", None)
            metadata = metadata if isinstance(metadata, dict) else {}
            execution = metadata.get("execution")
            execution = execution if isinstance(execution, dict) else {}
            transport = execution.get("work_transport")
            if not isinstance(transport, dict):
                raise ValueError("missing authoritative transport binding")
            attempt_id = transport.get("work_attempt_id")
            receipt = execution_receipt_for_checkpoint(
                metadata, work_store=self._store, work_item_id=handle["work_item_id"]
            )
            if not isinstance(attempt_id, str) or receipt is None:
                raise ValueError("missing final successful transport receipt")
            from src.utils.quick_scan_work_transport import (
                project_quick_scan_answer_sources,
            )

            search_projection = project_quick_scan_answer_sources(
                execution, work_store=self._store, work_item_id=handle["work_item_id"]
            )
            description, standard_body = self._standard_transport(getattr(answer, "text", ""))
            payload = {
                "entity_id": self._entity_id,
                "question_id": getattr(getattr(result, "question", None), "question_id", None),
                "status": getattr(answer, "status", None),
                "score": getattr(answer, "score", None),
                "description": description,
            }
            _preflight_checkpoint(payload, receipt, search_projection=search_projection)
            observation_context = self._work_observation_context(handle["work_item_id"])
            self._preflight_standard_answer(
                payload,
                receipt,
                standard_body,
                search_projection=search_projection,
                observation_context=observation_context,
            )
            # Store checks same work/lease/model/request/hash and successful
            # phase atomically. A forged final ID or receipt cannot save.
            self._store.save_answer_checkpoint(
                handle["work_item_id"],
                handle["lease"],
                attempt_id,
                answer=payload,
                execution_receipt=receipt,
                observation_context=observation_context,
                standard_answer=standard_body,
                _recovery_session=(
                    self._owner_refresh
                    if self._owner_refresh is not None
                    and self._owner_refresh.snapshot().recovery_only
                    else None
                ),
                external_context_use=(
                    None
                    if search_projection is None
                    else search_projection.get("external_context_use")
                ),
            )
            self._seal_delivery(handle["work_item_id"])
        except Exception as exc:  # noqa: BLE001 - retain authoritative transport state
            log_caught_failure(
                logger, exc, logging.WARNING, "transport checkpoint 拒绝（%s）——原请求状态保留", exc
            )
            raise ProcessingError("快扫答案未能保存检查点；请恢复或核对本次回执") from exc

    def after_question(self, handle: Dict[str, Any], result: Any) -> None:
        if self._transport_managed:
            self._save_transport_checkpoint(handle, result)
            return
        # Q07 layering (r2 P2-r2-1: no absolute claims): with a
        # checkpoint-quality receipt the store closes the attempt
        # (response_available) and persists the answer. EVERY deterministic
        # input precondition is pre-checked before any state is recorded
        # (verified identity, answer shape/I05, the route this attempt
        # prepared, plus the full save input surface via _preflight); the
        # non-preflightable window after a committed record (crash / lease
        # race / DB error) is never double-recorded and is handed to lease
        # recovery. Anything less stays on the Q06 honest-unknown path
        # (no fabricated success).
        if result is not None and self._identity.get("identity_state") == "verified":
            receipt = None
            answer_payload = None
            standard_body: Optional[Dict[str, Any]] = None
            try:
                from src.core.models import execution_receipt_for_checkpoint

                receipt = execution_receipt_for_checkpoint(
                    getattr(getattr(result, "answer", None), "metadata", None)
                )
                question_id = getattr(getattr(result, "question", None), "question_id", None)
                answer = getattr(result, "answer", None)
                if receipt is not None and question_id and answer is not None:
                    status = getattr(answer, "status", None)
                    score = getattr(answer, "score", None)
                    receipt_provider = receipt.get("provider")
                    receipt_protocol = receipt.get("search_protocol")
                    receipt_requested = receipt.get("requested_model")
                    shape_ok = (
                        status in REUSABLE_ANSWER_STATUSES
                        and (
                            type(score) is int and 1 <= score <= 10
                            if status == "scored"
                            else score is None
                        )
                        and isinstance(receipt_provider, str)
                        and isinstance(receipt_protocol, str)
                        and isinstance(receipt_requested, str)
                        and model_resolution_allowed(
                            receipt_provider,
                            receipt_protocol,
                            receipt_requested,
                            receipt.get("actual_model"),
                            self._model_resolution,
                        )
                    )
                    if shape_ok:
                        description, standard_body = self._standard_transport(
                            getattr(answer, "text", "")
                        )
                        answer_payload = {
                            "entity_id": self._entity_id,
                            "question_id": question_id,
                            "status": status,
                            "score": score,
                            "description": description,
                        }
            except Exception as exc:  # noqa: BLE001
                if isinstance(self._c06_authority, dict) and self._c06_authority.get(
                    "schema_version"
                ) in {"2.0.0", "3.0.0"}:
                    raise ProcessingError("完整 C06 答案未通过检查点预检；原请求回执保留") from exc
                logger.debug("checkpoint receipt build skipped (%s)", exc)
            if receipt is not None and answer_payload is not None:
                # r1 P1-1: the FULL deterministic save surface runs first, with
                # zero state recorded — a rejected input falls back to the
                # honest-unknown path instead of stranding the attempt between
                # response_available and a missing checkpoint.
                try:
                    _preflight_checkpoint(answer_payload, receipt)
                    self._preflight_standard_answer(answer_payload, receipt, standard_body)
                except ValueError as exc:
                    if isinstance(self._c06_authority, dict) and self._c06_authority.get(
                        "schema_version"
                    ) in {"2.0.0", "3.0.0"}:
                        raise ProcessingError(
                            "完整 C06 答案未通过检查点预检；原请求回执保留"
                        ) from exc
                    log_caught_failure(
                        logger,
                        exc,
                        logging.WARNING,
                        "检查点预检拒绝（%s）——零状态降级为诚实 unknown",
                        exc,
                    )
                    receipt = None
            if receipt is not None and answer_payload is not None:
                recorded = False
                try:
                    from src.utils.quick_scan_work_store import (
                        quick_scan_receipt_sha256,
                    )

                    receipt_sha256 = quick_scan_receipt_sha256(receipt)
                    self._store.record_attempt_outcome(
                        handle["work_item_id"],
                        handle["lease"],
                        handle["attempt_id"],
                        outcome="response_available",
                        receipt_sha256=receipt_sha256,
                        http_status_code=receipt["http_status_code"],
                        request_id=receipt.get("request_id"),
                        execution_receipt=receipt,
                    )
                    recorded = True
                    self._store.save_answer_checkpoint(
                        handle["work_item_id"],
                        handle["lease"],
                        handle["attempt_id"],
                        answer=answer_payload,
                        execution_receipt=receipt,
                        observation_context=self._observation_context,
                        standard_answer=standard_body,
                    )
                    logger.info("Q07 检查点已存（%s）", answer_payload["question_id"])
                    self._seal_delivery(handle["work_item_id"])
                    return
                except Exception as exc:  # noqa: BLE001
                    if recorded:
                        # phase already committed to response_available: never
                        # double-record; lease recovery owns the rest.
                        log_caught_failure(
                            logger,
                            exc,
                            logging.ERROR,
                            "检查点已收执但保存异常（%s）——交由恢复流程",
                            exc,
                        )
                        return
                    log_caught_failure(
                        logger,
                        exc,
                        logging.WARNING,
                        "收执记录未完成（%s）——降级为诚实 unknown",
                        exc,
                    )
        try:
            # P0-3/r1: response_available requires a REAL transport receipt +
            # 2xx (store rejects fabrication); at the engine seam without a
            # checkpoint-quality receipt the honest outcome is "unknown" ->
            # attempt phase uncertain, work_item->uncertain (lease cleared:
            # claim can never re-dispatch it; C04 treats uncertain as resume,
            # not a fresh dispatch).
            self._store.record_attempt_outcome(
                handle["work_item_id"],
                handle["lease"],
                handle["attempt_id"],
                outcome="unknown",
            )
        except Exception as exc:  # noqa: BLE001 - 记录失败交由 store 对账兜底
            log_caught_failure(logger, exc, logging.ERROR, "record_attempt_outcome 失败（%s）", exc)

    def after_question_failed(self, handle: Dict[str, Any], error_message: Any) -> None:
        if self._transport_managed:
            for current in iter_exception_chain(error_message):
                if isinstance(current, UncertainTransportOutcome):
                    return  # Retain explicit original transport evidence, even before DB receipt.
            # Only deterministic pack-member parse failures finish logical
            # work. Generic processing/DB/timeout errors remain recoverable;
            # the existence of a 2xx alone never declares the answer invalid.
            if isinstance(error_message, str) and error_message in {
                "missing_question",
                "invalid_question",
                "answer_generator_rejected_member",
            }:
                from src.utils.quick_scan_work_store import (
                    LeaseFencedError,
                    WorkConflictError,
                )

                attempts = self._store.list_attempts(handle["work_item_id"])
                if attempts:
                    try:
                        self._store.fail_received_without_answer(
                            handle["work_item_id"],
                            handle["lease"],
                            attempts[-1]["attempt_id"],
                            reason_code=error_message,
                        )
                    except (ValueError, WorkConflictError, LeaseFencedError) as source_error:
                        log_caught_failure(
                            logger,
                            source_error,
                            logging.WARNING,
                            "Received member could not finish under its current lease; native recovery remains required",
                        )
                return
            try:
                # A renderer/provider may fail before begin creates an attempt.
                # The original owner alone proves whether this exact live lease
                # is unsent; real send/response/unknown evidence rejects release.
                self._store.release_unsent(handle["work_item_id"], handle["lease"])
            except Exception as cleanup_error:
                # Record the local failure separately. The owner retains the
                # original lease and any physical outcome for recovery.
                record_execution_failure(
                    logger,
                    cleanup_error,
                    stage="owner.local.unsent.release",
                    references={
                        "work_item_id": handle.get("work_item_id"),
                        "work_attempt_id": handle.get("attempt_id"),
                    },
                    explains_invocation=False,
                )
            return
        try:
            # P0-3: confirmed_failure requires a recognized provider refusal
            # (store rejects unclassified failures); without transport evidence
            # the honest outcome is "unknown" as well.
            self._store.record_attempt_outcome(
                handle["work_item_id"],
                handle["lease"],
                handle["attempt_id"],
                outcome="unknown",
                failure_category="dispatch_error",
            )
        except Exception as exc:  # noqa: BLE001
            log_caught_failure(
                logger, exc, logging.ERROR, "record_attempt_outcome(failed) 失败（%s）", exc
            )


def _preflight_checkpoint(
    answer_payload: Dict[str, Any],
    receipt: Dict[str, Any],
    *,
    search_projection: Optional[Dict[str, Any]] = None,
) -> None:
    """Run EVERY input validation ``save_answer_checkpoint`` applies BEFORE any
    state is recorded (r1 P1-1), using the store's own validators so the
    pre-flight and the save can never disagree. Raises ValueError when the
    answer/receipt is not checkpoint-quality — the caller then falls back to
    the Q06 honest-unknown path with zero recorded state (no strand)."""
    from src.utils.quick_scan_work_store import (
        ENTITY_ID,
        canonical_source_urls,
        quick_scan_receipt_sha256,
        sanitize_transport_receipt,
        validate_safe_identifier,
        validate_timestamp,
        validate_transport_text,
    )

    if set(answer_payload) != {
        "entity_id",
        "question_id",
        "status",
        "score",
        "description",
    }:
        raise ValueError("answer must match the normalized checkpoint contract")
    if not ENTITY_ID.fullmatch(validate_safe_identifier(answer_payload["entity_id"], "entity_id")):
        raise ValueError("invalid answer entity_id")
    validate_safe_identifier(answer_payload["question_id"], "question_id")
    if answer_payload["status"] not in REUSABLE_ANSWER_STATUSES:
        raise ValueError("answer status is not reusable")
    score = answer_payload["score"]
    if answer_payload["status"] == "scored":
        if type(score) is not int or not 1 <= score <= 10:
            raise ValueError("scored answer requires an integer score from 1 to 10")
    elif score is not None:
        raise ValueError("non-scored answer must have a null score")
    validate_transport_text(answer_payload["description"], "answer description", maximum=5000)
    if not isinstance(receipt, dict):
        raise ValueError("execution receipt is required")
    sanitized = sanitize_transport_receipt(receipt)
    if not sanitized:
        raise ValueError("execution receipt is empty")
    search = sanitized if search_projection is None else search_projection
    if search.get("search_status") != "executed":
        raise ValueError("answer checkpoint requires a verified search")
    if sanitized.get("provider") not in {"openai", "minimax", "mimo"} and not (
        sanitized.get("provider") == "deepseek" and search_projection is not None
    ):
        raise ValueError("execution receipt has no verified provider")
    validate_transport_text(sanitized.get("actual_model"), "actual_model", maximum=160)
    validate_transport_text(sanitized.get("response_id"), "response_id", maximum=300)
    validate_transport_text(sanitized.get("attempt_id"), "attempt_id", maximum=300)
    validate_transport_text(search.get("search_receipt_id"), "search_receipt_id", maximum=300)
    if sanitized.get("response_status") != "completed":
        raise ValueError("execution receipt response is not complete")
    http_status_code = sanitized.get("http_status_code")
    if type(http_status_code) is not int or not 200 <= http_status_code < 300:
        raise ValueError("execution receipt has no successful HTTP status")
    validate_timestamp(sanitized.get("completed_at"), "response completion timestamp")
    canonical_source_urls(search.get("source_urls"))
    if sanitized.get("request_id") is not None:
        validate_transport_text(sanitized.get("request_id"), "request_id", maximum=300)
    quick_scan_receipt_sha256(receipt)


def recovery_report(store: QuickScanWorkStore, *, run_id: str, scan_id: str) -> Dict[str, Any]:
    """Q07/JOB-04: read-only recovery partition for one run.

    Every item of the run lands in EXACTLY ONE bucket — no silent task loss:
    * ``pre_dispatch`` — pending (or leased without send intent): never sent,
      no cost, safe to re-dispatch;
    * ``unknown_in_flight`` — uncertain (or leased after send intent): the
      response is unknown — listed separately, never blindly re-POSTed;
    * ``persisted`` — has an answer checkpoint: never re-asked;
    * ``checkpoint_unavailable`` — stored evidence could not be read or validated;
      hold this work for inspection instead of treating it as safe to re-dispatch;
    * ``import_ack_pending`` — result_ready/delivered without checkpoint yet
      in the import/ACK flow (Q10's domain — annotated, re-import only);
    * ``cancelled`` — state change, history kept (JOB-05).
    """
    items = store.list_run_items(run_id, scan_id, include_checkpoints=False)
    report: Dict[str, Any] = {
        "pre_dispatch": [],
        "unknown_in_flight": [],
        "persisted": [],
        "checkpoint_unavailable": [],
        "import_ack_pending": [],
        "cancelled": [],
        "q10_import_ack_note": ("pre-ACK imports are Q10's domain: re-import only, never re-ask"),
    }
    for item in items:
        work_item_id = item["work_item_id"]
        try:
            checkpoint = store.get_answer_checkpoint(work_item_id, for_recovery=True)
        except (ValueError, SQLiteError) as error:
            report["checkpoint_unavailable"].append(work_item_id)
            _record_checkpoint_failure(error, run_id=run_id, work_item_id=work_item_id)
            continue
        if checkpoint is not None:
            report["persisted"].append(work_item_id)
            continue
        status = item.get("status")
        if status == "pending":
            report["pre_dispatch"].append(work_item_id)
        elif status == "cancelled":
            report["cancelled"].append(work_item_id)
        elif status == "uncertain":
            report["unknown_in_flight"].append(work_item_id)
        elif status == "leased":
            attempts = store.list_attempts(work_item_id)
            sent = any(
                attempt.get("phase") not in {"prepared", "abandoned_unsent"} for attempt in attempts
            )
            bucket = "unknown_in_flight" if sent else "pre_dispatch"
            report[bucket].append(work_item_id)
        elif status in {"result_ready", "delivered"}:
            report["import_ack_pending"].append(work_item_id)
        else:
            report["unknown_in_flight"].append(work_item_id)
    return report


def cancel_pending_work(store: QuickScanWorkStore, work_item_ids: List[str]) -> Dict[str, str]:
    """Q07/JOB-05: cancel not-yet-run work by STATE CHANGE (history kept).

    Pending -> cancelled (idempotent); anything already running is refused
    by name — never silently cancelled, never deleted.
    """
    outcomes: Dict[str, str] = {}
    for work_item_id in work_item_ids:
        try:
            outcomes[work_item_id] = store.cancel_pending(work_item_id)
        except Exception as exc:  # noqa: BLE001
            outcomes[work_item_id] = f"refused:{type(exc).__name__}"
    return outcomes


def _spend_authorization_preflight(path: Optional[str]) -> Optional[str]:
    """B01-a/BENCH-02: validate the spend-authorization snapshot for a
    require-search run. Returns None when a valid snapshot authorizes the
    run; otherwise a BOUNDED reason code for the explicit
    needs_configuration result — before any attempt, reservation, or store
    file exists."""
    # r1 LOW-2: an absent flag falls back to the conventional default path
    # (cwd-relative), matching the card wording; absence still blocks.
    resolved = Path(path) if path else Path("spend_authorization.json")
    try:
        raw = resolved.read_text(encoding="utf-8")
        payload = json.loads(raw)
    except OSError:
        return "spend_authorization_missing"
    except ValueError:
        return "spend_authorization_invalid"
    if not isinstance(payload, dict) or payload.get("schema_version") != "1.0.0":
        return "spend_authorization_invalid"
    currency = payload.get("currency")
    if not isinstance(currency, str) or not re.fullmatch(r"[A-Z]{3}", currency):
        return "spend_authorization_invalid_currency"
    hard_cap = payload.get("hard_cap")
    if isinstance(hard_cap, bool) or not isinstance(hard_cap, (int, float)) or hard_cap <= 0:
        return "spend_authorization_invalid_hard_cap"
    snapshot_ref = payload.get("pricing_snapshot_ref")
    if not isinstance(snapshot_ref, str) or not snapshot_ref.strip():
        return "spend_authorization_missing_pricing_snapshot"
    if not isinstance(payload.get("authorized_at"), str) or not payload["authorized_at"].strip():
        return "spend_authorization_invalid_authorized_at"
    return None


def load_run_c06_authority(
    path: Optional[str],
    *,
    manifest: Optional[Dict[str, Any]] = None,
    identity_snapshot_sha256: Optional[str] = None,
) -> Optional[Dict[str, Any]]:
    """Resolve the C06 delivery authority for one run (Q10/DB-07).

    An explicit ``--c06-authority`` path must load successfully — a malformed
    document is a configuration error and fails before any dispatch. Without
    the flag the conventional cwd-relative file is used when present; its
    absence returns ``None``, which the seal step turns into a durable block.

    A 2.0.0 authority additionally binds its frozen observation context to the
    manifest file and identity bytes the run actually loaded; supply both
    whenever the caller has them.
    """
    from src.utils.quick_scan_c06_authority import (
        DEFAULT_AUTHORITY_FILENAME,
        load_c06_authority,
    )

    if path is not None:
        return load_c06_authority(
            path,
            manifest=manifest,
            identity_snapshot_sha256=identity_snapshot_sha256,
        )
    conventional = Path(DEFAULT_AUTHORITY_FILENAME)
    if conventional.is_file():
        return load_c06_authority(
            conventional,
            manifest=manifest,
            identity_snapshot_sha256=identity_snapshot_sha256,
        )
    return None


def load_stock_list(file_path: str) -> list[str]:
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

        logger.info(f"成功加载 {len(stocks)} 个股票: {', '.join(stocks)}")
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
    provider_name: Optional[str],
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
    import time

    start_time = time.time()
    results: Dict[str, Any] = {
        "total_stocks": len(stocks),
        "success_count": 0,
        "failed_count": 0,
        "failed_stocks": [],
        "output_files": [],
        "skipped_count": 0,
    }

    logger.info(f"\n{'=' * 70}")
    logger.info(f"开始批量处理 {len(stocks)} 个股票")
    logger.info(f"{'=' * 70}\n")

    # 加载问题（所有股票共享）
    questions = load_questions(config_file, config_format)

    # 依次处理每个股票
    for idx, stock in enumerate(stocks, 1):
        logger.info(f"\n{'=' * 70}")
        logger.info(f"[{idx}/{len(stocks)}] 正在处理: {stock}")
        logger.info(f"{'=' * 70}")

        # 检查输出文件是否已存在，读取现有答案
        output_filename = f"QALLM_{stock}.json"
        output_path = Path(output_dir) / output_filename
        existing_answers = load_existing_answers(output_path)

        # 计算需要处理的问题
        questions_to_process, skipped_questions, needs_processing = calculate_questions_to_process(
            questions, existing_answers, override
        )

        if not needs_processing:
            results["skipped_count"] = cast(int, results.get("skipped_count", 0)) + 1
            # 验证现有文件
            if provider_name is not None:
                validate_and_repair_existing_file(output_path, questions, stock, provider_name)
            continue

        # 处理股票（带重试）
        if provider_name is None:
            logger.error("provider_name is None, skipping stock")
            results["failed_count"] += 1
            results["failed_stocks"].append({"stock": stock, "error": "provider_name is None"})
            continue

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
            results["success_count"] = cast(int, results.get("success_count", 0)) + 1
            cast(List[str], results.get("output_files", [])).append(str(output_path))
        else:
            results["failed_count"] = cast(int, results.get("failed_count", 0)) + 1
            cast(List[Dict[str, Any]], results.get("failed_stocks", [])).append(
                {"stock": stock, "error": str(error) if error else "Unknown error"}
            )

    # 显示最终统计
    log_final_results(results, start_time, output_dir)
    return results


def log_final_results(results: dict[str, Any], start_time: float, output_dir: str) -> None:
    """记录最终结果统计。

    Args:
        results: 结果字典
        start_time: 开始时间
        output_dir: 输出目录
    """
    import time

    elapsed_time = time.time() - start_time
    logger.info(f"\n{'=' * 70}")
    logger.info("批量处理完成")
    logger.info(f"{'=' * 70}")
    logger.info(f"总股票数: {results['total_stocks']}")
    logger.info(f"成功处理: {results['success_count']}")
    logger.info(f"处理失败: {results['failed_count']}")
    if "skipped_count" in results:
        logger.info(f"已跳过: {results['skipped_count']}")
    logger.info("总耗时: %.1f 秒", elapsed_time)

    if results["failed_stocks"]:
        logger.warning("\n失败的股票:")
        for item in results["failed_stocks"]:
            logger.warning(f"  - {item['stock']}: {item['error']}")

    logger.info("\n输出文件位置: %s", output_dir)


def shared_recovery_report_state(
    unknown_question_ids, recovery_work_item_ids, never_sent_question_ids, remaining_question_ids
):
    """Project recovery-only work into a stable, non-dispatching report state."""
    has_unknown = bool(unknown_question_ids)
    never_sent_only = (
        not recovery_work_item_ids
        and bool(never_sent_question_ids)
        and len(never_sent_question_ids) == len(remaining_question_ids)
    )
    return {
        "recovery_mode": (
            "received_plus_unknown"
            if has_unknown and recovery_work_item_ids
            else (
                "outcome_unknown_only"
                if has_unknown
                else "never_sent_only" if never_sent_only else "received_original_response"
            )
        ),
        "status": (
            "paused_unknown"
            if has_unknown
            else "partial" if remaining_question_ids else "completed"
        ),
        "pause_reason": (
            "original_send_outcome_unknown"
            if has_unknown
            else "original_scope_never_sent" if never_sent_only else None
        ),
    }


class LLMRunner:
    """LLM运行器类。

    负责执行LLM模式的处理逻辑。
    """

    def __init__(self, verbose: bool = False):
        """初始化LLM运行器。

        Args:
            verbose: 是否启用详细日志输出
        """
        self.logger = get_logger(__name__, verbose=verbose)

    @staticmethod
    def _read_policy_effective_mode(config_path: Path) -> str:
        """Read the StockQA-owned effective-mode hint from a separate config key.

        ``next_run`` remains the default for any absent or unknown value; any
        value that is not ``immediate`` keeps runs on the safer default.
        """
        try:
            with open(config_path, "r", encoding="utf-8") as handle:
                raw = json.load(handle)
        except (OSError, ValueError, json.JSONDecodeError):
            return "next_run"
        value = raw.get("quick_scan_model_policy_effective_mode")
        return value if isinstance(value, str) and value == "immediate" else "next_run"

    @staticmethod
    def _build_route_providers(
        policy_snapshot: Dict[str, Any],
        *,
        company: str,
        entity_id: Optional[str],
        config_file: Path,
        thinking_enabled: Optional[bool] = None,
        max_output_tokens: Optional[int] = None,
    ) -> List[Optional[LLMProvider]]:
        """Materialize one provider instance per eligible ordered route."""
        from src.providers.llm_client import validate_search_generation_controls

        validate_search_generation_controls(thinking_enabled, max_output_tokens)
        generation_options: _SearchGenerationOptions = {}
        if thinking_enabled is not None:
            generation_options["thinking_enabled"] = thinking_enabled
        if max_output_tokens is not None:
            generation_options["max_output_tokens"] = max_output_tokens
        route_providers: List[Optional[LLMProvider]] = []
        for route in policy_snapshot["routes"]:
            if not route["eligible"]:
                route_providers.append(None)
                continue
            route_provider = LLMProvider(
                provider_name=route["provider_config_ref"],
                model=route["model"],
                company_name=company,
                config_file=str(config_file),
                require_search=True,
                entity_id=entity_id,
                model_resolution=route.get("model_resolution"),
                **generation_options,
            )
            # A quota-rejected route should advance promptly instead
            # of retrying the same exhausted account. Later quota
            # policy work can add persisted, category-specific waits.
            route_provider.max_retries = 1
            route_provider.retry_strategy.max_retries = 1
            # A separate repair request has no independent budget in
            # model-policy v2; keep it from exceeding the dispatch cap.
            route_provider.format_repair_budget = 0
            route_providers.append(route_provider)
        return route_providers

    def run(
        self,
        company: Optional[str] = None,
        batch_file: Optional[str] = None,
        provider: Optional[str] = None,
        config: str = "config.json",
        output: str = "outputs/analysis_result.json",
        override: bool = False,
        config_format: str = "json",
        entity_id: Optional[str] = None,
        require_search: bool = False,
        identity_snapshot: Optional[str] = None,
        spend_authorization: Optional[str] = None,
        c06_authority: Optional[str] = None,
        seal_deliveries: bool = False,
        recover_checkpoints: bool = False,
        question_manifest: Optional[str] = None,
        security_scope_id: Optional[str] = None,
        search_policy: Optional[str] = None,
        owner_refresh_config: Optional[str] = None,
        refresh_admission_config: Optional[str] = None,
        refresh_confirmation_id: Optional[str] = None,
        question_pack_size: int = 1,
        thinking_enabled: Optional[bool] = None,
        max_output_tokens: Optional[int] = None,
        work_lease_seconds: float = 600.0,
        shared_company_config: Optional[str] = None,
    ) -> int:
        """运行LLM模式处理。

        Args:
            company: 公司名称（单股票模式）
            batch_file: 批量处理文件路径（批量模式）
            provider: LLM提供商名称
            config: 配置文件路径
            output: 输出文件路径
            override: 是否覆盖已存在的文件
            config_format: 配置文件格式
            identity_snapshot: 可选；W04 ``identity-export-g2b`` 身份包 JSON
                路径——提供后逐题 work-item 生命周期激活（Q06），缺省关闭。
            c06_authority: 可选；版本化 C06 权威文档路径（Q10）。显式提供
                却无效时在任何 HTTP 之前失败关闭；缺省时按约定路径查找，
                找不到则检查点落 durable block（DB-07），不猜补字段。
            seal_deliveries: 重启/补封入口——只把已落定的检查点封存或记录
                阻断，模型请求恒为 0，不需要 --company/--batch。

        Returns:
            退出码（0 表示成功，1 表示失败）
        """
        if recover_checkpoints:
            if (
                not seal_deliveries
                or batch_file
                or not refresh_admission_config
                or not refresh_confirmation_id
                or not all(
                    (
                        config,
                        identity_snapshot,
                        question_manifest,
                        c06_authority,
                        owner_refresh_config,
                    )
                )
            ):
                raise ValueError("received_checkpoint_complete_registered_inputs_required")
            if shared_company_config is not None:
                if not company or not require_search:
                    raise ValueError("shared_recovery_original_company_required")
                return self._run_single_company(
                    company=company,
                    provider=provider,
                    config=config,
                    output=output,
                    config_format=config_format,
                    entity_id=entity_id,
                    require_search=True,
                    identity_payload=load_identity_snapshot(
                        cast(str, identity_snapshot), expected_entity_id=entity_id
                    ),
                    identity_snapshot_path=identity_snapshot,
                    c06_authority_path=c06_authority,
                    question_manifest=question_manifest,
                    security_scope_id=security_scope_id,
                    search_policy=search_policy,
                    owner_refresh_config=owner_refresh_config,
                    refresh_admission_config=refresh_admission_config,
                    refresh_confirmation_id=refresh_confirmation_id,
                    question_pack_size=question_pack_size,
                    thinking_enabled=thinking_enabled,
                    max_output_tokens=max_output_tokens,
                    shared_company_config=shared_company_config,
                    shared_company_recovery_only=True,
                )
            from src.providers.llm_provider import final_answer_diagnostic_policy
            from src.utils.quick_scan_owner_refresh_api import adapt_owner_refresh
            from src.utils.quick_scan_refresh_execution import prepare_execution

            policy = final_answer_diagnostic_policy(
                Path.cwd() / "llm_apis.json", recovery_only=True
            )
            session = adapt_owner_refresh(
                prepare_execution(
                    refresh_admission_config,
                    refresh_confirmation_id,
                    recovery_only=True,
                    input_paths={
                        "questions.json": config,
                        "identity.json": identity_snapshot,
                        "manifest.json": question_manifest,
                        "authority.json": c06_authority,
                        "owner-config.json": owner_refresh_config,
                    },
                )
            )
            result = owner_recovery_authority(session).recover_received_checkpoints(
                capture_policy=policy
            )
            payload = dict(
                schema="stockqa.seal_deliveries/1.0.0",
                recovery_mode="received_original_response",
                **result,
            )
            encoded = json.dumps(payload, ensure_ascii=False, sort_keys=True)
            Path(output).parent.mkdir(parents=True, exist_ok=True)
            atomic_write_text(Path(output), encoded + "\n")
            print(encoded)
            return 0
        if shared_company_config is not None:
            if (
                not company
                or batch_file
                or seal_deliveries
                or not require_search
                or not refresh_admission_config
                or not refresh_confirmation_id
            ):
                raise ValueError("shared_company_requires_original_approved_single_company")
            from src.utils.quick_scan_shared_company import read_shared_company_config

            read_shared_company_config(shared_company_config)
        from src.providers.llm_client import validate_search_generation_controls

        work_lease_seconds = validate_work_lease_seconds(work_lease_seconds)
        if work_lease_seconds != 600.0 and (
            not company
            or batch_file
            or seal_deliveries
            or not require_search
            or not identity_snapshot
        ):
            raise ValueError("nondefault work lease requires one identity-bound search company")
        if type(question_pack_size) is not int or not 1 <= question_pack_size <= 30:
            raise ValueError("question_pack_size must be an integer from 1 to 30")
        validate_search_generation_controls(thinking_enabled, max_output_tokens)
        if (thinking_enabled is not None or max_output_tokens is not None) and (
            not require_search or batch_file or seal_deliveries
        ):
            raise ValueError("explicit generation controls require one search-enabled company")
        if question_pack_size > 1 and (
            not require_search
            or not company
            or batch_file
            or seal_deliveries
            or not identity_snapshot
            or not question_manifest
            or not c06_authority
            or not owner_refresh_config
        ):
            raise ValueError("question packs require one complete native owner-bound company")
        # 验证参数互斥性
        approved_refresh = (
            refresh_admission_config is not None or refresh_confirmation_id is not None
        )
        if approved_refresh and (
            not refresh_admission_config
            or not refresh_confirmation_id
            or not company
            or batch_file
            or seal_deliveries
            or not require_search
            or not identity_snapshot
            or not question_manifest
            or not c06_authority
            or not owner_refresh_config
        ):
            raise ValueError(
                "refresh admission requires paired config/confirmation and one complete owner-bound company"
            )
        if seal_deliveries:
            if company or batch_file:
                raise ValueError("--seal-deliveries 不能与 company/batch 同时使用")
            return self._run_seal_deliveries(c06_authority=c06_authority)

        if company and batch_file:
            raise ValueError("不能同时使用 company 和 batch_file 参数")

        if not company and not batch_file:
            raise ValueError("必须指定 company 或 batch_file 参数")
        if require_search and batch_file:
            raise ValueError(
                "--require-search 当前只支持单公司入口；批量接续由quick-scan运行器负责"
            )
        if require_search and not entity_id:
            self.logger.error("--require-search 需要 --entity-id")
            raise ValueError("--require-search必须显式提供 --entity-id，不能从公司名称猜测")
        if identity_snapshot and not require_search:
            raise ValueError("--identity-snapshot 需要与 --require-search 同时使用")
        if question_manifest is not None and not require_search:
            raise ValueError("--question-manifest 需要与 --require-search 同时使用")
        if question_manifest is not None and not identity_snapshot:
            raise ValueError(
                "--question-manifest 需要 --identity-snapshot：增量派发计划必须"
                "对账已有 work item，不能只凭题面重问"
            )
        if security_scope_id is not None and question_manifest is None:
            raise ValueError("--security-scope-id 只在 --question-manifest 下生效")
        if search_policy is not None and not require_search:
            raise ValueError("--search-policy 需要与 --require-search 同时使用")
        if owner_refresh_config is not None and (
            question_manifest is None or not identity_snapshot or batch_file
        ):
            raise ValueError(
                "--quick-scan-owner-config requires one identity-bound question manifest"
            )
        # B01-a/BENCH-02: the public quick-scan entry fails closed on
        # zero/unknown spend authorization BEFORE creating any dispatchable
        # attempt — an explicit bounded blocked result, a fresh auditable run
        # id, zero outbound requests, and zero budget/work rows.
        if require_search and not approved_refresh:
            blocked = _spend_authorization_preflight(spend_authorization)
            if blocked is not None:
                identity = current_execution_references()
                record_execution_failure(
                    self.logger,
                    None,
                    stage="spend.preflight",
                    refusal_code=blocked,
                    references=identity,
                )
                payload = {
                    "schema": "stockqa.spend_preflight/1.0.0",
                    "status": "needs_configuration",
                    "blocked": True,
                    "reason": blocked,
                    "run_id": identity["run_id"],
                    "attempt_id": identity["attempt_id"],
                }
                print(json.dumps(payload, ensure_ascii=False, sort_keys=True))
                return 2
        identity_payload = (
            load_identity_snapshot(identity_snapshot, expected_entity_id=entity_id)
            if identity_snapshot
            else None
        )

        self.logger.info("=" * 70)
        if company:
            single_options: _SingleCompanyOptions = {}
            if shared_company_config is not None:
                single_options["shared_company_config"] = shared_company_config
            if work_lease_seconds != 600.0:
                single_options["work_lease_seconds"] = work_lease_seconds
            if question_pack_size != 1:
                single_options["question_pack_size"] = question_pack_size
            if thinking_enabled is not None:
                single_options["thinking_enabled"] = thinking_enabled
            if max_output_tokens is not None:
                single_options["max_output_tokens"] = max_output_tokens
            self.logger.info("公司分析 - %s", company)
            self.logger.info("=" * 70)
            return self._run_single_company(
                company=company,
                provider=provider,
                config=config,
                output=output,
                config_format=config_format,
                entity_id=entity_id,
                require_search=require_search,
                identity_payload=identity_payload,
                c06_authority_path=c06_authority,
                question_manifest=question_manifest,
                security_scope_id=security_scope_id,
                search_policy=search_policy,
                owner_refresh_config=owner_refresh_config,
                refresh_admission_config=refresh_admission_config,
                refresh_confirmation_id=refresh_confirmation_id,
                identity_snapshot_path=identity_snapshot,
                spend_authorization=spend_authorization,
                **single_options,
            )
        else:
            self.logger.info("批量股票分析模式")
            self.logger.info("=" * 70)
            # batch_file is guaranteed to be non-None here due to the validation above
            return self._run_batch_mode(
                batch_file=cast(str, batch_file),
                provider=provider,
                config=config,
                output=output,
                override=override,
                config_format=config_format,
            )

    def _run_seal_deliveries(self, *, c06_authority: Optional[str]) -> int:
        """Q10 public recovery entry: settle checkpoints into C06 packages.

        Zero model requests, zero HTTP — it only reads the durable store,
        seals what the authority now allows, and records blocks for the rest.
        """
        from src.utils.quick_scan_delivery_seal import seal_pending_deliveries

        authority = load_run_c06_authority(c06_authority)
        llm_config = LLMConfig("llm_apis.json")
        store = QuickScanWorkStore(llm_config.config_file.parent / "quick_scan_work.sqlite")
        report = seal_pending_deliveries(store, authority=authority)
        payload = {
            "schema": "stockqa.seal_deliveries/1.0.0",
            "authority_sha256": (None if authority is None else authority["authority_sha256"]),
            "store": str(store.path),
            **report,
        }
        print(json.dumps(payload, ensure_ascii=False, sort_keys=True))
        return 0

    def _run_single_company(
        self,
        company: str,
        provider: Optional[str],
        config: str,
        output: str,
        config_format: str,
        entity_id: Optional[str] = None,
        require_search: bool = False,
        identity_payload: Optional[Dict[str, Any]] = None,
        c06_authority_path: Optional[str] = None,
        question_manifest: Optional[str] = None,
        security_scope_id: Optional[str] = None,
        search_policy: Optional[str] = None,
        owner_refresh_config: Optional[str] = None,
        refresh_admission_config: Optional[str] = None,
        refresh_confirmation_id: Optional[str] = None,
        identity_snapshot_path: Optional[str] = None,
        spend_authorization: Optional[str] = None,
        question_pack_size: int = 1,
        thinking_enabled: Optional[bool] = None,
        max_output_tokens: Optional[int] = None,
        work_lease_seconds: float = 600.0,
        shared_company_config: Optional[str] = None,
        shared_company_recovery_only: bool = False,
    ) -> int:
        """运行单公司处理模式。

        Args:
            company: 公司名称
            provider: LLM提供商名称
            config: 配置文件路径
            output: 输出文件路径
            config_format: 配置文件格式

        Returns:
            退出码
        """
        if shared_company_recovery_only and shared_company_config is None:
            raise ValueError("shared_recovery_original_config_required_no_legacy_fallback")
        if not shared_company_recovery_only:
            work_lease_seconds = validate_work_lease_seconds(work_lease_seconds)
        try:
            # Bound on every path below before first read, so no branch can
            # observe an unbound name (explicit over implicit control flow).
            c06_authority: Optional[Dict[str, Any]] = None
            search_document = None
            shared_budget_policy = None
            provider_health = None
            approved_session = None
            approved_runtime = None
            shared_document = None
            if shared_company_config is not None:
                from src.utils.quick_scan_shared_company import (
                    read_shared_company_config,
                )

                shared_document = read_shared_company_config(
                    shared_company_config,
                    **({"recovery_only": True} if shared_company_recovery_only else {}),
                )
            from src.providers.llm_client import validate_search_generation_controls

            if not shared_company_recovery_only:
                validate_search_generation_controls(thinking_enabled, max_output_tokens)
            generation_options: _SearchGenerationOptions = {}
            if thinking_enabled is not None:
                generation_options["thinking_enabled"] = thinking_enabled
            if max_output_tokens is not None:
                generation_options["max_output_tokens"] = max_output_tokens
            if question_pack_size > 1:
                generation_options.setdefault("thinking_enabled", True)
                generation_options.setdefault("max_output_tokens", 8192)
            if require_search and config_format != "json":
                raise ValueError("--require-search要求JSON题目文件中的显式question_id")
            config_manager: ConfigProvider
            if config_format == "json":
                config_manager = JSONConfigManager(config)
            else:
                config_manager = ConfigManager(config)
            questions = (
                config_manager.load_question_items()
                if require_search and isinstance(config_manager, JSONConfigManager)
                else config_manager.load_questions()
            )
            if require_search and any(
                not isinstance(question, Question) or not question.question_id
                for question in questions
            ):
                raise ValueError("--require-search要求每道题提供稳定question_id")

            # Q13: the frozen questionnaire manifest is consumed and BOUND to
            # the loaded question file before any attempt, reservation or HTTP.
            # Duplicate IDs, truncation, re-worded prompts or a cross-module
            # replacement conflict are refused here with a bounded reason.
            manifest: Optional[Dict[str, Any]] = None
            if question_manifest is not None:
                from src.utils.quick_scan_question_manifest import (
                    bind_manifest_to_questions,
                    load_question_manifest,
                )

                manifest = load_question_manifest(question_manifest)
                bind_manifest_to_questions(manifest, cast(List[Question], questions))
                self.logger.info(
                    "冻结问卷已校验（%s 题，manifest %s）",
                    manifest["question_count"],
                    manifest["manifest_sha256"][:16],
                )

            # Resolve the complete original authority before deciding whether
            # this action needs model credentials or only original recovery.
            identity_snapshot_sha256 = (
                identity_payload["identity_snapshot_sha256"] if identity_payload else None
            )
            c06_authority = load_run_c06_authority(
                c06_authority_path,
                manifest=manifest,
                identity_snapshot_sha256=identity_snapshot_sha256,
            )
            if (
                c06_authority is not None
                and c06_authority.get("schema_version") in {"2.0.0", "3.0.0"}
                and (manifest is None or identity_snapshot_sha256 is None)
            ):
                raise ValueError(
                    "complete authority requires identity and full manifest before any HTTP"
                )
            if refresh_admission_config is not None:
                from src.utils.quick_scan_refresh_execution import (
                    prepare_runtime_execution,
                )

                if c06_authority is None or c06_authority.get("schema_version") != "3.0.0":
                    raise ValueError("approved refresh requires complete authority3/context2")
                approved_runtime = prepare_runtime_execution(
                    refresh_admission_config,
                    refresh_confirmation_id,
                    recovery_only=shared_company_recovery_only,
                    allow_unknown_only=shared_company_recovery_only,
                    input_paths={
                        "manifest.json": question_manifest,
                        "identity.json": identity_snapshot_path,
                        "authority.json": c06_authority_path,
                        "owner-config.json": owner_refresh_config,
                        "questions.json": config,
                    },
                )
                recovery_store = approved_runtime.ledger
                approved_session = approved_runtime.owner
                approved_snapshot = approved_session.snapshot()
                if approved_snapshot.needs_new_dispatch and not shared_company_recovery_only:
                    approved_session.assert_execution_controls(
                        pack_size=question_pack_size,
                        thinking_enabled=generation_options.get("thinking_enabled"),
                        max_output_tokens=generation_options.get("max_output_tokens"),
                    )
            readonly_recovery = (
                approved_session is not None and not approved_session.snapshot().needs_new_dispatch
            )

            if shared_company_recovery_only:
                if approved_runtime is None or shared_document is None or identity_payload is None:
                    raise ValueError("shared_recovery_original_registered_inputs_required")
                selected = set(approved_runtime.owner.snapshot().requested_question_ids)
                original_questions = [
                    q for q in questions if isinstance(q, Question) and q.question_id in selected
                ]
                return self._recover_shared_company_answers(
                    approved_runtime.owner,
                    shared_document,
                    original_questions,
                    ledger=approved_runtime.ledger,
                    result_proof=approved_runtime.result_proof,
                    lifecycle_factory=self._paid_lifecycle_factory(approved_runtime.ledger),
                    identity=identity_payload,
                    company=company,
                    entity_id=entity_id,
                    output=output,
                )

            if readonly_recovery and approved_session is not None:
                report = approved_session.recovery_report()
                destination = Path(output)
                destination.parent.mkdir(parents=True, exist_ok=True)
                atomic_write_text(
                    destination,
                    json.dumps(report, ensure_ascii=False, allow_nan=False, indent=2) + "\n",
                )
                atomic_write_text(
                    destination.with_suffix(destination.suffix + ".scope.json"),
                    json.dumps(report, ensure_ascii=False, allow_nan=False, indent=2) + "\n",
                )
                print(json.dumps(report, ensure_ascii=False, allow_nan=False))
                return 0

            # Q02: import and admit the versioned search policy BEFORE any
            # attempt. The IQS fillable template is refused as non-executable,
            # and an external mode with no admitted route fails closed instead
            # of silently falling back to native search.
            if search_policy is not None:
                from src.config.quick_scan_search_policy import (
                    SearchPolicyRejected,
                    load_search_policy,
                    policy_receipt,
                )

                # A fresh process can verify an owner checkpoint with search
                # credentials withdrawn. Actual new retrieval still performs
                # the provider's normal credential gate before any send.
                search_document = load_search_policy(search_policy, allow_cached_recovery=True)
                if not search_document.requires_external:
                    print(
                        json.dumps(
                            policy_receipt(search_document),
                            ensure_ascii=False,
                            sort_keys=True,
                        )
                    )
                if (
                    search_document.requires_external
                    and not search_document.admitted
                    and not readonly_recovery
                ):
                    raise SearchPolicyRejected("external_search_routes_unadmitted")
                if search_document.requires_external:
                    from src.config.quick_scan_search_policy import (
                        execution_query_plans,
                    )

                    execution_query_plans(search_document)
                    plan = search_document.execution_plan
                    if plan is None:
                        raise SearchPolicyRejected("frozen_execution_plan_required")
                    if identity_payload is None or manifest is None:
                        raise SearchPolicyRejected(
                            "external_context_requires_identity_and_manifest"
                        )
                    if (
                        plan["entity_id"] != entity_id
                        or plan["identity_snapshot_sha256"]
                        != identity_payload["identity_snapshot_sha256"]
                    ):
                        raise SearchPolicyRejected("external_policy_identity_mismatch")
                    if plan["question_manifest_sha256"] != manifest["manifest_sha256"]:
                        raise SearchPolicyRejected("external_policy_manifest_mismatch")
                    planned = {qid for query in plan["queries"] for qid in query["question_ids"]}
                    expected = {question["id"] for question in manifest["questions"]}
                    if planned != expected:
                        raise SearchPolicyRejected("external_policy_question_binding_mismatch")

            if (
                question_pack_size > 1
                and search_document is not None
                and search_document.requires_external
            ):
                raise ValueError(
                    "question packs currently require native search; external proof is per question"
                )
            # Q10/DB-07: resolve the C06 delivery authority BEFORE any HTTP.
            # An explicitly supplied but invalid document fails the run closed;
            # an absent conventional document means every checkpoint settles as
            # a durable block instead of an invented envelope field.
            if c06_authority is not None:
                self.logger.info("C06 权威文档已加载（%s）", c06_authority["authority_sha256"][:16])
            elif c06_authority_path is None:
                self.logger.warning(
                    "未找到 C06 权威文档：检查点将记录 durable block，稍后由 "
                    "--seal-deliveries 补封（模型请求不增加）"
                )

            if approved_session is not None:
                # FULL manifest and any supplied full external query plan are
                # validated above. Only the execution collection is selected.
                selected = set(approved_session.snapshot().requested_question_ids)
                if not all(isinstance(question, Question) for question in questions):
                    raise ValueError("owner_refresh_requires_stable_question_items")
                question_items = cast(List[Question], questions)
                questions = [
                    question for question in question_items if question.question_id in selected
                ]
                blocked = (
                    None
                    if shared_company_recovery_only
                    else _spend_authorization_preflight(spend_authorization)
                )
                if blocked is not None:
                    record_execution_failure(
                        None, ValueError(), stage="spend.preflight", refusal_code=blocked
                    )
                    print(
                        json.dumps(
                            dict(
                                schema="stockqa.spend_preflight/1.0.0",
                                status="needs_configuration",
                                blocked=True,
                                reason=blocked,
                                confirmation_id=refresh_confirmation_id,
                                dispatch_started=False,
                                API_requests=0,
                            )
                        )
                    )
                    return 2

            self.logger.info(f"\n成功加载 {len(questions)} 个问题")
            self.logger.info(f"配置文件: {config} ({config_format}格式)")
            self.logger.info("输出文件: %s\n", output)

            # Quick-scan snapshots StockQA's ordered model policy at run start.
            # With the default effective mode the snapshot applies to the whole
            # run; explicit ``immediate`` re-reads the policy at each
            # undispatched question boundary and records revision transitions.
            quick_scan_policy = None
            budget_store = None
            cost_resolver = None
            llm_config: Optional[LLMConfig] = None
            if provider is None and not require_search:
                raise ValueError("provider 参数不能为 None")
            if require_search:
                llm_config = LLMConfig("llm_apis.json")
                policy = llm_config.get_quick_scan_model_policy(default_provider=provider)
                quick_scan_policy = policy
                if question_pack_size > 1 and not policy["configured"]:
                    raise ValueError("question_pack_configured_model_budget_required")
                if search_document is not None and search_document.requires_external:
                    if not policy["configured"]:
                        raise ValueError("external_context_requires_configured_model_budget")
                    from src.utils.quick_scan_external_context import (
                        build_shared_external_budget_policy,
                    )

                    shared_budget_policy = build_shared_external_budget_policy(
                        policy, search_document
                    )
                if approved_session is not None:
                    budget_store = recovery_store
                    approved_session.assert_executor_policy(
                        llm_config.config_file,
                        shared_budget_policy or policy,
                        executor_store=budget_store,
                    )
                if policy["configured"]:
                    cost_resolver = QuickScanCostResolver(
                        llm_config.config_file.parent / "quick_scan_rate_cards.json",
                        policy,
                    )
                    if (
                        policy["cost_policy"]["pricing_basis"] == "verified_rate_card"
                        and not cost_resolver.has_pricing_reference
                    ):
                        self.logger.warning(
                            "Quick-scan rate card %s is unavailable; after the first provider "
                            "attempt its reserved cost will remain unpriced and dispatch will pause.",
                            policy["cost_policy"]["pricing_ref"],
                        )
                    if budget_store is None:
                        budget_store = QuickScanWorkStore(
                            llm_config.config_file.parent / "quick_scan_work.sqlite"
                        )
                    provider_health = QuickScanProviderHealth(
                        llm_config.config_file.parent / "quick_scan_health.sqlite"
                    )
                    route_providers: List[Optional[LLMProvider]] = []
                    if shared_company_recovery_only:
                        from src.utils.quick_scan_shared_company import (
                            registered_recovery_routes,
                        )

                    execution_routes = (
                        registered_recovery_routes(approved_session, policy, store=recovery_store)
                        if shared_company_recovery_only
                        else (
                            approved_session.execution_routes(policy)
                            if approved_session is not None
                            else policy["routes"]
                        )
                    )
                    for route in execution_routes:
                        if not route["eligible"] and not shared_company_recovery_only:
                            route_providers.append(None)
                            continue
                        route_provider = LLMProvider(
                            provider_name=route["provider_config_ref"],
                            model=route["model"],
                            company_name=company,
                            config_file=str(llm_config.config_file),
                            require_search=True,
                            entity_id=entity_id,
                            model_resolution=route.get("model_resolution"),
                            **generation_options,
                        )
                        # A quota-rejected route should advance promptly instead
                        # of retrying the same exhausted account. Later quota
                        # policy work can add persisted, category-specific waits.
                        route_provider.max_retries = 1
                        route_provider.retry_strategy.max_retries = 1
                        # A separate repair request has no independent budget in
                        # model-policy v2; keep it from exceeding the dispatch cap.
                        route_provider.format_repair_budget = 0
                        route_providers.append(route_provider)

                    def policy_provider() -> Dict[str, Any]:
                        try:
                            fresh = LLMConfig(str(llm_config.config_file))
                            snapshot = fresh.get_quick_scan_model_policy(default_provider=provider)
                            if snapshot.get("configured"):
                                return snapshot
                        except Exception:
                            self.logger.exception(
                                "Quick-scan hot policy reload failed; keeping the "
                                "running revision."
                            )
                        return quick_scan_policy

                    freeze_policy_source = False
                    if approved_session is not None:

                        def approved_policy_reader():
                            fresh = LLMConfig(
                                str(llm_config.config_file)
                            ).get_quick_scan_model_policy(default_provider=provider)
                            if search_document is not None and search_document.requires_external:
                                return build_shared_external_budget_policy(fresh, search_document)
                            return fresh

                        approved_session.assert_executor_policy(
                            llm_config.config_file,
                            shared_budget_policy or policy,
                            executor_store=budget_store,
                            policy_reader=approved_policy_reader,
                        )
                        approved_proof = approved_session.snapshot().proof
                        if approved_proof is None:
                            raise ValueError("approved_refresh_original_proof_unavailable")
                        freeze_policy_source = (
                            approved_proof["request"]["protocol"] == "iqs.refresh_request/1.3.0"
                        )

                    llm_provider: SearchProvider = OrderedSearchProviderCascade(
                        providers=route_providers,
                        routes=execution_routes,
                        policy_version=policy["policy_version"],
                        max_attempts_per_dispatch_round=policy["max_attempts_per_dispatch_round"],
                        require_search=True,
                        health_store=provider_health,
                        quota_groups=policy["quota_groups"],
                        policy_source=(
                            None
                            if freeze_policy_source
                            else {
                                "policy_provider": policy_provider,
                                "provider_factory": lambda snapshot: self._build_route_providers(
                                    snapshot,
                                    company=company,
                                    entity_id=entity_id,
                                    config_file=llm_config.config_file,
                                    **generation_options,
                                ),
                                "effective_mode": lambda: self._read_policy_effective_mode(
                                    llm_config.config_file
                                ),
                            }
                        ),
                    )
                else:
                    # Preserve existing retry behavior until the user activates
                    # an ordered multi-model policy.
                    llm_provider = LLMProvider(
                        provider_name=policy["routes"][0]["provider_config_ref"],
                        model=policy["routes"][0]["model"] or None,
                        company_name=company,
                        config_file=str(llm_config.config_file),
                        require_search=True,
                        entity_id=entity_id,
                        model_resolution=policy["routes"][0].get("model_resolution"),
                        **generation_options,
                    )
            else:
                llm_provider = LLMProvider(
                    provider_name=provider,
                    company_name=company,
                    require_search=False,
                    entity_id=entity_id,
                )

            answer_generator = AnswerGenerator()
            work_lifecycle = None
            owner_session: Optional["QuickScanOwnerRefreshPort"] = None
            result_proof: Optional["QuickScanResultProofPort"] = None
            if identity_payload is not None:
                if not entity_id:
                    raise ValueError("--identity-snapshot 需要 --entity-id")
                if llm_config is None:
                    # --identity-snapshot requires --require-search, which is
                    # the only branch that binds the quick-scan config; keep the
                    # dependency explicit instead of relying on branch order.
                    raise RuntimeError("quick-scan lifecycle binding: llm config is not bound")
                work_store = budget_store or QuickScanWorkStore(
                    llm_config.config_file.parent / "quick_scan_work.sqlite"
                )
                result_proof = (
                    approved_runtime.result_proof
                    if approved_runtime is not None
                    else result_proof_port_for_store(work_store)
                )
                # Q13: the incremental plan over the frozen manifest is a
                # read-only receipt printed BEFORE dispatch; its per-question
                # scope/generation bindings are the only authority the
                # lifecycle uses to attach work items.
                scope_bindings: Dict[str, Dict[str, str]] = {}
                generation_overrides: Dict[str, int] = {}
                routing_overrides: Dict[str, str] = {}
                if manifest is not None and owner_refresh_config is None:
                    from src.utils.quick_scan_question_manifest import (
                        manifest_scope_bindings,
                        plan_manifest_dispatch,
                    )

                    frozen_entity = entity_id
                    scope_bindings = manifest_scope_bindings(
                        manifest,
                        entity_id=frozen_entity,
                        security_scope_id=security_scope_id,
                    )
                    dispatch_plan = plan_manifest_dispatch(
                        manifest,
                        work_store,
                        entity_id=frozen_entity,
                        identity_snapshot_sha256=identity_payload["identity_snapshot_sha256"],
                        bindings=scope_bindings,
                    )
                    generation_overrides = dispatch_plan["generation_by_question"]
                    routing_overrides = dispatch_plan["routing_fingerprint_by_question"]
                    print(json.dumps(dispatch_plan, ensure_ascii=False, sort_keys=True))
                # Q09: reserve-before-dispatch rides the activated lifecycle —
                # when a policy is configured, the pair reserves against the
                # FIRST ELIGIBLE route (the cascade may fall back afterwards;
                # total-ledger conservation is unaffected, route attribution
                # is the intended route — disclosed on the Q09 card).
                budget_pair_policy = None
                budget_pair_route = None
                primary_route = None
                if quick_scan_policy is not None and quick_scan_policy.get("configured"):
                    primary_route = next(
                        (
                            r
                            for r in (
                                execution_routes
                                if shared_company_recovery_only
                                else (
                                    approved_session.execution_routes(quick_scan_policy)
                                    if approved_session is not None
                                    else quick_scan_policy.get("routes", [])
                                )
                            )
                            if r.get("eligible") or shared_company_recovery_only
                        ),
                        None,
                    )
                    if primary_route is not None:
                        budget_pair_policy = quick_scan_policy
                        budget_pair_route = {
                            "route_id": primary_route["id"],
                            "provider": primary_route["provider_config_ref"],
                            "model_requested": primary_route["model"],
                            "quota_group": primary_route["quota_group"],
                        }
                # Q10/Q07 glue: the attempt's ``model_requested`` must name the
                # model that actually answers, otherwise the checkpoint contract
                # (attempt.model_requested == receipt.actual_model) can never
                # hold and NO checkpoint — hence no C06 package — would ever
                # land on the production activation path.
                if primary_route is not None:
                    lifecycle_model = primary_route["model"]
                elif quick_scan_policy is not None and quick_scan_policy.get("routes"):
                    lifecycle_model = quick_scan_policy["routes"][0]["model"]
                else:
                    lifecycle_model = None
                if owner_refresh_config is not None:
                    from datetime import datetime, timezone

                    from src.utils.quick_scan_owner_refresh import OwnerRefreshClient
                    from src.utils.quick_scan_owner_refresh_api import (
                        adapt_owner_refresh,
                    )

                    if (
                        primary_route is None
                        or manifest is None
                        or not isinstance(c06_authority, dict)
                        or c06_authority.get("schema_version") not in {"2.0.0", "3.0.0"}
                    ):
                        raise ValueError(
                            "owner_refresh_requires_admitted_model_and_complete_c06_authority"
                        )
                    # The route configuration reference is durable work identity;
                    # current-answer reuse compares the actual allowlisted adapter.
                    from src.providers.llm_client import resolve_search_endpoint

                    provider_config = llm_config.get_provider_config(
                        primary_route["provider_config_ref"]
                    )
                    if provider_config is None:
                        raise ValueError("owner_refresh_provider_config_missing")
                    _, refresh_provider, _ = resolve_search_endpoint(
                        provider_config["base_url"],
                        primary_route["model"],
                        primary_route["provider_config_ref"],
                        external_context_only=search_document is not None
                        and search_document.requires_external,
                    )
                    if approved_session is not None:
                        approved_session.assert_provider_model(
                            refresh_provider, primary_route["model"]
                        )
                        # Loading selects the frozen approved route. Each paid
                        # dispatch performs its own current permission check.
                        validate_owner_refresh_session(approved_session)
                        owner_session = approved_session
                    else:
                        owner_session = adapt_owner_refresh(
                            OwnerRefreshClient(Path(owner_refresh_config)).prepare(
                                manifest,
                                work_store,
                                identity=identity_payload,
                                provider=refresh_provider,
                                model=primary_route["model"],
                                now=datetime.now(timezone.utc).isoformat().replace("+00:00", "Z"),
                                observation_context=c06_authority.get("observation_context"),
                            )
                        )
                    owner_snapshot = owner_session.snapshot()
                    scope_bindings = dict(owner_snapshot.scope_bindings)
                    generation_overrides = {
                        qid: row["generation"]
                        for qid, row in owner_snapshot.fields.items()
                        if type(row.get("generation")) is int
                    }
                    routing_overrides = owner_routing_policy(owner_session).routing_fingerprints()
                    print(json.dumps(owner_snapshot.plan, ensure_ascii=False, sort_keys=True))
                if approved_session is None:
                    run_id = "run-" + time.strftime("%Y%m%dT%H%M%SZ", time.gmtime())
                    scan_id = "scan-l02"
                else:
                    approved_record = approved_session.snapshot().record
                    if approved_record is None:
                        raise ValueError("approved_refresh_original_registration_unavailable")
                    run_id = approved_record["inputs"]["run_id"]
                    scan_id = approved_record["inputs"]["scan_id"]
                work_lifecycle = QuickScanWorkLifecycle(
                    work_store,
                    entity_id=entity_id,
                    run_id=run_id,
                    scan_id=scan_id,
                    identity=identity_payload,
                    lease_seconds=work_lease_seconds,
                    routing_fingerprint=routing_fingerprint_for(questions),
                    budget_policy=budget_pair_policy,
                    budget_route=budget_pair_route,
                    model_requested=lifecycle_model or "quick-scan",
                    model_resolution=(
                        primary_route or (quick_scan_policy or {}).get("routes", [{}])[0]
                    ).get("model_resolution"),
                    route_id=(
                        primary_route or (quick_scan_policy or {}).get("routes", [{}])[0]
                    ).get("id", "cli"),
                    provider_name=(
                        primary_route or (quick_scan_policy or {}).get("routes", [{}])[0]
                    ).get("provider_config_ref", "quick-scan-cli"),
                    c06_authority=c06_authority,
                    observation_context=(
                        c06_authority.get("observation_context")
                        if isinstance(c06_authority, dict)
                        else None
                    ),
                    scope_by_question=scope_bindings,
                    generation_by_question=generation_overrides,
                    routing_fingerprint_by_question=routing_overrides,
                    transport_managed=True,
                    owner_refresh_session=owner_session,
                    external_retrieval=(
                        {
                            "policy": search_document,
                            "model_policy": quick_scan_policy,
                            "question_manifest_sha256": cast(dict[str, Any], manifest)[
                                "manifest_sha256"
                            ],
                            "health_store": provider_health,
                            "unknown_reset_cooldown_seconds": 60,
                            "rate_limit_cooldown_seconds": 60,
                        }
                        if search_document is not None and search_document.requires_external
                        else None
                    ),
                )
            if work_lifecycle is not None:
                print(
                    f"[EXECUTION] work_lease_seconds={work_lease_seconds:g}; "
                    "scope=new_claims_only; existing_lease_extension=false"
                )
            if question_pack_size > 1:
                if work_lifecycle is None:
                    raise ValueError("question_pack_owner_lifecycle_required")
                # question_pack_size > 1 requires the frozen explicit Question manifest.
                work_lifecycle.assert_question_pack_ready(cast(List[Question], questions))
            qa_engine = QAEngine(llm_provider, answer_generator, work_item_lifecycle=work_lifecycle)
            processing_options: _QuestionProcessingOptions = (
                {"question_pack_size": question_pack_size, **generation_options}
                if question_pack_size > 1
                else {}
            )

            # Q10 complete path: EXPLICITLY turn the standard-answer transport
            # on for this run only when the loaded authority carries the frozen
            # observation context; every other run keeps the compact prompt.
            from src.providers.base_llm_provider import standard_answer_transport

            complete_transport = isinstance(c06_authority, dict) and c06_authority.get(
                "schema_version"
            ) in {"2.0.0", "3.0.0"}
            if search_document is not None and search_document.requires_external:
                print(
                    json.dumps(
                        policy_receipt(search_document, external_dispatch_enabled=True),
                        ensure_ascii=False,
                        sort_keys=True,
                    )
                )

            def process_selected_questions():
                if shared_document is None:
                    return qa_engine.process_questions(questions, **processing_options)
                if (
                    approved_session is None
                    or work_lifecycle is None
                    or quick_scan_policy is None
                    or not quick_scan_policy["configured"]
                ):
                    raise ValueError("shared_company_original_configured_owner_required")
                from src.utils.quick_scan_shared_routes import run_ordered_company_scan

                run_ordered_company_scan(
                    work_lifecycle,
                    [
                        (route, provider.client if provider is not None else None)
                        for route, provider in zip(execution_routes, route_providers)
                    ],
                    config=shared_document,
                    questions=questions,
                    cost_resolver=cost_resolver,
                    question_pack_size=question_pack_size,
                    thinking_enabled=thinking_enabled is not False,
                    max_output_tokens=max_output_tokens if max_output_tokens is not None else 8192,
                    recovery_only=shared_company_recovery_only,
                )
                return qa_engine.hydrate_questions(cast(List[Question], questions))

            with standard_answer_transport(complete_transport):
                # 处理问题
                if quick_scan_policy is not None and quick_scan_policy["configured"]:
                    if budget_store is None:
                        raise RuntimeError("quick-scan budget binding: budget store is not bound")
                    with bind_quick_scan_budget(
                        budget_store,
                        shared_budget_policy or quick_scan_policy,
                        cost_resolver=cost_resolver,
                    ):
                        batch_result = process_selected_questions()
                else:
                    batch_result = process_selected_questions()

            # 显示结果摘要
            print("\n" + "=" * 70)
            if company:
                print(f"{company} 分析报告")
            else:
                print("分析报告")
            print("=" * 70)

            for i, result in enumerate(batch_result.results, 1):
                question = result.question.text
                # 只显示问题前60个字符，避免太长
                display_question = question if len(question) <= 60 else question[:60] + "..."

                print(f"\n{'─' * 70}")
                print(f"[{i}/{len(questions)}] {display_question}")
                print(f"{'─' * 70}")
                score_text = f"{result.answer.score}/10" if result.answer.score is not None else "—"
                print(f"Score: {score_text}")
                # 显示描述的前200个字符
                description_preview = (
                    result.answer.text[:200] + "..."
                    if len(result.answer.text) > 200
                    else result.answer.text
                )
                print(f"\n{description_preview}")

            # 输出完整结果到JSON文件
            if require_search and quick_scan_policy is not None:
                approved_scope_report = (
                    approved_session.dispatch_scope_report(batch_result)
                    if approved_session is not None
                    else None
                )
                qa_engine.output_results(
                    batch_result,
                    output,
                    quick_scan_context={
                        "entity_id": cast(str, entity_id),
                        "company_name": company,
                        # Top-level fields show the configured preference; the
                        # per-question receipt names the route that answered.
                        "provider_name": quick_scan_policy["routes"][0]["provider_config_ref"],
                        "requested_model": quick_scan_policy["routes"][0]["model"],
                        "result_proof_port": result_proof,
                    },
                    owner_refresh_session=owner_session,
                )
                if approved_scope_report is not None:
                    destination = Path(output)
                    atomic_write_text(
                        destination.with_suffix(destination.suffix + ".scope.json"),
                        json.dumps(
                            approved_scope_report,
                            ensure_ascii=False,
                            allow_nan=False,
                            indent=2,
                        )
                        + "\n",
                    )
            elif require_search:
                raise RuntimeError("quick-scan output binding: model policy is not bound")
            else:
                qa_engine.output_results(batch_result, output)

            # 显示统计
            stats = qa_engine.get_statistics(batch_result)
            print("\n" + "=" * 70)
            print("分析完成统计")
            print("=" * 70)
            print(f"[OK] 处理问题数: {stats['total_questions']}")
            print(f"[OK] 成功处理: {stats['success_count']}")
            if require_search:
                unscored_count = sum(
                    1 for item in batch_result.results if item.answer.score is None
                )
                print(f"[INFO] 未评分问题: {unscored_count}")
            else:
                print("[OK] 处理成功率: 100%")
            print(f"[OK] 完整报告已保存到: {output}")

            # 计算平均评分
            scored_answers = [
                r.answer.score for r in batch_result.results if r.answer.score is not None
            ]
            if scored_answers:
                avg_score = sum(scored_answers) / len(scored_answers)
                print(f"[OK] 平均评分: {avg_score:.1f}/10")

                # 显示评分分布
                score_distribution: Dict[int, int] = {}
                for r in batch_result.results:
                    score = r.answer.score
                    if score is not None:
                        score_distribution[score] = score_distribution.get(score, 0) + 1
                print(f"[OK] 评分分布: {dict(sorted(score_distribution.items()))}")

            if require_search and stats["error_count"]:
                self.logger.error(
                    "Quick-scan contains %d failed question(s); partial results were saved.",
                    stats["error_count"],
                )
                return 1

            self.logger.info("\nQuestion processing completed.")
            return 0

        except (ConnectionError, TimeoutError, OSError) as e:
            record_execution_failure(None, e, stage="company.run")
            log_caught_failure(self.logger, e, logging.ERROR, "处理失败: %s", type(e).__name__)
            return 1

    @staticmethod
    def _paid_lifecycle_factory(ledger):
        """Bind the trusted transport lifecycle once at the composition entry."""
        from functools import partial

        return partial(QuickScanWorkLifecycle, ledger)

    def _recover_shared_company_answers(
        self,
        session,
        shared_config,
        questions,
        *,
        ledger: "QuickScanRecoveryLedger",
        result_proof: "QuickScanResultProofPort",
        lifecycle_factory,
        identity,
        company,
        entity_id,
        output,
    ) -> int:
        """Preserve paid answers without loading today's sending configuration.

        The original SDK object carries only verified response/model metadata;
        it has no credentials or network endpoint. All generation paths remain
        forbidden by the original recovery-only owner. This path consumes
        the original ledger's read port and cannot acquire its transactions.
        """
        from src.utils.quick_scan_owner_refresh_api import runtime_projection

        snapshot = runtime_projection(session)
        pairs = []
        # A response_available owner row is not the only reason to consult the
        # original Company Agent task. A durable send_intent/uncertain row
        # must be matched back to its exact original route so the versioned
        # Runtime port can inspect that task's pending intent before we pause.
        recovery_route_work_ids = set(snapshot.recovery_work_item_ids)
        unknown_route_work_ids = set()
        route_attempts: list[tuple[str, dict[str, Any]]] = []
        for question_id, entry in snapshot.entries.items():
            work_id = entry.get("work_item_id")
            if entry.get("kind") != "work" or not isinstance(work_id, str):
                continue
            attempts = ledger.list_attempts(work_id)
            if work_id in snapshot.recovery_work_item_ids:
                route_attempts.extend(
                    (work_id, attempt)
                    for attempt in attempts
                    if attempt.get("phase") == "response_available"
                )
            if work_id not in snapshot.remaining_work_item_ids:
                continue
            if attempts and attempts[-1].get("phase") in {"send_intent", "uncertain"}:
                unknown_route_work_ids.add(work_id)
                route_attempts.append((work_id, attempts[-1]))
        recovery_route_work_ids.update(unknown_route_work_ids)
        if recovery_route_work_ids:
            from src.providers.llm_client import LLMClient
            from src.utils.quick_scan_shared_routes import run_ordered_company_scan

            # Recovery route selection must use the frozen admission proof,
            # not today's execution order (which deliberately exposes no route
            # for unknown-only rows). WorkStore attempts are matched back to
            # that proof before a credential-free Runtime task is opened.
            ordered_targets = snapshot.ordered_route_targets
            if ordered_targets is None:
                legacy_route = snapshot.legacy_route_target or {}
                approved_routes = [
                    dict(
                        id=legacy_route.get("route_id"),
                        provider_config_ref=legacy_route.get("provider_config_ref"),
                        model=legacy_route.get("model"),
                        provider=legacy_route.get("provider"),
                    )
                ]
            else:
                approved_routes = [
                    {**dict(target), "id": target.get("route_id")} for target in ordered_targets
                ]
            routes_by_binding = {
                (route.get("id"), route.get("provider_config_ref"), route.get("model")): route
                for route in approved_routes
            }
            used_bindings = set()
            for work_id, attempt in route_attempts:
                if work_id not in recovery_route_work_ids:
                    continue
                binding = (attempt["route_id"], attempt["provider"], attempt["model_requested"])
                if binding not in routes_by_binding:
                    raise ValueError("shared_recovery_original_route_unavailable")
                used_bindings.add(binding)
            for route in approved_routes:
                binding = (
                    route.get("id"),
                    route.get("provider_config_ref"),
                    route.get("model"),
                )
                if binding not in used_bindings:
                    continue
                response_vendors = set()
                has_unknown_route = False
                for work_id, attempt in route_attempts:
                    if (
                        work_id not in recovery_route_work_ids
                        or (attempt["route_id"], attempt["provider"], attempt["model_requested"])
                        != binding
                    ):
                        continue
                    response = ledger.get_attempt_response(attempt["attempt_id"])
                    if response is not None:
                        response_vendors.add(response["receipt"]["provider"])
                    elif work_id in unknown_route_work_ids:
                        has_unknown_route = True
                # Recovery-only clients carry no key/endpoint. When there is
                # no safe response from which to read the resolved provider,
                # the provider in the original admission proof is used only to
                # bind the task DTO. Current route order/config is never read.
                vendors = response_vendors or (
                    {route.get("provider")} if has_unknown_route else set()
                )
                vendors.discard(None)
                if len(vendors) != 1:
                    if not vendors:
                        continue
                    raise ValueError("paid_recovery_original_response_vendor_required")
                if route.get("provider") not in (None, next(iter(vendors))):
                    raise ValueError("shared_recovery_original_route_unavailable")
                pairs.append(
                    (
                        route,
                        LLMClient(
                            api_key="",
                            model=cast(str, route["model"]),
                            base_url="",
                            provider_name=next(iter(vendors)),
                        ),
                    ),
                )
        # Materialize the frozen bootstrap data once. Runtime routing and
        # classification use the bounded projection above.
        registration = session.snapshot()
        if pairs:
            route = pairs[0][0]
            lifecycle = lifecycle_factory(
                entity_id=entity_id,
                run_id=registration.record["inputs"]["run_id"],
                scan_id=registration.record["inputs"]["scan_id"],
                identity=identity,
                transport_managed=True,
                owner_refresh_session=session,
                c06_authority=registration.bundle["authority"],
                route_id=cast(str, route["id"]),
                provider_name=cast(str, route["provider_config_ref"]),
                model_requested=cast(str, route["model"]),
                observation_context=registration.observation_context,
                scope_by_question=dict(registration.scope_bindings),
                generation_by_question={
                    qid: session.existing_work(qid)["generation"]
                    for qid, entry in snapshot.entries.items()
                    if entry["kind"] == "work"
                },
            )
            try:
                run_ordered_company_scan(
                    lifecycle, pairs, config=shared_config, questions=questions, recovery_only=True
                )
            except ValueError as error:
                # The shared engine has already inspected the original pending
                # intent through the public Runtime port. With no native safe
                # receipt there is intentionally nothing to hydrate; preserve
                # that outcome for the report below.
                if (
                    str(error) != "shared_company_original_saved_response_required"
                    or not unknown_route_work_ids
                ):
                    raise
            batch = QAEngine.hydrate_saved_questions(questions, lifecycle, allow_partial=True)
        else:
            from src.core.models import QABatchResult

            batch = QABatchResult(total_questions=len(questions))
        unavailable = [
            result.question.question_id
            for result in batch.results
            if result.answer.status == "error"
        ]
        saved = [
            result.question.question_id
            for result in batch.results
            if result.answer.status != "error"
        ]
        remaining = [q.question_id for q in questions if q.question_id not in saved]
        QAEngine.output_results(
            batch,
            output,
            quick_scan_context=dict(
                entity_id=entity_id,
                company_name=company,
                provider_name=registration.proof["owner_policy"]["qa"]["provider_config_ref"],
                requested_model=registration.plan["model"],
                result_proof_port=result_proof,
            ),
            owner_refresh_session=session,
        )
        unknown_question_ids = []
        unknown_intent_question_ids = []
        unknown_dispatch_receipt_question_ids = []
        never_sent_question_ids = []
        recovery_ids = set(snapshot.recovery_work_item_ids)
        remaining_ids = set(snapshot.remaining_work_item_ids)
        for question_id, entry in snapshot.entries.items():
            work_id = entry.get("work_item_id")
            if entry.get("kind") != "work" or work_id not in remaining_ids:
                continue
            attempts = ledger.list_attempts(work_id)
            if attempts and attempts[-1].get("phase") in {"send_intent", "uncertain"}:
                unknown_question_ids.append(question_id)
                attempt_id = attempts[-1]["attempt_id"]
                transmission = ledger.get_attempt_transmission(attempt_id)
                if transmission.get("send_intent_at") is None:
                    raise ValueError("shared_recovery_unknown_send_intent_unavailable")
                unknown_intent_question_ids.append(question_id)
                receipt_record = ledger.get_subject_dispatch_receipt(attempt_id)
                if receipt_record is not None:
                    dispatch_request = receipt_record["receipt"]["dispatch_request"]
                    if (
                        dispatch_request.get("work_item_id") != work_id
                        or dispatch_request.get("work_attempt_id") != attempt_id
                        or dispatch_request.get("question_id") != question_id
                    ):
                        raise ValueError("shared_recovery_unknown_dispatch_receipt_mismatch")
                    unknown_dispatch_receipt_question_ids.append(question_id)
            elif not attempts or all(
                attempt.get("phase") in {"prepared", "abandoned_unsent"}
                and ledger.get_attempt_transmission(attempt["attempt_id"]).get("send_intent_at")
                is None
                for attempt in attempts
            ):
                never_sent_question_ids.append(question_id)
        recovery_state = shared_recovery_report_state(
            unknown_question_ids,
            recovery_ids,
            never_sent_question_ids,
            remaining,
        )
        report = {
            **session.dispatch_scope_report(batch),
            **recovery_state,
            "unknown_question_ids": unknown_question_ids,
            "unknown_intent_question_ids": unknown_intent_question_ids,
            "unknown_dispatch_receipt_question_ids": unknown_dispatch_receipt_question_ids,
            "never_sent_question_ids": never_sent_question_ids,
            "saved_question_ids": saved,
            "checkpoint_unavailable_question_ids": unavailable,
            "remaining_question_ids": remaining,
            "original_question_count": len(questions),
            "restored_question_count": len(saved),
            "API_requests": 0,
            "dispatch_started": False,
        }
        destination = Path(output)
        destination.parent.mkdir(parents=True, exist_ok=True)
        atomic_write_text(
            destination.with_suffix(destination.suffix + ".scope.json"),
            json.dumps(report, ensure_ascii=False, allow_nan=False, indent=2) + "\n",
        )
        print(json.dumps(report, ensure_ascii=False, allow_nan=False))
        return 0

    def _run_batch_mode(
        self,
        batch_file: str,
        provider: Optional[str],
        config: str,
        output: str,
        override: bool,
        config_format: str,
    ) -> int:
        """运行批量处理模式。

        Args:
            batch_file: 批量处理文件路径
            provider: LLM提供商名称
            config: 配置文件路径
            output: 输出文件路径
            override: 是否覆盖已存在的文件
            config_format: 配置文件格式

        Returns:
            退出码
        """
        try:
            # 加载股票列表
            stocks = load_stock_list(batch_file)

            # 确保输出目录存在
            output_dir = Path(output).parent
            output_dir.mkdir(parents=True, exist_ok=True)

            # 批量处理
            results = process_batch_stocks(
                stocks=stocks,
                config_file=config,
                provider_name=provider,
                output_dir=str(output_dir),
                override=override,
                config_format=config_format,
            )

            # 返回码：如果有失败则返回 1
            return 1 if results["failed_count"] > 0 else 0

        except (ValueError, TypeError, OSError, ConnectionError, TimeoutError) as e:
            record_execution_failure(None, e, stage="batch.run")
            log_caught_failure(self.logger, e, logging.ERROR, "批量处理失败: %s", type(e).__name__)
            return 1


@observed_command
def main() -> int:
    """LLM运行器命令行入口。

    用于独立运行LLM模式。

    Returns:
        退出码（0 表示成功，1 表示失败）
    """
    parser = ObservedArgumentParser(
        description="使用LLM分析公司股票投资价值",
        formatter_class=argparse.RawDescriptionHelpFormatter,
        epilog="""
示例用法：
  # 分析海康威视（使用默认配置文件中的 API，JSON格式）
  python -m src.runners.llm_runner --company "海康威视"

  # 使用文本配置文件
  python -m src.runners.llm_runner --company "海康威视" --config config.txt --config-format txt

  # 分析其他公司
  python -m src.runners.llm_runner --company "腾讯控股" --config questions.txt \\
         --config-format txt --output tencent_analysis.json

  # 指定使用特定的 LLM 提供商
  python -m src.runners.llm_runner --company "阿里巴巴" --provider minimax

  # 批量处理股票列表（跳过已存在的输出文件，默认JSON配置）
  python -m src.runners.llm_runner --batch input_stocks.txt

  # 批量处理并覆盖已存在的输出文件，使用文本配置
  python -m src.runners.llm_runner --batch input_stocks.txt --override --config-format txt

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

    parser.add_argument("--verbose", "-v", action="store_true", help="启用详细日志输出")
    args = parser.parse_args()

    runner = LLMRunner(verbose=args.verbose)
    return runner.run(
        company=args.company,
        batch_file=args.batch,
        provider=args.provider,
        config=args.config,
        output=args.output,
        override=args.override,
        config_format=args.config_format,
    )
