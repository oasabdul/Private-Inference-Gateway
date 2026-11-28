"""Shared test helpers."""

from __future__ import annotations

import contextlib
import uuid
from collections.abc import AsyncIterator
from datetime import datetime
from pathlib import Path
from typing import Any

import httpx
import yaml
from argon2 import PasswordHasher
from prometheus_client.parser import text_string_to_metric_families

from private_inference_gateway.api.app import create_app
from private_inference_gateway.config import APIKeyFile, APIKeyRecord, GatewayConfig
from private_inference_gateway.security.keys import hash_api_key
from tests.mock_upstream import app as mock_upstream_app

TEST_TIME_COST = 1
TEST_MEMORY_COST = 1024
TEST_PARALLELISM = 1


def make_key(
    *,
    tenant_id: str = "tenant_test",
    models: list[str] | None = None,
    rate_limit_per_minute: int | None = 10_000,
    expires_at: datetime | None = None,
    revoked: bool = False,
    key_id: str | None = None,
) -> tuple[str, APIKeyRecord]:
    token = f"sk-test-{uuid.uuid4().hex}"
    record = hash_api_key(
        token,
        key_id=key_id or f"key_{uuid.uuid4().hex[:32]}",
        tenant_id=tenant_id,
        expires_at=expires_at,
        models=models,
        rate_limit_per_minute=rate_limit_per_minute,
        revoked=revoked,
        time_cost=TEST_TIME_COST,
        memory_cost=TEST_MEMORY_COST,
        parallelism=TEST_PARALLELISM,
    )
    return token, record


def hash_token(token: str) -> str:
    return PasswordHasher(
        time_cost=TEST_TIME_COST,
        memory_cost=TEST_MEMORY_COST,
        parallelism=TEST_PARALLELISM,
    ).hash(token)


def write_keys(path: Path, records: list[APIKeyRecord]) -> Path:
    key_file = APIKeyFile(apiVersion="pai/v1", kind="APIKeyFile", keys=records)
    path.parent.mkdir(parents=True, exist_ok=True)
    path.write_text(yaml.safe_dump(key_file.model_dump(mode="json"), sort_keys=False))
    path.chmod(0o600)
    return path


def make_config(
    tmp_path: Path,
    *,
    keys: list[APIKeyRecord] | None = None,
    auth_enabled: bool = True,
    auth_mode: str = "local",
    security_service_url: str | None = None,
    upstreams: list[dict[str, Any]] | None = None,
    rate_limit: int = 10_000,
    tenant_rate_limit: int = 0,
    max_body_bytes: int = 65_536,
    max_input_chars: int = 10_000,
    max_output_tokens: int = 100,
    max_messages: int = 20,
    max_choices: int = 4,
    strategy: str = "priority",
    failure_threshold: int = 2,
    health_interval: float = 3600.0,
    health_timeout: float = 1.0,
    unhealthy_cooldown: float = 0.0,
    max_retries: int = 0,
    admin_enabled: bool = False,
    admin_key_hash: str | None = None,
    metering_enabled: bool = False,
    metering_url: str = "http://metering.test",
    metering_retry_attempts: int = 0,
    metering_queue_size: int = 100,
    emit_usage_unavailable: bool = True,
    collect_stream_usage: bool = True,
    request_timeout: float = 5.0,
    capabilities: dict[str, list[str]] | None = None,
) -> GatewayConfig:
    keys_path: Path | None = None
    if auth_enabled and auth_mode == "local":
        keys_path = write_keys(tmp_path / f"keys-{uuid.uuid4().hex}.yaml", keys or [])
    if upstreams is None:
        upstreams = [
            {
                "alias": "chat",
                "backend": "openai",
                "upstream": "http://primary.test",
                "health_path": "/health",
                "priority": 10,
                "weight": 1,
                "timeout_seconds": 2,
                "max_retries": max_retries,
                "upstream_model": "backend-model",
            }
        ]
    aliases = sorted({entry["alias"] for entry in upstreams})
    capability_map = capabilities or {alias: ["chat"] for alias in aliases}
    spec: dict[str, Any] = {
        "server": {
            "host": "127.0.0.1",
            "port": 8080,
            "max_body_bytes": max_body_bytes,
            "request_timeout_seconds": request_timeout,
            "shutdown_grace_seconds": 3,
        },
        "auth": {
            "enabled": auth_enabled,
            "mode": auth_mode,
            "keys_file": str(keys_path) if keys_path is not None else None,
            "security_service_url": security_service_url,
            "security_service_timeout_seconds": 2,
            "cache_ttl_seconds": 60,
            "admin_enabled": admin_enabled,
            "admin_key_hash": admin_key_hash,
        },
        "routing": {
            "strategy": strategy,
            "health_check_interval_seconds": health_interval,
            "unhealthy_cooldown_seconds": unhealthy_cooldown,
            "health_check_timeout_seconds": health_timeout,
            "failure_threshold": failure_threshold,
            "least_errors_window": 20,
        },
        "limits": {
            "default_rate_limit_per_minute": rate_limit,
            "default_tenant_rate_limit_per_minute": tenant_rate_limit,
            "default_max_input_chars": max_input_chars,
            "default_max_output_tokens": max_output_tokens,
            "max_messages": max_messages,
            "max_choices": max_choices,
            "rate_limit_backend": "memory",
            "collect_stream_usage": collect_stream_usage,
        },
        "metering": {
            "enabled": metering_enabled,
            "url": metering_url if metering_enabled else None,
            "timeout_seconds": 1,
            "retry_attempts": metering_retry_attempts,
            "queue_size": metering_queue_size,
            "emit_usage_unavailable": emit_usage_unavailable,
        },
        "observability": {"otel_enabled": False},
        "model_metadata": [
            {
                "alias": alias,
                "owned_by": "test",
                "created": 0,
                "capabilities": capability_map.get(alias, []),
            }
            for alias in aliases
        ],
        "models": upstreams,
    }
    return GatewayConfig.model_validate(
        {
            "apiVersion": "pai/v1",
            "kind": "GatewayConfig",
            "metadata": {"name": "test-gateway"},
            "spec": spec,
        }
    )


DEFAULT = object()


@contextlib.asynccontextmanager
async def gateway_context(
    config: GatewayConfig,
    *,
    config_path: Path | None = None,
    upstream_transport: Any = DEFAULT,
    security_transport: httpx.AsyncBaseTransport | None = None,
) -> AsyncIterator[tuple[httpx.AsyncClient, Any]]:
    if upstream_transport is DEFAULT:
        upstream_transport = httpx.ASGITransport(app=mock_upstream_app)
    app = create_app(
        config,
        config_path=config_path,
        upstream_transport=upstream_transport,
        security_transport=security_transport,
    )
    async with app.router.lifespan_context(app):
        async with httpx.AsyncClient(
            transport=httpx.ASGITransport(app=app),
            base_url="http://gateway.test",
        ) as client:
            yield client, app


def bearer(token: str) -> dict[str, str]:
    return {"Authorization": f"Bearer {token}"}


def chat_payload(
    *,
    model: str = "chat",
    content: str = "hello",
    stream: bool = False,
    **extra: Any,
) -> dict[str, Any]:
    payload = {
        "model": model,
        "messages": [{"role": "user", "content": content}],
        "stream": stream,
    }
    payload.update(extra)
    return payload


def embeddings_payload(
    *,
    model: str = "embeddings",
    value: Any = "hello",
    **extra: Any,
) -> dict[str, Any]:
    payload = {"model": model, "input": value}
    payload.update(extra)
    return payload


def sample_value(
    metrics_text: str, name: str, **labels: str
) -> float | None:
    for family in text_string_to_metric_families(metrics_text):
        for sample in family.samples:
            if sample.name != name:
                continue
            if all(sample.labels.get(key) == value for key, value in labels.items()):
                return float(sample.value)
    return None


def all_samples(metrics_text: str) -> list[Any]:
    return [
        sample
        for family in text_string_to_metric_families(metrics_text)
        for sample in family.samples
    ]