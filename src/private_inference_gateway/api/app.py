"""FastAPI application factory."""

from __future__ import annotations

import os
from contextlib import asynccontextmanager
from pathlib import Path

import httpx
from fastapi import FastAPI
from starlette.responses import Response

from .. import SERVICE_NAME, __version__
from ..config import GatewayConfig, load_gateway_config
from ..errors import install_exception_handlers
from ..logging import configure_logging
from ..observability import TelemetryMiddleware, setup_telemetry
from ..runtime import GatewayRuntime
from .admin import list_upstreams, reload_upstreams
from .health import health, metrics, ready
from .inference import chat_completions, completions, embeddings, list_models
from .middleware import RequestContextMiddleware

DESCRIPTION = """\
An OpenAI-compatible HTTP gateway for privately hosted inference.

The gateway validates bearer API keys, applies bounded request and rate limits,
routes by model alias, fails over only before a response body has started, and
forwards OpenAI chat, completion, and embedding requests to OpenAI-compatible
upstreams.

Supported endpoints: `/v1/chat/completions`, `/v1/completions`, `/v1/embeddings`,
`/v1/models`, `/health`, `/ready`, and `/metrics`.

Not every OpenAI endpoint or field is implemented. Tools and other unknown
fields are passed through untouched; the upstream decides whether it supports
them. See the repository `docs/api-reference.md` for the detailed limitations.
"""


def create_app(
    config: GatewayConfig,
    *,
    config_path: str | Path | None = None,
    upstream_transport: httpx.AsyncBaseTransport | None = None,
    security_transport: httpx.AsyncBaseTransport | None = None,
) -> FastAPI:
    resolved_path = Path(config_path).expanduser().resolve() if config_path else None
    telemetry = setup_telemetry(
        config.spec.observability,
        service_name=os.environ.get("PAI_SERVICE_NAME", SERVICE_NAME),
        version=__version__,
    )
    try:
        runtime = GatewayRuntime(
            config=config,
            config_path=resolved_path,
            upstream_transport=upstream_transport,
            security_transport=security_transport,
        )
    except Exception:
        if telemetry is not None:
            telemetry.shutdown()
        raise

    @asynccontextmanager
    async def lifespan(app: FastAPI):
        del app
        try:
            await runtime.start()
        except Exception:
            if telemetry is not None:
                telemetry.shutdown()
            raise
        try:
            yield
        finally:
            await runtime.stop()
            if telemetry is not None:
                telemetry.shutdown()

    app = FastAPI(
        title="Private Inference Gateway",
        description=DESCRIPTION,
        version=__version__,
        lifespan=lifespan,
    )
    app.state.runtime = runtime
    app.state.telemetry = telemetry

    app.add_middleware(
        RequestContextMiddleware,
        service=SERVICE_NAME,
        version=__version__,
        metrics=runtime.metrics,
    )
    if telemetry is not None:
        app.add_middleware(TelemetryMiddleware, telemetry=telemetry)

    app.add_api_route(
        "/v1/chat/completions",
        chat_completions,
        methods=["POST"],
        tags=["inference"],
        summary="Create a chat completion",
        response_class=Response,
    )
    app.add_api_route(
        "/v1/completions",
        completions,
        methods=["POST"],
        tags=["inference"],
        summary="Create a text completion",
        response_class=Response,
    )
    app.add_api_route(
        "/v1/embeddings",
        embeddings,
        methods=["POST"],
        tags=["inference"],
        summary="Create embeddings",
        response_class=Response,
    )
    app.add_api_route(
        "/v1/models",
        list_models,
        methods=["GET"],
        tags=["inference"],
        summary="List model aliases available to the API key",
        response_class=Response,
    )
    app.add_api_route("/health", health, methods=["GET"], tags=["operations"])
    app.add_api_route("/ready", ready, methods=["GET"], tags=["operations"])
    app.add_api_route("/metrics", metrics, methods=["GET"], tags=["operations"])

    if config.spec.auth.admin_enabled:
        app.add_api_route(
            "/admin/upstreams",
            list_upstreams,
            methods=["GET"],
            tags=["admin"],
            summary="List upstream health and routing state",
        )
        app.add_api_route(
            "/admin/upstreams/reload",
            reload_upstreams,
            methods=["POST"],
            tags=["admin"],
            summary="Reload model and routing configuration",
        )

    install_exception_handlers(app)
    return app


def create_app_from_env() -> FastAPI:
    config_file = os.environ.get("PAI_CONFIG_FILE")
    if not config_file:
        raise RuntimeError("PAI_CONFIG_FILE is required when using the app factory")
    configure_logging()
    loaded = load_gateway_config(config_file)
    return create_app(loaded.config, config_path=loaded.path)