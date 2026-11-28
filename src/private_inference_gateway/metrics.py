"""Prometheus metrics with bounded labels."""

from __future__ import annotations

import re

from prometheus_client import CollectorRegistry, Counter, Gauge, Histogram, generate_latest

_CONTROL_CHARACTERS = re.compile(r"[\x00-\x1f\x7f]")

REQUEST_DURATION_BUCKETS = (0.01, 0.025, 0.05, 0.1, 0.25, 0.5, 1.0, 2.5, 5.0, 10.0, 30.0, 60.0)


def safe_label(value: object, *, fallback: str = "unknown", max_length: int = 256) -> str:
    if value is None:
        return fallback
    text = str(value)
    text = _CONTROL_CHARACTERS.sub("", text).strip()
    if not text:
        return fallback
    return text[:max_length]


class GatewayMetrics:
    """Per-application registry so multiple app instances do not collide."""

    def __init__(self) -> None:
        self.registry = CollectorRegistry(auto_describe=True)
        self.requests_total = Counter(
            "requests_total",
            "Completed inference requests.",
            ["model", "status", "tenant"],
            namespace="pai_gateway",
            registry=self.registry,
        )
        self.request_duration = Histogram(
            "request_duration_seconds",
            "End-to-end inference request duration.",
            ["model", "status"],
            namespace="pai_gateway",
            buckets=REQUEST_DURATION_BUCKETS,
            registry=self.registry,
        )
        self.active_requests = Gauge(
            "active_requests",
            "In-flight inference requests.",
            ["model"],
            namespace="pai_gateway",
            registry=self.registry,
        )
        self.streaming_requests = Gauge(
            "streaming_requests",
            "In-flight streaming inference requests.",
            ["model"],
            namespace="pai_gateway",
            registry=self.registry,
        )
        self.upstream_errors = Counter(
            "upstream_errors_total",
            "Upstream attempt failures.",
            ["model", "upstream", "reason"],
            namespace="pai_gateway",
            registry=self.registry,
        )
        self.upstream_up = Gauge(
            "upstream_up",
            "Whether the last health check considered an upstream healthy.",
            ["model", "upstream"],
            namespace="pai_gateway",
            registry=self.registry,
        )
        self.tokens_total = Counter(
            "tokens_total",
            "Tokens observed in upstream usage data; never estimated.",
            ["model", "direction"],
            namespace="pai_gateway",
            registry=self.registry,
        )
        self.rate_limited_total = Counter(
            "rate_limited_total",
            "Requests rejected by the rate limiter.",
            ["tenant"],
            namespace="pai_gateway",
            registry=self.registry,
        )
        self.metering_events_total = Counter(
            "metering_events_total",
            "Usage metering delivery outcomes.",
            ["status"],
            namespace="pai_gateway",
            registry=self.registry,
        )

    def observe_request(
        self, *, model: str, status: str, tenant: str, duration_seconds: float
    ) -> None:
        model_label = safe_label(model)
        status_label = safe_label(status)
        tenant_label = safe_label(tenant, fallback="anonymous")
        self.requests_total.labels(model_label, status_label, tenant_label).inc()
        self.request_duration.labels(model_label, status_label).observe(
            max(0.0, duration_seconds)
        )

    def upstream_state(self, *, model: str, upstream: str, healthy: bool) -> None:
        self.upstream_up.labels(safe_label(model), safe_label(upstream, max_length=512)).set(
            1.0 if healthy else 0.0
        )

    def record_upstream_error(self, *, model: str, upstream: str, reason: str) -> None:
        self.upstream_errors.labels(
            safe_label(model),
            safe_label(upstream, max_length=512),
            safe_label(reason),
        ).inc()

    def record_tokens(self, *, model: str, input_tokens: int | None, output_tokens: int | None) -> None:
        model_label = safe_label(model)
        if input_tokens is not None:
            self.tokens_total.labels(model_label, "input").inc(input_tokens)
        if output_tokens is not None:
            self.tokens_total.labels(model_label, "output").inc(output_tokens)

    def record_rate_limited(self, *, tenant: str) -> None:
        self.rate_limited_total.labels(safe_label(tenant, fallback="anonymous")).inc()

    def record_metering_event(self, *, status: str) -> None:
        self.metering_events_total.labels(safe_label(status)).inc()

    def reset_upstream_states(self, entries: list[tuple[str, str]]) -> None:
        self.upstream_up.clear()
        for model, upstream in entries:
            self.upstream_state(model=model, upstream=upstream, healthy=False)

    def render(self) -> bytes:
        return generate_latest(self.registry)