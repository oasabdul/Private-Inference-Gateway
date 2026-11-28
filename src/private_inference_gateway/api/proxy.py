"""Proxying to OpenAI-compatible upstreams with safe failover and streaming."""

from __future__ import annotations

import asyncio
import contextlib
import json
import logging
import time
from dataclasses import dataclass
from datetime import datetime
from typing import Literal

import httpx
from starlette.background import BackgroundTask
from starlette.requests import Request
from starlette.responses import Response, StreamingResponse

from ..config import GatewayConfig, UpstreamSettings
from ..errors import GatewayError
from ..ids import utc_now
from ..metering import MeteringClient, build_usage_event
from ..metrics import GatewayMetrics
from ..routing.backends import ensure_backend_supported, join_upstream_url
from ..routing.registry import UpstreamRegistry, UpstreamRuntime
from ..routing.selector import UpstreamSelector
from ..usage import Usage, extract_usage
from .streaming import SSEDecoder, SSEProtocolError, format_sse_error

logger = logging.getLogger("private_inference_gateway.api.proxy")

PASS_THROUGH_STATUS_PREFIX = "upstream_"
RETRYABLE_STATUSES = frozenset({502, 503, 504})
SAFE_UPSTREAM_HEADERS = ("x-request-id", "openai-processing-ms", "retry-after")


@dataclass
class ProxyOutcome:
    response: Response
    upstream: str
    runtime: str
    usage: Usage | None
    status: Literal["success", "error"]
    error_code: str | None
    streaming: bool


class RequestTracker:
    """Collects metrics/metering facts for one authenticated request."""

    def __init__(
        self,
        *,
        metering: MeteringClient | None,
        metrics: GatewayMetrics,
        request_id: str,
        tenant_id: str | None,
        key_id: str | None,
        streaming: bool,
    ) -> None:
        self.metering = metering
        self.metrics = metrics
        self.request_id = request_id
        self.tenant_id = tenant_id
        self.key_id = key_id
        self.model: str | None = None
        self.upstream: str | None = None
        self.runtime: str | None = None
        self.streaming = streaming
        self.usage: Usage | None = None
        self.started_at: datetime = utc_now()
        self.started_monotonic = time.monotonic()
        self._finalized = False

    def set_model(self, alias: str) -> None:
        self.model = alias

    def set_upstream(self, runtime: UpstreamRuntime) -> None:
        self.upstream = runtime.label
        self.runtime = runtime.settings.runtime or runtime.settings.backend

    def set_usage(self, usage: Usage | None) -> None:
        if usage is not None:
            self.usage = usage

    def finalize(
        self,
        *,
        status: Literal["success", "error", "cancelled"],
        error_code: str | None = None,
        usage: Usage | None = None,
    ) -> None:
        if self._finalized:
            return
        self._finalized = True
        if usage is not None:
            self.usage = usage
        try:
            if self.usage is not None:
                self.metrics.record_tokens(
                    model=self.model or "unknown",
                    input_tokens=self.usage.input_tokens,
                    output_tokens=self.usage.output_tokens,
                )
        except Exception:  # pragma: no cover - defensive
            logger.exception("metrics_token_record_failed")
        if self.metering is None:
            return
        try:
            event = build_usage_event(
                request_id=self.request_id,
                tenant_id=self.tenant_id,
                api_key_id=self.key_id,
                model=self.model,
                input_tokens=self.usage.input_tokens if self.usage else None,
                output_tokens=self.usage.output_tokens if self.usage else None,
                status=status,
                error_code=error_code,
                started_at=self.started_at,
                duration_ms=(time.monotonic() - self.started_monotonic) * 1000.0,
                runtime=self.runtime,
                upstream=self.upstream,
                streaming=self.streaming,
            )
            self.metering.enqueue(event)
        except Exception:  # pragma: no cover - metering must never break a response
            logger.exception(
                "metering_event_build_failed",
                extra={"request_id": self.request_id, "event_id": None},
            )


class StreamGuard:
    """Owns streaming gauges and guarantees exactly one metering event."""

    def __init__(self, *, tracker: RequestTracker, metrics: GatewayMetrics, model: str, state: dict) -> None:
        self.tracker = tracker
        self.metrics = metrics
        self.model = model
        self.state = state
        self.finished = False
        self.metrics.streaming_requests.labels(model).inc()

    @property
    def usage(self) -> Usage | None:
        return self.tracker.usage

    def observe_usage(self, usage: Usage | None) -> None:
        self.tracker.set_usage(usage)

    def finish(
        self,
        status: Literal["success", "error", "cancelled"],
        error_code: str | None = None,
    ) -> None:
        if self.finished:
            return
        self.finished = True
        self.metrics.active_requests.labels(self.model).dec()
        self.metrics.streaming_requests.labels(self.model).dec()
        if status == "cancelled":
            self.state["stream_outcome"] = "cancelled"
        elif status == "error":
            self.state["stream_outcome"] = "stream_error"
        self.tracker.finalize(status=status, error_code=error_code)
        self.state["stream_finished"] = True

    async def background_finish(self) -> None:
        if not self.finished:
            self.finish("cancelled", "response_not_consumed")


def build_upstream_body(
    body: dict, settings: UpstreamSettings, *, stream: bool, collect_stream_usage: bool
) -> dict:
    payload = dict(body)
    payload["model"] = settings.upstream_model or settings.alias
    if stream and collect_stream_usage:
        stream_options = payload.get("stream_options")
        if stream_options is None:
            payload["stream_options"] = {"include_usage": True}
        elif isinstance(stream_options, dict) and "include_usage" not in stream_options:
            options = dict(stream_options)
            options["include_usage"] = True
            payload["stream_options"] = options
    return payload


def build_upstream_headers(
    settings: UpstreamSettings, *, request_id: str, stream: bool
) -> dict[str, str]:
    headers = dict(settings.headers)
    headers["Content-Type"] = "application/json"
    headers["Accept"] = "text/event-stream" if stream else "application/json"
    headers["X-PAI-Request-ID"] = request_id
    headers["X-Request-ID"] = request_id
    return headers


def _safe_header_value(value: str, *, max_length: int = 512) -> str | None:
    if not value or len(value) > max_length:
        return None
    if "\r" in value or "\n" in value or "\x00" in value:
        return None
    return value


def response_headers(
    upstream_response: httpx.Response,
    *,
    request_id: str,
    runtime: UpstreamRuntime,
    content_type: str | None,
    streaming: bool,
) -> dict[str, str]:
    headers: dict[str, str] = {}
    for name in SAFE_UPSTREAM_HEADERS:
        value = upstream_response.headers.get(name)
        safe = _safe_header_value(value) if value else None
        if safe:
            headers[name] = safe
    if content_type:
        headers["content-type"] = content_type
    if streaming:
        headers.setdefault("cache-control", "no-cache")
        headers["x-accel-buffering"] = "no"
    headers["x-pai-request-id"] = request_id
    headers["x-pai-upstream"] = runtime.label
    headers.setdefault("x-request-id", request_id)
    return headers


def _gateway_error_for_exception(
    exc: httpx.HTTPError, runtime: UpstreamRuntime
) -> tuple[GatewayError, str, bool]:
    del runtime
    if isinstance(
        exc,
        (
            httpx.ConnectTimeout,
            httpx.ReadTimeout,
            httpx.WriteTimeout,
            httpx.PoolTimeout,
            httpx.TimeoutException,
        ),
    ):
        return (
            GatewayError(
                status_code=504,
                code="upstream_timeout",
                message="Upstream request timed out",
                error_type="upstream_error",
                error_type_for_logs="upstream_timeout",
            ),
            "timeout",
            True,
        )
    if isinstance(exc, httpx.ConnectError):
        return (
            GatewayError(
                status_code=503,
                code="upstream_unavailable",
                message="Upstream is unavailable",
                error_type="upstream_error",
                error_type_for_logs="upstream_unavailable",
            ),
            "connect_error",
            True,
        )
    if isinstance(exc, httpx.RemoteProtocolError):
        return (
            GatewayError(
                status_code=502,
                code="upstream_invalid_response",
                message="Upstream returned an invalid response",
                error_type="upstream_error",
                error_type_for_logs="upstream_invalid_response",
            ),
            "protocol_error",
            False,
        )
    return (
        GatewayError(
            status_code=502,
            code="upstream_error",
            message="Upstream request failed",
            error_type="upstream_error",
            error_type_for_logs="upstream_error",
        ),
        "protocol_error",
        False,
    )


def _record_upstream_failure(
    *,
    runtime: UpstreamRuntime,
    registry: UpstreamRegistry,
    metrics: GatewayMetrics,
    config: GatewayConfig,
    reason: str,
    request_id: str,
    status_code: int | None = None,
    error_type: str | None = None,
) -> None:
    metrics.record_upstream_error(
        model=runtime.alias, upstream=runtime.label, reason=reason
    )
    transitioned = registry.mark_request_failure(
        runtime, failure_threshold=config.spec.routing.failure_threshold
    )
    if runtime.healthy is not True:
        metrics.upstream_state(model=runtime.alias, upstream=runtime.label, healthy=False)
    logger.warning(
        "upstream_attempt_failed",
        extra={
            "request_id": request_id,
            "model": runtime.alias,
            "upstream": runtime.label,
            "reason": reason,
            "status_code": status_code,
            "error_type": error_type or reason,
        },
    )
    if transitioned:
        logger.warning(
            "upstream_marked_unhealthy",
            extra={
                "model": runtime.alias,
                "upstream": runtime.label,
                "error_type": reason,
            },
        )


def _no_healthy_error(alias: str) -> GatewayError:
    return GatewayError(
        status_code=503,
        code="no_healthy_upstream",
        message=f"No healthy upstream is available for model {alias!r}",
        error_type="server_error",
        error_type_for_logs="no_healthy_upstream",
    )


def _http_5xx_error(runtime: UpstreamRuntime) -> GatewayError:
    return GatewayError(
        status_code=502,
        code="upstream_error",
        message="Upstream returned an error",
        error_type="upstream_error",
        error_type_for_logs="upstream_error",
        log_message=f"upstream returned a 5xx response for {runtime.alias}",
    )


def _setup_timeout(
    settings: UpstreamSettings, default_seconds: float
) -> httpx.Timeout:
    values = settings.timeout_for(default_seconds)
    return httpx.Timeout(
        connect=values["connect"],
        read=values["read"],
        write=values["write"],
        pool=values["pool"],
    )


async def proxy_completion(
    *,
    request: Request,
    body: dict,
    alias: str,
    endpoint_path: str,
    stream: bool,
    request_id: str,
    config: GatewayConfig,
    registry: UpstreamRegistry,
    selector: UpstreamSelector,
    metrics: GatewayMetrics,
    client: httpx.AsyncClient,
    tracker: RequestTracker,
) -> ProxyOutcome:
    attempted: set[str] = set()
    retry_budget: int | None = None
    attempt_index = 0
    last_error: GatewayError | None = None
    state = request.scope.setdefault("state", {})
    state["streaming"] = stream
    metrics.active_requests.labels(alias).inc()
    transferred_to_guard = False

    try:
        while True:
            candidates = selector.candidates(alias, exclude=attempted)
            if not candidates:
                if attempt_index == 0:
                    raise _no_healthy_error(alias)
                raise last_error or _no_healthy_error(alias)
            runtime = candidates[0]
            if retry_budget is None:
                retry_budget = runtime.settings.max_retries
            attempted.add(runtime.label)
            ensure_backend_supported(runtime.settings)
            tracker.set_upstream(runtime)
            state["upstream"] = runtime.label

            upstream_body = build_upstream_body(
                body,
                runtime.settings,
                stream=stream,
                collect_stream_usage=config.spec.limits.collect_stream_usage,
            )
            headers = build_upstream_headers(
                runtime.settings, request_id=request_id, stream=stream
            )
            url = join_upstream_url(runtime.settings.upstream, endpoint_path)
            timeout = _setup_timeout(
                runtime.settings, config.spec.server.request_timeout_seconds
            )
            upstream_request = client.build_request(
                "POST",
                url,
                json=upstream_body,
                headers=headers,
                timeout=timeout,
            )
            try:
                upstream_response = await client.send(
                    upstream_request, stream=stream
                )
            except asyncio.CancelledError:
                raise
            except httpx.HTTPError as exc:
                error, reason, retryable = _gateway_error_for_exception(exc, runtime)
                last_error = error
                _record_upstream_failure(
                    runtime=runtime,
                    registry=registry,
                    metrics=metrics,
                    config=config,
                    reason=reason,
                    request_id=request_id,
                    error_type=type(exc).__name__,
                )
                if retryable and retry_budget is not None and attempt_index < retry_budget:
                    attempt_index += 1
                    continue
                raise error from exc

            status_code = upstream_response.status_code
            if 200 <= status_code < 300:
                if stream:
                    content_type = upstream_response.headers.get("content-type", "")
                    if not content_type.lower().startswith("text/event-stream"):
                        with contextlib.suppress(Exception):
                            await upstream_response.aread()
                        with contextlib.suppress(Exception):
                            await upstream_response.aclose()
                        reason = "invalid_response"
                        _record_upstream_failure(
                            runtime=runtime,
                            registry=registry,
                            metrics=metrics,
                            config=config,
                            reason=reason,
                            request_id=request_id,
                            status_code=status_code,
                        )
                        raise GatewayError(
                            status_code=502,
                            code="upstream_invalid_response",
                            message="Upstream did not return an SSE stream",
                            error_type="upstream_error",
                            error_type_for_logs="upstream_invalid_response",
                        )
                    streaming_guard = _streaming_response(
                        upstream_response=upstream_response,
                        runtime=runtime,
                        request=request,
                        request_id=request_id,
                        registry=registry,
                        metrics=metrics,
                        config=config,
                        tracker=tracker,
                        alias=alias,
                    )
                    stream_response, _ = streaming_guard
                    transferred_to_guard = True
                    state["upstream"] = runtime.label
                    registry.mark_request_success(runtime)
                    return ProxyOutcome(
                        response=stream_response,
                        upstream=runtime.label,
                        runtime=runtime.settings.runtime or runtime.settings.backend,
                        usage=None,
                        status="success",
                        error_code=None,
                        streaming=True,
                    )
                raw = upstream_response.content
                content_type = upstream_response.headers.get(
                    "content-type", "application/json"
                )
                try:
                    parsed = json.loads(raw)
                except (ValueError, UnicodeDecodeError):
                    with contextlib.suppress(Exception):
                        await upstream_response.aclose()
                    _record_upstream_failure(
                        runtime=runtime,
                        registry=registry,
                        metrics=metrics,
                        config=config,
                        reason="invalid_response",
                        request_id=request_id,
                        status_code=status_code,
                    )
                    raise GatewayError(
                        status_code=502,
                        code="upstream_invalid_response",
                        message="Upstream returned invalid JSON",
                        error_type="upstream_error",
                        error_type_for_logs="upstream_invalid_response",
                    ) from None
                usage = extract_usage(parsed)
                headers_out = response_headers(
                    upstream_response,
                    request_id=request_id,
                    runtime=runtime,
                    content_type=content_type,
                    streaming=False,
                )
                with contextlib.suppress(Exception):
                    await upstream_response.aclose()
                registry.mark_request_success(runtime)
                return ProxyOutcome(
                    response=Response(
                        content=raw,
                        status_code=status_code,
                        headers=headers_out,
                    ),
                    upstream=runtime.label,
                    runtime=runtime.settings.runtime or runtime.settings.backend,
                    usage=usage,
                    status="success",
                    error_code=None,
                    streaming=False,
                )

            if 400 <= status_code < 500:
                raw = await upstream_response.aread()
                content_type = upstream_response.headers.get(
                    "content-type", "application/json"
                )
                headers_out = response_headers(
                    upstream_response,
                    request_id=request_id,
                    runtime=runtime,
                    content_type=content_type,
                    streaming=False,
                )
                with contextlib.suppress(Exception):
                    await upstream_response.aclose()
                registry.mark_request_success(runtime)
                return ProxyOutcome(
                    response=Response(
                        content=raw, status_code=status_code, headers=headers_out
                    ),
                    upstream=runtime.label,
                    runtime=runtime.settings.runtime or runtime.settings.backend,
                    usage=None,
                    status="error",
                    error_code=f"{PASS_THROUGH_STATUS_PREFIX}{status_code}",
                    streaming=False,
                )

            reason = f"http_{status_code}"
            with contextlib.suppress(Exception):
                await upstream_response.aread()
            with contextlib.suppress(Exception):
                await upstream_response.aclose()
            _record_upstream_failure(
                runtime=runtime,
                registry=registry,
                metrics=metrics,
                config=config,
                reason=reason,
                request_id=request_id,
                status_code=status_code,
            )
            error = _http_5xx_error(runtime)
            last_error = error
            if (
                status_code in RETRYABLE_STATUSES
                and retry_budget is not None
                and attempt_index < retry_budget
            ):
                attempt_index += 1
                continue
            raise error
    finally:
        if not transferred_to_guard:
            metrics.active_requests.labels(alias).dec()


def _streaming_response(
    *,
    upstream_response: httpx.Response,
    runtime: UpstreamRuntime,
    request: Request,
    request_id: str,
    registry: UpstreamRegistry,
    metrics: GatewayMetrics,
    config: GatewayConfig,
    tracker: RequestTracker,
    alias: str,
) -> tuple[StreamingResponse, StreamGuard]:
    state = request.scope.setdefault("state", {})
    guard = StreamGuard(tracker=tracker, metrics=metrics, model=alias, state=state)
    headers = response_headers(
        upstream_response,
        request_id=request_id,
        runtime=runtime,
        content_type="text/event-stream",
        streaming=True,
    )
    generator = _stream_generator(
        upstream_response=upstream_response,
        runtime=runtime,
        request_id=request_id,
        registry=registry,
        metrics=metrics,
        config=config,
        guard=guard,
        alias=alias,
    )
    response = StreamingResponse(
        generator,
        status_code=200,
        headers=headers,
        background=BackgroundTask(guard.background_finish),
    )
    return response, guard


async def _stream_generator(
    *,
    upstream_response: httpx.Response,
    runtime: UpstreamRuntime,
    request_id: str,
    registry: UpstreamRegistry,
    metrics: GatewayMetrics,
    config: GatewayConfig,
    guard: StreamGuard,
    alias: str,
):
    decoder = SSEDecoder()
    done = False
    stream_error = False
    error_code: str | None = None
    try:
        async for chunk in upstream_response.aiter_bytes():
            if not chunk:
                continue
            try:
                events = decoder.feed(chunk)
            except SSEProtocolError:
                stream_error = True
                error_code = "upstream_invalid_response"
                break
            for event in events:
                if event.is_error:
                    stream_error = True
                    error_code = "upstream_stream_error"
                    break
                if event.usage is not None:
                    guard.observe_usage(event.usage)
                yield event.raw
                if event.is_done:
                    done = True
                    break
            if stream_error or done:
                break

        if not stream_error and not done:
            try:
                for event in decoder.close():
                    if event.is_error:
                        stream_error = True
                        error_code = "upstream_stream_error"
                        break
                    if event.usage is not None:
                        guard.observe_usage(event.usage)
                    yield event.raw
                    if event.is_done:
                        done = True
                        break
            except SSEProtocolError:
                stream_error = True
                error_code = "upstream_invalid_response"

        if stream_error:
            reason = (
                "mid_stream_error"
                if error_code != "upstream_invalid_response"
                else "invalid_response"
            )
            _record_upstream_failure(
                runtime=runtime,
                registry=registry,
                metrics=metrics,
                config=config,
                reason=reason,
                request_id=request_id,
            )
            logger.warning(
                "upstream_stream_failed",
                extra={
                    "request_id": request_id,
                    "model": alias,
                    "upstream": runtime.label,
                    "error_type": error_code,
                },
            )
            yield format_sse_error(
                request_id=request_id,
                code="upstream_error" if reason == "mid_stream_error" else "upstream_invalid_response",
                message=(
                    "Upstream streaming error"
                    if reason == "mid_stream_error"
                    else "Upstream returned an invalid SSE stream"
                ),
            )
            guard.finish("error", error_code)
            return

        if not done:
            yield b"data: [DONE]\n\n"
        guard.finish("success")
    except asyncio.CancelledError:
        guard.finish("cancelled", "client_cancelled")
        raise
    except GeneratorExit:
        guard.finish("cancelled", "response_closed")
        raise
    except httpx.HTTPError as exc:
        timed_out = isinstance(exc, httpx.TimeoutException)
        code = "upstream_timeout" if timed_out else "upstream_error"
        _record_upstream_failure(
            runtime=runtime,
            registry=registry,
            metrics=metrics,
            config=config,
            reason="timeout" if timed_out else "mid_stream_error",
            request_id=request_id,
            error_type=type(exc).__name__,
        )
        logger.warning(
            "upstream_stream_failed",
            extra={
                "request_id": request_id,
                "model": alias,
                "upstream": runtime.label,
                "error_type": type(exc).__name__,
            },
        )
        yield format_sse_error(
            request_id=request_id,
            code=code,
            message="Upstream streaming timed out" if timed_out else "Upstream streaming error",
            error_type="upstream_error",
        )
        guard.finish("error", code)
    except Exception:  # pragma: no cover - defensive
        logger.exception(
            "stream_internal_error",
            extra={"request_id": request_id, "model": alias, "upstream": runtime.label},
        )
        yield format_sse_error(
            request_id=request_id,
            code="upstream_error",
            message="Upstream streaming error",
        )
        guard.finish("error", "upstream_error")
    finally:
        with contextlib.suppress(Exception):
            await upstream_response.aclose()
        if not guard.finished:
            guard.finish("cancelled", "stream_closed")