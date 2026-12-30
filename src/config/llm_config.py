#!/usr/bin/env python3
# -*- coding: utf-8 -*-
"""LLM API 配置管理器。

从配置文件加载多个 LLM API 配置，支持自动切换和备用。
"""

import copy
import hashlib
import json
import math
import os
import re
from pathlib import Path
from typing import Any, Dict, List, Optional, cast

from src.config.settings import (
    DEFAULT_LLM_CONFIG_FILE,
    DEFAULT_MAX_RETRIES,
    DEFAULT_TIMEOUT,
    MIMO_TOKEN_PLAN_BASE_URL,
)
from src.interfaces.model_resolution import normalize_model_resolution
from src.interfaces.search_controls import (
    normalize_reasoning_effort,
    normalize_thinking_control,
)
from src.storage.atomic_output import atomic_write_text
from src.utils.logger import get_logger, log_caught_failure

logger = get_logger(__name__)


def provider_credential_env_names(provider_name: str, base_url: str = "") -> tuple[str, ...]:
    """Return ordered environment variable names for one provider's API key."""
    normalized = (provider_name or "").casefold()
    if normalized == "glm":
        return (
            "ZAI_API_KEY",
            "GLM_API_KEY",
            "ZHIPU_API_KEY",
            "GLM_KEY",
            "API_KEY",
            "LLM_API_KEY",
        )
    if normalized == "mimo":
        if isinstance(base_url, str) and base_url.casefold().startswith(
            MIMO_TOKEN_PLAN_BASE_URL.casefold()
        ):
            return (
                "MIMO_PLAN_API_KEY",
                "MIMO_API_KEY",
                "MIMO_KEY",
                "API_KEY",
                "LLM_API_KEY",
            )
        return (
            "MIMO_API_KEY",
            "MIMO_PLAN_API_KEY",
            "MIMO_KEY",
            "API_KEY",
            "LLM_API_KEY",
        )
    upper = (provider_name or "").upper()
    return (
        f"{upper}_API_KEY",
        f"{upper}_KEY",
        "API_KEY",
        "LLM_API_KEY",
    )


class LLMConfig:
    """LLM API 配置管理器。"""

    def __init__(self, config_file: str = DEFAULT_LLM_CONFIG_FILE):
        """初始化配置管理器。

        Args:
            config_file: 配置文件路径
        """
        self.config_file = Path(config_file)
        self.config: Dict[str, Any] = {}
        self._load_config()

    def _load_config(self) -> None:
        """从文件加载配置。"""
        if not self.config_file.exists():
            logger.warning("配置文件不存在: %s", self.config_file)
            self.config = {"default_provider": "deepseek", "providers": {}}
            return

        try:
            with open(self.config_file, "r", encoding="utf-8") as f:
                self.config = json.load(f)
            logger.info("成功加载 LLM 配置文件: %s", self.config_file)
        except json.JSONDecodeError as e:
            log_caught_failure(logger, e, 40, "配置文件 JSON 格式错误: %s", e)
            self.config = {"default_provider": "deepseek", "providers": {}}
        except (OSError, ValueError) as e:
            log_caught_failure(logger, e, 40, "加载配置文件失败: %s", e)
            self.config = {"default_provider": "deepseek", "providers": {}}

    def get_default_provider(self) -> str:
        """获取默认的 LLM 提供者名称。"""
        return cast(str, self.config.get("default_provider", "deepseek"))

    def get_provider_config(self, provider_name: str) -> Optional[Dict[str, Any]]:
        """获取指定 LLM 提供者的配置。

        Args:
            provider_name: 提供者名称（如：deepseek, minimax, glm）

        Returns:
            提供者配置字典，如果不存在返回 None
        """
        providers: Dict[str, Any] = cast(Dict[str, Any], self.config.get("providers", {}))
        return cast(Optional[Dict[str, Any]], providers.get(provider_name))

    def get_enabled_providers(self) -> Dict[str, Dict[str, Any]]:
        """获取所有已启用的 LLM 提供者。

        Returns:
            {provider_name: provider_config} 字典
        """
        providers = self.config.get("providers", {})
        enabled = {
            name: config for name, config in providers.items() if config.get("enabled", False)
        }
        logger.info(f"已启用的 LLM 提供者: {list(enabled.keys())}")
        return enabled

    def get_api_key(self, provider_name: str) -> Optional[str]:
        """获取指定提供者的 API 密钥。

        Args:
            provider_name: 提供者名称

        Returns:
            API 密钥字符串，如果不存在或未启用返回 None
        """
        config = self.get_provider_config(provider_name)
        if not config:
            logger.warning("提供者配置不存在: %s", provider_name)
            return None

        if not config.get("enabled", False):
            logger.warning("提供者未启用: %s", provider_name)
            return None

        api_key = cast(Optional[str], config.get("api_key", ""))
        if not api_key:
            logger.warning("提供者 API 密钥为空: %s", provider_name)
            return None

        return api_key

    def get_base_url(self, provider_name: str) -> str:
        """获取指定提供者的 API base URL。

        Args:
            provider_name: 提供者名称

        Returns:
            Base URL 字符串
        """
        config = self.get_provider_config(provider_name)
        if not config:
            return ""
        return cast(str, config.get("base_url", ""))

    def get_model(self, provider_name: str) -> str:
        """获取指定提供者的默认模型名称。

        Args:
            provider_name: 提供者名称

        Returns:
            模型名称字符串
        """
        config = self.get_provider_config(provider_name)
        if not config:
            return ""
        return cast(str, config.get("model", ""))

    def get_quick_scan_model_resolution(self) -> Dict[str, Any]:
        """Return one validated, detached permission projection for this call."""
        # The providers package eagerly imports this config; defer its shared
        # resolution helper until runtime to avoid an import cycle.

        return normalize_model_resolution(self.config.get("quick_scan_model_resolution"))

    def get_quick_scan_model_policy(self, default_provider: Optional[str] = None) -> Dict[str, Any]:
        """Return one immutable-at-call-time ordered quick-scan route snapshot.

        The optional policy lives in this StockQA-owned config file under
        ``quick_scan_model_policy``. An absent or unconfigured policy preserves
        the legacy single-provider behavior. Active routes follow the order in
        the saved policy; the returned fingerprint changes even if a user edits
        the route order but reuses the same policy_id.
        """
        resolution = self.get_quick_scan_model_resolution()
        policy = self.config.get("quick_scan_model_policy")
        if policy is None or (isinstance(policy, dict) and policy.get("configured") is False):
            provider = default_provider or self.get_default_provider()
            provider_config = self.get_provider_config(provider) or {}
            model = provider_config.get("model", "")
            has_key = self._has_provider_credential(provider, provider_config)
            route = {
                "id": "legacy-default",
                "provider_config_ref": provider,
                "model": model,
                "enabled": True,
                "eligible": has_key,
                "unavailable_reason": None if has_key else "provider_credential_missing",
                "model_resolution": copy.deepcopy(resolution),
            }
            version_projection = {
                "mode": "legacy-single-provider",
                "provider": provider,
                "model": model,
            }
            if resolution["aliases"]:
                version_projection["quick_scan_model_resolution"] = resolution
            version_input = json.dumps(
                version_projection,
                sort_keys=True,
                separators=(",", ":"),
            )
            return {
                "configured": False,
                "policy_id": "legacy-single-provider",
                "policy_version": "legacy-single-provider@"
                + hashlib.sha256(version_input.encode("utf-8")).hexdigest()[:12],
                "routes": [route],
                "required_capabilities": ["web_search", "structured_output"],
                "max_attempts_per_dispatch_round": 1,
            }

        if not isinstance(policy, dict):
            raise ValueError("quick_scan_model_policy必须是对象")
        self.validate_quick_scan_model_policy(policy)

        routes: List[Dict[str, Any]] = []
        providers = self.config.get("providers", {})
        for entry in policy["models"]:
            if not entry["enabled"]:
                continue
            provider_ref = entry["provider_config_ref"]
            provider_config = providers.get(provider_ref)
            if not isinstance(provider_config, dict):
                raise ValueError(f"模型策略引用了不存在的StockQA提供商配置: {provider_ref}")
            enabled = provider_config.get("enabled") is True
            has_key = self._has_provider_credential(provider_ref, provider_config)
            reason = None
            if not enabled:
                reason = "provider_config_disabled"
            elif not has_key:
                reason = "provider_credential_missing"
            route_entry: Dict[str, Any] = {
                "id": entry["id"],
                "provider_config_ref": provider_ref,
                "model": entry["model"],
                "quota_group": entry["quota_group"],
                "max_in_flight": entry["max_in_flight"],
                "enabled": True,
                "eligible": enabled and has_key,
                "unavailable_reason": reason,
                "model_resolution": copy.deepcopy(resolution),
            }
            provider_effort = provider_config.get("reasoning_effort")
            provider_thinking = (
                provider_config.get("thinking")
                if "thinking" in provider_config
                else provider_config.get("thinking_enabled")
            )
            if provider_effort is not None and provider_thinking is not None:
                raise ValueError(
                    f"提供商配置 {provider_ref} 不能同时配置 reasoning_effort 和 thinking"
                )
            route_effort = entry.get("reasoning_effort")
            route_thinking = entry.get("thinking")
            if route_effort is not None and route_thinking is not None:
                raise ValueError(f"模型路由 {entry['id']} 不能同时配置 reasoning_effort 和 thinking")
            if route_effort is not None:
                route_entry["reasoning_effort"] = normalize_reasoning_effort(route_effort)
            elif route_thinking is not None:
                route_entry["thinking"] = normalize_thinking_control(route_thinking)
            elif provider_effort is not None:
                route_entry["reasoning_effort"] = normalize_reasoning_effort(provider_effort)
            elif provider_thinking is not None:
                route_entry["thinking"] = normalize_thinking_control(provider_thinking)
            routes.append(route_entry)

        version_projection = policy
        if resolution["aliases"]:
            version_projection = {
                "quick_scan_model_policy": policy,
                "quick_scan_model_resolution": resolution,
            }
        canonical = json.dumps(
            version_projection, ensure_ascii=False, sort_keys=True, separators=(",", ":")
        )
        digest = hashlib.sha256(canonical.encode("utf-8")).hexdigest()[:16]
        result = {
            "configured": True,
            "policy_id": policy["policy_id"],
            "policy_version": f"{policy['policy_id']}@{digest}",
            "routes": routes,
            "quota_groups": [
                {
                    "id": group["id"],
                    "max_in_flight": group["max_in_flight"],
                    "unknown_reset_cooldown_seconds": group.get(
                        "unknown_reset_cooldown_seconds", 18000
                    ),
                    "half_open_probe_limit": group.get("half_open_probe_limit", 1),
                }
                for group in policy["quota_groups"]
            ],
            "dispatch": {
                "max_in_flight_total": policy["dispatch"]["max_in_flight_total"],
            },
            "budget": copy.deepcopy(policy["budget"]),
            "cost_policy": copy.deepcopy(policy["cost_policy"]),
            "required_capabilities": list(
                policy["dispatch"].get("required_capabilities", ["web_search", "structured_output"])
            ),
            "max_attempts_per_dispatch_round": policy.get("fallback", {}).get(
                "max_attempts_per_dispatch_round", 2
            ),
        }
        if policy.get("fallback", {}).get("on_timeout") == "fallback_next":
            result["on_timeout"] = "fallback_next"
        if policy["dispatch"].get("on_preferred_capacity_full") == "overflow_next":
            result["on_preferred_capacity_full"] = "overflow_next"
        return result

    def save_quick_scan_model_policy(self, policy: Dict[str, Any]) -> Dict[str, Any]:
        """Atomically save a validated policy for the next run.

        A running LLMRunner retains the snapshot it loaded at run start. This
        method never stores provider credentials inside the policy object.
        """
        self.validate_quick_scan_model_policy(policy)
        # Validate provider references and model selection before touching disk.
        snapshot_policy = copy.deepcopy(self.config)
        snapshot_policy["quick_scan_model_policy"] = copy.deepcopy(policy)
        previous = self.config
        self.config = snapshot_policy
        try:
            self.get_quick_scan_model_policy()
        except Exception:
            self.config = previous
            raise

        self.config = previous
        self.config_file.parent.mkdir(parents=True, exist_ok=True)
        encoded = json.dumps(snapshot_policy, ensure_ascii=False, indent=2) + "\n"
        atomic_write_text(self.config_file, encoded, newline="\n")

        self.config = snapshot_policy
        return self.get_quick_scan_model_policy()

    @staticmethod
    def _validate_quick_scan_policy(policy: Dict[str, Any]) -> None:
        """Compatibility entry for existing callers of the former private API."""
        LLMConfig.validate_quick_scan_model_policy(policy)

    @staticmethod
    def validate_quick_scan_model_policy(policy: Dict[str, Any]) -> None:
        """Validate a policy without file I/O, provider setup, or mutation.

        Public callers can validate a draft before saving it. Provider-reference
        resolution remains part of ``get/save_quick_scan_model_policy``.
        """
        if not isinstance(policy, dict):
            raise ValueError("quick_scan_model_policy必须是对象")
        LLMConfig._reject_secret_fields(policy)

        def obj(value: Any, path: str, keys: set[str]) -> Dict[str, Any]:
            if not isinstance(value, dict):
                raise ValueError(f"{path}必须是对象")
            missing = keys - set(value)
            if missing:
                raise ValueError(f"{path}字段缺失 (missing={sorted(missing)})")
            return value

        def text(value: Any, path: str, max_length: Optional[int] = None) -> str:
            if not isinstance(value, str) or not value.strip():
                raise ValueError(f"{path}必须是非空字符串")
            if max_length is not None and len(value) > max_length:
                raise ValueError(f"{path}长度不能超过{max_length}字符")
            return value

        def boolean(value: Any, path: str) -> None:
            if type(value) is not bool:
                raise ValueError(f"{path}必须是布尔值")

        def integer(value: Any, path: str, low: int, high: Optional[int] = None) -> None:
            if type(value) is not int or value < low or (high is not None and value > high):
                raise ValueError(f"{path}整数范围不符合v2策略约束")

        def number(value: Any, path: str, low: float, exclusive: bool = False) -> None:
            try:
                finite = type(value) in (int, float) and math.isfinite(value)
            except OverflowError:
                finite = False
            if not finite or (value <= low if exclusive else value < low):
                raise ValueError(f"{path}数值范围不符合v2策略约束")

        def const(value: Any, expected: Any, path: str) -> None:
            if type(value) is not type(expected) or value != expected:
                raise ValueError(f"{path}必须为{expected!r}")

        root = obj(
            policy,
            "quick_scan_model_policy",
            {
                "schema_version",
                "policy_id",
                "execution_owner",
                "configured",
                "dispatch",
                "budget",
                "cost_policy",
                "quota_groups",
                "models",
            },
        )
        const(root["schema_version"], "2.0.0", "schema_version")
        text(root["policy_id"], "policy_id", max_length=200)
        const(root["execution_owner"], "StockQAbyLLM", "execution_owner")
        const(root["configured"], True, "configured")

        dispatch = obj(
            root["dispatch"],
            "dispatch",
            {"max_in_flight_total"},
        )
        integer(dispatch["max_in_flight_total"], "dispatch.max_in_flight_total", 1, 32)
        if "max_questions_per_pack" in dispatch:
            integer(dispatch["max_questions_per_pack"], "dispatch.max_questions_per_pack", 1)
        if "one_entity_per_pack" in dispatch:
            const(dispatch["one_entity_per_pack"], True, "dispatch.one_entity_per_pack")
        if "separate_score_and_fact_packs" in dispatch:
            const(
                dispatch["separate_score_and_fact_packs"],
                True,
                "dispatch.separate_score_and_fact_packs",
            )
        if "required_capabilities" in dispatch:
            caps = dispatch["required_capabilities"]
            if (
                not isinstance(caps, list)
                or any(not isinstance(cap, str) or not cap.strip() for cap in caps)
                or len(set(caps)) != len(caps)
            ):
                raise ValueError("dispatch.required_capabilities必须是唯一非空字符串列表")
        if "on_preferred_capacity_full" in dispatch:
            mode = dispatch["on_preferred_capacity_full"]
            if not isinstance(mode, str) or mode not in {"wait", "overflow_next"}:
                raise ValueError(
                    "dispatch.on_preferred_capacity_full必须是wait或overflow_next"
                )
        if "speculative_racing" in dispatch:
            const(dispatch["speculative_racing"], False, "dispatch.speculative_racing")

        budget = obj(
            root["budget"],
            "budget",
            {"currency", "max_cost", "max_requests", "max_cost_per_attempt"},
        )
        currency = text(budget["currency"], "budget.currency")
        if re.fullmatch(r"[A-Z]{3}", currency) is None:
            raise ValueError("budget.currency必须是三个大写ASCII字母")
        number(budget["max_cost"], "budget.max_cost", 0, exclusive=True)
        integer(budget["max_requests"], "budget.max_requests", 1)
        number(budget["max_cost_per_attempt"], "budget.max_cost_per_attempt", 0, exclusive=True)
        if "max_daily_utc_cost" in budget and budget["max_daily_utc_cost"] is not None:
            number(budget["max_daily_utc_cost"], "budget.max_daily_utc_cost", 0, exclusive=True)
        if "reset_on_restart" in budget:
            const(budget["reset_on_restart"], False, "budget.reset_on_restart")

        cost = obj(
            root["cost_policy"],
            "cost_policy",
            {"pricing_basis"},
        )
        if not isinstance(cost["pricing_basis"], str) or cost["pricing_basis"] not in {
            "verified_rate_card",
            "user_cap",
        }:
            raise ValueError("cost_policy.pricing_basis不受支持")
        pricing_ref = cost.get("pricing_ref")
        if pricing_ref is not None:
            text(pricing_ref, "cost_policy.pricing_ref")
        if "include_search_charges" in cost:
            boolean(cost["include_search_charges"], "cost_policy.include_search_charges")
        if "include_failed_attempts" in cost:
            boolean(cost["include_failed_attempts"], "cost_policy.include_failed_attempts")
        if "reserve_before_dispatch" in cost:
            const(cost["reserve_before_dispatch"], True, "cost_policy.reserve_before_dispatch")
        if "unknown_actual_cost_action" in cost:
            text(cost["unknown_actual_cost_action"], "cost_policy.unknown_actual_cost_action")

        groups = root["quota_groups"]
        if not isinstance(groups, list) or not groups:
            raise ValueError("quota_groups必须是非空数组")
        group_ids: set[str] = set()
        for index, value in enumerate(groups):
            path = f"quota_groups[{index}]"
            group = obj(
                value,
                path,
                {"id", "max_in_flight"},
            )
            group_id = text(group["id"], f"{path}.id", max_length=200)
            if group_id in group_ids:
                raise ValueError(f"quota_groups.id重复: {group_id}")
            group_ids.add(group_id)
            integer(group["max_in_flight"], f"{path}.max_in_flight", 1, 32)
            if group.get("window_seconds_hint") is not None:
                integer(group["window_seconds_hint"], f"{path}.window_seconds_hint", 1)
            if "unknown_reset_cooldown_seconds" in group:
                integer(
                    group["unknown_reset_cooldown_seconds"],
                    f"{path}.unknown_reset_cooldown_seconds",
                    1,
                    86400,
                )
            if "half_open_probe_limit" in group:
                const(group["half_open_probe_limit"], 1, f"{path}.half_open_probe_limit")

        models = root["models"]
        if not isinstance(models, list) or not models:
            raise ValueError("models必须是非空数组")
        route_ids: set[str] = set()
        active_count = 0
        for index, value in enumerate(models):
            path = f"models[{index}]"
            model = obj(
                value,
                path,
                {"id", "enabled", "provider_config_ref", "model", "quota_group", "max_in_flight"},
            )
            route_id = text(model["id"], f"{path}.id", max_length=200)
            if route_id in route_ids:
                raise ValueError(f"models.id重复: {route_id}")
            route_ids.add(route_id)
            boolean(model["enabled"], f"{path}.enabled")
            text(model["provider_config_ref"], f"{path}.provider_config_ref", max_length=200)
            text(model["model"], f"{path}.model", max_length=200)
            group_id = text(model["quota_group"], f"{path}.quota_group", max_length=200)
            if group_id not in group_ids:
                raise ValueError(f"{path}.quota_group引用不存在的组: {group_id}")
            integer(model["max_in_flight"], f"{path}.max_in_flight", 1, 32)
            has_effort = "reasoning_effort" in model and model["reasoning_effort"] is not None
            has_thinking = "thinking" in model and model["thinking"] is not None
            if has_effort and has_thinking:
                raise ValueError(f"{path}不能同时配置reasoning_effort和thinking")
            if has_effort:
                normalize_reasoning_effort(model["reasoning_effort"])
            if has_thinking:
                normalize_thinking_control(model["thinking"])
            active_count += int(model["enabled"])
        if active_count == 0:
            raise ValueError("模型策略至少需要一个enabled模型")

        if "fallback" in root:
            fallback = obj(root["fallback"], "fallback", set())
            for key, expected in {
                "on_quota_exhausted": "cooldown_group_then_next",
                "on_rate_limit": "respect_retry_after_then_next",
                "on_server_error": "bounded_retry_then_next",
                "on_auth_error": "disable_route_then_next",
                "on_invalid_request": "stop_without_fallback",
                "on_malformed_response": "bounded_retry_then_next",
                "on_missing_capability": "skip_before_dispatch",
                "on_low_score": "accept",
                "on_unknown_answer": "accept_with_gap",
                "on_fallback_success": "stop_dispatch_keep_primary_health",
            }.items():
                if key in fallback:
                    const(fallback[key], expected, f"fallback.{key}")
            if "on_timeout" in fallback and fallback["on_timeout"] not in {
                "reconcile_receipt_before_retry",
                "fallback_next",
            }:
                raise ValueError("fallback.on_timeout必须是reconcile_receipt_before_retry或fallback_next")
            if "max_attempts_per_dispatch_round" in fallback:
                integer(
                    fallback["max_attempts_per_dispatch_round"],
                    "fallback.max_attempts_per_dispatch_round",
                    1,
                    32,
                )

        if "comparison" in root:
            comparison = obj(root["comparison"], "comparison", {"enabled"})
            boolean(comparison["enabled"], "comparison.enabled")
            if "max_models_per_question" in comparison:
                integer(
                    comparison["max_models_per_question"],
                    "comparison.max_models_per_question",
                    2,
                    8,
                )
            comparison_enabled = comparison["enabled"]
            if "max_cost" in comparison:
                number(
                    comparison["max_cost"],
                    "comparison.max_cost",
                    0,
                    exclusive=comparison_enabled,
                )
            if "max_requests" in comparison:
                integer(
                    comparison["max_requests"],
                    "comparison.max_requests",
                    1 if comparison_enabled else 0,
                )
            if "same_input_and_cutoff_required" in comparison:
                const(
                    comparison["same_input_and_cutoff_required"],
                    True,
                    "comparison.same_input_and_cutoff_required",
                )
            if "separate_from_primary_fallback" in comparison:
                const(
                    comparison["separate_from_primary_fallback"],
                    True,
                    "comparison.separate_from_primary_fallback",
                )

        if "resume" in root:
            resume = obj(root["resume"], "resume", set())
            if "success_checkpoint" in resume:
                text(resume["success_checkpoint"], "resume.success_checkpoint")
            for key in (
                "replay_outbox_before_dispatch",
                "preserve_uncertain_requests",
                "persist_cooldowns_and_budget",
            ):
                if key in resume:
                    boolean(resume[key], f"resume.{key}")

    @staticmethod
    def _reject_secret_fields(value: Any) -> None:
        forbidden = {"api_key", "secret", "access_token", "refresh_token", "password"}
        if isinstance(value, dict):
            for key, child in value.items():
                if isinstance(key, str) and key.lower() in forbidden:
                    raise ValueError("模型策略不得包含API密钥或其他凭据字段")
                LLMConfig._reject_secret_fields(child)
        elif isinstance(value, list):
            for child in value:
                LLMConfig._reject_secret_fields(child)

    @staticmethod
    def _has_provider_credential(provider_name: str, provider_config: Dict[str, Any]) -> bool:
        if isinstance(provider_config.get("api_key"), str) and provider_config["api_key"].strip():
            return True
        base_url = provider_config.get("base_url")
        env_names = provider_credential_env_names(
            provider_name, base_url if isinstance(base_url, str) else ""
        )
        return any(bool(os.getenv(name)) for name in env_names)

    def get_timeout(self, provider_name: str) -> int:
        """获取指定提供者的超时时间。

        Args:
            provider_name: 提供者名称

        Returns:
            超时时间（秒）
        """
        config = self.get_provider_config(provider_name)
        if not config:
            return DEFAULT_TIMEOUT
        return cast(int, config.get("timeout", DEFAULT_TIMEOUT))

    def get_max_retries(self, provider_name: str) -> int:
        """获取指定提供者的最大重试次数。

        Args:
            provider_name: 提供者名称

        Returns:
            最大重试次数
        """
        config = self.get_provider_config(provider_name)
        if not config:
            return DEFAULT_MAX_RETRIES
        return cast(int, config.get("max_retries", DEFAULT_MAX_RETRIES))

    def is_provider_enabled(self, provider_name: str) -> bool:
        """检查提供者是否已启用。

        Args:
            provider_name: 提供者名称

        Returns:
            True 如果已启用，否则 False
        """
        config = self.get_provider_config(provider_name)
        if not config:
            return False
        return cast(bool, config.get("enabled", False))

    def reload(self) -> None:
        """重新加载配置文件。"""
        logger.info("重新加载 LLM 配置...")
        self._load_config()
