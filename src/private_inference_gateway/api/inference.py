"""Authentication, limits, validation, and proxy orchestration for inference routes."""

from __future__ import annotations

import asyncio
import json
import logging
from typing import Any

from fastapi import Request
from starlette.responses import JSONResponse, Response

from ..config import GatewayConfig
from ..errors import GatewayError
from ..ids import new_request_id
from ..metering import MeteringClient
from ..routing.backends import CHAT_PATH, COMPLETIONS_PATH, EMBEDDINGS_PATH
from ..runtime import GatewayRuntime
from ..security.auth import AuthContext, AuthFailure
from ..security.rate_limit import RateLimitDecision, RateLimitUnavailable
from .proxy import RequestTracker, proxy_completion
from .schemas import (
    ChatCompletionRequest,
    CompletionRequest,
    EmbeddingsRequest,
    count_chat_input_chars,
    count_completion_input_chars,
    count_embeddings_input_chars,
    enforce_limits,
    parse_request_model,
)

logger = logging.getLogger("private_inference_gateway.api.inference")


def request_id_for(request: Request) -> str:
    value = getattr(request.state, "request_id", None)
    return value if isinstance(value, str) else new_request_id()


def _error_from_auth(exc: AuthFailure) -> GatewayError:
    return GatewayError(
        status_code=exc.status_code,
        code=exc.code,
        message=exc.message,
        error_type="authentication_error",
        error_type_for_logs=exc.reason,
        log_key_id=exc.key_id,
    )


async def authenticate_request(request: Request, runtime: GatewayRuntime) -> AuthContext:
    try:
        context = await runtime.authenticator.authenticate(
            request.headers.get("authorization"),
            request_id_for(request),
        )
    except AuthFailure as exc:
        raise _error_from_auth(exc) from exc
    request.state.tenant_id = context.tenant_id
    request.state.key_id = context.key_id
    return context


async def apply_rate_limit(
    request: Request,
    runtime: GatewayRuntime,
    auth: AuthContext,
) -> RateLimitDecision:
    limits = runtime.config.spec.limits
    key_limit = auth.rate_limit_per_minute or limits.default_rate_limit_per_minute
    tenant_limit = limits.default_tenant_rate_limit_per_minute
    try:
        decision = await runtime.rate_limiter.check(
            key_id=auth.key_id,
            tenant_id=auth.tenant_id,
            key_limit_per_minute=key_limit,
            tenant_limit_per_minute=tenant_limit,
        )
    except RateLimitUnavailable as exc:
        logger.error(
            "rate_limit_unavailable",
            extra={
                "request_id": request_id_for(request),
                "error_type": "rate_limit_unavailable",
            },
        )
        raise GatewayError(
            status_code=503,
            code="rate_limit_unavailable",
            message="Rate limiting is temporarily unavailable",
            error_type="server_error",
            error_type_for_logs="rate_limit_unavailable",
        ) from exc
    request.state.rate_limit_headers = decision.headers()
    if not decision.allowed:
        runtime.metrics.record_rate_limited(tenant=auth.tenant_id)
        logger.warning(
            "rate_limited",
            extra={
                "request_id": request_id_for(request),
                "tenant_id": auth.tenant_id,
                "key_id": auth.key_id,
                "scope": decision.scope,
            },
        )
        raise GatewayError(
            status_code=429,
            code="rate_limit_exceeded",
            message="Rate limit exceeded",
            error_type="rate_limit_error",
            error_type_for_logs="rate_limit_exceeded",
        )
    return decision


def _parse_content_length(request: Request, limit: int) -> None:
    raw = request.headers.get("content-length")
    if raw is None:
        return
    try:
        length = int(raw)
    except ValueError as exc:
        raise GatewayError(
            status_code=400,
            code="invalid_request",
            message="Content-Length must be an integer",
            error_type_for_logs="invalid_content_length",
        ) from exc
    if length < 0:
        raise GatewayError(
            status_code=400,
            code="invalid_request",
            message="Content-Length must not be negative",
            error_type_for_logs="invalid_content_length",
        )
    if length > limit:
        raise _body_too_large(limit)


def _body_too_large(limit: int) -> GatewayError:
    return GatewayError(
        status_code=413,
        code="request_too_large",
        message=f"Request body exceeds the gateway limit of {limit} bytes",
        error_type_for_logs="request_too_large",
    )


async def read_body_limited(request: Request, limit: int) -> bytes:
    _parse_content_length(request, limit)
    chunks: list[bytes] = []
    total = 0
    async for chunk in request.stream():
        total += len(chunk)
        if total > limit:
            raise _body_too_large(limit)
        chunks.append(chunk)
    return b"".join(chunks)


def _reject_json_constant(value: str) -> None:
    raise ValueError(f"invalid JSON constant {value}")


def parse_json_object(raw: bytes) -> dict[str, Any]:
    if not raw:
        raise GatewayError(
            status_code=400,
            code="invalid_json",
            message="Request body must be a JSON object",
            error_type_for_logs="invalid_json",
        )
    try:
        text = raw.decode("utf-8")
    except UnicodeDecodeError as exc:
        raise GatewayError(
            status_code=400,
            code="invalid_json",
            message="Request body must be valid UTF-8 JSON",
            error_type_for_logs="invalid_json",
        ) from exc
    try:
        document = json.loads(text, parse_constant=_reject_json_constant)
    except (json.JSONDecodeError, ValueError) as exc:
        raise GatewayError(
            status_code=400,
            code="invalid_json",
            message="Request body is not valid JSON",
            error_type_for_logs="invalid_json",
        ) from exc
    if not isinstance(document, dict):
        raise GatewayError(
            status_code=400,
            code="invalid_request",
            message="Request body must be a JSON object",
            error_type_for_logs="invalid_json",
        )
    return document


async def handle_inference(
    request: Request,
    *,
    endpoint_path: str,
    model_type: type[ChatCompletionRequest] | type[CompletionRequest] | type[EmbeddingsRequest],
) -> Response:
    runtime = request.app.state.runtime
    config: GatewayConfig = runtime.config
    request_id = request_id_for(request)
    auth = await authenticate_request(request, runtime)

    metering: MeteringClient | None = (
        runtime.metering_client if auth.authenticated else None
    )
    tracker = RequestTracker(
        metering=metering,
        metrics=runtime.metrics,
        request_id=request_id,
        tenant_id=auth.tenant_id,
        key_id=auth.key_id,
        streaming=False,
    )
    deferred = False
    finalized = False
    error_code: str | None = None

    try:
        await apply_rate_limit(request, runtime, auth)
        raw = await read_body_limited(request, config.spec.server.max_body_bytes)
        body = parse_json_object(raw)
        parsed = parse_request_model(model_type, body)
        alias = str(parsed.model)
        if not runtime.registry.snapshot(alias):
            raise GatewayError(
                status_code=404,
                code="model_not_found",
                message="The requested model is not available",
                error_type_for_logs="model_not_found",
            )
        tracker.set_model(alias)
        request.state.model = alias
        if not auth.allows_model(alias):
            raise GatewayError(
                status_code=403,
                code="model_not_permitted",
                message="This API key cannot access the requested model",
                error_type="permission_error",
                error_type_for_logs="model_not_permitted",
            )
        if isinstance(parsed, EmbeddingsRequest):
            if parsed.stream:
                raise GatewayError(
                    status_code=400,
                    code="invalid_request",
                    message="stream is not supported for embeddings",
                    param="stream",
                    error_type_for_logs="invalid_stream",
                )
            input_chars = count_embeddings_input_chars(parsed)
        elif isinstance(parsed, ChatCompletionRequest):
            input_chars = count_chat_input_chars(parsed)
        else:
            input_chars = count_completion_input_chars(parsed)
        enforce_limits(parsed, config.spec.limits, input_chars=input_chars)
        stream = False if isinstance(parsed, EmbeddingsRequest) else bool(parsed.stream)
        tracker.streaming = stream
        outcome = await proxy_completion(
            request=request,
            body=body,
            alias=alias,
            endpoint_path=endpoint_path,
            stream=stream,
            request_id=request_id,
            config=config,
            registry=runtime.registry,
            selector=runtime.selector,
            metrics=runtime.metrics,
            client=runtime.upstream_client,
            tracker=tracker,
        )
        tracker.set_usage(outcome.usage)
        if outcome.streaming:
            deferred = True
            return outcome.response
        tracker.finalize(status=outcome.status, error_code=outcome.error_code)
        finalized = True
        return outcome.response
    except GatewayError as exc:
        error_code = exc.code
        raise
    except asyncio.CancelledError:
        error_code = "client_cancelled"
        tracker.finalize(status="cancelled", error_code=error_code)
        finalized = True
        raise
    except Exception:
        error_code = "internal_error"
        raise
    finally:
        if not deferred and not finalized:
            tracker.finalize(
                status="error",
                error_code=error_code or "internal_error",
            )


async def chat_completions(request: Request) -> Response:
    return await handle_inference(
        request,
        endpoint_path=CHAT_PATH,
        model_type=ChatCompletionRequest,
    )


async def completions(request: Request) -> Response:
    return await handle_inference(
        request,
        endpoint_path=COMPLETIONS_PATH,
        model_type=CompletionRequest,
    )


async def embeddings(request: Request) -> Response:
    return await handle_inference(
        request,
        endpoint_path=EMBEDDINGS_PATH,
        model_type=EmbeddingsRequest,
    )


async def list_models(request: Request) -> Response:
    runtime: GatewayRuntime = request.app.state.runtime
    auth = await authenticate_request(request, runtime)
    aliases = [alias for alias in runtime.registry.aliases if auth.allows_model(alias)]
    data = []
    for alias in aliases:
        metadata = runtime.model_metadata.get(alias)
        item: dict[str, Any] = {
            "id": alias,
            "object": "model",
            "created": metadata.created if metadata is not None else 0,
            "owned_by": metadata.owned_by if metadata is not None else "private-inference",
        }
        if metadata is not None:
            if metadata.display_name:
                item["display_name"] = metadata.display_name
            if metadata.max_context_tokens is not None:
                item["max_context_tokens"] = metadata.max_context_tokens
            if metadata.capabilities:
                item["capabilities"] = list(metadata.capabilities)
        data.append(item)
    return JSONResponse({"object": "list", "data": data})