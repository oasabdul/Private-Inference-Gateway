"""Runtime lifecycle shared by the FastAPI app and CLI."""

from __future__ import annotations

import asyncio
import contextlib
import logging
from datetime import datetime
from pathlib import Path
from typing import Any

import httpx

from . import SERVICE_NAME, __version__
from .config import (
    ConfigError,
    GatewayConfig,
    LoadedConfig,
    load_gateway_config,
    load_key_file,
)
from .ids import isoformat_z
from .metering import MeteringClient
from .metrics import GatewayMetrics
from .routing.health import HealthChecker
from .routing.registry import UpstreamRegistry
from .routing.selector import UpstreamSelector
from .security.auth import (
    AdminAuthenticator,
    Authenticator,
    build_authenticator,
)
from .security.keys import KeyStore
from .security.rate_limit import (
    RateLimiter,
    RateLimitUnavailable,
    build_rate_limiter,
)

logger = logging.getLogger("private_inference_gateway.runtime")


class ReloadError(RuntimeError):
    """Raised when an admin config reload cannot be performed."""


def _resolve_keys_path(config: GatewayConfig, config_path: Path | None) -> Path | None:
    keys_file = config.spec.auth.keys_file
    if not keys_file:
        return None
    path = Path(keys_file)
    if not path.is_absolute():
        base = config_path.parent if config_path is not None else Path.cwd()
        path = base / path
    return path.resolve()


class GatewayRuntime:
    def __init__(
        self,
        *,
        config: GatewayConfig,
        config_path: Path | None = None,
        upstream_transport: httpx.AsyncBaseTransport | None = None,
        security_transport: httpx.AsyncBaseTransport | None = None,
    ) -> None:
        self.config = config
        self.config_path = config_path
        self.metrics = GatewayMetrics()
        self.started = False
        self._closed = False

        self.key_store: KeyStore | None = None
        if config.spec.auth.enabled and config.spec.auth.mode == "local":
            keys_path = _resolve_keys_path(config, config_path)
            if keys_path is None:
                raise ConfigError("auth.keys_file is required for local authentication")
            loaded_keys = load_key_file(keys_path)
            self.key_store = KeyStore(loaded_keys.key_file.keys)

        self.authenticator: Authenticator = build_authenticator(
            config.spec.auth,
            key_store=self.key_store,
            security_transport=security_transport,
        )
        self.admin_authenticator: AdminAuthenticator | None = None
        if config.spec.auth.admin_enabled and config.spec.auth.admin_key_hash:
            self.admin_authenticator = AdminAuthenticator(config.spec.auth.admin_key_hash)

        self.rate_limiter: RateLimiter = build_rate_limiter(config.spec.limits)
        self.metering_client: MeteringClient | None = None
        if config.spec.metering.enabled and config.spec.metering.url:
            self.metering_client = MeteringClient(
                url=config.spec.metering.url,
                timeout_seconds=config.spec.metering.timeout_seconds,
                retry_attempts=config.spec.metering.retry_attempts,
                queue_size=config.spec.metering.queue_size,
                emit_usage_unavailable=config.spec.metering.emit_usage_unavailable,
                metrics=self.metrics,
                api_key=config.spec.metering.api_key,
            )

        self.upstream_client = httpx.AsyncClient(
            transport=upstream_transport,
            timeout=httpx.Timeout(
                config.spec.server.request_timeout_seconds,
                connect=min(10.0, config.spec.server.request_timeout_seconds),
            ),
            follow_redirects=False,
            trust_env=False,
            headers={"User-Agent": f"{SERVICE_NAME}/{__version__}"},
        )
        self.registry = UpstreamRegistry(
            config.spec.models, window=config.spec.routing.least_errors_window
        )
        self.selector = UpstreamSelector(self.registry, config.spec.routing)
        self.health = HealthChecker(
            registry=self.registry,
            routing=config.spec.routing,
            client=self.upstream_client,
            metrics=self.metrics,
        )
        self.model_metadata = {
            metadata.alias: metadata for metadata in config.spec.model_metadata
        }

    async def start(self) -> None:
        if self.started:
            return
        try:
            try:
                pinged = await self.rate_limiter.ping()
                if not pinged:
                    raise RateLimitUnavailable("rate limiter ping did not succeed")
            except RateLimitUnavailable as exc:
                raise RuntimeError(str(exc)) from exc
            if self.metering_client is not None:
                await self.metering_client.start()
            self.metrics.reset_upstream_states(self.registry.entries())
            await self.health.check_all(force=True)
            self.health.start_loop()
            self.started = True
            if not self.config.spec.auth.enabled:
                logger.warning(
                    "authentication_disabled",
                    extra={"reason": "auth.enabled is false; use only on trusted networks"},
                )
            logger.info(
                "gateway_started",
                extra={
                    "host": self.config.spec.server.host,
                    "port": self.config.spec.server.port,
                    "auth_mode": "disabled"
                    if not self.config.spec.auth.enabled
                    else self.config.spec.auth.mode,
                    "rate_limit_backend": self.config.spec.limits.rate_limit_backend,
                    "model_aliases": list(self.registry.aliases),
                    "upstreams": len(self.registry.all_runtimes()),
                },
            )
        except Exception:
            await self.stop()
            raise

    async def stop(self) -> None:
        if self._closed:
            return
        self._closed = True
        self.started = False
        await self.health.stop()
        if self.metering_client is not None:
            await self.metering_client.stop(
                timeout_seconds=max(
                    1.0,
                    min(10.0, float(self.config.spec.server.shutdown_grace_seconds)),
                )
            )
        with contextlib.suppress(Exception):
            await self.rate_limiter.aclose()
        with contextlib.suppress(Exception):
            await self.authenticator.aclose()
        with contextlib.suppress(Exception):
            await self.upstream_client.aclose()
        logger.info("gateway_stopped")

    async def reload(self) -> dict[str, Any]:
        if self.config_path is None:
            raise ReloadError("this app was not started from a configuration file")
        loaded: LoadedConfig = load_gateway_config(self.config_path)
        new_config = loaded.config
        await self.registry.replace(new_config.spec.models, preserve_health=True)
        self.registry.set_window(new_config.spec.routing.least_errors_window)
        self.selector.update_routing(new_config.spec.routing)
        self.health.update_settings(new_config.spec.routing)
        self.model_metadata = {
            metadata.alias: metadata for metadata in new_config.spec.model_metadata
        }
        self.metrics.reset_upstream_states(self.registry.entries())
        await self.health.check_all(force=True)
        logger.info(
            "upstreams_reloaded",
            extra={
                "model_aliases": list(self.registry.aliases),
                "upstreams": len(self.registry.all_runtimes()),
            },
        )
        return {
            "reloaded_at": isoformat_z(datetime.now().astimezone()),
            "model_aliases": list(self.registry.aliases),
            "upstreams": len(self.registry.all_runtimes()),
            "note": "only models and routing settings are reloaded; restart for other changes",
        }

    async def readiness(self) -> tuple[bool, dict[str, Any]]:
        checks: dict[str, Any] = {}
        upstream_details = self.registry.ready_models()
        upstream_status = (
            "ok"
            if upstream_details and all(
                detail["status"] == "ok" for detail in upstream_details.values()
            )
            else "error"
        )
        checks["upstreams"] = {"status": upstream_status, "models": upstream_details}
        checks["health_checker"] = {
            "status": "ok" if self.health.running else "error",
            "running": self.health.running,
        }
        try:
            pinged = await asyncio.wait_for(self.rate_limiter.ping(), timeout=2.0)
            rate_status = "ok" if pinged else "error"
            rate_error: str | None = None if pinged else "ping_failed"
        except Exception as exc:
            rate_status = "error"
            rate_error = type(exc).__name__
        checks["rate_limit"] = {
            "status": rate_status,
            "backend": self.config.spec.limits.rate_limit_backend,
        }
        if rate_error:
            checks["rate_limit"]["error"] = rate_error
        checks["auth"] = {
            "status": "ok",
            "enabled": self.config.spec.auth.enabled,
            "mode": self.config.spec.auth.mode
            if self.config.spec.auth.enabled
            else "disabled",
            "local_keys": self.key_store.count if self.key_store is not None else None,
        }
        if self.config.spec.auth.enabled and self.config.spec.auth.mode == "security-service":
            checks["auth"]["status"] = "unknown"
            checks["auth"]["probe"] = "not_measured"
        overall = (
            self.started
            and self.health.running
            and upstream_status == "ok"
            and rate_status == "ok"
        )
        payload: dict[str, Any] = {
            "status": "ok" if overall else "error",
            "service": SERVICE_NAME,
            "version": __version__,
            "started": self.started,
            "checks": checks,
        }
        return overall, payload

    def upstream_entries(self) -> list[dict[str, Any]]:
        return [runtime.as_dict() for runtime in self.registry.all_runtimes()]