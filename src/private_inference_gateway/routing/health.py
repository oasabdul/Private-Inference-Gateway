"""Background health checks and circuit state updates."""

from __future__ import annotations

import asyncio
import contextlib
import logging
import time
from typing import Any

import httpx

from ..config import RoutingSettings
from ..metrics import GatewayMetrics
from .backends import join_upstream_url
from .registry import UpstreamRegistry, UpstreamRuntime

logger = logging.getLogger("private_inference_gateway.routing.health")


class HealthChecker:
    def __init__(
        self,
        *,
        registry: UpstreamRegistry,
        routing: RoutingSettings,
        client: httpx.AsyncClient,
        metrics: GatewayMetrics,
    ) -> None:
        self._registry = registry
        self._routing = routing
        self._client = client
        self._metrics = metrics
        self._task: asyncio.Task[None] | None = None
        self._running = False
        self._semaphore = asyncio.Semaphore(20)
        self._last_results: dict[tuple[str, str], dict[str, Any]] = {}

    @property
    def running(self) -> bool:
        return self._running and self._task is not None and not self._task.done()

    def update_settings(self, routing: RoutingSettings) -> None:
        self._routing = routing

    async def check_all(self, *, force: bool = False) -> list[dict[str, Any]]:
        now = time.monotonic()
        due: list[UpstreamRuntime] = []
        for runtime in self._registry.all_runtimes():
            if force or self._is_due(runtime, now):
                due.append(runtime)
        if not due:
            return []
        results = await asyncio.gather(*(self._check_one(runtime) for runtime in due))
        return [result for result in results if result is not None]

    def _is_due(self, runtime: UpstreamRuntime, now: float) -> bool:
        if runtime.last_checked is None:
            return True
        if runtime.healthy is False:
            last_change = runtime.last_state_change or runtime.last_checked
            if now - last_change < self._routing.unhealthy_cooldown_seconds:
                return False
        return now - runtime.last_checked >= self._routing.health_check_interval_seconds

    async def _check_one(self, runtime: UpstreamRuntime) -> dict[str, Any] | None:
        async with self._semaphore:
            url = join_upstream_url(runtime.settings.upstream, runtime.settings.health_path)
            timeout = httpx.Timeout(
                self._routing.health_check_timeout_seconds,
                connect=min(self._routing.health_check_timeout_seconds, 2.0),
            )
            started = time.monotonic()
            status_code: int | None = None
            error_type: str | None = None
            success = False
            try:
                response = await self._client.get(
                    url,
                    headers=dict(runtime.settings.headers),
                    timeout=timeout,
                )
                status_code = response.status_code
                success = 200 <= response.status_code < 300
            except httpx.HTTPError as exc:
                error_type = type(exc).__name__
            latency_ms = (time.monotonic() - started) * 1000.0
            now = time.monotonic()
            changed = runtime.record_health(
                success=success,
                latency_ms=latency_ms,
                now=now,
                failure_threshold=self._routing.failure_threshold,
                window=self._routing.least_errors_window,
            )
            self._metrics.upstream_state(
                model=runtime.alias,
                upstream=runtime.label,
                healthy=runtime.healthy is True,
            )
            result = {
                "alias": runtime.alias,
                "upstream": runtime.label,
                "healthy": success,
                "state": runtime.state,
                "status_code": status_code,
                "latency_ms": round(latency_ms, 3),
                "error_type": error_type,
            }
            self._last_results[(runtime.alias, runtime.label)] = result
            if changed:
                logger.info(
                    "upstream_health_changed",
                    extra={
                        "model": runtime.alias,
                        "upstream": runtime.label,
                        "healthy": runtime.healthy is True,
                        "latency_ms": round(latency_ms, 3),
                        "status_code": status_code,
                        "error_type": error_type,
                    },
                )
            return result

    def start_loop(self) -> None:
        if self._task is not None and not self._task.done():
            return
        self._running = True
        self._task = asyncio.create_task(self._loop(), name="pai-health-checker")

    async def _loop(self) -> None:
        try:
            while True:
                await asyncio.sleep(self._routing.health_check_interval_seconds)
                await self.check_all()
        except asyncio.CancelledError:
            raise

    async def stop(self) -> None:
        self._running = False
        if self._task is None:
            return
        self._task.cancel()
        with contextlib.suppress(asyncio.CancelledError):
            await self._task
        self._task = None

    @property
    def last_results(self) -> dict[tuple[str, str], dict[str, Any]]:
        return dict(self._last_results)