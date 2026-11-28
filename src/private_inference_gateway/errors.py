"""OpenAI-shaped errors and FastAPI exception handlers."""

from __future__ import annotations

import logging
from collections.abc import Mapping
from typing import Any

from fastapi import FastAPI, Request
from fastapi.exceptions import RequestValidationError
from fastapi.responses import JSONResponse
from starlette.exceptions import HTTPException as StarletteHTTPException

from . import __version__
from .ids import REQUEST_ID_RE, new_request_id

logger = logging.getLogger("private_inference_gateway.errors")


class GatewayError(Exception):
    """A client-visible error rendered in the shared JSON envelope."""

    def __init__(
        self,
        *,
        status_code: int,
        code: str,
        message: str,
        error_type: str = "invalid_request_error",
        param: str | None = None,
        headers: Mapping[str, str] | None = None,
        error_type_for_logs: str | None = None,
        log_message: str | None = None,
        log_key_id: str | None = None,
    ) -> None:
        super().__init__(message)
        self.status_code = status_code
        self.code = code
        self.message = message
        self.error_type = error_type
        self.param = param
        self.headers = dict(headers or {})
        self.error_type_for_logs = error_type_for_logs or code
        self.log_message = log_message or message
        self.log_key_id = log_key_id

    def envelope(self, request_id: str) -> dict[str, Any]:
        error: dict[str, Any] = {
            "type": self.error_type,
            "code": self.code,
            "message": self.message,
            "request_id": request_id,
        }
        if self.param is not None:
            error["param"] = self.param
        return {"error": error}


def request_id_for(request: Request) -> str:
    request_id = getattr(request.state, "request_id", None)
    if isinstance(request_id, str) and REQUEST_ID_RE.fullmatch(request_id):
        return request_id
    return new_request_id()


def error_response(request: Request, exc: GatewayError) -> JSONResponse:
    request_id = request_id_for(request)
    headers = dict(exc.headers)
    headers.setdefault("x-pai-request-id", request_id)
    headers.setdefault("x-request-id", request_id)
    if exc.status_code == 401:
        headers.setdefault("WWW-Authenticate", "Bearer")
    upstream = getattr(request.state, "upstream", None)
    if isinstance(upstream, str) and upstream:
        headers.setdefault("x-pai-upstream", upstream)
    rate_headers = getattr(request.state, "rate_limit_headers", None)
    if isinstance(rate_headers, Mapping):
        for key, value in rate_headers.items():
            headers.setdefault(str(key), str(value))
    return JSONResponse(exc.envelope(request_id), status_code=exc.status_code, headers=headers)


def _fallback_error(status_code: int, code: str, message: str) -> GatewayError:
    error_type = "invalid_request_error"
    if status_code == 401:
        error_type = "authentication_error"
    elif status_code == 403:
        error_type = "permission_error"
    elif status_code == 429:
        error_type = "rate_limit_error"
    elif status_code >= 500:
        error_type = "server_error"
    return GatewayError(
        status_code=status_code,
        code=code,
        message=message,
        error_type=error_type,
    )


def install_exception_handlers(app: FastAPI) -> None:
    @app.exception_handler(GatewayError)
    async def gateway_error_handler(request: Request, exc: GatewayError) -> JSONResponse:
        request_id = request_id_for(request)
        request.state.error_type = exc.error_type_for_logs
        logger.warning(
            "gateway_error",
            extra={
                "request_id": request_id,
                "error_type": exc.error_type_for_logs,
                "status_code": exc.status_code,
                "code": exc.code,
                "key_id": exc.log_key_id,
            },
        )
        return error_response(request, exc)

    @app.exception_handler(RequestValidationError)
    async def validation_error_handler(
        request: Request, exc: RequestValidationError
    ) -> JSONResponse:
        errors = exc.errors()
        first = errors[0] if errors else {}
        location = ".".join(str(part) for part in first.get("loc", ()) if part != "body")
        message = str(first.get("msg", "Invalid request"))
        if location:
            message = f"{location}: {message}"
        error = _fallback_error(400, "invalid_request", message)
        error.param = location or None
        request.state.error_type = "request_validation"
        return error_response(request, error)

    @app.exception_handler(StarletteHTTPException)
    async def http_error_handler(
        request: Request, exc: StarletteHTTPException
    ) -> JSONResponse:
        status_code = exc.status_code
        code = "not_found" if status_code == 404 else "http_error"
        if status_code == 405:
            code = "method_not_allowed"
        if isinstance(exc.detail, str) and exc.detail:
            message = exc.detail
        else:
            message = "Request could not be completed"
        if status_code == 404:
            message = "Endpoint not found"
        error = _fallback_error(status_code, code, message)
        request.state.error_type = code
        return error_response(request, error)

    @app.exception_handler(Exception)
    async def unhandled_error_handler(request: Request, exc: Exception) -> JSONResponse:
        request_id = request_id_for(request)
        request.state.error_type = "internal_error"
        logger.exception(
            "unhandled_error",
            extra={"request_id": request_id, "error_type": type(exc).__name__},
        )
        error = GatewayError(
            status_code=500,
            code="internal_error",
            message="An internal gateway error occurred",
            error_type="server_error",
        )
        response = error_response(request, error)
        response.headers["x-pai-service-version"] = __version__
        return response