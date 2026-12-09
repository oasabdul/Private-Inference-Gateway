"""API key hashing, authentication, and security-service tests."""

from __future__ import annotations

from datetime import UTC, datetime, timedelta

import httpx
import pytest
import respx

import private_inference_gateway.security.auth as auth_module
from private_inference_gateway.security.auth import (
    AdminAuthenticator,
    AuthFailure,
    LocalAuthenticator,
    SecurityServiceAuthenticator,
    require_bearer_token,
)
from private_inference_gateway.security.keys import (
    KeyStore,
    KeyVerificationError,
    hash_api_key,
    verify_admin_key,
)
from tests.helpers import hash_token, make_key


def test_hash_key_verify_and_wrong_key() -> None:
    token, record = make_key(models=["chat"], rate_limit_per_minute=7)
    assert record.key_hash.startswith("$argon2id$")
    store = KeyStore([record])
    authenticated = store.verify(token)
    assert authenticated.key_id == record.key_id
    assert authenticated.allows_model("chat")
    assert not authenticated.allows_model("other")
    assert authenticated.rate_limit_per_minute == 7
    with pytest.raises(KeyVerificationError, match="invalid"):
        store.verify("wrong-key")


def test_expired_and_revoked_keys_are_rejected_with_reason() -> None:
    expired_token, expired = make_key(
        expires_at=datetime.now(UTC) - timedelta(seconds=1)
    )
    revoked_token, revoked = make_key(revoked=True)
    store = KeyStore([expired, revoked])
    with pytest.raises(KeyVerificationError) as expired_error:
        store.verify(expired_token)
    assert expired_error.value.reason == "expired"
    assert expired_error.value.key_id == expired.key_id
    with pytest.raises(KeyVerificationError) as revoked_error:
        store.verify(revoked_token)
    assert revoked_error.value.reason == "revoked"
    assert revoked_error.value.key_id == revoked.key_id


def test_multiple_keys_and_unrestricted_permissions() -> None:
    first_token, first = make_key()
    second_token, second = make_key()
    store = KeyStore([first, second])
    assert store.verify(second_token).key_id == second.key_id
    assert store.verify(first_token).models is None
    assert store.count == 2


@pytest.mark.asyncio
async def test_local_authenticator_header_failures(log_capture: list[str]) -> None:
    _, record = make_key()
    authenticator = LocalAuthenticator(KeyStore([record]))
    for header in (None, "Basic abc", "Bearer ", "Bearer two words"):
        with pytest.raises(AuthFailure) as excinfo:
            await authenticator.authenticate(header, "req_test")
        assert excinfo.value.status_code == 401
        assert excinfo.value.code == "invalid_api_key"
    assert not any("two words" in message for message in log_capture)


@pytest.mark.asyncio
async def test_local_authenticator_logs_key_id_but_not_token(
    log_capture: list[str]
) -> None:
    token, record = make_key(revoked=True)
    authenticator = LocalAuthenticator(KeyStore([record]))
    with pytest.raises(AuthFailure):
        await authenticator.authenticate(f"Bearer {token}", "req_test")
    joined = "\n".join(log_capture)
    assert record.key_id in joined
    assert token not in joined
    assert "revoked" in joined


def test_bearer_header_parsing() -> None:
    assert require_bearer_token("Bearer abc") == "abc"
    assert require_bearer_token("bearer abc") == "abc"
    with pytest.raises(AuthFailure):
        require_bearer_token("Bearer " + "x" * 5000)


def test_admin_hash_verification() -> None:
    token = "admin-token"
    admin_hash = hash_token(token)
    assert verify_admin_key(token, admin_hash)
    assert not verify_admin_key("wrong", admin_hash)
    assert not verify_admin_key(token, "not-a-hash")


@pytest.mark.asyncio
async def test_admin_authenticator() -> None:
    token = "admin-token"
    authenticator = AdminAuthenticator(hash_token(token))
    await authenticator.verify(f"Bearer {token}", "req_test")
    with pytest.raises(AuthFailure) as excinfo:
        await authenticator.verify("Bearer wrong", "req_test")
    assert excinfo.value.status_code == 401
    assert excinfo.value.code == "invalid_admin_key"


def _security_body(**overrides):
    payload = {
        "key_id": "key_0123456789abcdef0123456789abcdef",
        "tenant_id": "tenant_secure",
        "revoked": False,
        "models": ["chat"],
        "rate_limit_per_minute": 33,
        "expires_at": "2035-01-01T00:00:00Z",
    }
    payload.update(overrides)
    return payload


@pytest.mark.asyncio
async def test_security_service_success_and_cache() -> None:
    calls = 0

    def handler(request: httpx.Request) -> httpx.Response:
        nonlocal calls
        calls += 1
        assert request.url == "http://security.test/v1/authenticate"
        assert request.headers["authorization"] == "Bearer secure-token"
        return httpx.Response(200, json=_security_body())

    authenticator = SecurityServiceAuthenticator(
        "http://security.test",
        timeout_seconds=1,
        cache_ttl_seconds=60,
        transport=httpx.MockTransport(handler),
    )
    first = await authenticator.authenticate("Bearer secure-token", "req_one")
    second = await authenticator.authenticate("Bearer secure-token", "req_two")
    assert first == second
    assert first.tenant_id == "tenant_secure"
    assert first.rate_limit_per_minute == 33
    assert calls == 1
    await authenticator.aclose()


@pytest.mark.asyncio
async def test_security_service_rejection_maps_to_401() -> None:
    authenticator = SecurityServiceAuthenticator(
        "http://security.test",
        timeout_seconds=1,
        cache_ttl_seconds=0,
        transport=httpx.MockTransport(lambda request: httpx.Response(401, json={"detail": "no"})),
    )
    with pytest.raises(AuthFailure) as excinfo:
        await authenticator.authenticate("Bearer bad", "req_test")
    assert excinfo.value.status_code == 401
    assert excinfo.value.code == "invalid_api_key"
    await authenticator.aclose()


@pytest.mark.asyncio
@pytest.mark.parametrize("status", [500, 503, 429])
async def test_security_service_fail_closed_on_status(status: int) -> None:
    authenticator = SecurityServiceAuthenticator(
        "http://security.test",
        timeout_seconds=1,
        cache_ttl_seconds=0,
        transport=httpx.MockTransport(lambda request: httpx.Response(status)),
    )
    with pytest.raises(AuthFailure) as excinfo:
        await authenticator.authenticate("Bearer token", "req_test")
    assert excinfo.value.status_code == 503
    assert excinfo.value.code == "authentication_unavailable"
    await authenticator.aclose()


@pytest.mark.asyncio
async def test_security_service_fail_closed_on_transport_error() -> None:
    def handler(request: httpx.Request) -> httpx.Response:
        raise httpx.ConnectError("security service down", request=request)

    authenticator = SecurityServiceAuthenticator(
        "http://security.test",
        timeout_seconds=1,
        cache_ttl_seconds=0,
        transport=httpx.MockTransport(handler),
    )
    with pytest.raises(AuthFailure) as excinfo:
        await authenticator.authenticate("Bearer token", "req_test")
    assert excinfo.value.status_code == 503
    await authenticator.aclose()


@pytest.mark.asyncio
async def test_security_service_invalid_or_expired_response() -> None:
    malformed = SecurityServiceAuthenticator(
        "http://security.test",
        timeout_seconds=1,
        cache_ttl_seconds=0,
        transport=httpx.MockTransport(
            lambda request: httpx.Response(200, json={"tenant_id": "tenant_x"})
        ),
    )
    with pytest.raises(AuthFailure) as excinfo:
        await malformed.authenticate("Bearer token", "req_test")
    assert excinfo.value.status_code == 503
    await malformed.aclose()

    expired = SecurityServiceAuthenticator(
        "http://security.test",
        timeout_seconds=1,
        cache_ttl_seconds=0,
        transport=httpx.MockTransport(
            lambda request: httpx.Response(
                200, json=_security_body(expires_at="2020-01-01T00:00:00Z")
            )
        ),
    )
    with pytest.raises(AuthFailure) as excinfo:
        await expired.authenticate("Bearer token", "req_test")
    assert excinfo.value.status_code == 401
    await expired.aclose()

    revoked = SecurityServiceAuthenticator(
        "http://security.test",
        timeout_seconds=1,
        cache_ttl_seconds=0,
        transport=httpx.MockTransport(
            lambda request: httpx.Response(200, json=_security_body(revoked=True))
        ),
    )
    with pytest.raises(AuthFailure) as excinfo:
        await revoked.authenticate("Bearer token", "req_test")
    assert excinfo.value.status_code == 401
    await revoked.aclose()


@pytest.mark.asyncio
async def test_security_service_cached_expiry_is_rechecked(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    calls = 0

    def handler(request: httpx.Request) -> httpx.Response:
        nonlocal calls
        calls += 1
        return httpx.Response(200, json=_security_body(expires_at="2035-01-01T00:00:00Z"))

    authenticator = SecurityServiceAuthenticator(
        "http://security.test",
        timeout_seconds=1,
        cache_ttl_seconds=60,
        transport=httpx.MockTransport(handler),
    )
    context = await authenticator.authenticate("Bearer cached-token", "req_one")
    assert context.expires_at is not None
    assert calls == 1

    class _Clock(datetime):
        @classmethod
        def now(cls, tz=None):  # type: ignore[override]
            return cls(2036, 1, 1, tzinfo=UTC)

    monkeypatch.setattr(auth_module, "datetime", _Clock)
    with pytest.raises(AuthFailure) as excinfo:
        await authenticator.authenticate("Bearer cached-token", "req_two")

    assert excinfo.value.status_code == 401
    assert excinfo.value.reason == "expired"
    assert calls == 1, "an expired cached entry must not call the security service"
    await authenticator.aclose()


@pytest.mark.asyncio
@respx.mock
async def test_security_service_with_respx_transport() -> None:
    route = respx.post("http://security.test/v1/authenticate").mock(
        return_value=httpx.Response(200, json=_security_body())
    )
    authenticator = SecurityServiceAuthenticator(
        "http://security.test", timeout_seconds=1, cache_ttl_seconds=0
    )
    context = await authenticator.authenticate("Bearer token", "req_test")
    assert context.tenant_id == "tenant_secure"
    assert route.called
    await authenticator.aclose()


def test_hash_api_key_rejects_empty_and_long_values() -> None:
    with pytest.raises(ValueError, match="empty"):
        hash_api_key("", key_id="key_0123456789abcdef0123456789abcdef", tenant_id="tenant_test")
    with pytest.raises(ValueError, match="longer"):
        hash_api_key(
            "x" * 4097,
            key_id="key_0123456789abcdef0123456789abcdef",
            tenant_id="tenant_test",
        )