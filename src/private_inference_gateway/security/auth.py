"""Bearer-token authentication with local hashes or a security service."""

from __future__ import annotations

import hashlib
import logging
import time
from dataclasses import dataclass
from datetime import UTC, datetime
from typing import Protocol

import httpx
from pydantic import BaseModel, ConfigDict, Field, ValidationError, field_validator

from ..config import AuthSettings
from ..ids import KEY_ID_RE, MODEL_ALIAS_RE, TENANT_ID_RE
from .keys import AuthenticatedKey, KeyStore, KeyVerificationError, verify_admin_key

logger = logging.getLogger("private_inference_gateway.security.auth")

MAX_TOKEN_LENGTH = 4096
CACHE_MAX_ENTRIES = 10_000


class AuthFailure(Exception):
    """A client-visible authentication failure with a server-side reason."""

    def __init__(
        self,
        *,
        status_code: int,
        code: str,
        reason: str,
        key_id: str | None = None,
        message: str = "Invalid API key",
    ) -> None:
        super().__init__(message)
        self.status_code = status_code
        self.code = code
        self.reason = reason
        self.key_id = key_id
        self.message = message

    @property
    def error_type(self) -> str:
        return "authentication_error"


@dataclass(frozen=True)
class AuthContext:
    key_id: str
    tenant_id: str
    models: frozenset[str] | None
    rate_limit_per_minute: int | None
    source: str
    authenticated: bool = True
    expires_at: datetime | None = None

    def allows_model(self, alias: str) -> bool:
        if self.models is None:
            return True
        return alias in self.models


def require_bearer_token(authorization: str | None) -> str:
    """Extract a bearer token without logging or storing the raw header."""
    if authorization is None or not authorization.strip():
        raise AuthFailure(
            status_code=401,
            code="invalid_api_key",
            reason="missing_credentials",
        )
    parts = authorization.strip().split(None, 1)
    if len(parts) != 2 or parts[0].lower() != "bearer":
        raise AuthFailure(
            status_code=401,
            code="invalid_api_key",
            reason="invalid_scheme",
        )
    token = parts[1].strip()
    if not token or len(token) > MAX_TOKEN_LENGTH or any(character.isspace() for character in token):
        raise AuthFailure(
            status_code=401,
            code="invalid_api_key",
            reason="malformed_token",
        )
    return token


class Authenticator(Protocol):
    async def authenticate(self, authorization: str | None, request_id: str) -> AuthContext: ...

    async def aclose(self) -> None: ...


class DisabledAuthenticator:
    """Used only when authentication is explicitly disabled."""

    async def authenticate(self, authorization: str | None, request_id: str) -> AuthContext:
        return AuthContext(
            key_id="anonymous",
            tenant_id="tenant_public",
            models=None,
            rate_limit_per_minute=None,
            source="disabled",
            authenticated=False,
        )

    async def aclose(self) -> None:
        return None


class LocalAuthenticator:
    def __init__(self, key_store: KeyStore) -> None:
        self._key_store = key_store

    async def authenticate(self, authorization: str | None, request_id: str) -> AuthContext:
        token = require_bearer_token(authorization)
        try:
            key = self._key_store.verify(token)
        except KeyVerificationError as exc:
            logger.warning(
                "auth_failed",
                extra={
                    "request_id": request_id,
                    "reason": exc.reason,
                    "key_id": exc.key_id,
                },
            )
            raise AuthFailure(
                status_code=401,
                code="invalid_api_key",
                reason=exc.reason,
                key_id=exc.key_id,
            ) from exc
        return _context_from_key(key)

    async def aclose(self) -> None:
        return None


class _SecurityServiceResponse(BaseModel):
    model_config = ConfigDict(extra="ignore")

    key_id: str
    tenant_id: str
    expires_at: datetime | None = None
    revoked: bool = False
    models: list[str] | None = None
    rate_limit_per_minute: int | None = Field(default=None, ge=1, le=1_000_000)

    @field_validator("key_id")
    @classmethod
    def _key_id(cls, value: str) -> str:
        if not KEY_ID_RE.fullmatch(value):
            raise ValueError("invalid key_id")
        return value

    @field_validator("tenant_id")
    @classmethod
    def _tenant_id(cls, value: str) -> str:
        if not TENANT_ID_RE.fullmatch(value):
            raise ValueError("invalid tenant_id")
        return value

    @field_validator("models")
    @classmethod
    def _models(cls, value: list[str] | None) -> list[str] | None:
        if value is None:
            return None
        for alias in value:
            if not MODEL_ALIAS_RE.fullmatch(alias):
                raise ValueError("invalid model alias")
        return value

    @field_validator("expires_at")
    @classmethod
    def _expiry(cls, value: datetime | None) -> datetime | None:
        if value is None:
            return None
        if value.tzinfo is None:
            value = value.replace(tzinfo=UTC)
        return value.astimezone(UTC)


class SecurityServiceAuthenticator:
    """Validate keys against ``POST {url}/v1/authenticate``.

    The raw bearer token is sent only over the configured URL (use TLS on
    untrusted networks). Successful metadata is cached by SHA-256 digest for a
    short TTL; raw tokens are never cached. Any transport error, 5xx response,
    or malformed response fails closed with HTTP 503.
    """

    def __init__(
        self,
        base_url: str,
        *,
        timeout_seconds: float,
        cache_ttl_seconds: int,
        transport: httpx.AsyncBaseTransport | None = None,
    ) -> None:
        self._base_url = base_url.rstrip("/")
        self._cache_ttl = cache_ttl_seconds
        self._cache: dict[str, tuple[AuthContext, float]] = {}
        self._last_cleanup = 0.0
        self._client = httpx.AsyncClient(
            timeout=httpx.Timeout(
                connect=min(2.0, timeout_seconds),
                read=timeout_seconds,
                write=timeout_seconds,
                pool=min(2.0, timeout_seconds),
            ),
            transport=transport,
            follow_redirects=False,
            trust_env=False,
        )

    async def authenticate(self, authorization: str | None, request_id: str) -> AuthContext:
        token = require_bearer_token(authorization)
        digest = hashlib.sha256(token.encode("utf-8")).hexdigest()
        cached = self._get_cached(digest)
        if cached is not None:
            if cached.expires_at is not None and cached.expires_at <= datetime.now(UTC):
                self._cache.pop(digest, None)
                logger.warning(
                    "auth_failed",
                    extra={
                        "request_id": request_id,
                        "reason": "expired",
                        "key_id": cached.key_id,
                    },
                )
                raise AuthFailure(
                    status_code=401,
                    code="invalid_api_key",
                    reason="expired",
                    key_id=cached.key_id,
                )
            return cached

        try:
            response = await self._client.post(
                f"{self._base_url}/v1/authenticate",
                headers={"Authorization": f"Bearer {token}"},
                json={},
            )
        except httpx.HTTPError as exc:
            logger.warning(
                "auth_service_unavailable",
                extra={"request_id": request_id, "reason": type(exc).__name__},
            )
            raise AuthFailure(
                status_code=503,
                code="authentication_unavailable",
                reason="security_service_transport_error",
                message="Authentication is temporarily unavailable",
            ) from exc

        if response.status_code in {401, 403}:
            logger.warning(
                "auth_failed",
                extra={
                    "request_id": request_id,
                    "reason": f"security_service_{response.status_code}",
                },
            )
            raise AuthFailure(
                status_code=401,
                code="invalid_api_key",
                reason="security_service_rejected",
            )
        if response.status_code < 200 or response.status_code >= 300:
            logger.warning(
                "auth_service_unavailable",
                extra={
                    "request_id": request_id,
                    "reason": f"status_{response.status_code}",
                },
            )
            raise AuthFailure(
                status_code=503,
                code="authentication_unavailable",
                reason="security_service_status",
                message="Authentication is temporarily unavailable",
            )
        try:
            payload = _SecurityServiceResponse.model_validate(response.json())
        except (ValueError, ValidationError) as exc:
            logger.warning(
                "auth_service_invalid_response",
                extra={"request_id": request_id, "reason": "invalid_payload"},
            )
            raise AuthFailure(
                status_code=503,
                code="authentication_unavailable",
                reason="security_service_invalid_response",
                message="Authentication is temporarily unavailable",
            ) from exc
        if payload.revoked:
            logger.warning(
                "auth_failed",
                extra={
                    "request_id": request_id,
                    "reason": "revoked",
                    "key_id": payload.key_id,
                },
            )
            raise AuthFailure(
                status_code=401,
                code="invalid_api_key",
                reason="revoked",
                key_id=payload.key_id,
            )
        if payload.expires_at is not None and payload.expires_at <= datetime.now(UTC):
            logger.warning(
                "auth_failed",
                extra={
                    "request_id": request_id,
                    "reason": "expired",
                    "key_id": payload.key_id,
                },
            )
            raise AuthFailure(
                status_code=401,
                code="invalid_api_key",
                reason="expired",
                key_id=payload.key_id,
            )
        context = AuthContext(
            key_id=payload.key_id,
            tenant_id=payload.tenant_id,
            models=frozenset(payload.models) if payload.models is not None else None,
            rate_limit_per_minute=payload.rate_limit_per_minute,
            source="security-service",
            expires_at=payload.expires_at,
        )
        self._cache_put(digest, context)
        return context

    def _get_cached(self, digest: str) -> AuthContext | None:
        if self._cache_ttl <= 0:
            return None
        entry = self._cache.get(digest)
        if entry is None:
            return None
        context, expires_at = entry
        if expires_at <= time.monotonic():
            self._cache.pop(digest, None)
            return None
        return context

    def _cache_put(self, digest: str, context: AuthContext) -> None:
        if self._cache_ttl <= 0:
            return
        now = time.monotonic()
        if len(self._cache) >= CACHE_MAX_ENTRIES:
            self._cleanup(now, force=True)
        self._cache[digest] = (context, now + self._cache_ttl)

    def _cleanup(self, now: float, *, force: bool = False) -> None:
        if not force and now - self._last_cleanup < 30:
            return
        self._last_cleanup = now
        expired = [digest for digest, (_, expires) in self._cache.items() if expires <= now]
        for digest in expired:
            self._cache.pop(digest, None)
        if len(self._cache) >= CACHE_MAX_ENTRIES:
            for digest, _ in sorted(self._cache.items(), key=lambda item: item[1][1])[
                : CACHE_MAX_ENTRIES // 10
            ]:
                self._cache.pop(digest, None)

    async def aclose(self) -> None:
        await self._client.aclose()


class AdminAuthenticator:
    """Separate-scope bearer-token check for optional admin endpoints."""

    def __init__(self, admin_key_hash: str) -> None:
        self._admin_key_hash = admin_key_hash

    async def verify(self, authorization: str | None, request_id: str) -> None:
        token = require_bearer_token(authorization)
        if not verify_admin_key(token, self._admin_key_hash):
            logger.warning(
                "admin_auth_failed",
                extra={"request_id": request_id, "reason": "invalid_admin_key"},
            )
            raise AuthFailure(
                status_code=401,
                code="invalid_admin_key",
                reason="invalid_admin_key",
                message="Invalid admin key",
            )


def _context_from_key(key: AuthenticatedKey) -> AuthContext:
    return AuthContext(
        key_id=key.key_id,
        tenant_id=key.tenant_id,
        models=key.models,
        rate_limit_per_minute=key.rate_limit_per_minute,
        source=key.source,
    )


# Cached security-service responses may outlive a key's expiry. Expiry is
# re-checked on every cache hit; revocation is re-checked when the cache entry
# expires. This is why the recommended cache TTL is short.


def build_authenticator(
    settings: AuthSettings,
    *,
    key_store: KeyStore | None,
    security_transport: httpx.AsyncBaseTransport | None = None,
    cache_ttl_seconds: int | None = None,
) -> Authenticator:
    if not settings.enabled:
        return DisabledAuthenticator()
    if settings.mode == "local":
        if key_store is None:
            raise ValueError("local authentication requires a loaded key store")
        return LocalAuthenticator(key_store)
    if not settings.security_service_url:
        raise ValueError("security-service authentication requires a URL")
    return SecurityServiceAuthenticator(
        settings.security_service_url,
        timeout_seconds=settings.security_service_timeout_seconds,
        cache_ttl_seconds=settings.cache_ttl_seconds if cache_ttl_seconds is None else cache_ttl_seconds,
        transport=security_transport,
    )