"""Optional OpenTelemetry tracing over OTLP HTTP."""

from __future__ import annotations

import logging
from typing import Any

from .config import ObservabilitySettings

logger = logging.getLogger("private_inference_gateway.observability")


class TelemetryManager:
    def __init__(self, *, tracer: Any, provider: Any) -> None:
        self.tracer = tracer
        self.provider = provider

    def shutdown(self) -> None:
        try:
            self.provider.shutdown()
        except Exception:  # pragma: no cover - defensive
            logger.exception("telemetry_shutdown_failed")


class TelemetryMiddleware:
    """Create a bounded-attribute span around each HTTP request."""

    def __init__(self, app, *, telemetry: TelemetryManager) -> None:
        self.app = app
        self.telemetry = telemetry

    async def __call__(self, scope, receive, send) -> None:
        if scope["type"] != "http":
            await self.app(scope, receive, send)
            return
        state = scope.setdefault("state", {})
        path = scope.get("path", "")
        with self.telemetry.tracer.start_as_current_span("gateway.request") as span:
            span.set_attribute("http.request.method", scope.get("method", ""))
            span.set_attribute("http.route", path)
            status_code = 500
            sent = False

            async def send_wrapper(message) -> None:
                nonlocal status_code, sent
                if message["type"] == "http.response.start":
                    status_code = int(message["status"])
                    sent = True
                await send(message)

            try:
                await self.app(scope, receive, send_wrapper)
            finally:
                request_id = state.get("request_id")
                if request_id:
                    span.set_attribute("pai.request_id", str(request_id))
                model = state.get("model")
                if model:
                    span.set_attribute("pai.model", str(model))
                tenant = state.get("tenant_id")
                if tenant:
                    span.set_attribute("pai.tenant_id", str(tenant))
                upstream = state.get("upstream")
                if upstream:
                    span.set_attribute("pai.upstream", str(upstream))
                outcome = state.get("stream_outcome")
                span.set_attribute("http.response.status_code", status_code)
                if outcome:
                    span.set_attribute("pai.stream_outcome", str(outcome))
                if (not sent) or status_code >= 500 or outcome in {"stream_error", "cancelled"}:
                    span.set_attribute("error", True)


def setup_telemetry(
    settings: ObservabilitySettings,
    *,
    service_name: str,
    version: str,
) -> TelemetryManager | None:
    if not settings.otel_enabled:
        return None
    if not settings.otlp_endpoint:
        raise RuntimeError("observability.otlp_endpoint is required when OTel is enabled")
    try:
        from opentelemetry import trace
        from opentelemetry.exporter.otlp.proto.http.trace_exporter import OTLPSpanExporter
        from opentelemetry.sdk.resources import Resource
        from opentelemetry.sdk.trace import TracerProvider
        from opentelemetry.sdk.trace.export import BatchSpanProcessor
    except ImportError as exc:  # pragma: no cover - depends on optional extra
        raise RuntimeError(
            "OpenTelemetry is enabled but not installed; install the [otel] extra"
        ) from exc

    endpoint = settings.otlp_endpoint.rstrip("/")
    if not endpoint.endswith("/v1/traces"):
        endpoint = f"{endpoint}/v1/traces"
    resource = Resource.create(
        {"service.name": service_name, "service.version": version}
    )
    provider = TracerProvider(resource=resource)
    provider.add_span_processor(BatchSpanProcessor(OTLPSpanExporter(endpoint=endpoint)))
    trace.set_tracer_provider(provider)
    logger.info(
        "telemetry_enabled",
        extra={"service": service_name, "version": version},
    )
    return TelemetryManager(tracer=trace.get_tracer("private_inference_gateway"), provider=provider)