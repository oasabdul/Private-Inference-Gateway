"""Validation of OpenAI-compatible request bodies.

Unknown fields are preserved and forwarded to the upstream. The gateway only
validates the fields needed for routing, safety limits, and permission checks.
"""

from __future__ import annotations

import json
from typing import Any, Literal

from pydantic import BaseModel, ConfigDict, Field, StrictBool, StrictInt, ValidationError

from ..config import LimitsSettings
from ..errors import GatewayError


class _ForwardingModel(BaseModel):
    model_config = ConfigDict(extra="allow")


class ChatMessage(_ForwardingModel):
    role: Literal["system", "user", "assistant", "tool", "function", "developer"]
    content: str | list[dict[str, Any]] | None = None
    name: str | None = None
    tool_call_id: str | None = None
    tool_calls: list[dict[str, Any]] | None = None


class ChatCompletionRequest(_ForwardingModel):
    model: str = Field(min_length=1, max_length=512)
    messages: list[ChatMessage] = Field(min_length=1)
    stream: StrictBool = False
    stream_options: dict[str, Any] | None = None
    max_tokens: StrictInt | None = Field(default=None, ge=1)
    max_completion_tokens: StrictInt | None = Field(default=None, ge=1)
    n: StrictInt | None = Field(default=None, ge=1)


class CompletionRequest(_ForwardingModel):
    model: str = Field(min_length=1, max_length=512)
    prompt: str | list[str] | list[int] | list[list[int]]
    stream: StrictBool = False
    stream_options: dict[str, Any] | None = None
    max_tokens: StrictInt | None = Field(default=None, ge=1)
    max_completion_tokens: StrictInt | None = Field(default=None, ge=1)
    suffix: str | None = None
    n: StrictInt | None = Field(default=None, ge=1)


class EmbeddingsRequest(_ForwardingModel):
    model: str = Field(min_length=1, max_length=512)
    input: str | list[str] | list[int] | list[list[int]]
    encoding_format: Literal["float", "base64"] | None = None
    dimensions: StrictInt | None = Field(default=None, ge=1)
    user: str | None = None
    stream: StrictBool = False


def _invalid(message: str, *, param: str | None = None, code: str = "invalid_request") -> GatewayError:
    return GatewayError(
        status_code=400,
        code=code,
        message=message,
        param=param,
        error_type_for_logs=code,
    )


def parse_request_model(model_type: type[BaseModel], body: dict[str, Any]) -> Any:
    try:
        return model_type.model_validate(body)
    except ValidationError as exc:
        errors = exc.errors(include_url=False, include_input=False)
        first = errors[0] if errors else None
        location = ".".join(str(part) for part in first.get("loc", ())) if first else ""
        message = str(first.get("msg", "Invalid request")) if first else "Invalid request"
        if location:
            message = f"{location}: {message}"
        raise _invalid(message, param=location or None) from exc


def count_chat_input_chars(request: ChatCompletionRequest) -> int:
    total = 0
    for message in request.messages:
        content = message.content
        if isinstance(content, str):
            total += len(content)
        elif isinstance(content, list):
            for part in content:
                text = part.get("text")
                if isinstance(text, str):
                    total += len(text)
        if message.tool_calls:
            total += len(json.dumps(message.tool_calls, ensure_ascii=False, separators=(",", ":")))
        if message.name:
            total += len(message.name)
    return total


def count_completion_input_chars(request: CompletionRequest) -> int | None:
    prompt = request.prompt
    if isinstance(prompt, str):
        total = len(prompt)
    elif isinstance(prompt, list) and all(isinstance(item, str) for item in prompt):
        total = sum(len(item) for item in prompt if isinstance(item, str))
    else:
        # Token-ID prompts cannot be measured in characters without a tokenizer.
        # The request body size limit still applies.
        return None
    if request.suffix:
        total += len(request.suffix)
    return total


def count_embeddings_input_chars(request: EmbeddingsRequest) -> int | None:
    value = request.input
    if isinstance(value, str):
        return len(value)
    if isinstance(value, list) and all(isinstance(item, str) for item in value):
        return sum(len(item) for item in value if isinstance(item, str))
    # Token-ID arrays cannot be measured in characters without a tokenizer.
    # The request body size limit still applies.
    return None


def enforce_limits(
    request: ChatCompletionRequest | CompletionRequest | EmbeddingsRequest,
    limits: LimitsSettings,
    *,
    input_chars: int | None,
) -> None:
    if isinstance(request, (ChatCompletionRequest, CompletionRequest)):
        max_tokens_values = [
            value
            for value in (request.max_tokens, request.max_completion_tokens)
            if value is not None
        ]
        if any(value > limits.default_max_output_tokens for value in max_tokens_values):
            raise GatewayError(
                status_code=400,
                code="max_tokens_exceeded",
                message=(
                    "Requested max_tokens exceeds the gateway limit of "
                    f"{limits.default_max_output_tokens}"
                ),
                param="max_tokens",
            )
        if request.n is not None and request.n > limits.max_choices:
            raise GatewayError(
                status_code=400,
                code="invalid_request",
                message=f"n must not exceed {limits.max_choices}",
                param="n",
            )
    if isinstance(request, ChatCompletionRequest) and len(request.messages) > limits.max_messages:
        raise GatewayError(
            status_code=400,
            code="too_many_messages",
            message=f"messages must not contain more than {limits.max_messages} entries",
            param="messages",
        )
    if input_chars is not None and input_chars > limits.default_max_input_chars:
        if isinstance(request, ChatCompletionRequest):
            param = "messages"
        elif isinstance(request, CompletionRequest):
            param = "prompt"
        else:
            param = "input"
        raise GatewayError(
            status_code=413,
            code="input_too_large",
            message=(
                "Input text exceeds the gateway character limit of "
                f"{limits.default_max_input_chars}"
            ),
            param=param,
        )