"""OpenAI-compatible embeddings pass-through tests."""

from __future__ import annotations

import json
from pathlib import Path
from typing import Any

import httpx
import pytest
import respx

from private_inference_gateway.ids import REQUEST_ID_RE
from tests.helpers import (
    bearer,
    embeddings_payload,
    gateway_context,
    make_config,
    make_key,
    sample_value,
)
from tests.mock_upstream import STATE


def _embeddings_config(tmp_path: Path, record: Any, **kwargs: Any):
    upstream = {
        "alias": "embeddings",
        "backend": "openai",
        "upstream": "http://primary.test",
        "health_path": "/health",
        "timeout_seconds": 2,
        "upstream_model": "backend-embeddings",
    }
    return make_config(
        tmp_path,
        keys=[record],
        upstreams=[upstream],
        capabilities={"embeddings": ["embeddings"]},
        **kwargs,
    )


@pytest.mark.asyncio
async def test_embeddings_success_rewrites_model_and_captures_usage(
    tmp_path: Path,
) -> None:
    token, record = make_key(models=["embeddings"], rate_limit_per_minute=120)
    config = _embeddings_config(tmp_path, record)
    async with gateway_context(config) as (client, _):
        response = await client.post(
            "/v1/embeddings",
            headers=bearer(token),
            json=embeddings_payload(
                value=["first", "second"],
                encoding_format="float",
                dimensions=3,
                custom_field={"keep": True},
            ),
        )
        assert response.status_code == 200, response.text
        payload = response.json()
        assert payload["object"] == "list"
        assert payload["model"] == "backend-embeddings"
        assert len(payload["data"]) == 2
        assert payload["data"][1]["index"] == 1
        assert payload["usage"]["prompt_tokens"] >= 1
        assert response.headers["x-pai-upstream"] == "http://primary.test"
        assert response.headers["x-request-id"] == "upstream-primary.test-request"
        assert response.headers["openai-processing-ms"] == "7"
        assert REQUEST_ID_RE.fullmatch(response.headers["x-pai-request-id"])

        upstream_requests = STATE.requests_for("primary.test")
        assert len(upstream_requests) == 1
        sent = upstream_requests[0]
        assert sent["path"] == "/v1/embeddings"
        assert sent["body"]["model"] == "backend-embeddings"
        assert sent["body"]["input"] == ["first", "second"]
        assert sent["body"]["encoding_format"] == "float"
        assert sent["body"]["dimensions"] == 3
        assert sent["body"]["custom_field"] == {"keep": True}
        assert sent["stream"] is False

        models = await client.get("/v1/models", headers=bearer(token))
        assert models.status_code == 200
        assert models.json()["data"][0]["capabilities"] == ["embeddings"]

        metrics = (await client.get("/metrics")).text
        assert sample_value(
            metrics,
            "pai_gateway_requests_total",
            model="embeddings",
            status="200",
            tenant="tenant_test",
        ) == 1.0
        assert sample_value(
            metrics,
            "pai_gateway_tokens_total",
            model="embeddings",
            direction="input",
        ) == float(payload["usage"]["prompt_tokens"])
        assert sample_value(
            metrics,
            "pai_gateway_tokens_total",
            model="embeddings",
            direction="output",
        ) is None


@pytest.mark.asyncio
async def test_embeddings_unknown_model_is_rejected_before_upstream(
    tmp_path: Path,
) -> None:
    token, record = make_key(models=["embeddings"])
    config = _embeddings_config(tmp_path, record)
    async with gateway_context(config) as (client, _):
        response = await client.post(
            "/v1/embeddings",
            headers=bearer(token),
            json=embeddings_payload(model="missing-model"),
        )
        assert response.status_code == 404
        assert response.json()["error"]["code"] == "model_not_found"
    assert STATE.requests == []


@pytest.mark.asyncio
async def test_embeddings_requires_authentication(tmp_path: Path) -> None:
    _, record = make_key(models=["embeddings"])
    config = _embeddings_config(tmp_path, record)
    async with gateway_context(config) as (client, _):
        missing = await client.post(
            "/v1/embeddings", json=embeddings_payload(value="hello")
        )
        assert missing.status_code == 401
        assert missing.json()["error"]["code"] == "invalid_api_key"

        invalid = await client.post(
            "/v1/embeddings",
            headers=bearer("sk-test-not-a-real-key"),
            json=embeddings_payload(value="hello"),
        )
        assert invalid.status_code == 401
        assert invalid.json()["error"]["code"] == "invalid_api_key"
    assert STATE.requests == []


@pytest.mark.asyncio
async def test_embeddings_upstream_5xx_maps_to_502(tmp_path: Path) -> None:
    token, record = make_key(models=["embeddings"])
    config = _embeddings_config(tmp_path, record)
    STATE.behavior["primary.test"] = "http_500"
    async with gateway_context(config) as (client, _):
        response = await client.post(
            "/v1/embeddings",
            headers=bearer(token),
            json=embeddings_payload(value="fail"),
        )
        assert response.status_code == 502
        assert response.json()["error"]["code"] == "upstream_error"
        assert response.headers["x-pai-upstream"] == "http://primary.test"
        metrics = (await client.get("/metrics")).text
        assert sample_value(
            metrics,
            "pai_gateway_upstream_errors_total",
            model="embeddings",
            upstream="http://primary.test",
            reason="http_500",
        ) == 1.0
    assert len(STATE.requests_for("primary.test")) == 1


@pytest.mark.asyncio
@respx.mock
async def test_embeddings_timeout_maps_to_504(tmp_path: Path) -> None:
    token, record = make_key(models=["embeddings"])
    config = _embeddings_config(tmp_path, record)
    respx.get("http://primary.test/health").mock(return_value=httpx.Response(200))
    respx.post("http://primary.test/v1/embeddings").mock(
        side_effect=httpx.ReadTimeout("upstream read timed out")
    )
    async with gateway_context(config, upstream_transport=None) as (client, _):
        response = await client.post(
            "/v1/embeddings",
            headers=bearer(token),
            json=embeddings_payload(value="slow"),
        )
        assert response.status_code == 504
        assert response.json()["error"]["code"] == "upstream_timeout"
        metrics = (await client.get("/metrics")).text
        assert sample_value(
            metrics,
            "pai_gateway_upstream_errors_total",
            model="embeddings",
            upstream="http://primary.test",
            reason="timeout",
        ) == 1.0


@pytest.mark.asyncio
async def test_embeddings_rejects_streaming(tmp_path: Path) -> None:
    token, record = make_key(models=["embeddings"])
    config = _embeddings_config(tmp_path, record)
    async with gateway_context(config) as (client, _):
        response = await client.post(
            "/v1/embeddings",
            headers=bearer(token),
            json=embeddings_payload(value="hello", stream=True),
        )
        assert response.status_code == 400
        error = response.json()["error"]
        assert error["type"] == "invalid_request_error"
        assert error["code"] == "invalid_request"
        assert error["param"] == "stream"
        assert error["message"] == "stream is not supported for embeddings"
    assert STATE.requests == []


@pytest.mark.asyncio
async def test_embeddings_missing_usage_is_not_estimated(tmp_path: Path) -> None:
    token, record = make_key(models=["embeddings"])
    config = _embeddings_config(tmp_path, record)
    STATE.behavior["primary.test"] = "no_usage"
    async with gateway_context(config) as (client, _):
        response = await client.post(
            "/v1/embeddings",
            headers=bearer(token),
            json=embeddings_payload(value="no usage"),
        )
        assert response.status_code == 200
        assert "usage" not in response.json()
        metrics = (await client.get("/metrics")).text
        assert sample_value(
            metrics,
            "pai_gateway_tokens_total",
            model="embeddings",
            direction="input",
        ) is None
        assert sample_value(
            metrics,
            "pai_gateway_tokens_total",
            model="embeddings",
            direction="output",
        ) is None


@pytest.mark.asyncio
async def test_embeddings_metering_reports_partial_usage(tmp_path: Path) -> None:
    token, record = make_key(models=["embeddings"])
    config = _embeddings_config(
        tmp_path,
        record,
        metering_enabled=True,
        metering_url="http://metering.test",
    )
    with respx.mock(assert_all_called=False) as router:
        route = router.post("http://metering.test/v1/events").mock(
            return_value=httpx.Response(204)
        )
        async with gateway_context(config) as (client, app):
            response = await client.post(
                "/v1/embeddings",
                headers=bearer(token),
                json=embeddings_payload(value="metered input"),
            )
            assert response.status_code == 200
            await app.state.runtime.metering_client.flush(timeout_seconds=3)
            assert route.call_count == 1
            event = json.loads(route.calls[0].request.content)
            assert event["model"] == "embeddings"
            assert event["input_tokens"] is not None
            assert event["output_tokens"] is None
            assert event["total_tokens"] is None
            assert event["usage_status"] == "partial"
            assert event["status"] == "success"
            assert event["metadata"]["streaming"] is False
            assert event["metadata"]["upstream"] == "http://primary.test"
            assert "metered input" not in json.dumps(event)
