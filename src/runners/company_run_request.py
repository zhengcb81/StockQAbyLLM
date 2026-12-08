"""The explicit single-company request and run coordinates.

The public command keeps its original keyword contract; the admitted values
become one frozen request value, and the run coordinates the work lifecycle
binds become one frozen coordinate value. Both are plain values: no ledger,
no provider, and no ambient state is attached to them.
"""

from __future__ import annotations

from dataclasses import dataclass, replace
from typing import Any, Dict, Optional

from src.config.settings import DEFAULT_MAX_OUTPUT_TOKENS, DEFAULT_WORK_LEASE_SECONDS
from src.runners.company_provider_setup import SearchGenerationOptions


@dataclass(frozen=True, slots=True)
class CompanyRunRequest:
    """The explicit single-company request admitted by the public entry."""

    company: str
    provider: Optional[str]
    config_path: str
    config_format: str
    output_path: str
    entity_id: Optional[str]
    require_search: bool
    identity_payload: Optional[Dict[str, Any]]
    identity_snapshot_path: Optional[str]
    c06_authority_path: Optional[str]
    question_manifest: Optional[str]
    security_scope_id: Optional[str]
    search_policy: Optional[str]
    owner_refresh_config: Optional[str]
    refresh_admission_config: Optional[str]
    refresh_confirmation_id: Optional[str]
    spend_authorization: Optional[str]
    question_pack_size: int
    generation: SearchGenerationOptions
    work_lease_seconds: float
    shared_company_config: Optional[str]
    shared_company_recovery_only: bool
    native_source: Any = None


def draft_company_run_request(
    *,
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
    work_lease_seconds: float = DEFAULT_WORK_LEASE_SECONDS,
    shared_company_config: Optional[str] = None,
    shared_company_recovery_only: bool = False,
    native_source=None,
) -> CompanyRunRequest:
    """Assemble the explicit request value in the public entry's original order."""
    generation: SearchGenerationOptions = {}
    if thinking_enabled is not None:
        generation["thinking_enabled"] = thinking_enabled
    if max_output_tokens is not None:
        generation["max_output_tokens"] = max_output_tokens
    return CompanyRunRequest(
        company=company,
        provider=provider,
        config_path=config,
        config_format=config_format,
        output_path=output,
        entity_id=entity_id,
        require_search=require_search,
        identity_payload=identity_payload,
        identity_snapshot_path=identity_snapshot_path,
        c06_authority_path=c06_authority_path,
        question_manifest=question_manifest,
        security_scope_id=security_scope_id,
        search_policy=search_policy,
        owner_refresh_config=owner_refresh_config,
        refresh_admission_config=refresh_admission_config,
        refresh_confirmation_id=refresh_confirmation_id,
        spend_authorization=spend_authorization,
        question_pack_size=question_pack_size,
        generation=generation,
        work_lease_seconds=work_lease_seconds,
        shared_company_config=shared_company_config,
        shared_company_recovery_only=shared_company_recovery_only,
        native_source=native_source,
    )


def admit_company_run_request(
    draft: CompanyRunRequest,
    *,
    validate_work_lease_seconds,
) -> CompanyRunRequest:
    """Admit the request's guard and lease policy before any file read.

    The public entry's original order: the recovery guard and the lease
    validation run before the shared document is read, so an invalid lease
    keeps its original uncaught precedence.
    """
    if draft.shared_company_recovery_only and draft.shared_company_config is None:
        raise ValueError("shared_recovery_original_config_required_no_legacy_fallback")
    if draft.shared_company_recovery_only:
        return draft
    lease_seconds = validate_work_lease_seconds(draft.work_lease_seconds)
    return replace(draft, work_lease_seconds=lease_seconds)


def admit_company_run_controls(
    request: CompanyRunRequest,
    *,
    validate_search_generation_controls,
) -> CompanyRunRequest:
    """Admit the generation controls and pack defaults after the shared read.

    Recovery-only runs keep the pack defaults but skip today's controls
    validation, exactly like the entry's original inline block.
    """
    if not request.shared_company_recovery_only:
        validate_search_generation_controls(
            request.generation.get("thinking_enabled"),
            request.generation.get("max_output_tokens"),
        )
    return replace(request, generation=_admitted_generation(request))


def _admitted_generation(draft: CompanyRunRequest) -> SearchGenerationOptions:
    generation: SearchGenerationOptions = {**draft.generation}
    if draft.question_pack_size > 1:
        generation.setdefault("thinking_enabled", True)
        generation.setdefault("max_output_tokens", DEFAULT_MAX_OUTPUT_TOKENS)
    return generation


@dataclass(frozen=True, slots=True)
class CompanyRunCoordinates:
    """The run coordinates the original work lifecycle binds for one dispatch."""

    entity_id: Optional[str]
    lease_seconds: float
    route_id: str
    provider_name: str
    model_requested: str
    model_resolution: Optional[Dict[str, Any]]
    budget_policy: Optional[Dict[str, Any]]
    budget_route: Optional[Dict[str, Any]]
