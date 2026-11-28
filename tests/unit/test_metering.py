"""Usage event and metering client tests."""

from __future__ import annotations

import json
from datetime import UTC, datetime

import httpx
import pytest
import respx

from private_inference_gateway.metering import MeteringClient, build_usage_event
from private_inference_gateway.metrics import GatewayMetrics
from tests.helpers import sample_value


def _event(*, input_tokens: int | None = 5, output_tokens: int | None = 6):
    return build_usage_event(
        request_id="req_" + "a" * 32,
        tenant_id="tenant_test",
        api_key_id="key_" + "b" * 32,
        model="chat",
        input_tokens=input_tokens,
        output_tokens=output_tokens,
        status="success",
        error_code=None,
        started_at=datetime.now(UTC),
        duration_ms=12,
        runtime="vllm",
        upstream="http://primary.test",
        streaming=False,
    )


def test_usage_event_shape_and_unavailable_counts() -> None:
    event = _event()
    payload = event.model_dump(mode="json")
    assert payload["event_id"].startswith("evt_")
    assert payload["usage_status"] == "available"
    assert payload["input_tokens"] == 5
    assert payload["output_tokens"] == 6
    assert payload["total_tokens"] == 11
    assert payload["status"] == "success"
    assert "prompt" not in json.dumps(payload).lower()

    ingest = event.to_metering_payload()
    assert ingest["metadata"]["upstream"] == "http://primary.test"
    assert ingest["metadata"]["streaming"] is False
    assert "upstream" not in ingest
    assert "streaming" not in ingest

    unavailable = _event(input_tokens=None, output_tokens=None)
    assert unavailable.usage_status == "unavailable"
    assert unavailable.input_tokens is None
    assert unavailable.output_tokens is None
    assert unavailable.total_tokens is None

    partial = _event(input_tokens=5, output_tokens=None)
    assert partial.usage_status == "partial"
    assert partial.total_tokens is None


def _client(*, retry_attempts: int = 0, queue_size: int = 10, emit_unavailable: bool = True):
    metrics = GatewayMetrics()
    client = MeteringClient(
        url="http://metering.test",
        timeout_seconds=1,
        retry_attempts=retry_attempts,
        queue_size=queue_size,
        emit_usage_unavailable=emit_unavailable,
        metrics=metrics,
        api_key="test-ingest-key",
    )
    return client, metrics


@pytest.mark.asyncio
@respx.mock
async def test_metering_retries_5xx_and_records_success() -> None:
    route = respx.post("http://metering.test/v1/events").mock(
        side_effect=[httpx.Response(500), httpx.Response(200)]
    )
    client, metrics = _client(retry_attempts=1)
    await client.start()
    event = _event()
    client.enqueue(event)
    await client.flush(timeout_seconds=3)
    await client.stop(timeout_seconds=3)
    assert route.call_count == 2
    sent_request = route.calls[-1].request
    body = json.loads(sent_request.content)
    assert sent_request.headers["Authorization"] == "Bearer test-ingest-key"
    assert body["event_id"] == event.event_id
    assert body["event_id"] == event.event_id  # retries reuse the idempotency key
    assert body["total_tokens"] == 11
    assert body["metadata"]["upstream"] == "http://primary.test"
    rendered = metrics.render().decode()
    assert sample_value(rendered, "pai_gateway_metering_events_total", status="sent") == 1.0


@pytest.mark.asyncio
@respx.mock
async def test_metering_4xx_is_not_retried() -> None:
    route = respx.post("http://metering.test/v1/events").mock(
        return_value=httpx.Response(400)
    )
    client, metrics = _client(retry_attempts=3)
    await client.start()
    client.enqueue(_event())
    await client.flush(timeout_seconds=3)
    await client.stop(timeout_seconds=3)
    assert route.call_count == 1
    rendered = metrics.render().decode()
    assert sample_value(rendered, "pai_gateway_metering_events_total", status="failed") == 1.0


@pytest.mark.asyncio
@respx.mock
async def test_transport_error_does_not_escape_and_is_counted() -> None:
    route = respx.post("http://metering.test/v1/events").mock(
        side_effect=httpx.ConnectError("down")
    )
    client, metrics = _client(retry_attempts=0)
    await client.start()
    client.enqueue(_event())
    await client.flush(timeout_seconds=3)
    await client.stop(timeout_seconds=3)
    assert route.call_count == 1
    assert sample_value(
        metrics.render().decode(),
        "pai_gateway_metering_events_total",
        status="failed",
    ) == 1.0


@pytest.mark.asyncio
async def test_queue_is_bounded_and_drops_are_counted() -> None:
    client, metrics = _client(queue_size=1)
    first = _event()
    second = _event()
    client.enqueue(first)
    client.enqueue(second)
    await client.stop(timeout_seconds=1)
    assert sample_value(
        metrics.render().decode(),
        "pai_gateway_metering_events_total",
        status="dropped",
    ) == 1.0


@pytest.mark.asyncio
async def test_unavailable_events_can_be_suppressed() -> None:
    client, metrics = _client(emit_unavailable=False)
    client.enqueue(_event(input_tokens=None, output_tokens=None))
    await client.stop(timeout_seconds=1)
    assert client._queue.qsize() == 0
    assert sample_value(
        metrics.render().decode(),
        "pai_gateway_metering_events_total",
        status="dropped",
    ) is None


def test_metering_endpoint_preserves_explicit_events_path() -> None:
    metrics = GatewayMetrics()
    client = MeteringClient(
        url="http://metering.test/custom/v1/events",
        timeout_seconds=1,
        retry_attempts=0,
        queue_size=1,
        emit_usage_unavailable=True,
        metrics=metrics,
    )
    assert client._endpoint == "http://metering.test/custom/v1/events"