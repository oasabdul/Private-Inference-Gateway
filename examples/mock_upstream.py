"""Deterministic mock OpenAI-compatible upstream for the demo and manual tests.

This is not an inference server. It returns fixed text and explicitly synthetic
token counts for demonstration. The counts are not tokenizer measurements.
"""

from __future__ import annotations

import asyncio
import json
import time
from collections.abc import AsyncIterator
from typing import Any

from fastapi import FastAPI, Request
from fastapi.responses import JSONResponse, StreamingResponse

app = FastAPI(title="Mock OpenAI-compatible upstream", version="0.1.0")


def _text_from_content(content: Any) -> str:
    if isinstance(content, str):
        return content
    if isinstance(content, list):
        parts = []
        for part in content:
            if isinstance(part, dict) and isinstance(part.get("text"), str):
                parts.append(part["text"])
        return " ".join(parts)
    return ""


def _synthetic_usage(prompt_chars: int, answer: str) -> dict[str, int]:
    # Deliberately synthetic. The mock does not tokenize and makes no claim
    # about real model token counts.
    prompt_tokens = max(1, prompt_chars // 4)
    completion_tokens = max(1, len(answer) // 4)
    return {
        "prompt_tokens": prompt_tokens,
        "completion_tokens": completion_tokens,
        "total_tokens": prompt_tokens + completion_tokens,
    }


def _chat_answer(body: dict[str, Any]) -> tuple[str, int]:
    messages = body.get("messages") if isinstance(body.get("messages"), list) else []
    text_parts: list[str] = []
    for message in messages:
        if isinstance(message, dict):
            text_parts.append(_text_from_content(message.get("content")))
    prompt = "\n".join(part for part in text_parts if part)
    focus = prompt[-400:] if prompt else "an empty prompt"
    return f"Mock reply to: {focus}", len(prompt)


def _completion_answer(body: dict[str, Any]) -> tuple[str, int]:
    prompt = body.get("prompt")
    if isinstance(prompt, str):
        text = prompt
    elif isinstance(prompt, list) and all(isinstance(item, str) for item in prompt):
        text = "\n".join(prompt)
    else:
        text = "token-array prompt"
    focus = text[-400:] if text else "an empty prompt"
    return f"Mock completion for: {focus}", len(text)


@app.get("/health")
async def health() -> dict[str, str]:
    return {"status": "ok", "service": "mock-upstream", "version": "0.1.0"}


@app.post("/v1/chat/completions")
async def chat_completions(request: Request):
    body = await request.json()
    answer, prompt_chars = _chat_answer(body)
    model = str(body.get("model", "mock-chat"))
    created = int(time.time())
    usage = _synthetic_usage(prompt_chars, answer)
    include_usage = bool((body.get("stream_options") or {}).get("include_usage"))
    if not body.get("stream"):
        return JSONResponse(
            {
                "id": "chatcmpl-mock-0001",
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
                "usage": usage,
            }
        )

    async def events() -> AsyncIterator[bytes]:
        def event(payload: dict[str, Any]) -> bytes:
            return f"data: {json.dumps(payload, separators=(',', ':'))}\n\n".encode()

        base = {
            "id": "chatcmpl-mock-0001",
            "object": "chat.completion.chunk",
            "created": created,
            "model": model,
        }
        yield event({**base, "choices": [{"index": 0, "delta": {"role": "assistant"}, "finish_reason": None}]})
        for word in answer.split(" "):
            await asyncio.sleep(0.02)
            yield event(
                {
                    **base,
                    "choices": [
                        {"index": 0, "delta": {"content": word + " "}, "finish_reason": None}
                    ],
                }
            )
        yield event({**base, "choices": [{"index": 0, "delta": {}, "finish_reason": "stop"}]})
        if include_usage:
            yield event({**base, "choices": [], "usage": usage})
        yield b"data: [DONE]\n\n"

    return StreamingResponse(events(), media_type="text/event-stream")


def _embedding_inputs(body: dict[str, Any]) -> tuple[list[str], int]:
    value = body.get("input")
    if isinstance(value, str):
        return [value], len(value)
    if isinstance(value, list) and all(isinstance(item, str) for item in value):
        return list(value), sum(len(item) for item in value)
    if isinstance(value, list) and all(isinstance(item, int) for item in value):
        return ["token-array-input"], len(value)
    if isinstance(value, list):
        return ["token-array-input"] * max(1, len(value)), max(1, len(value))
    return [""], 0


@app.post("/v1/embeddings")
async def embeddings(request: Request):
    body = await request.json()
    texts, prompt_chars = _embedding_inputs(body)
    model = str(body.get("model", "mock-embeddings"))
    prompt_tokens = max(1, prompt_chars // 4)
    return JSONResponse(
        {
            "object": "list",
            "data": [
                {"object": "embedding", "index": index, "embedding": [0.1, 0.2, 0.3]}
                for index in range(len(texts))
            ],
            "model": model,
            "usage": {"prompt_tokens": prompt_tokens, "total_tokens": prompt_tokens},
        }
    )


@app.post("/v1/completions")
async def completions(request: Request):
    body = await request.json()
    answer, prompt_chars = _completion_answer(body)
    model = str(body.get("model", "mock-completions"))
    created = int(time.time())
    usage = _synthetic_usage(prompt_chars, answer)
    include_usage = bool((body.get("stream_options") or {}).get("include_usage"))
    if not body.get("stream"):
        return JSONResponse(
            {
                "id": "cmpl-mock-0001",
                "object": "text_completion",
                "created": created,
                "model": model,
                "choices": [
                    {"text": answer, "index": 0, "logprobs": None, "finish_reason": "stop"}
                ],
                "usage": usage,
            }
        )

    async def events() -> AsyncIterator[bytes]:
        def event(payload: dict[str, Any]) -> bytes:
            return f"data: {json.dumps(payload, separators=(',', ':'))}\n\n".encode()

        base = {
            "id": "cmpl-mock-0001",
            "object": "text_completion",
            "created": created,
            "model": model,
        }
        for word in answer.split(" "):
            await asyncio.sleep(0.02)
            yield event(
                {
                    **base,
                    "choices": [
                        {"text": word + " ", "index": 0, "logprobs": None, "finish_reason": None}
                    ],
                }
            )
        yield event(
            {
                **base,
                "choices": [{"text": "", "index": 0, "logprobs": None, "finish_reason": "stop"}],
            }
        )
        if include_usage:
            yield event({**base, "choices": [], "usage": usage})
        yield b"data: [DONE]\n\n"

    return StreamingResponse(events(), media_type="text/event-stream")