"""Request schema and input-limit tests."""

from __future__ import annotations

import pytest

from private_inference_gateway.api.schemas import (
    ChatCompletionRequest,
    CompletionRequest,
    EmbeddingsRequest,
    count_chat_input_chars,
    count_completion_input_chars,
    count_embeddings_input_chars,
    enforce_limits,
    parse_request_model,
)
from private_inference_gateway.config import LimitsSettings
from private_inference_gateway.errors import GatewayError


def _chat(**overrides) -> dict:
    payload = {
        "model": "chat",
        "messages": [{"role": "user", "content": "hello"}],
    }
    payload.update(overrides)
    return payload


def test_chat_accepts_unknown_fields_for_pass_through() -> None:
    parsed = parse_request_model(
        ChatCompletionRequest,
        _chat(tools=[{"type": "function", "function": {"name": "lookup"}}], custom=1),
    )
    assert isinstance(parsed, ChatCompletionRequest)
    assert parsed.model_extra is not None
    assert parsed.model_extra["custom"] == 1


def test_chat_rejects_invalid_role_and_message_shape() -> None:
    with pytest.raises(GatewayError) as excinfo:
        parse_request_model(
            ChatCompletionRequest,
            _chat(messages=[{"role": "wizard", "content": "x"}]),
        )
    assert excinfo.value.code == "invalid_request"
    assert "messages.0.role" in (excinfo.value.param or "")
    with pytest.raises(GatewayError):
        parse_request_model(ChatCompletionRequest, {"model": "chat", "messages": []})
    with pytest.raises(GatewayError):
        parse_request_model(ChatCompletionRequest, {"messages": []})


def test_stream_must_be_a_boolean() -> None:
    with pytest.raises(GatewayError):
        parse_request_model(ChatCompletionRequest, _chat(stream=1))
    assert parse_request_model(ChatCompletionRequest, _chat(stream=True)).stream is True


def test_max_tokens_and_choice_bounds() -> None:
    limits = LimitsSettings(default_max_output_tokens=10, max_choices=2)
    parsed = parse_request_model(ChatCompletionRequest, _chat(max_tokens=10, n=2))
    enforce_limits(parsed, limits, input_chars=5)
    with pytest.raises(GatewayError) as excinfo:
        enforce_limits(
            parse_request_model(ChatCompletionRequest, _chat(max_tokens=11)),
            limits,
            input_chars=5,
        )
    assert excinfo.value.code == "max_tokens_exceeded"
    with pytest.raises(GatewayError):
        enforce_limits(
            parse_request_model(ChatCompletionRequest, _chat(n=3)),
            limits,
            input_chars=5,
        )
    with pytest.raises(GatewayError):
        parse_request_model(ChatCompletionRequest, _chat(max_tokens=0))


def test_input_character_limits_and_tool_calls() -> None:
    limits = LimitsSettings(default_max_input_chars=5)
    parsed = parse_request_model(
        ChatCompletionRequest,
        _chat(messages=[{"role": "user", "content": "123456"}]),
    )
    assert count_chat_input_chars(parsed) == 6
    with pytest.raises(GatewayError) as excinfo:
        enforce_limits(parsed, limits, input_chars=6)
    assert excinfo.value.status_code == 413
    assert excinfo.value.code == "input_too_large"

    with_tools = parse_request_model(
        ChatCompletionRequest,
        _chat(
            messages=[
                {
                    "role": "assistant",
                    "content": None,
                    "tool_calls": [
                        {
                            "id": "call_1",
                            "type": "function",
                            "function": {"name": "lookup", "arguments": "{}"},
                        }
                    ],
                }
            ]
        ),
    )
    assert count_chat_input_chars(with_tools) > 0


def test_too_many_messages() -> None:
    limits = LimitsSettings(max_messages=2)
    parsed = parse_request_model(
        ChatCompletionRequest,
        _chat(
            messages=[
                {"role": "user", "content": "a"},
                {"role": "assistant", "content": "b"},
                {"role": "user", "content": "c"},
            ]
        ),
    )
    with pytest.raises(GatewayError) as excinfo:
        enforce_limits(parsed, limits, input_chars=3)
    assert excinfo.value.code == "too_many_messages"


def test_completion_prompt_types_and_character_count() -> None:
    limits = LimitsSettings(default_max_input_chars=10)
    text = parse_request_model(
        CompletionRequest, {"model": "completions", "prompt": "hello", "suffix": "!"}
    )
    assert count_completion_input_chars(text) == 6
    with pytest.raises(GatewayError):
        enforce_limits(text, limits, input_chars=11)

    token_prompt = parse_request_model(
        CompletionRequest, {"model": "completions", "prompt": [[1, 2, 3]]}
    )
    assert count_completion_input_chars(token_prompt) is None
    enforce_limits(token_prompt, limits, input_chars=None)

    missing = {"model": "completions"}
    with pytest.raises(GatewayError):
        parse_request_model(CompletionRequest, missing)


def test_validation_errors_do_not_include_prompt_text() -> None:
    secret_prompt = "secret-prompt-must-not-appear"
    with pytest.raises(GatewayError) as excinfo:
        parse_request_model(
            ChatCompletionRequest,
            _chat(messages=[{"role": "bad", "content": secret_prompt}]),
        )
    assert secret_prompt not in excinfo.value.message


def test_embeddings_input_types_and_character_count() -> None:
    limits = LimitsSettings(default_max_input_chars=10)
    text = parse_request_model(
        EmbeddingsRequest, {"model": "embeddings", "input": "hello"}
    )
    assert count_embeddings_input_chars(text) == 5
    enforce_limits(text, limits, input_chars=5)

    multiple = parse_request_model(
        EmbeddingsRequest, {"model": "embeddings", "input": ["ab", "cde"]}
    )
    assert count_embeddings_input_chars(multiple) == 5

    token_input = parse_request_model(
        EmbeddingsRequest, {"model": "embeddings", "input": [[1, 2, 3]]}
    )
    assert count_embeddings_input_chars(token_input) is None
    enforce_limits(token_input, limits, input_chars=None)

    with pytest.raises(GatewayError) as excinfo:
        enforce_limits(text, limits, input_chars=11)
    assert excinfo.value.code == "input_too_large"
    assert excinfo.value.param == "input"

    with pytest.raises(GatewayError):
        parse_request_model(
            EmbeddingsRequest, {"model": "embeddings", "input": "hello", "stream": 1}
        )
    with pytest.raises(GatewayError):
        parse_request_model(EmbeddingsRequest, {"model": "embeddings"})