"""Optional protected admin endpoints."""

from __future__ import annotations

import logging

from fastapi import Request
from starlette.responses import JSONResponse, Response

from ..config import ConfigError
from ..errors import GatewayError
from ..runtime import GatewayRuntime, ReloadError
from ..security.auth import AuthFailure

logger = logging.getLogger("private_inference_gateway.api.admin")


def _request_id(request: Request) -> str:
    value = getattr(request.state, "request_id", "unknown")
    return str(value)


async def require_admin(request: Request) -> None:
    runtime: GatewayRuntime = request.app.state.runtime
    if runtime.admin_authenticator is None:
        raise GatewayError(
            status_code=404,
            code="not_found",
            message="Endpoint not found",
            error_type_for_logs="admin_disabled",
        )
    try:
        await runtime.admin_authenticator.verify(
            request.headers.get("authorization"), _request_id(request)
        )
    except AuthFailure as exc:
        raise GatewayError(
            status_code=exc.status_code,
            code=exc.code,
            message=exc.message,
            error_type="authentication_error",
            error_type_for_logs=exc.reason,
        ) from exc


async def list_upstreams(request: Request) -> Response:
    await require_admin(request)
    runtime: GatewayRuntime = request.app.state.runtime
    return JSONResponse(
        {
            "object": "list",
            "data": runtime.upstream_entries(),
        }
    )


async def reload_upstreams(request: Request) -> Response:
    await require_admin(request)
    runtime: GatewayRuntime = request.app.state.runtime
    try:
        summary = await runtime.reload()
    except ReloadError as exc:
        raise GatewayError(
            status_code=409,
            code="reload_unavailable",
            message="Configuration reload is unavailable for this process",
            error_type_for_logs="reload_unavailable",
        ) from exc
    except ConfigError as exc:
        logger.warning(
            "upstream_reload_invalid_config",
            extra={
                "request_id": _request_id(request),
                "error_type": "config_invalid",
            },
        )
        raise GatewayError(
            status_code=400,
            code="config_invalid",
            message=str(exc),
            error_type_for_logs="config_invalid",
        ) from exc
    return JSONResponse(summary)