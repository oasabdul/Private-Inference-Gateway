"""Incremental Server-Sent Events decoding for streaming proxy responses."""

from __future__ import annotations

import json
from dataclasses import dataclass
from typing import Any

from ..usage import Usage, extract_usage

MAX_EVENT_BYTES = 1_048_576


class SSEProtocolError(ValueError):
    """Raised when an upstream event exceeds the bounded parser buffer."""


@dataclass(frozen=True)
class ParsedSSEEvent:
    raw: bytes
    data: str | None
    event: str | None
    is_done: bool
    is_error: bool
    usage: Usage | None
    payload: dict[str, Any] | None


class SSEDecoder:
    """Split raw bytes into complete SSE events without re-encoding them.

    Complete events are returned as their original bytes so comments, line
    endings, and fields are preserved exactly for the client.
    """

    def __init__(self, max_event_bytes: int = MAX_EVENT_BYTES) -> None:
        self._buffer = bytearray()
        self._max_event_bytes = max_event_bytes

    def feed(self, chunk: bytes) -> list[ParsedSSEEvent]:
        self._buffer.extend(chunk)
        events: list[ParsedSSEEvent] = []
        while True:
            match = self._find_delimiter()
            if match is None:
                if len(self._buffer) > self._max_event_bytes:
                    raise SSEProtocolError("SSE event exceeds maximum buffered size")
                break
            index, length = match
            raw = bytes(self._buffer[: index + length])
            del self._buffer[: index + length]
            events.append(self._parse(raw))
        return events

    def close(self) -> list[ParsedSSEEvent]:
        if not self._buffer:
            return []
        raw = bytes(self._buffer)
        self._buffer.clear()
        if len(raw) > self._max_event_bytes:
            raise SSEProtocolError("SSE event exceeds maximum buffered size")
        return [self._parse(raw)]

    def _find_delimiter(self) -> tuple[int, int] | None:
        candidates: list[tuple[int, int]] = []
        for delimiter in (b"\r\n\r\n", b"\n\n", b"\r\r"):
            index = self._buffer.find(delimiter)
            if index >= 0:
                candidates.append((index, len(delimiter)))
        if not candidates:
            return None
        return min(candidates, key=lambda item: (item[0], -item[1]))

    @staticmethod
    def _parse(raw: bytes) -> ParsedSSEEvent:
        text = raw.decode("utf-8", errors="replace")
        data_lines: list[str] = []
        event_name: str | None = None
        for line in text.splitlines():
            if line.startswith("data:"):
                value = line[5:]
                if value.startswith(" "):
                    value = value[1:]
                data_lines.append(value)
            elif line.startswith("event:"):
                value = line[6:].strip()
                event_name = value or None
        data = "\n".join(data_lines) if data_lines else None
        if data is not None and data.strip() == "[DONE]":
            return ParsedSSEEvent(
                raw=raw,
                data=data,
                event=event_name,
                is_done=True,
                is_error=False,
                usage=None,
                payload=None,
            )
        payload: dict[str, Any] | None = None
        if data is not None and data.strip():
            try:
                parsed = json.loads(data)
            except json.JSONDecodeError:
                parsed = None
            if isinstance(parsed, dict):
                payload = parsed
        usage = extract_usage(payload) if payload is not None else None
        is_error = event_name == "error" or (
            payload is not None and isinstance(payload.get("error"), dict)
        )
        return ParsedSSEEvent(
            raw=raw,
            data=data,
            event=event_name,
            is_done=False,
            is_error=is_error,
            usage=usage,
            payload=payload,
        )


def format_sse_error(
    *,
    request_id: str,
    code: str = "upstream_error",
    message: str = "Upstream streaming error",
    error_type: str = "upstream_error",
) -> bytes:
    envelope = {
        "error": {
            "type": error_type,
            "code": code,
            "message": message,
            "request_id": request_id,
        }
    }
    return f"data: {json.dumps(envelope, separators=(',', ':'))}\n\n".encode()