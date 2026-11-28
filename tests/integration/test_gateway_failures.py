"""Upstream failure, failover, timeout, and mid-stream error tests."""

from __future__ import annotations

from pathlib import Path

import httpx
import pytest
import respx

from private_inference_gateway.config import GatewayConfig
from tests.helpers import (
    bearer,
    chat_payload,
    gateway_context,
    make_config,
    make_key,
    sample_value,
)
from tests.mock_upstream import STATE


def _backup_config(tmp_path: Path, record, *, primary_retries: int = 1):
    upstreams = [
        {
            "alias": "chat",
            "backend": "openai",
            "upstream": "http://primary.test",
            "health_path": "/health",
            "priority": 10,
            "timeout_seconds": 2,
            "max_retries": primary_retries,
            "upstream_model": "primary-model",
        },
        {
            "alias": "chat",
            "backend": "openai",
            "upstream": "http://backup.test",
            "health_path": "/health",
            "priority": 20,
            "timeout_seconds": 2,
            "upstream_model": "backup-model",
        },
    ]
    return make_config(tmp_path, keys=[record], upstreams=upstreams)


@pytest.mark.asyncio
async def test_upstream_500_maps_to_502_and_is_not_retried(tmp_path: Path) -> None:
    token, record = make_key()
    config = _backup_config(tmp_path, record, primary_retries=1)
    STATE.behavior["primary.test"] = "http_500"
    async with gateway_context(config) as (client, _):
        response = await client.post(
            "/v1/chat/completions", headers=bearer(token), json=chat_payload()
        )
        assert response.status_code == 502
        assert response.json()["error"]["code"] == "upstream_error"
        assert response.headers["x-pai-upstream"] == "http://primary.test"
        metrics = (await client.get("/metrics")).text
        assert sample_value(
            metrics,
            "pai_gateway_upstream_errors_total",
            model="chat",
            upstream="http://primary.test",
            reason="http_500",
        ) == 1.0
    assert len(STATE.requests_for("primary.test")) == 1
    assert len(STATE.requests_for("backup.test")) == 0


@pytest.mark.asyncio
async def test_503_failover_to_backup_within_retry_budget(tmp_path: Path) -> None:
    token, record = make_key()
    config = _backup_config(tmp_path, record, primary_retries=1)
    STATE.behavior["primary.test"] = "http_503"
    async with gateway_context(config) as (client, _):
        response = await client.post(
            "/v1/chat/completions",
            headers=bearer(token),
            json=chat_payload(content="fail over"),
        )
        assert response.status_code == 200, response.text
        assert response.headers["x-pai-upstream"] == "http://backup.test"
        assert response.json()["model"] == "backup-model"
        metrics = (await client.get("/metrics")).text
        assert sample_value(
            metrics,
            "pai_gateway_upstream_errors_total",
            model="chat",
            upstream="http://primary.test",
            reason="http_503",
        ) == 1.0
    assert len(STATE.requests_for("primary.test")) == 1
    assert len(STATE.requests_for("backup.test")) == 1


@pytest.mark.asyncio
async def test_streaming_failover_before_any_bytes(tmp_path: Path) -> None:
    token, record = make_key()
    config = _backup_config(tmp_path, record, primary_retries=1)
    STATE.behavior["primary.test"] = "http_503"
    async with gateway_context(config) as (client, _):
        response = await client.post(
            "/v1/chat/completions",
            headers=bearer(token),
            json=chat_payload(stream=True),
        )
        assert response.status_code == 200
        assert response.headers["x-pai-upstream"] == "http://backup.test"
        assert "data: [DONE]" in response.text
    assert len(STATE.requests_for("primary.test")) == 1
    assert len(STATE.requests_for("backup.test")) == 1


@pytest.mark.asyncio
@respx.mock
async def test_connect_error_maps_to_503(tmp_path: Path) -> None:
    token, record = make_key()
    config = make_config(tmp_path, keys=[record])
    respx.get("http://primary.test/health").mock(return_value=httpx.Response(200))
    respx.post("http://primary.test/v1/chat/completions").mock(
        side_effect=httpx.ConnectError("connection refused")
    )
    async with gateway_context(config, upstream_transport=None) as (client, _):
        response = await client.post(
            "/v1/chat/completions", headers=bearer(token), json=chat_payload()
        )
        assert response.status_code == 503
        assert response.json()["error"]["code"] == "upstream_unavailable"
        metrics = (await client.get("/metrics")).text
        assert sample_value(
            metrics,
            "pai_gateway_upstream_errors_total",
            model="chat",
            upstream="http://primary.test",
            reason="connect_error",
        ) == 1.0


@pytest.mark.asyncio
@respx.mock
async def test_timeout_maps_to_504(tmp_path: Path) -> None:
    token, record = make_key()
    config = make_config(tmp_path, keys=[record])
    respx.get("http://primary.test/health").mock(return_value=httpx.Response(200))
    respx.post("http://primary.test/v1/chat/completions").mock(
        side_effect=httpx.ReadTimeout("upstream read timed out")
    )
    async with gateway_context(config, upstream_transport=None) as (client, _):
        response = await client.post(
            "/v1/chat/completions", headers=bearer(token), json=chat_payload()
        )
        assert response.status_code == 504
        assert response.json()["error"]["code"] == "upstream_timeout"
        metrics = (await client.get("/metrics")).text
        assert sample_value(
            metrics,
            "pai_gateway_upstream_errors_total",
            model="chat",
            upstream="http://primary.test",
            reason="timeout",
        ) == 1.0


@pytest.mark.asyncio
@respx.mock
async def test_connect_failover_to_backup(tmp_path: Path) -> None:
    token, record = make_key()
    config = _backup_config(tmp_path, record, primary_retries=1)
    respx.get("http://primary.test/health").mock(return_value=httpx.Response(200))
    respx.get("http://backup.test/health").mock(return_value=httpx.Response(200))
    respx.post("http://primary.test/v1/chat/completions").mock(
        side_effect=httpx.ConnectError("refused")
    )
    backup_response = {
        "id": "backup-completion",
        "object": "chat.completion",
        "created": 1,
        "model": "backup-model",
        "choices": [{"index": 0, "message": {"role": "assistant", "content": "ok"}}],
        "usage": {"prompt_tokens": 1, "completion_tokens": 1, "total_tokens": 2},
    }
    backup_route = respx.post("http://backup.test/v1/chat/completions").mock(
        return_value=httpx.Response(200, json=backup_response)
    )
    async with gateway_context(config, upstream_transport=None) as (client, _):
        response = await client.post(
            "/v1/chat/completions", headers=bearer(token), json=chat_payload()
        )
        assert response.status_code == 200
        assert response.headers["x-pai-upstream"] == "http://backup.test"
        assert backup_route.call_count == 1


@pytest.mark.asyncio
async def test_no_healthy_upstream_returns_503(tmp_path: Path) -> None:
    token, record = make_key()
    STATE.health_status["primary.test"] = 503
    config = make_config(tmp_path, keys=[record], failure_threshold=1)
    async with gateway_context(config) as (client, _):
        response = await client.post(
            "/v1/chat/completions", headers=bearer(token), json=chat_payload()
        )
        assert response.status_code == 503
        assert response.json()["error"]["code"] == "no_healthy_upstream"
    assert STATE.requests == []


@pytest.mark.asyncio
async def test_unhealthy_primary_is_skipped_without_a_failed_request(tmp_path: Path) -> None:
    token, record = make_key()
    config = _backup_config(tmp_path, record, primary_retries=1)
    config_data = config.model_dump()
    config_data["spec"]["routing"]["failure_threshold"] = 1
    config = GatewayConfig.model_validate(config_data)
    STATE.health_status["primary.test"] = 503
    async with gateway_context(config) as (client, _):
        response = await client.post(
            "/v1/chat/completions", headers=bearer(token), json=chat_payload()
        )
        assert response.status_code == 200, response.text
        assert response.headers["x-pai-upstream"] == "http://backup.test"
    assert len(STATE.requests_for("primary.test")) == 0
    assert len(STATE.requests_for("backup.test")) == 1


@pytest.mark.asyncio
async def test_upstream_4xx_is_passed_through_with_headers(tmp_path: Path) -> None:
    token, record = make_key()
    config = make_config(tmp_path, keys=[record])
    STATE.behavior["primary.test"] = "http_400"
    async with gateway_context(config) as (client, _):
        response = await client.post(
            "/v1/chat/completions", headers=bearer(token), json=chat_payload()
        )
        assert response.status_code == 400
        assert response.json()["error"]["code"] == "mock_400"
        assert response.headers["x-request-id"] == "upstream-error-request"
        assert response.headers["x-pai-upstream"] == "http://primary.test"
    assert len(STATE.requests_for("primary.test")) == 1


@pytest.mark.asyncio
async def test_invalid_json_upstream_response_maps_to_502(tmp_path: Path) -> None:
    token, record = make_key()
    config = make_config(tmp_path, keys=[record])
    STATE.behavior["primary.test"] = "broken_json"
    async with gateway_context(config) as (client, _):
        response = await client.post(
            "/v1/chat/completions", headers=bearer(token), json=chat_payload()
        )
        assert response.status_code == 502
        assert response.json()["error"]["code"] == "upstream_invalid_response"


@pytest.mark.asyncio
async def test_non_sse_upstream_for_stream_maps_to_502(tmp_path: Path) -> None:
    token, record = make_key()
    config = make_config(tmp_path, keys=[record])
    STATE.behavior["primary.test"] = "json_for_stream"
    async with gateway_context(config) as (client, _):
        response = await client.post(
            "/v1/chat/completions", headers=bearer(token), json=chat_payload(stream=True)
        )
        assert response.status_code == 502
        assert response.json()["error"]["code"] == "upstream_invalid_response"


@pytest.mark.asyncio
async def test_midstream_error_emits_one_gateway_error_and_no_retry(tmp_path: Path) -> None:
    token, record = make_key()
    config = _backup_config(tmp_path, record, primary_retries=1)
    STATE.behavior["primary.test"] = "midstream_error"
    async with gateway_context(config) as (client, _):
        response = await client.post(
            "/v1/chat/completions", headers=bearer(token), json=chat_payload(stream=True)
        )
        assert response.status_code == 200
        text = response.text
        assert "upstream_error" in text
        assert "synthetic upstream stream failure" not in text
        assert text.count('"error"') == 1
        assert "data: [DONE]" not in text
        metrics = (await client.get("/metrics")).text
        assert sample_value(
            metrics,
            "pai_gateway_upstream_errors_total",
            model="chat",
            upstream="http://primary.test",
            reason="mid_stream_error",
        ) == 1.0
        assert sample_value(
            metrics,
            "pai_gateway_requests_total",
            model="chat",
            status="stream_error",
            tenant="tenant_test",
        ) == 1.0
    assert len(STATE.requests_for("primary.test")) == 1
    assert len(STATE.requests_for("backup.test")) == 0


@pytest.mark.asyncio
async def test_truncated_upstream_stream_gets_done_and_no_fabricated_tokens(
    tmp_path: Path,
) -> None:
    token, record = make_key()
    config = make_config(tmp_path, keys=[record])
    STATE.behavior["primary.test"] = "midstream_truncated"
    async with gateway_context(config) as (client, _):
        response = await client.post(
            "/v1/chat/completions", headers=bearer(token), json=chat_payload(stream=True)
        )
        assert response.status_code == 200
        assert response.text.count("data: [DONE]") == 1
        metrics = (await client.get("/metrics")).text
        assert sample_value(
            metrics, "pai_gateway_tokens_total", model="chat", direction="input"
        ) is None


@pytest.mark.asyncio
async def test_missing_usage_does_not_create_token_series(tmp_path: Path) -> None:
    token, record = make_key()
    config = make_config(tmp_path, keys=[record])
    STATE.behavior["primary.test"] = "no_usage"
    async with gateway_context(config) as (client, _):
        response = await client.post(
            "/v1/chat/completions", headers=bearer(token), json=chat_payload()
        )
        assert response.status_code == 200
        assert "usage" not in response.json()
        metrics = (await client.get("/metrics")).text
        assert sample_value(
            metrics, "pai_gateway_tokens_total", model="chat", direction="input"
        ) is None
        assert sample_value(
            metrics, "pai_gateway_tokens_total", model="chat", direction="output"
        ) is None