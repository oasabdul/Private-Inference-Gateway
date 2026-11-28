"""Auth, rate-limit, body-limit, and error-envelope gateway tests."""

from __future__ import annotations

from collections.abc import AsyncIterator
from datetime import UTC, datetime, timedelta
from pathlib import Path

import httpx
import pytest

from private_inference_gateway.ids import REQUEST_ID_RE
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
async def test_missing_invalid_expired_and_revoked_keys(tmp_path: Path) -> None:
    _token, record = make_key()
    config = make_config(tmp_path, keys=[record])
    async with gateway_context(config) as (client, _):
        missing = await client.post("/v1/chat/completions", json=chat_payload())
        assert missing.status_code == 401
        assert missing.json()["error"]["type"] == "authentication_error"
        assert missing.json()["error"]["code"] == "invalid_api_key"
        assert missing.headers["WWW-Authenticate"] == "Bearer"
        assert REQUEST_ID_RE.fullmatch(missing.json()["error"]["request_id"])

        invalid = await client.post(
            "/v1/chat/completions", headers=bearer("sk-wrong"), json=chat_payload()
        )
        assert invalid.status_code == 401
        assert invalid.json()["error"]["message"] == "Invalid API key"

    expired_token, expired = make_key(expires_at=datetime.now(UTC) - timedelta(seconds=1))
    expired_config = make_config(tmp_path, keys=[expired])
    async with gateway_context(expired_config) as (client, _):
        response = await client.post(
            "/v1/chat/completions", headers=bearer(expired_token), json=chat_payload()
        )
        assert response.status_code == 401
        assert "expired" not in response.text.lower()

    revoked_token, revoked = make_key(revoked=True)
    revoked_config = make_config(tmp_path, keys=[revoked])
    async with gateway_context(revoked_config) as (client, _):
        response = await client.post(
            "/v1/chat/completions", headers=bearer(revoked_token), json=chat_payload()
        )
        assert response.status_code == 401
        assert "revoked" not in response.text.lower()

    assert STATE.requests == []


@pytest.mark.asyncio
async def test_model_permission_and_unknown_model(tmp_path: Path) -> None:
    token, record = make_key(models=["completions"])
    config = make_config(
        tmp_path,
        keys=[record],
        upstreams=[
            {
                "alias": "chat",
                "upstream": "http://primary.test",
                "health_path": "/health",
                "timeout_seconds": 2,
            }
        ],
    )
    async with gateway_context(config) as (client, _):
        forbidden = await client.post(
            "/v1/chat/completions", headers=bearer(token), json=chat_payload()
        )
        assert forbidden.status_code == 403
        assert forbidden.json()["error"]["code"] == "model_not_permitted"

        unknown = await client.post(
            "/v1/chat/completions",
            headers=bearer(token),
            json=chat_payload(model="missing"),
        )
        assert unknown.status_code == 404
        assert unknown.json()["error"]["code"] == "model_not_found"
    assert STATE.requests == []


@pytest.mark.asyncio
async def test_auth_can_be_explicitly_disabled(tmp_path: Path) -> None:
    config = make_config(tmp_path, auth_enabled=False)
    async with gateway_context(config) as (client, _):
        response = await client.post("/v1/chat/completions", json=chat_payload())
        assert response.status_code == 200
        assert response.headers["x-pai-request-id"]
        metrics = (await client.get("/metrics")).text
        assert sample_value(
            metrics, "pai_gateway_requests_total", model="chat", status="200", tenant="tenant_public"
        ) == 1.0


@pytest.mark.asyncio
async def test_security_service_mode_success_and_fail_closed(tmp_path: Path) -> None:
    security_calls = 0

    def success_handler(request: httpx.Request) -> httpx.Response:
        nonlocal security_calls
        security_calls += 1
        return httpx.Response(
            200,
            json={
                "key_id": "key_0123456789abcdef0123456789abcdef",
                "tenant_id": "tenant-secure",
                "models": ["chat"],
                "rate_limit_per_minute": 100,
                "expires_at": "2035-01-01T00:00:00Z",
            },
        )

    config = make_config(
        tmp_path,
        auth_mode="security-service",
        security_service_url="http://security.test",
    )
    async with gateway_context(
        config, security_transport=httpx.MockTransport(success_handler)
    ) as (client, _):
        response = await client.post(
            "/v1/chat/completions",
            headers=bearer("opaque-token"),
            json=chat_payload(),
        )
        assert response.status_code == 200, response.text
        metrics = (await client.get("/metrics")).text
        assert sample_value(
            metrics,
            "pai_gateway_requests_total",
            model="chat",
            status="200",
            tenant="tenant-secure",
        ) == 1.0
    assert security_calls == 1

    STATE.requests.clear()

    def failure_handler(request: httpx.Request) -> httpx.Response:
        raise httpx.ConnectError("security service is down", request=request)

    failure_config = make_config(
        tmp_path,
        auth_mode="security-service",
        security_service_url="http://security.test",
    )
    async with gateway_context(
        failure_config, security_transport=httpx.MockTransport(failure_handler)
    ) as (client, _):
        failed = await client.post(
            "/v1/chat/completions",
            headers=bearer("opaque-token"),
            json=chat_payload(),
        )
        assert failed.status_code == 503
        assert failed.json()["error"]["code"] == "authentication_unavailable"
    assert STATE.requests == []


@pytest.mark.asyncio
async def test_key_rate_limit_headers_and_metrics(tmp_path: Path) -> None:
    token, record = make_key(rate_limit_per_minute=2)
    config = make_config(tmp_path, keys=[record], rate_limit=10_000)
    async with gateway_context(config) as (client, _):
        first = await client.post(
            "/v1/chat/completions", headers=bearer(token), json=chat_payload(content="one")
        )
        assert first.status_code == 200
        assert first.headers["X-RateLimit-Limit"] == "2"
        assert first.headers["X-RateLimit-Remaining"] == "1"
        second = await client.post(
            "/v1/chat/completions", headers=bearer(token), json=chat_payload(content="two")
        )
        assert second.status_code == 200
        assert second.headers["X-RateLimit-Remaining"] == "0"
        third = await client.post(
            "/v1/chat/completions", headers=bearer(token), json=chat_payload(content="three")
        )
        assert third.status_code == 429
        assert third.json()["error"]["code"] == "rate_limit_exceeded"
        assert third.headers["Retry-After"]
        assert third.headers["X-RateLimit-Remaining"] == "0"
        metrics = (await client.get("/metrics")).text
        assert sample_value(
            metrics, "pai_gateway_rate_limited_total", tenant="tenant-test"
        ) == 1.0
    assert len(STATE.requests) == 2


@pytest.mark.asyncio
async def test_tenant_rate_limit_spans_keys(tmp_path: Path) -> None:
    first_token, first = make_key(tenant_id="tenant-shared", rate_limit_per_minute=100)
    second_token, second = make_key(tenant_id="tenant-shared", rate_limit_per_minute=100)
    config = make_config(tmp_path, keys=[first, second], tenant_rate_limit=2)
    async with gateway_context(config) as (client, _):
        one = await client.post(
            "/v1/chat/completions", headers=bearer(first_token), json=chat_payload()
        )
        two = await client.post(
            "/v1/chat/completions", headers=bearer(second_token), json=chat_payload()
        )
        three = await client.post(
            "/v1/chat/completions", headers=bearer(first_token), json=chat_payload()
        )
        assert (one.status_code, two.status_code) == (200, 200)
        assert three.status_code == 429
        assert three.headers["X-RateLimit-Limit"] == "2"


@pytest.mark.asyncio
async def test_body_size_is_limited_before_content_length_and_chunked(
    tmp_path: Path,
) -> None:
    token, record = make_key()
    config = make_config(tmp_path, keys=[record], max_body_bytes=300)
    async with gateway_context(config) as (client, _):
        too_large = await client.post(
            "/v1/chat/completions",
            headers=bearer(token),
            json=chat_payload(content="x" * 1000),
        )
        assert too_large.status_code == 413
        assert too_large.json()["error"]["code"] == "request_too_large"

        async def chunks() -> AsyncIterator[bytes]:
            yield b'{"model":"chat","messages":[{"role":"user","content":"'
            yield b"x" * 1000
            yield b'"}]}'

        chunked = await client.post(
            "/v1/chat/completions",
            headers={**bearer(token), "Content-Type": "application/json"},
            content=chunks(),
        )
        assert chunked.status_code == 413
        assert chunked.json()["error"]["code"] == "request_too_large"
    assert STATE.requests == []


@pytest.mark.asyncio
async def test_input_character_and_max_token_limits(tmp_path: Path) -> None:
    token, record = make_key()
    config = make_config(
        tmp_path,
        keys=[record],
        max_input_chars=5,
        max_output_tokens=4,
    )
    async with gateway_context(config) as (client, _):
        too_long = await client.post(
            "/v1/chat/completions",
            headers=bearer(token),
            json=chat_payload(content="123456"),
        )
        assert too_long.status_code == 413
        assert too_long.json()["error"]["code"] == "input_too_large"

        too_many_tokens = await client.post(
            "/v1/chat/completions",
            headers=bearer(token),
            json=chat_payload(content="hi", max_tokens=5),
        )
        assert too_many_tokens.status_code == 400
        assert too_many_tokens.json()["error"]["code"] == "max_tokens_exceeded"
    assert STATE.requests == []


@pytest.mark.asyncio
async def test_json_validation_errors_and_unsupported_routes(tmp_path: Path) -> None:
    token, record = make_key()
    config = make_config(tmp_path, keys=[record])
    async with gateway_context(config) as (client, _):
        invalid = await client.post(
            "/v1/chat/completions",
            headers={**bearer(token), "Content-Type": "application/json"},
            content=b"{not-json",
        )
        assert invalid.status_code == 400
        assert invalid.json()["error"]["code"] == "invalid_json"

        empty = await client.post(
            "/v1/chat/completions", headers=bearer(token), content=b""
        )
        assert empty.status_code == 400
        assert empty.json()["error"]["code"] == "invalid_json"

        bad_stream = await client.post(
            "/v1/chat/completions",
            headers=bearer(token),
            json=chat_payload(stream=1),
        )
        assert bad_stream.status_code == 400
        assert bad_stream.json()["error"]["code"] == "invalid_request"
        assert bad_stream.json()["error"]["request_id"]

        not_found = await client.get("/v1/does-not-exist")
        assert not_found.status_code == 404
        assert not_found.json()["error"]["code"] == "not_found"

        wrong_method = await client.get("/v1/chat/completions")
        assert wrong_method.status_code == 405
        assert wrong_method.json()["error"]["code"] == "method_not_allowed"


@pytest.mark.asyncio
async def test_request_id_is_validated_and_preserved(tmp_path: Path) -> None:
    token, record = make_key()
    config = make_config(tmp_path, keys=[record])
    async with gateway_context(config) as (client, _):
        supplied = "req_" + "a" * 32
        response = await client.post(
            "/v1/chat/completions",
            headers={**bearer(token), "x-request-id": supplied},
            json=chat_payload(),
        )
        assert response.headers["x-pai-request-id"] == supplied

        invalid = await client.post(
            "/v1/chat/completions",
            headers={**bearer(token), "x-request-id": "not-a-request-id"},
            json=chat_payload(),
        )
        generated = invalid.headers["x-pai-request-id"]
        assert generated != "not-a-request-id"
        assert REQUEST_ID_RE.fullmatch(generated)