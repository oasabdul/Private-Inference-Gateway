"""Liveness, readiness, and Prometheus exposition endpoints."""

from __future__ import annotations

from fastapi import Request
from prometheus_client import CONTENT_TYPE_LATEST
from starlette.responses import JSONResponse, Response

from .. import SERVICE_NAME, __version__


async def health() -> dict[str, str]:
    return {"status": "ok", "service": SERVICE_NAME, "version": __version__}


async def ready(request: Request) -> Response:
    runtime = request.app.state.runtime
    ok, payload = await runtime.readiness()
    return JSONResponse(payload, status_code=200 if ok else 503)


async def metrics(request: Request) -> Response:
    runtime = request.app.state.runtime
    return Response(content=runtime.metrics.render(), media_type=CONTENT_TYPE_LATEST)