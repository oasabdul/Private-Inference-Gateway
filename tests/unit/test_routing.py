"""Routing strategy, health state, and health-checker tests."""

from __future__ import annotations

import random
import time
from collections import deque

import httpx
import pytest

from private_inference_gateway.config import RoutingSettings, UpstreamSettings
from private_inference_gateway.metrics import GatewayMetrics
from private_inference_gateway.routing.health import HealthChecker
from private_inference_gateway.routing.registry import UpstreamRegistry, UpstreamRuntime
from private_inference_gateway.routing.selector import UpstreamSelector
from tests.helpers import sample_value


def _upstream(
    upstream: str = "http://primary.test",
    *,
    priority: int = 10,
    weight: int = 1,
    alias: str = "chat",
) -> UpstreamSettings:
    return UpstreamSettings(
        alias=alias,
        upstream=upstream,
        priority=priority,
        weight=weight,
        timeout_seconds=2,
    )


def _ready_registry(*settings: UpstreamSettings, window: int = 20) -> UpstreamRegistry:
    registry = UpstreamRegistry(list(settings), window=window)
    for runtime in registry.all_runtimes():
        runtime.healthy = True
    return registry


def _runtime(registry: UpstreamRegistry) -> UpstreamRuntime:
    return registry.snapshot("chat")[0]


def test_priority_order_beats_weight() -> None:
    primary = _upstream(priority=10, weight=1)
    backup = _upstream("http://backup.test", priority=20, weight=1000)
    registry = _ready_registry(primary, backup)
    selector = UpstreamSelector(
        registry, RoutingSettings(strategy="priority"), rng=random.Random(1)
    )
    ordered = selector.order(list(registry.snapshot("chat")))
    assert ordered[0].label == "http://primary.test"
    assert ordered[1].label == "http://backup.test"


def test_weighted_strategy_favours_heavier_upstream() -> None:
    light = _upstream("http://light.test", weight=1)
    heavy = _upstream("http://heavy.test", weight=100)
    registry = _ready_registry(light, heavy)
    selector = UpstreamSelector(
        registry, RoutingSettings(strategy="weighted"), rng=random.Random(1234)
    )
    first_choices = {"http://light.test": 0, "http://heavy.test": 0}
    for _ in range(300):
        ordered = selector.order(list(registry.snapshot("chat")))
        first_choices[ordered[0].label] += 1
    assert first_choices["http://heavy.test"] > 260
    assert first_choices["http://light.test"] > 0


def test_least_errors_orders_by_recent_error_rate() -> None:
    healthy = _upstream(priority=10)
    flaky = _upstream("http://flaky.test", priority=5)
    registry = _ready_registry(healthy, flaky)
    runtimes = {runtime.label: runtime for runtime in registry.snapshot("chat")}
    runtimes["http://flaky.test"].recent_results = deque(
        [False, False, False, True], maxlen=20
    )
    runtimes["http://primary.test"].recent_results = deque([True, True, True], maxlen=20)
    selector = UpstreamSelector(registry, RoutingSettings(strategy="least-errors"))
    ordered = selector.order(list(registry.snapshot("chat")))
    assert ordered[0].label == "http://primary.test"


def test_candidates_filter_unhealthy_and_excluded() -> None:
    primary = _upstream(priority=10)
    backup = _upstream("http://backup.test", priority=20)
    registry = _ready_registry(primary, backup)
    registry.snapshot("chat")[1].healthy = False
    selector = UpstreamSelector(registry, RoutingSettings(strategy="priority"))
    candidates = selector.candidates("chat")
    assert [runtime.label for runtime in candidates] == ["http://primary.test"]
    assert selector.candidates("chat", exclude={"http://primary.test"}) == []
    assert selector.candidates("missing") == []


def test_health_failure_threshold_and_recovery() -> None:
    registry = _ready_registry(_upstream())
    runtime = _runtime(registry)
    now = time.monotonic()
    assert runtime.record_health(
        success=False, latency_ms=5, now=now, failure_threshold=2, window=20
    ) is False
    assert runtime.healthy is True  # still within the threshold
    assert runtime.record_health(
        success=False, latency_ms=5, now=now + 1, failure_threshold=2, window=20
    )
    assert runtime.healthy is False
    assert runtime.state == "error"
    assert runtime.record_health(
        success=True, latency_ms=3, now=now + 2, failure_threshold=2, window=20
    )
    assert runtime.healthy is True
    assert runtime.consecutive_failures == 0


def test_unknown_state_is_not_ready() -> None:
    registry = UpstreamRegistry([_upstream()], window=20)
    assert registry.alias_ready("chat") is False
    details = registry.ready_models()["chat"]
    assert details["status"] == "error"
    assert details["healthy_upstreams"] == 0
    assert details["upstreams"][0]["state"] == "unknown"


def test_request_failures_trip_breaker_and_success_resets() -> None:
    registry = _ready_registry(_upstream())
    runtime = _runtime(registry)
    assert registry.mark_request_failure(runtime, failure_threshold=2) is False
    assert runtime.healthy is True
    assert registry.mark_request_failure(runtime, failure_threshold=2) is True
    assert runtime.healthy is False
    assert registry.alias_ready("chat") is False


@pytest.mark.asyncio
async def test_health_checker_updates_state_and_metrics() -> None:
    registry = UpstreamRegistry([_upstream()], window=20)
    metrics = GatewayMetrics()
    status = {"value": 200}

    def handler(request: httpx.Request) -> httpx.Response:
        return httpx.Response(status["value"], json={"status": "ok"})

    client = httpx.AsyncClient(transport=httpx.MockTransport(handler))
    checker = HealthChecker(
        registry=registry,
        routing=RoutingSettings(
            health_check_interval_seconds=3600,
            health_check_timeout_seconds=1,
            failure_threshold=1,
        ),
        client=client,
        metrics=metrics,
    )
    results = await checker.check_all(force=True)
    assert results[0]["healthy"] is True
    assert registry.alias_ready("chat") is True
    rendered = metrics.render().decode()
    assert sample_value(
        rendered, "pai_gateway_upstream_up", model="chat", upstream="http://primary.test"
    ) == 1.0

    status["value"] = 503
    await checker.check_all(force=True)
    assert registry.alias_ready("chat") is False
    rendered = metrics.render().decode()
    assert sample_value(
        rendered, "pai_gateway_upstream_up", model="chat", upstream="http://primary.test"
    ) == 0.0
    await client.aclose()


@pytest.mark.asyncio
async def test_health_checker_respects_unhealthy_cooldown() -> None:
    routing = RoutingSettings(
        health_check_interval_seconds=10,
        unhealthy_cooldown_seconds=30,
        failure_threshold=1,
    )
    registry = UpstreamRegistry([_upstream()], window=20)
    runtime = _runtime(registry)
    runtime.healthy = False
    now = time.monotonic()
    runtime.last_checked = now - 20
    runtime.last_state_change = now - 5
    client = httpx.AsyncClient(transport=httpx.MockTransport(lambda request: httpx.Response(200)))
    checker = HealthChecker(
        registry=registry,
        routing=routing,
        client=client,
        metrics=GatewayMetrics(),
    )
    assert checker._is_due(runtime, now) is False  # cooldown not elapsed
    runtime.last_state_change = now - 31
    assert checker._is_due(runtime, now) is True
    await client.aclose()


@pytest.mark.asyncio
async def test_registry_reload_preserves_matching_health() -> None:
    registry = _ready_registry(_upstream())
    runtime = _runtime(registry)
    runtime.latency_ms = 12.5
    await registry.replace([_upstream(), _upstream("http://new.test")])
    preserved = registry.snapshot("chat")[0]
    assert preserved.healthy is True
    assert preserved.latency_ms == 12.5
    assert registry.snapshot("chat")[1].healthy is None


def test_registry_entries_and_aliases() -> None:
    registry = _ready_registry(
        _upstream(alias="chat"), _upstream("http://second.test", alias="completions")
    )
    assert registry.aliases == ("chat", "completions")
    assert len(registry.entries()) == 2
    assert len(registry.all_runtimes()) == 2