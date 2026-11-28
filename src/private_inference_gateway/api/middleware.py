"""ASGI middleware for request IDs, structured access logs, and API metrics."""

from __future__ import annotations

import asyncio
import logging
import time
from collections.abc import Mapping

from ..ids import REQUEST_ID_RE, new_request_id
from ..metrics import GatewayMetrics

logger = logging.getLogger("private_inference_gateway.api.middleware")

INFERENCE_PATHS = frozenset(
    {"/v1/chat/completions", "/v1/completions", "/v1/embeddings"}
)
QUIET_PATHS = frozenset({"/metrics", "/health", "/ready"})


def _has_header(headers: list[tuple[bytes, bytes]], name: bytes) -> bool:
    lowered = name.lower()
    return any(key.lower() == lowered for key, _ in headers)


def _append_header(headers: list[tuple[bytes, bytes]], name: bytes, value: str) -> None:
    if not _has_header(headers, name):
        headers.append((name, value.encode("latin-1")))


class RequestContextMiddleware:
    def __init__(self, app, *, service: str, version: str, metrics: GatewayMetrics) -> None:
        self.app = app
        self.service = service
        self.version = version
        self.metrics = metrics

    async def __call__(self, scope, receive, send) -> None:
        if scope["type"] != "http":
            await self.app(scope, receive, send)
            return

        state = scope.setdefault("state", {})
        incoming = None
        for key, value in scope.get("headers", []):
            if key.lower() in {b"x-request-id", b"x-pai-request-id"}:
                incoming = value.decode("latin-1").strip()
                break
        request_id = incoming if incoming and REQUEST_ID_RE.fullmatch(incoming) else new_request_id()
        state["request_id"] = request_id

        path = scope.get("path", "")
        is_inference = path in INFERENCE_PATHS
        started = time.monotonic()
        status_code = 500
        response_started = False

        async def send_wrapper(message) -> None:
            nonlocal status_code, response_started
            if message["type"] == "http.response.start":
                response_started = True
                status_code = int(message["status"])
                headers = list(message.get("headers", []))
                _append_header(headers, b"x-pai-request-id", request_id)
                _append_header(headers, b"x-request-id", request_id)
                rate_headers = state.get("rate_limit_headers")
                if isinstance(rate_headers, Mapping):
                    for key, value in rate_headers.items():
                        _append_header(headers, str(key).encode("latin-1"), str(value))
                message["headers"] = headers
            await send(message)

        try:
            await self.app(scope, receive, send_wrapper)
        except asyncio.CancelledError:
            state["stream_outcome"] = "cancelled"
            raise
        finally:
            duration = time.monotonic() - started
            outcome = state.get("stream_outcome")
            status_label = str(outcome) if outcome else str(status_code)
            model = str(state.get("model") or "unknown")
            tenant = str(state.get("tenant_id") or "anonymous")
            if is_inference:
                self.metrics.observe_request(
                    model=model,
                    status=status_label,
                    tenant=tenant,
                    duration_seconds=duration,
                )
            if path not in QUIET_PATHS:
                logger.info(
                    "request_completed",
                    extra={
                        "request_id": request_id,
                        "method": scope.get("method"),
                        "path": path,
                        "status_code": status_code,
                        "duration_ms": round(duration * 1000.0, 3),
                        "model": None if model == "unknown" else model,
                        "tenant_id": None if tenant == "anonymous" else tenant,
                        "upstream": state.get("upstream"),
                        "streaming": bool(state.get("streaming", False)),
                        "error_type": state.get("error_type"),
                    },
                )