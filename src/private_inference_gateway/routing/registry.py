"""Upstream runtime registry and health state."""

from __future__ import annotations

import asyncio
import time
from collections import deque
from dataclasses import dataclass, field
from typing import Any

from ..config import UpstreamSettings


@dataclass
class UpstreamRuntime:
    settings: UpstreamSettings
    healthy: bool | None = None
    consecutive_failures: int = 0
    latency_ms: float | None = None
    last_checked: float | None = None
    last_state_change: float | None = None
    last_failure: float | None = None
    recent_results: deque[bool] = field(
        default_factory=lambda: deque(maxlen=50), repr=False
    )

    @property
    def alias(self) -> str:
        return self.settings.alias

    @property
    def label(self) -> str:
        return self.settings.label

    @property
    def state(self) -> str:
        if self.healthy is True:
            return "ok"
        if self.healthy is False:
            return "error"
        return "unknown"

    @property
    def error_rate(self) -> float:
        if not self.recent_results:
            return 0.0
        failures = sum(1 for result in self.recent_results if not result)
        return failures / len(self.recent_results)

    def record_health(
        self,
        *,
        success: bool,
        latency_ms: float | None,
        now: float,
        failure_threshold: int,
        window: int,
    ) -> bool:
        """Record a health probe. Returns True when the state label changed."""
        previous = self.healthy
        self.last_checked = now
        if latency_ms is not None:
            self.latency_ms = latency_ms
        if window != self.recent_results.maxlen:
            self.recent_results = deque(self.recent_results, maxlen=window)
        self.recent_results.append(success)
        if success:
            self.consecutive_failures = 0
            self.healthy = True
        else:
            self.consecutive_failures += 1
            self.last_failure = now
            if self.consecutive_failures >= failure_threshold:
                self.healthy = False
        if previous is not self.healthy:
            self.last_state_change = now
        return previous is not self.healthy

    def record_request_result(
        self,
        *,
        success: bool,
        now: float,
        failure_threshold: int,
        window: int,
    ) -> bool:
        """Record a proxied-request result and trip the breaker if needed."""
        if window != self.recent_results.maxlen:
            self.recent_results = deque(self.recent_results, maxlen=window)
        self.recent_results.append(success)
        if success:
            self.consecutive_failures = 0
            return False
        self.consecutive_failures += 1
        self.last_failure = now
        if self.consecutive_failures >= failure_threshold and self.healthy is not False:
            self.healthy = False
            self.last_state_change = now
            return True
        return False

    def as_dict(self) -> dict[str, Any]:
        return {
            "alias": self.alias,
            "backend": self.settings.backend,
            "upstream": self.settings.label,
            "priority": self.settings.priority,
            "weight": self.settings.weight,
            "state": self.state,
            "healthy": self.healthy,
            "latency_ms": round(self.latency_ms, 3) if self.latency_ms is not None else None,
            "consecutive_failures": self.consecutive_failures,
            "last_checked_seconds_ago": (
                round(time.monotonic() - self.last_checked, 3)
                if self.last_checked is not None
                else None
            ),
            "error_rate": round(self.error_rate, 4),
        }


class UpstreamRegistry:
    """An atomically swappable alias-to-upstream mapping."""

    def __init__(self, models: list[UpstreamSettings], *, window: int = 50) -> None:
        self._window = window
        self._models: dict[str, tuple[UpstreamRuntime, ...]] = {}
        self._replace(models)

    def _build(
        self, models: list[UpstreamSettings]
    ) -> dict[str, tuple[UpstreamRuntime, ...]]:
        grouped: dict[str, list[UpstreamRuntime]] = {}
        for model in models:
            grouped.setdefault(model.alias, []).append(
                UpstreamRuntime(settings=model, recent_results=deque(maxlen=self._window))
            )
        return {alias: tuple(runtimes) for alias, runtimes in grouped.items()}

    def _replace(self, models: list[UpstreamSettings]) -> None:
        self._models = self._build(models)

    async def replace(
        self, models: list[UpstreamSettings], *, preserve_health: bool = True
    ) -> None:
        new_models = self._build(models)
        if preserve_health:
            old = {
                (runtime.alias, runtime.label): runtime
                for runtimes in self._models.values()
                for runtime in runtimes
            }
            for runtimes in new_models.values():
                for runtime in runtimes:
                    previous = old.get((runtime.alias, runtime.label))
                    if previous is None:
                        continue
                    runtime.healthy = previous.healthy
                    runtime.consecutive_failures = previous.consecutive_failures
                    runtime.latency_ms = previous.latency_ms
                    runtime.last_checked = previous.last_checked
                    runtime.last_state_change = previous.last_state_change
                    runtime.last_failure = previous.last_failure
                    runtime.recent_results = deque(
                        previous.recent_results, maxlen=runtime.recent_results.maxlen
                    )
        self._models = new_models
        await asyncio.sleep(0)

    def snapshot(self, alias: str) -> tuple[UpstreamRuntime, ...]:
        return self._models.get(alias, ())

    def set_window(self, window: int) -> None:
        self._window = window
        for runtime in self.all_runtimes():
            if runtime.recent_results.maxlen != window:
                runtime.recent_results = deque(runtime.recent_results, maxlen=window)

    @property
    def aliases(self) -> tuple[str, ...]:
        return tuple(sorted(self._models))

    def all_runtimes(self) -> list[UpstreamRuntime]:
        return [runtime for runtimes in self._models.values() for runtime in runtimes]

    def entries(self) -> list[tuple[str, str]]:
        return [(runtime.alias, runtime.label) for runtime in self.all_runtimes()]

    def alias_ready(self, alias: str) -> bool:
        return any(runtime.healthy is True for runtime in self.snapshot(alias))

    def ready_models(self) -> dict[str, dict[str, Any]]:
        details: dict[str, dict[str, Any]] = {}
        for alias in self.aliases:
            runtimes = self.snapshot(alias)
            healthy = sum(1 for runtime in runtimes if runtime.healthy is True)
            details[alias] = {
                "status": "ok" if healthy > 0 else "error",
                "healthy_upstreams": healthy,
                "total_upstreams": len(runtimes),
                "upstreams": [
                    {
                        "upstream": runtime.label,
                        "state": runtime.state,
                        "latency_ms": (
                            round(runtime.latency_ms, 3)
                            if runtime.latency_ms is not None
                            else None
                        ),
                    }
                    for runtime in runtimes
                ],
            }
        return details

    def mark_request_failure(
        self, runtime: UpstreamRuntime, *, failure_threshold: int
    ) -> bool:
        return runtime.record_request_result(
            success=False,
            now=time.monotonic(),
            failure_threshold=failure_threshold,
            window=self._window,
        )

    def mark_request_success(self, runtime: UpstreamRuntime) -> None:
        runtime.record_request_result(
            success=True,
            now=time.monotonic(),
            failure_threshold=1,
            window=self._window,
        )