"""Argon2id API key hashing and verification."""

from __future__ import annotations

from dataclasses import dataclass
from datetime import UTC, datetime

from argon2 import PasswordHasher
from argon2.exceptions import InvalidHashError, VerificationError

from ..config import APIKeyRecord

# RFC 9106 / OWASP-recommended starting point for Argon2id.
DEFAULT_TIME_COST = 3
DEFAULT_MEMORY_COST = 65536
DEFAULT_PARALLELISM = 4
DEFAULT_HASH_LEN = 32
DEFAULT_SALT_LEN = 16


class KeyVerificationError(Exception):
    """Internal authentication failure with a reason that stays server-side."""

    def __init__(self, reason: str, *, key_id: str | None = None) -> None:
        super().__init__(reason)
        self.reason = reason
        self.key_id = key_id


@dataclass(frozen=True)
class AuthenticatedKey:
    key_id: str
    tenant_id: str
    models: frozenset[str] | None
    rate_limit_per_minute: int | None
    source: str

    def allows_model(self, alias: str) -> bool:
        if self.models is None:
            return True
        return alias in self.models


def _hasher(
    *,
    time_cost: int = DEFAULT_TIME_COST,
    memory_cost: int = DEFAULT_MEMORY_COST,
    parallelism: int = DEFAULT_PARALLELISM,
) -> PasswordHasher:
    return PasswordHasher(
        time_cost=time_cost,
        memory_cost=memory_cost,
        parallelism=parallelism,
        hash_len=DEFAULT_HASH_LEN,
        salt_len=DEFAULT_SALT_LEN,
    )


def hash_api_key(
    plaintext_key: str,
    *,
    key_id: str,
    tenant_id: str,
    expires_at: datetime | None = None,
    models: list[str] | None = None,
    rate_limit_per_minute: int | None = None,
    revoked: bool = False,
    time_cost: int = DEFAULT_TIME_COST,
    memory_cost: int = DEFAULT_MEMORY_COST,
    parallelism: int = DEFAULT_PARALLELISM,
) -> APIKeyRecord:
    """Hash a plaintext key and return a validated key record.

    The plaintext key is never stored, logged, or returned.
    """
    if not plaintext_key:
        raise ValueError("API key must not be empty")
    if len(plaintext_key) > 4096:
        raise ValueError("API key is longer than 4096 characters")
    hashed = _hasher(
        time_cost=time_cost,
        memory_cost=memory_cost,
        parallelism=parallelism,
    ).hash(plaintext_key)
    return APIKeyRecord(
        key_id=key_id,
        tenant_id=tenant_id,
        key_hash=hashed,
        expires_at=expires_at,
        revoked=revoked,
        models=models,
        rate_limit_per_minute=rate_limit_per_minute,
    )


def verify_admin_key(plaintext_key: str, key_hash: str) -> bool:
    """Verify an admin bearer token against an Argon2id hash."""
    if not plaintext_key or not key_hash:
        return False
    try:
        return _hasher().verify(key_hash, plaintext_key)
    except (VerificationError, InvalidHashError):
        return False


class KeyStore:
    """An immutable, validated set of API key records."""

    def __init__(self, records: list[APIKeyRecord] | tuple[APIKeyRecord, ...]) -> None:
        self._records = tuple(records)

    @property
    def count(self) -> int:
        return len(self._records)

    @property
    def records(self) -> tuple[APIKeyRecord, ...]:
        return self._records

    def verify(self, plaintext_key: str) -> AuthenticatedKey:
        """Find and verify a key.

        Each candidate hash is checked with Argon2id. Verification is
        computationally expensive by design; local mode is intended for small
        key sets. Failure reasons stay server-side so callers cannot learn
        whether an unknown key was expired, revoked, or never existed.
        """
        now = datetime.now(UTC)
        for record in self._records:
            try:
                _hasher().verify(record.key_hash, plaintext_key)
            except (VerificationError, InvalidHashError):
                continue
            if record.revoked:
                raise KeyVerificationError("revoked", key_id=record.key_id)
            expires_at = record.expires_at
            if expires_at is not None:
                if expires_at.tzinfo is None:
                    expires_at = expires_at.replace(tzinfo=UTC)
                if expires_at <= now:
                    raise KeyVerificationError("expired", key_id=record.key_id)
            return AuthenticatedKey(
                key_id=record.key_id,
                tenant_id=record.tenant_id,
                models=frozenset(record.models) if record.models is not None else None,
                rate_limit_per_minute=record.rate_limit_per_minute,
                source="local",
            )
        raise KeyVerificationError("invalid")