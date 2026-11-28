"""In-process gateway tests: proxying, streaming, model discovery, readiness."""

from __future__ import annotations

from pathlib import Path

import pytest

from private_inference_gateway.ids import REQUEST_ID_RE
from tests.helpers import (
    bearer,
    chat_payload,
    gateway_context,
    make_config,
    make_key,
    sample_value,
)
from tests.mock_upstream import STATE


@pytest.mark.asyncio
async def test_non_streaming_chat_completion(tmp_path: Path) -> None:
    token, record = make_key(models=["chat"], rate_limit_per_minute=120)
    config = make_config(tmp_path, keys=[record])
    async with gateway_context(config) as (client, _):
        response = await client.post(
            "/v1/chat/completions",
            headers=bearer(token),
            json=chat_payload(content="hello gateway"),
        )
        assert response.status_code == 200, response.text
        payload = response.json()
        assert payload["object"] == "chat.completion"
        assert payload["model"] == "backend-model"
        assert payload["usage"]["prompt_tokens"] >= 1
        assert response.headers["x-pai-upstream"] == "http://primary.test"
        assert response.headers["x-request-id"] == "upstream-primary.test-request"
        assert response.headers["openai-processing-ms"] == "12"
        assert REQUEST_ID_RE.fullmatch(response.headers["x-pai-request-id"])

        upstream_requests = STATE.requests_for("primary.test")
        assert len(upstream_requests) == 1
        assert upstream_requests[0]["body"]["model"] == "backend-model"
        assert upstream_requests[0]["body"]["messages"][0]["content"] == "hello gateway"

        metrics = (await client.get("/metrics")).text
        assert sample_value(
            metrics,
            "pai_gateway_requests_total",
            model="chat",
            status="200",
            tenant="tenant_test",
        ) == 1.0
        assert sample_value(
            metrics, "pai_gateway_tokens_total", model="chat", direction="input"
        ) == float(payload["usage"]["prompt_tokens"])
        assert sample_value(
            metrics, "pai_gateway_upstream_up", model="chat", upstream="http://primary.test"
        ) == 1.0


@pytest.mark.asyncio
async def test_streaming_chat_completion_preserves_sse_and_usage(tmp_path: Path) -> None:
    token, record = make_key(models=["chat"], rate_limit_per_minute=120)
    config = make_config(tmp_path, keys=[record])
    async with gateway_context(config) as (client, _):
        response = await client.post(
            "/v1/chat/completions",
            headers=bearer(token),
            json=chat_payload(content="stream please", stream=True),
        )
        assert response.status_code == 200
        assert response.headers["content-type"].startswith("text/event-stream")
        assert response.headers["cache-control"] == "no-cache"
        assert response.headers["x-pai-upstream"] == "http://primary.test"
        text = response.text
        assert text.count("data: [DONE]") == 1
        assert '"usage"' in text
        assert "mock answer" in text
        upstream_body = STATE.requests_for("primary.test")[0]["body"]
        assert upstream_body["stream"] is True
        assert upstream_body["stream_options"] == {"include_usage": True}
        assert upstream_body["model"] == "backend-model"

        metrics = (await client.get("/metrics")).text
        assert sample_value(
            metrics, "pai_gateway_requests_total", model="chat", status="200", tenant="tenant_test"
        ) == 1.0
        assert sample_value(
            metrics, "pai_gateway_streaming_requests", model="chat"
        ) == 0.0
        assert sample_value(metrics, "pai_gateway_active_requests", model="chat") == 0.0
        assert sample_value(
            metrics, "pai_gateway_tokens_total", model="chat", direction="output"
        ) is not None


@pytest.mark.asyncio
async def test_completions_endpoint_and_unknown_fields_forwarded(tmp_path: Path) -> None:
    token, record = make_key(models=["completions"])
    upstream = {
        "alias": "completions",
        "backend": "openai",
        "upstream": "http://primary.test",
        "health_path": "/health",
        "timeout_seconds": 2,
        "upstream_model": "backend-completions",
    }
    config = make_config(tmp_path, keys=[record], upstreams=[upstream])
    async with gateway_context(config) as (client, _):
        response = await client.post(
            "/v1/completions",
            headers=bearer(token),
            json={
                "model": "completions",
                "prompt": "say hello",
                "custom_field": {"keep": True},
                "max_tokens": 5,
            },
        )
        assert response.status_code == 200, response.text
        assert response.json()["model"] == "backend-completions"
        sent = STATE.requests_for("primary.test")[0]["body"]
        assert sent["custom_field"] == {"keep": True}


@pytest.mark.asyncio
async def test_models_are_authenticated_and_filtered_by_key(tmp_path: Path) -> None:
    token, record = make_key(models=["chat"])
    upstreams = [
        {
            "alias": alias,
            "backend": "openai",
            "upstream": "http://primary.test",
            "health_path": "/health",
            "timeout_seconds": 2,
        }
        for alias in ("chat", "completions")
    ]
    config = make_config(tmp_path, keys=[record], upstreams=upstreams)
    async with gateway_context(config) as (client, _):
        unauthorized = await client.get("/v1/models")
        assert unauthorized.status_code == 401
        assert unauthorized.json()["error"]["code"] == "invalid_api_key"

        response = await client.get("/v1/models", headers=bearer(token))
        assert response.status_code == 200
        payload = response.json()
        assert payload["object"] == "list"
        assert [item["id"] for item in payload["data"]] == ["chat"]
        assert payload["data"][0]["owned_by"] == "test"
        assert payload["data"][0]["capabilities"] == ["chat"]


@pytest.mark.asyncio
async def test_health_and_ready_reports(tmp_path: Path) -> None:
    config = make_config(tmp_path, auth_enabled=False)
    async with gateway_context(config) as (client, _):
        health = await client.get("/health")
        assert health.status_code == 200
        assert health.json() == {
            "status": "ok",
            "service": "private-inference-gateway",
            "version": "0.1.0",
        }
        ready = await client.get("/ready")
        assert ready.status_code == 200
        payload = ready.json()
        assert payload["status"] == "ok"
        assert payload["checks"]["upstreams"]["models"]["chat"]["status"] == "ok"
        assert payload["checks"]["rate_limit"]["status"] == "ok"


@pytest.mark.asyncio
async def test_ready_is_503_when_no_upstream_is_healthy(tmp_path: Path) -> None:
    STATE.health_status["primary.test"] = 503
    config = make_config(tmp_path, auth_enabled=False, failure_threshold=1)
    async with gateway_context(config) as (client, _):
        health = await client.get("/health")
        assert health.status_code == 200
        ready = await client.get("/ready")
        assert ready.status_code == 503
        payload = ready.json()
        assert payload["status"] == "error"
        assert payload["checks"]["upstreams"]["models"]["chat"]["healthy_upstreams"] == 0


@pytest.mark.asyncio
async def test_readiness_reports_health_checker_state(tmp_path: Path) -> None:
    config = make_config(tmp_path, auth_enabled=False)
    async with gateway_context(config) as (client, app):
        runtime = app.state.runtime
        assert runtime.health.running is True
        payload = (await client.get("/ready")).json()
        assert payload["checks"]["health_checker"]["running"] is True
        assert payload["checks"]["auth"]["local_keys"] is None

    assert runtime.health.running is False


@pytest.mark.asyncio
@pytest.mark.parametrize("backend", ["openai", "litellm", "mock"])
async def test_passthrough_backends_use_the_openai_path(tmp_path: Path, backend: str) -> None:
    token, record = make_key(models=["chat"])
    config = make_config(
        tmp_path,
        keys=[record],
        upstreams=[
            {
                "alias": "chat",
                "backend": backend,
                "upstream": "http://primary.test",
                "health_path": "/health",
                "timeout_seconds": 2,
                "upstream_model": "backend-model",
            }
        ],
    )
    async with gateway_context(config) as (client, _):
        response = await client.post(
            "/v1/chat/completions", headers=bearer(token), json=chat_payload()
        )
        assert response.status_code == 200, response.text
    assert len(STATE.requests_for("primary.test")) == 1
    assert STATE.requests_for("primary.test")[0]["path"] == "/v1/chat/completions"


@pytest.mark.asyncio
async def test_triton_backend_is_rejected_clearly(tmp_path: Path) -> None:
    token, record = make_key(models=["chat"])
    config = make_config(
        tmp_path,
        keys=[record],
        upstreams=[
            {
                "alias": "chat",
                "backend": "triton",
                "upstream": "http://primary.test",
                "health_path": "/health",
                "timeout_seconds": 2,
            }
        ],
    )
    async with gateway_context(config) as (client, _):
        response = await client.post(
            "/v1/chat/completions", headers=bearer(token), json=chat_payload()
        )
        assert response.status_code == 501
        assert response.json()["error"]["code"] == "unsupported_backend"
    assert STATE.requests == []