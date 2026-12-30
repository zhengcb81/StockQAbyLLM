"""Assemble the company's model providers after the original owner admission."""

from __future__ import annotations

from collections.abc import Callable
from dataclasses import dataclass, field
from logging import Logger
from pathlib import Path
from typing import TYPE_CHECKING, TypedDict

from src.config.settings import DEFAULT_LLM_CONFIG_FILE, DEFAULT_QUICK_SCAN_WORK_DB_FILENAME

if TYPE_CHECKING:
    from src.config.llm_config import LLMConfig
    from src.interfaces.quick_scan_owner_refresh import OwnerRefreshRoutingPort
    from src.interfaces.search_provider import SearchProvider
    from src.providers.llm_provider import LLMProvider
    from src.utils.quick_scan_cost_resolver import QuickScanCostResolver
    from src.utils.quick_scan_provider_health import QuickScanProviderHealth
    from src.utils.quick_scan_work_store import QuickScanWorkStore


class SearchGenerationOptions(TypedDict, total=False):
    thinking_enabled: bool
    max_output_tokens: int


@dataclass(frozen=True, slots=True)
class CompanyProviderOptions:
    company: str | None
    entity_id: str | None
    selected_provider: str | None
    require_search: bool
    question_pack_size: int
    generation_options: SearchGenerationOptions
    routing_authority: OwnerRefreshRoutingPort | None = None
    registered_protocol: str | None = None
    original_ledger: QuickScanWorkStore | None = None
    external_budget_policy: Callable[[dict], dict] | None = None
    recovery_routes: Callable[[dict], list[dict]] | None = None


@dataclass(frozen=True, slots=True)
class CompanyProviderDependencies:
    read_config: Callable[[str], LLMConfig]
    make_provider: Callable[..., LLMProvider]
    open_ledger: Callable[[Path], QuickScanWorkStore]
    make_health: Callable[[Path], QuickScanProviderHealth]
    make_cost_resolver: Callable[[Path, dict], QuickScanCostResolver]
    make_cascade: Callable[..., SearchProvider]
    build_route_providers: Callable[..., list[LLMProvider | None]]
    read_effective_mode: Callable[[Path], str]
    logger: Logger


@dataclass(frozen=True, slots=True)
class CompanyProviderPlan:
    provider: SearchProvider
    config: LLMConfig | None = None
    policy: dict | None = None
    shared_budget_policy: dict | None = None
    ledger: QuickScanWorkStore | None = None
    health: QuickScanProviderHealth | None = None
    cost_resolver: QuickScanCostResolver | None = None
    routes: list[dict] = field(default_factory=list)
    route_providers: list[LLMProvider | None] = field(default_factory=list)


def build_company_provider_plan(
    options: CompanyProviderOptions, dependencies: CompanyProviderDependencies
) -> CompanyProviderPlan:
    """Bind the original owner, load its policy, and create local provider clients."""
    if not options.require_search:
        if options.selected_provider is None:
            raise ValueError("provider 参数不能为 None")
        return CompanyProviderPlan(
            provider=dependencies.make_provider(
                provider_name=options.selected_provider,
                company_name=options.company,
                require_search=False,
                entity_id=options.entity_id,
                **options.generation_options,
            )
        )

    config = dependencies.read_config(DEFAULT_LLM_CONFIG_FILE)

    def read_policy() -> dict:
        return dependencies.read_config(str(config.config_file)).get_quick_scan_model_policy(
            default_provider=options.selected_provider
        )

    policy = config.get_quick_scan_model_policy(default_provider=options.selected_provider)
    if not policy["configured"]:
        if options.external_budget_policy is not None:
            raise ValueError("external_context_requires_configured_model_budget")
    shared_policy = (
        None if options.external_budget_policy is None else options.external_budget_policy(policy)
    )
    original_ledger = options.original_ledger
    routing = options.routing_authority

    def read_owner_policy() -> dict:
        fresh = read_policy()
        return (
            fresh
            if options.external_budget_policy is None
            else options.external_budget_policy(fresh)
        )

    if routing is not None:
        routing.assert_executor_policy(
            config.config_file,
            shared_policy or policy,
            executor_store=original_ledger,
            policy_reader=read_owner_policy if policy["configured"] else None,
        )

    if not policy["configured"]:
        selected = policy["routes"][0]
        return CompanyProviderPlan(
            provider=dependencies.make_provider(
                provider_name=selected["provider_config_ref"],
                model=selected["model"] or None,
                company_name=options.company,
                config_file=str(config.config_file),
                require_search=True,
                entity_id=options.entity_id,
                model_resolution=selected.get("model_resolution"),
                **options.generation_options,
            ),
            config=config,
            policy=policy,
            ledger=original_ledger,
        )

    resolver = dependencies.make_cost_resolver(
        config.config_file.parent / "quick_scan_rate_cards.json", policy
    )
    if (
        policy["cost_policy"]["pricing_basis"] == "verified_rate_card"
        and not resolver.has_pricing_reference
    ):
        dependencies.logger.warning(
            "Quick-scan rate card %s is unavailable. After the first provider attempt its "
            "reserved cost will remain unpriced and dispatch will pause.",
            policy["cost_policy"]["pricing_ref"],
        )
    ledger = (
        original_ledger
        if original_ledger is not None
        else dependencies.open_ledger(
            config.config_file.parent / DEFAULT_QUICK_SCAN_WORK_DB_FILENAME
        )
    )
    health = dependencies.make_health(config.config_file.parent / "quick_scan_health.sqlite")
    recovery = options.recovery_routes
    if recovery is not None:
        routes = recovery(policy)
    elif routing is not None:
        routes = routing.execution_routes(policy)
    else:
        routes = policy["routes"]
    clients: list[LLMProvider | None] = []
    for route in routes:
        if not route["eligible"] and recovery is None:
            clients.append(None)
            continue
        route_gen_options = dict(options.generation_options)
        if route.get("reasoning_effort") is not None:
            route_gen_options.pop("thinking_enabled", None)
            route_gen_options["reasoning_effort"] = route["reasoning_effort"]
        elif route.get("thinking") is not None:
            route_gen_options.pop("reasoning_effort", None)
            route_gen_options["thinking_enabled"] = route["thinking"]
        client = dependencies.make_provider(
            provider_name=route["provider_config_ref"],
            model=route["model"],
            company_name=options.company,
            config_file=str(config.config_file),
            require_search=True,
            entity_id=options.entity_id,
            model_resolution=route.get("model_resolution"),
            **route_gen_options,
        )
        client.max_retries = 1
        client.retry_strategy.max_retries = 1
        client.format_repair_budget = 0
        clients.append(client)

    def read_configured_policy() -> dict:
        try:
            fresh = read_policy()
            if fresh.get("configured"):
                return fresh
        except Exception:
            dependencies.logger.exception(
                "Quick-scan hot policy reload failed. Keeping the running revision."
            )
        return policy

    provider = dependencies.make_cascade(
        providers=clients,
        routes=routes,
        policy_version=policy["policy_version"],
        max_attempts_per_dispatch_round=policy["max_attempts_per_dispatch_round"],
        require_search=True,
        health_store=health,
        quota_groups=policy["quota_groups"],
        policy_source=(
            None
            if options.registered_protocol == "iqs.refresh_request/1.3.0"
            else {
                "policy_provider": read_configured_policy,
                "provider_factory": lambda snapshot: dependencies.build_route_providers(
                    snapshot,
                    company=options.company,
                    entity_id=options.entity_id,
                    config_file=config.config_file,
                    **options.generation_options,
                ),
                "effective_mode": lambda: dependencies.read_effective_mode(config.config_file),
            }
        ),
        **({"fallback_on_timeout": True} if policy.get("on_timeout") == "fallback_next" else {}),
        **(
            {"on_preferred_capacity_full": "overflow_next"}
            if policy.get("on_preferred_capacity_full") == "overflow_next"
            else {}
        ),
    )
    return CompanyProviderPlan(
        provider=provider,
        config=config,
        policy=policy,
        shared_budget_policy=shared_policy,
        ledger=ledger,
        health=health,
        cost_resolver=resolver,
        routes=routes,
        route_providers=clients,
    )
