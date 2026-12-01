"""Provider cooldown policy for ordered quick-scan dispatch."""

from __future__ import annotations

import hashlib
import math
import time
import uuid
from dataclasses import dataclass
from datetime import datetime, timezone
from pathlib import Path
from typing import Callable, Optional

from src.storage.provider_health_repo import ProviderHealthRepository


def _utc_text(epoch_seconds: float) -> str:
    return datetime.fromtimestamp(epoch_seconds, tz=timezone.utc).isoformat().replace("+00:00", "Z")


def _keeps_prior_cooldown(prior: float, proposed: float, prior_source: str) -> bool:
    return prior > proposed or (prior == proposed and prior_source == "retry_after")


@dataclass(frozen=True)
class HealthDecision:
    allowed: bool
    reason: Optional[str] = None
    wait_seconds: Optional[float] = None
    next_probe_at: Optional[str] = None
    reset_at_source: Optional[str] = None
    probe_token: Optional[str] = None


class QuickScanProviderHealth:
    """Decide provider cooldown and one-at-a-time half-open probes.

    A refusal without trusted Retry-After metadata opens a future probe
    opportunity. An expired in-flight probe is ambiguous and ends in a
    fresh cooldown.
    """

    def __init__(self, path: Path, *, clock: Callable[[], float] = time.time) -> None:
        self.path = Path(path)
        self.clock = clock
        self.__repository = ProviderHealthRepository(self.path)

    @staticmethod
    def _positive_seconds(value: float, label: str, *, maximum: float = 86400) -> float:
        if isinstance(value, bool) or not isinstance(value, (int, float)):
            raise ValueError(f"{label} must be a positive number")
        value = float(value)
        if not math.isfinite(value) or value <= 0 or value > maximum:
            raise ValueError(f"{label} must be between 0 and {maximum:g} seconds")
        return value

    @staticmethod
    def _key(value: str, label: str) -> str:
        if not isinstance(value, str) or not value:
            raise ValueError(f"{label} is required")
        # Only opaque fingerprints enter the repository, even for malformed IDs.
        return hashlib.sha256(value.encode("utf-8")).hexdigest()

    def _now(self) -> float:
        value = self.clock()
        if (
            isinstance(value, bool)
            or not isinstance(value, (int, float))
            or not math.isfinite(value)
            or value <= 0
        ):
            raise ValueError("invalid quick-scan health clock")
        return float(value)

    def admit(
        self,
        *,
        route_id: str,
        group_id: str,
        unknown_reset_cooldown_seconds: int,
        probe_lease_seconds: float = 180,
    ) -> HealthDecision:
        """Atomically admit a normal request or the group's one half-open probe."""
        cooldown = self._positive_seconds(
            unknown_reset_cooldown_seconds, "unknown_reset_cooldown_seconds"
        )
        lease = self._positive_seconds(probe_lease_seconds, "probe_lease_seconds")
        route_id = self._key(route_id, "route_id")
        group_id = self._key(group_id, "group_id")
        now = self._now()
        with self.__repository.change_health() as health:
            group = health.group(group_id)
            if group is not None and group.probe is not None:
                if now < group.probe.until:
                    return HealthDecision(
                        False,
                        "quota_group_probe_in_flight",
                        group.probe.until - now,
                        _utc_text(group.probe.until),
                        group.reset_at_source,
                    )
                # An interrupted probe may have been sent and charged.
                next_probe = now + cooldown
                health.defer_probe(
                    group_id, token=group.probe.token, observed=now, until=next_probe
                )
                return HealthDecision(
                    False,
                    "quota_group_cooldown",
                    next_probe - now,
                    _utc_text(next_probe),
                    "unknown",
                )
            if group is not None and now < group.next_probe_at:
                return HealthDecision(
                    False,
                    "quota_group_cooldown",
                    group.next_probe_at - now,
                    _utc_text(group.next_probe_at),
                    group.reset_at_source,
                )
            route = health.route(route_id)
            if route is not None and now < route.cooldown_until:
                return HealthDecision(
                    False,
                    "route_rate_limited",
                    route.cooldown_until - now,
                    _utc_text(route.cooldown_until),
                    route.reset_at_source,
                )
            if group is None:
                return HealthDecision(True)
            token = uuid.uuid4().hex
            health.start_probe(group_id, token=token, until=now + lease)
            return HealthDecision(True, probe_token=token)

    def quota_exhausted(
        self,
        group_id: str,
        *,
        unknown_reset_cooldown_seconds: int,
        retry_after_seconds: Optional[float] = None,
    ) -> str:
        """Trip a shared group and preserve the strongest existing cooldown."""
        group_id = self._key(group_id, "group_id")
        cooldown = self._positive_seconds(
            unknown_reset_cooldown_seconds, "unknown_reset_cooldown_seconds"
        )
        wait = (
            self._positive_seconds(
                retry_after_seconds, "retry_after_seconds", maximum=100 * 365 * 86400
            )
            if retry_after_seconds is not None
            else cooldown
        )
        now = self._now()
        source = "retry_after" if retry_after_seconds is not None else "unknown"
        next_probe = now + wait
        with self.__repository.change_health() as health:
            existing = health.group(group_id)
            if existing is not None and _keeps_prior_cooldown(
                existing.next_probe_at, next_probe, existing.reset_at_source
            ):
                next_probe, source = existing.next_probe_at, existing.reset_at_source
            health.open_group(group_id, observed=now, until=next_probe, source=source)
            return _utc_text(next_probe)

    def rate_limited(self, route_id: str, *, cooldown_seconds: float, source: str) -> str:
        """Cool only the rate-limited route."""
        route_id = self._key(route_id, "route_id")
        if source not in {"retry_after", "unknown"}:
            raise ValueError("invalid quick-scan route cooldown source")
        wait = self._positive_seconds(
            cooldown_seconds, "cooldown_seconds", maximum=100 * 365 * 86400
        )
        now = self._now()
        until = now + wait
        with self.__repository.change_health() as health:
            existing = health.route(route_id)
            if existing is not None and _keeps_prior_cooldown(
                existing.cooldown_until, until, existing.reset_at_source
            ):
                until, source = existing.cooldown_until, existing.reset_at_source
            health.cool_route(route_id, observed=now, until=until, source=source)
            return _utc_text(until)

    def probe_succeeded(self, group_id: str, probe_token: Optional[str]) -> None:
        """Only the matching successful probe restores its own group."""
        if probe_token is None:
            return
        group_id = self._key(group_id, "group_id")
        with self.__repository.change_health() as health:
            health.clear_probe(group_id, token=probe_token)

    def probe_failed(
        self,
        group_id: str,
        probe_token: Optional[str],
        *,
        unknown_reset_cooldown_seconds: int,
    ) -> None:
        """A matching failed or ambiguous probe begins a new cooldown."""
        if probe_token is None:
            return
        group_id = self._key(group_id, "group_id")
        cooldown = self._positive_seconds(
            unknown_reset_cooldown_seconds, "unknown_reset_cooldown_seconds"
        )
        now = self._now()
        with self.__repository.change_health() as health:
            health.defer_probe(group_id, token=probe_token, observed=now, until=now + cooldown)
