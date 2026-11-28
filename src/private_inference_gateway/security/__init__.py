"""Security primitives: hashed API keys, authentication, and rate limiting."""

from __future__ import annotations

from .auth import (
    AdminAuthenticator,
    AuthContext,
    Authenticator,
    AuthFailure,
    LocalAuthenticator,
    SecurityServiceAuthenticator,
    build_authenticator,
    require_bearer_token,
)
from .keys import KeyStore, KeyVerificationError, hash_api_key, verify_admin_key
from .rate_limit import (
    InMemoryRateLimiter,
    RateLimitDecision,
    RateLimiter,
    RateLimitUnavailable,
    build_rate_limiter,
)

__all__ = [
    "AdminAuthenticator",
    "AuthContext",
    "AuthFailure",
    "Authenticator",
    "InMemoryRateLimiter",
    "KeyStore",
    "KeyVerificationError",
    "LocalAuthenticator",
    "RateLimitDecision",
    "RateLimitUnavailable",
    "RateLimiter",
    "SecurityServiceAuthenticator",
    "build_authenticator",
    "build_rate_limiter",
    "hash_api_key",
    "require_bearer_token",
    "verify_admin_key",
]