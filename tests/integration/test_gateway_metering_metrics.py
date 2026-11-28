"""Metering delivery, log redaction, and bounded metric label tests."""

from __future__ import annotations

import json
from pathlib import Path

import httpx
import pytest
import respx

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
async def test_metering_event_for_non_streaming_request(tmp_path: Path) -> None:
    token, record = make_key(models=["chat"])
    config = make_config(
        tmp_path,
        keys=[record],
        metering_enabled=True,
        metering_url="http://metering.test",
    )
    with respx.mock(assert_all_called=False) as router:
        route = router.post("http://metering.test/v1/events").mock(
            return_value=httpx.Response(204)
        )
        async with gateway_context(config) as (client, app):
            response = await client.post(
                "/v1/chat/completions",
                headers=bearer(token),
                json=chat_payload(content="metered prompt"),
            )
            assert response.status_code == 200
            await app.state.runtime.metering_client.flush(timeout_seconds=3)
            assert route.call_count == 1
            event = json.loads(route.calls[0].request.content)
            assert event["event_id"].startswith("evt_")
            assert event["request_id"] == response.headers["x-pai-request-id"]
            assert event["tenant_id"] == "tenant_test"
            assert event["api_key_id"] == record.key_id
            assert event["model"] == "chat"
            assert event["input_tokens"] is not None
            assert event["output_tokens"] is not None
            assert event["total_tokens"] == event["input_tokens"] + event["output_tokens"]
            assert event["usage_status"] == "available"
            assert event["status"] == "success"
            assert event["runtime"] == "openai"
            assert event["metadata"]["upstream"] == "http://primary.test"
            assert event["metadata"]["streaming"] is False
            assert "metered prompt" not in json.dumps(event)
            metrics = (await client.get("/metrics")).text
            assert sample_value(
                metrics, "pai_gateway_metering_events_total", status="sent"
            ) == 1.0


@pytest.mark.asyncio
async def test_metering_event_for_streaming_usage(tmp_path: Path) -> None:
    token, record = make_key(models=["chat"])
    config = make_config(
        tmp_path,
        keys=[record],
        metering_enabled=True,
        metering_url="http://metering.test",
    )
    with respx.mock(assert_all_called=False) as router:
        route = router.post("http://metering.test/v1/events").mock(
            return_value=httpx.Response(204)
        )
        async with gateway_context(config) as (client, app):
            response = await client.post(
                "/v1/chat/completions",
                headers=bearer(token),
                json=chat_payload(content="stream meter", stream=True),
            )
            assert response.status_code == 200
            await app.state.runtime.metering_client.flush(timeout_seconds=3)
            event = json.loads(route.calls[0].request.content)
            assert event["metadata"]["streaming"] is True
            assert event["usage_status"] == "available"
            assert event["input_tokens"] is not None
            assert event["output_tokens"] is not None
            assert event["status"] == "success"


@pytest.mark.asyncio
async def test_metering_failure_never_changes_client_response(tmp_path: Path) -> None:
    token, record = make_key(models=["chat"])
    config = make_config(
        tmp_path,
        keys=[record],
        metering_enabled=True,
        metering_url="http://metering.test",
        metering_retry_attempts=0,
    )
    with respx.mock(assert_all_called=False) as router:
        route = router.post("http://metering.test/v1/events").mock(
            return_value=httpx.Response(500)
        )
        async with gateway_context(config) as (client, app):
            response = await client.post(
                "/v1/chat/completions",
                headers=bearer(token),
                json=chat_payload(content="meter failure"),
            )
            assert response.status_code == 200
            await app.state.runtime.metering_client.flush(timeout_seconds=3)
            assert route.call_count == 1
            metrics = (await client.get("/metrics")).text
            assert sample_value(
                metrics, "pai_gateway_metering_events_total", status="failed"
            ) == 1.0


@pytest.mark.asyncio
async def test_unavailable_usage_is_explicit_in_metering(tmp_path: Path) -> None:
    token, record = make_key(models=["chat"])
    config = make_config(
        tmp_path,
        keys=[record],
        metering_enabled=True,
        metering_url="http://metering.test",
    )
    STATE.behavior["primary.test"] = "no_usage"
    with respx.mock(assert_all_called=False) as router:
        route = router.post("http://metering.test/v1/events").mock(
            return_value=httpx.Response(204)
        )
        async with gateway_context(config) as (client, app):
            response = await client.post(
                "/v1/chat/completions",
                headers=bearer(token),
                json=chat_payload(content="no usage upstream"),
            )
            assert response.status_code == 200
            await app.state.runtime.metering_client.flush(timeout_seconds=3)
            event = json.loads(route.calls[0].request.content)
            assert event["usage_status"] == "unavailable"
            assert event["input_tokens"] is None
            assert event["output_tokens"] is None


@pytest.mark.asyncio
async def test_stream_error_is_metered_as_error(tmp_path: Path) -> None:
    token, record = make_key(models=["chat"])
    config = make_config(
        tmp_path,
        keys=[record],
        metering_enabled=True,
        metering_url="http://metering.test",
    )
    STATE.behavior["primary.test"] = "midstream_error"
    with respx.mock(assert_all_called=False) as router:
        route = router.post("http://metering.test/v1/events").mock(
            return_value=httpx.Response(204)
        )
        async with gateway_context(config) as (client, app):
            response = await client.post(
                "/v1/chat/completions",
                headers=bearer(token),
                json=chat_payload(stream=True),
            )
            assert response.status_code == 200
            await app.state.runtime.metering_client.flush(timeout_seconds=3)
            event = json.loads(route.calls[0].request.content)
            assert event["status"] == "failed"
            assert event["metadata"]["error_code"] == "upstream_stream_error"
            assert event["usage_status"] == "unavailable"


@pytest.mark.asyncio
async def test_logs_never_contain_prompt_token_or_authorization(
    tmp_path: Path, log_capture: list[str]
) -> None:
    token, record = make_key(models=["chat"])
    config = make_config(tmp_path, keys=[record])
    prompt = "very-secret-prompt-marker"
    async with gateway_context(config) as (client, _):
        response = await client.post(
            "/v1/chat/completions",
            headers=bearer(token),
            json=chat_payload(content=prompt),
        )
        assert response.status_code == 200
        request_id = response.headers["x-pai-request-id"]
        joined = "\n".join(log_capture)
        assert prompt not in joined
        assert token not in joined
        assert "Authorization" not in joined
        assert "authorization" not in joined
        events = [json.loads(message) for message in log_capture]
        completed = [event for event in events if event["message"] == "request_completed"]
        assert completed
        assert completed[-1]["request_id"] == request_id
        assert completed[-1]["model"] == "chat"
        assert completed[-1]["tenant_id"] == "tenant_test"


@pytest.mark.asyncio
async def test_metrics_labels_are_bounded_and_do_not_include_secrets(
    tmp_path: Path,
) -> None:
    token, record = make_key(models=["chat"])
    config = make_config(tmp_path, keys=[record])
    async with gateway_context(config) as (client, _):
        prompt = "metrics-secret-prompt"
        response = await client.post(
            "/v1/chat/completions",
            headers=bearer(token),
            json=chat_payload(content=prompt),
        )
        assert response.status_code == 200
        missing = await client.post(
            "/v1/chat/completions",
            headers=bearer(token),
            json=chat_payload(model="evil-model-name"),
        )
        assert missing.status_code == 404
        unauthorized = await client.post(
            "/v1/chat/completions",
            headers=bearer("sk-invalid"),
            json=chat_payload(),
        )
        assert unauthorized.status_code == 401

        response = await client.get("/metrics")
        assert response.status_code == 200
        assert response.headers["content-type"].startswith("text/plain")
        metrics = response.text
        assert prompt not in metrics
        assert token not in metrics
        assert "sk-invalid" not in metrics
        assert "evil-model-name" not in metrics
        assert sample_value(
            metrics, "pai_gateway_requests_total", model="unknown", status="401", tenant="anonymous"
        ) == 1.0
        assert sample_value(
            metrics, "pai_gateway_requests_total", model="unknown", status="404", tenant="tenant_test"
        ) == 1.0


@pytest.mark.asyncio
async def test_metrics_include_rate_limit_and_upstream_errors(tmp_path: Path) -> None:
    token, record = make_key(rate_limit_per_minute=1)
    config = make_config(tmp_path, keys=[record])
    async with gateway_context(config) as (client, _):
        one = await client.post(
            "/v1/chat/completions", headers=bearer(token), json=chat_payload()
        )
        two = await client.post(
            "/v1/chat/completions", headers=bearer(token), json=chat_payload()
        )
        assert one.status_code == 200
        assert two.status_code == 429
        metrics = (await client.get("/metrics")).text
        assert sample_value(
            metrics, "pai_gateway_rate_limited_total", tenant="tenant_test"
        ) == 1.0
        assert sample_value(
            metrics,
            "pai_gateway_requests_total",
            model="unknown",
            status="429",
            tenant="tenant_test",
        ) == 1.0