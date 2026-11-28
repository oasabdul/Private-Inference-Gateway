"""SSE parsing and streaming cancellation tests."""

from __future__ import annotations

import asyncio
import json
from pathlib import Path

import pytest

from private_inference_gateway.api.proxy import RequestTracker, StreamGuard, _stream_generator
from private_inference_gateway.api.streaming import (
    SSEDecoder,
    SSEProtocolError,
    format_sse_error,
)
from private_inference_gateway.config import GatewayConfig
from private_inference_gateway.metrics import GatewayMetrics
from private_inference_gateway.routing.registry import UpstreamRegistry
from tests.helpers import make_config, sample_value


def _json_data(event) -> dict:
    assert event.data is not None
    return json.loads(event.data)


def test_decoder_handles_partial_and_multiple_events() -> None:
    decoder = SSEDecoder()
    assert decoder.feed(b'data: {"a":') == []
    events = decoder.feed(b'1}\n\ndata: {"b":2}\n\n')
    assert len(events) == 2
    assert _json_data(events[0]) == {"a": 1}
    assert _json_data(events[1]) == {"b": 2}
    assert events[0].raw == b'data: {"a":1}\n\n'


def test_decoder_preserves_crlf_and_done() -> None:
    decoder = SSEDecoder()
    events = decoder.feed(b'event: message\r\ndata: {"x": 1}\r\n\r\ndata: [DONE]\r\n\r\n')
    assert len(events) == 2
    assert events[0].event == "message"
    assert events[0].raw.endswith(b"\r\n\r\n")
    assert events[1].is_done
    assert decoder.feed(b"") == []


def test_decoder_handles_split_utf8_and_comments() -> None:
    decoder = SSEDecoder()
    comment = b": keepalive\n\n"
    assert len(decoder.feed(comment)) == 1
    assert decoder.feed(b"") == []
    text = 'data: {"text": "héllo"}\n\n'.encode()
    split = text.index(b"\xc3") + 1
    assert decoder.feed(text[:split]) == []
    events = decoder.feed(text[split:])
    assert len(events) == 1
    assert _json_data(events[0])["text"] == "héllo"


def test_decoder_detects_stream_error_and_usage() -> None:
    decoder = SSEDecoder()
    events = decoder.feed(
        b'data: {"choices":[],"usage":{"prompt_tokens":3,"completion_tokens":4}}\n\n'
        b'data: {"error":{"message":"upstream exploded"}}\n\n'
    )
    assert events[0].usage is not None
    assert events[0].usage.input_tokens == 3
    assert events[0].usage.output_tokens == 4
    assert events[1].is_error
    assert events[1].payload is not None
    assert events[1].payload["error"]["message"] == "upstream exploded"


def test_decoder_close_without_delimiter() -> None:
    decoder = SSEDecoder()
    assert decoder.feed(b"data: [DONE]") == []
    events = decoder.close()
    assert len(events) == 1
    assert events[0].is_done


def test_decoder_bounds_event_size() -> None:
    decoder = SSEDecoder(max_event_bytes=32)
    with pytest.raises(SSEProtocolError):
        decoder.feed(b"data: " + b"x" * 64)


def test_format_sse_error_is_openai_shaped() -> None:
    raw = format_sse_error(request_id="req_" + "a" * 32)
    assert raw.startswith(b"data: ")
    assert raw.endswith(b"\n\n")
    payload = json.loads(raw[6:].decode())
    assert payload["error"]["request_id"] == "req_" + "a" * 32
    assert payload["error"]["code"] == "upstream_error"


class _FakeStreamingResponse:
    def __init__(self) -> None:
        self.closed = False
        self.headers = {"content-type": "text/event-stream"}

    async def aiter_bytes(self):
        yield b'data: {"choices":[{"delta":{"content":"hi"}}]}\n\n'
        await asyncio.Event().wait()

    async def aclose(self) -> None:
        self.closed = True


@pytest.mark.asyncio
async def test_stream_cancellation_closes_upstream_and_records_cancelled(
    tmp_path: Path,
) -> None:
    config: GatewayConfig = make_config(tmp_path, auth_enabled=False)
    metrics = GatewayMetrics()
    registry = UpstreamRegistry(config.spec.models)
    upstream_runtime = registry.snapshot("chat")[0]
    tracker = RequestTracker(
        metering=None,
        metrics=metrics,
        request_id="req_" + "b" * 32,
        tenant_id="tenant_test",
        key_id="key_" + "c" * 32,
        streaming=True,
    )
    tracker.set_model("chat")
    state: dict = {}
    metrics.active_requests.labels("chat").inc()
    guard = StreamGuard(tracker=tracker, metrics=metrics, model="chat", state=state)
    fake = _FakeStreamingResponse()
    generator = _stream_generator(
        upstream_response=fake,
        runtime=upstream_runtime,
        request_id="req_" + "b" * 32,
        registry=registry,
        metrics=metrics,
        config=config,
        guard=guard,
        alias="chat",
    )
    first = await generator.__anext__()
    assert first.startswith(b"data: ")
    await generator.aclose()
    assert fake.closed is True
    assert guard.finished is True
    assert tracker._finalized is True
    assert state["stream_outcome"] == "cancelled"
    rendered = metrics.render().decode()
    assert sample_value(rendered, "pai_gateway_streaming_requests", model="chat") == 0.0
    assert sample_value(rendered, "pai_gateway_active_requests", model="chat") == 0.0


@pytest.mark.asyncio
async def test_stream_guard_background_finishes_unconsumed_stream(
    tmp_path: Path,
) -> None:
    metrics = GatewayMetrics()
    tracker = RequestTracker(
        metering=None,
        metrics=metrics,
        request_id="req_" + "d" * 32,
        tenant_id="tenant_test",
        key_id="key_" + "e" * 32,
        streaming=True,
    )
    metrics.active_requests.labels("chat").inc()
    state: dict = {}
    guard = StreamGuard(tracker=tracker, metrics=metrics, model="chat", state=state)
    await guard.background_finish()
    assert guard.finished
    assert state["stream_outcome"] == "cancelled"
    assert tracker._finalized