"""In-process mock OpenAI-compatible upstream used by the test suite."""

from __future__ import annotations

import asyncio
import json
import time
from collections.abc import AsyncIterator
from dataclasses import dataclass, field
from typing import Any

from fastapi import FastAPI, Request
from fastapi.responses import JSONResponse, Response, StreamingResponse

app = FastAPI(title="mock-upstream")


@dataclass
class MockState:
    behavior: dict[str, str] = field(default_factory=dict)
    health_status: dict[str, int] = field(default_factory=dict)
    requests: list[dict[str, Any]] = field(default_factory=list)

    def reset(self) -> None:
        self.behavior.clear()
        self.health_status.clear()
        self.requests.clear()

    def mode(self, host: str) -> str:
        return self.behavior.get(host, "ok")

    def health_for(self, host: str) -> int:
        return self.health_status.get(host, 200)

    def requests_for(self, host: str) -> list[dict[str, Any]]:
        return [item for item in self.requests if item["host"] == host]


STATE = MockState()


def _host(request: Request) -> str:
    return request.headers.get("host", "").split(":")[0]


def _error(status_code: int) -> JSONResponse:
    return JSONResponse(
        {
            "error": {
                "type": "invalid_request_error",
                "code": f"mock_{status_code}",
                "message": "synthetic upstream error",
            }
        },
        status_code=status_code,
        headers={"x-request-id": "upstream-error-request"},
    )


def _usage(prompt_chars: int, answer: str) -> dict[str, int]:
    return {
        "prompt_tokens": max(1, prompt_chars // 4),
        "completion_tokens": max(1, len(answer) // 4),
        "total_tokens": max(1, prompt_chars // 4) + max(1, len(answer) // 4),
    }


def _event(payload: dict[str, Any]) -> bytes:
    return f"data: {json.dumps(payload, separators=(',', ':'))}\n\n".encode()


@app.get("/health")
async def health(request: Request):
    host = _host(request)
    status = STATE.health_for(host)
    status_text = "ok" if status == 200 else "error"
    return JSONResponse({"status": status_text, "host": host}, status_code=status)


@app.post("/v1/chat/completions")
async def chat_completions(request: Request):
    host = _host(request)
    body = await request.json()
    STATE.requests.append(
        {"host": host, "path": "/v1/chat/completions", "body": body, "stream": body.get("stream", False)}
    )
    mode = STATE.mode(host)
    if mode in {"http_400", "http_500", "http_502", "http_503"}:
        return _error(int(mode.removeprefix("http_")))

    messages = body.get("messages") or []
    prompt = "\n".join(
        str(message.get("content", ""))
        for message in messages
        if isinstance(message, dict)
    )
    answer = f"mock answer: {prompt[-60:]}"
    created = int(time.time())
    model = str(body.get("model", "mock-model"))
    include_usage = bool((body.get("stream_options") or {}).get("include_usage"))
    usage = None if mode == "no_usage" else _usage(len(prompt), answer)
    response_headers = {
        "x-request-id": f"upstream-{host}-request",
        "openai-processing-ms": "12",
    }

    if mode == "broken_json":
        return Response(
            content=b"{not-json",
            status_code=200,
            media_type="application/json",
            headers=response_headers,
        )
    if body.get("stream"):
        if mode == "json_for_stream":
            return JSONResponse(
                {"object": "chat.completion", "choices": []},
                status_code=200,
                headers=response_headers,
            )

        async def events() -> AsyncIterator[bytes]:
            base = {
                "id": "chatcmpl-mock",
                "object": "chat.completion.chunk",
                "created": created,
                "model": model,
            }
            yield _event(
                {
                    **base,
                    "choices": [{"index": 0, "delta": {"role": "assistant"}, "finish_reason": None}],
                }
            )
            if mode == "midstream_error":
                yield _event(
                    {
                        "error": {
                            "message": "synthetic upstream stream failure",
                            "type": "server_error",
                        }
                    }
                )
                return
            if mode == "slow_stream":
                for index in range(30):
                    await asyncio.sleep(0.2)
                    yield _event(
                        {
                            **base,
                            "choices": [
                                {
                                    "index": 0,
                                    "delta": {"content": f"chunk-{index} "},
                                    "finish_reason": None,
                                }
                            ],
                        }
                    )
            else:
                await asyncio.sleep(0)
                yield _event(
                    {
                        **base,
                        "choices": [
                            {"index": 0, "delta": {"content": answer}, "finish_reason": None}
                        ],
                    }
                )
            if mode == "midstream_truncated":
                return
            yield _event(
                {**base, "choices": [{"index": 0, "delta": {}, "finish_reason": "stop"}]}
            )
            if include_usage and usage is not None:
                yield _event({**base, "choices": [], "usage": usage})
            yield b"data: [DONE]\n\n"

        return StreamingResponse(
            events(), media_type="text/event-stream", headers=response_headers
        )

    payload: dict[str, Any] = {
        "id": "chatcmpl-mock",
        "object": "chat.completion",
        "created": created,
        "model": model,
        "choices": [
            {
                "index": 0,
                "message": {"role": "assistant", "content": answer},
                "finish_reason": "stop",
            }
        ],
    }
    if usage is not None:
        payload["usage"] = usage
    return JSONResponse(payload, headers=response_headers)


@app.post("/v1/embeddings")
async def embeddings(request: Request):
    host = _host(request)
    body = await request.json()
    STATE.requests.append(
        {"host": host, "path": "/v1/embeddings", "body": body, "stream": body.get("stream", False)}
    )
    mode = STATE.mode(host)
    if mode in {"http_400", "http_500", "http_502", "http_503"}:
        return _error(int(mode.removeprefix("http_")))

    raw_input = body.get("input")
    if isinstance(raw_input, str):
        texts = [raw_input]
        prompt_chars = len(raw_input)
    elif isinstance(raw_input, list) and all(isinstance(item, str) for item in raw_input):
        texts = list(raw_input)
        prompt_chars = sum(len(item) for item in raw_input)
    elif isinstance(raw_input, list) and all(isinstance(item, int) for item in raw_input):
        texts = ["token-array-input"]
        prompt_chars = len(raw_input)
    elif isinstance(raw_input, list):
        texts = ["token-array-input"] * max(1, len(raw_input))
        prompt_chars = max(1, len(raw_input))
    else:
        texts = [""]
        prompt_chars = 0

    model = str(body.get("model", "mock-embeddings"))
    prompt_tokens = max(1, prompt_chars // 4)
    data = [
        {"object": "embedding", "index": index, "embedding": [0.1, 0.2, 0.3]}
        for index in range(len(texts))
    ]
    payload: dict[str, Any] = {
        "object": "list",
        "data": data,
        "model": model,
        "usage": {"prompt_tokens": prompt_tokens, "total_tokens": prompt_tokens},
    }
    if mode == "no_usage":
        payload.pop("usage")
    headers = {
        "x-request-id": f"upstream-{host}-request",
        "openai-processing-ms": "7",
    }
    if mode == "broken_json":
        return Response(
            content=b"{not-json",
            status_code=200,
            media_type="application/json",
            headers=headers,
        )
    return JSONResponse(payload, headers=headers)


@app.post("/v1/completions")
async def completions(request: Request):
    host = _host(request)
    body = await request.json()
    STATE.requests.append(
        {"host": host, "path": "/v1/completions", "body": body, "stream": body.get("stream", False)}
    )
    mode = STATE.mode(host)
    if mode in {"http_400", "http_500", "http_502", "http_503"}:
        return _error(int(mode.removeprefix("http_")))
    prompt = body.get("prompt")
    text_prompt = prompt if isinstance(prompt, str) else json.dumps(prompt)
    answer = f"mock completion: {text_prompt[-60:]}"
    created = int(time.time())
    model = str(body.get("model", "mock-model"))
    include_usage = bool((body.get("stream_options") or {}).get("include_usage"))
    usage = None if mode == "no_usage" else _usage(len(text_prompt), answer)
    headers = {"x-request-id": f"upstream-{host}-request"}
    if body.get("stream"):

        async def events() -> AsyncIterator[bytes]:
            base = {
                "id": "cmpl-mock",
                "object": "text_completion",
                "created": created,
                "model": model,
            }
            yield _event(
                {
                    **base,
                    "choices": [
                        {"text": answer, "index": 0, "logprobs": None, "finish_reason": None}
                    ],
                }
            )
            if mode == "midstream_error":
                yield _event({"error": {"message": "synthetic stream error"}})
                return
            if mode == "midstream_truncated":
                return
            yield _event(
                {
                    **base,
                    "choices": [
                        {"text": "", "index": 0, "logprobs": None, "finish_reason": "stop"}
                    ],
                }
            )
            if include_usage and usage is not None:
                yield _event({**base, "choices": [], "usage": usage})
            yield b"data: [DONE]\n\n"

        return StreamingResponse(
            events(), media_type="text/event-stream", headers=headers
        )

    payload: dict[str, Any] = {
        "id": "cmpl-mock",
        "object": "text_completion",
        "created": created,
        "model": model,
        "choices": [
            {"text": answer, "index": 0, "logprobs": None, "finish_reason": "stop"}
        ],
    }
    if usage is not None:
        payload["usage"] = usage
    return JSONResponse(payload, headers=headers)