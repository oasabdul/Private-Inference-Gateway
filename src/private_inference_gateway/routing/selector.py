"""Healthy-upstream ordering for priority, weighted, and least-errors strategies."""

from __future__ import annotations

import random

from ..config import RoutingSettings
from .registry import UpstreamRegistry, UpstreamRuntime


def _weighted_order(
    runtimes: list[UpstreamRuntime], rng: random.Random
) -> list[UpstreamRuntime]:
    remaining = list(runtimes)
    ordered: list[UpstreamRuntime] = []
    while remaining:
        total = sum(runtime.settings.weight for runtime in remaining)
        choice = rng.uniform(0.0, total)
        cursor = 0.0
        selected = remaining[-1]
        for runtime in remaining:
            cursor += runtime.settings.weight
            if choice <= cursor:
                selected = runtime
                break
        ordered.append(selected)
        remaining.remove(selected)
    return ordered


class UpstreamSelector:
    def __init__(
        self,
        registry: UpstreamRegistry,
        routing: RoutingSettings,
        *,
        rng: random.Random | None = None,
    ) -> None:
        self._registry = registry
        self._routing = routing
        self._rng = rng or random.Random()

    @property
    def strategy(self) -> str:
        return self._routing.strategy

    def update_routing(self, routing: RoutingSettings) -> None:
        self._routing = routing

    def candidates(self, alias: str, *, exclude: set[str] | None = None) -> list[UpstreamRuntime]:
        excluded = exclude or set()
        healthy = [
            runtime
            for runtime in self._registry.snapshot(alias)
            if runtime.healthy is True and runtime.label not in excluded
        ]
        return self.order(healthy)

    def order(self, runtimes: list[UpstreamRuntime]) -> list[UpstreamRuntime]:
        if not runtimes:
            return []
        if self.strategy == "priority":
            return self._priority_order(runtimes)
        if self.strategy == "weighted":
            return _weighted_order(runtimes, self._rng)
        return self._least_errors_order(runtimes)

    def _priority_order(self, runtimes: list[UpstreamRuntime]) -> list[UpstreamRuntime]:
        by_priority: dict[int, list[UpstreamRuntime]] = {}
        for runtime in runtimes:
            by_priority.setdefault(runtime.settings.priority, []).append(runtime)
        ordered: list[UpstreamRuntime] = []
        for priority in sorted(by_priority):
            ordered.extend(_weighted_order(by_priority[priority], self._rng))
        return ordered

    @staticmethod
    def _least_errors_order(runtimes: list[UpstreamRuntime]) -> list[UpstreamRuntime]:
        return sorted(
            runtimes,
            key=lambda runtime: (
                runtime.error_rate,
                runtime.settings.priority,
                -runtime.settings.weight,
                runtime.label,
            ),
        )