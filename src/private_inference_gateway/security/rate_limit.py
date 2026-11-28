"""Token-bucket rate limiting (in-memory by default, optional Redis)."""

from __future__ import annotations

import asyncio
import math
import time
from collections.abc import Callable
from dataclasses import dataclass
from typing import Protocol

from ..config import LimitsSettings

try:  # optional dependency
    from redis.asyncio import Redis
    from redis.exceptions import RedisError
except ImportError:  # pragma: no cover - exercised only without the redis extra
    Redis = None
    RedisError = Exception


class RateLimitUnavailable(RuntimeError):
    """Raised when the rate-limit backend cannot make a decision."""


@dataclass(frozen=True)
class RateLimitDecision:
    allowed: bool
    limit: int
    remaining: int
    retry_after: int | None = None
    scope: str | None = None

    def headers(self) -> dict[str, str]:
        values = {
            "X-RateLimit-Limit": str(self.limit),
            "X-RateLimit-Remaining": str(max(0, self.remaining)),
        }
        if not self.allowed and self.retry_after is not None:
            values["Retry-After"] = str(max(1, self.retry_after))
        return values


@dataclass
class _Bucket:
    tokens: float
    updated_at: float
    last_used: float


class RateLimiter(Protocol):
    async def check(
        self,
        *,
        key_id: str,
        tenant_id: str,
        key_limit_per_minute: int,
        tenant_limit_per_minute: int,
    ) -> RateLimitDecision: ...

    async def ping(self) -> bool: ...

    async def aclose(self) -> None: ...


class InMemoryRateLimiter:
    """Process-local token buckets with bounded, idle-aware cleanup.

    Buckets are not shared between workers. Use Redis when running uvicorn with
    more than one worker or when deploying multiple gateway replicas.
    """

    MAX_BUCKETS = 10_000
    CLEANUP_EVERY = 256
    IDLE_SECONDS = 300.0

    def __init__(self, *, clock: Callable[[], float] | None = None) -> None:
        self._buckets: dict[tuple[str, str], _Bucket] = {}
        self._lock = asyncio.Lock()
        self._checks = 0
        self._clock = clock or time.monotonic

    async def check(
        self,
        *,
        key_id: str,
        tenant_id: str,
        key_limit_per_minute: int,
        tenant_limit_per_minute: int,
    ) -> RateLimitDecision:
        now = float(self._clock())
        async with self._lock:
            self._checks += 1
            if self._checks % self.CLEANUP_EVERY == 0 or len(self._buckets) > self.MAX_BUCKETS:
                self._cleanup(now)

            key_limit = max(1, key_limit_per_minute)
            tenant_limit = max(0, tenant_limit_per_minute)
            states: list[tuple[tuple[str, str], int, float, bool, float]] = []

            key_state = self._project(("key", key_id), key_limit, now)
            states.append(key_state)
            if tenant_limit > 0:
                tenant_state = self._project(("tenant", tenant_id), tenant_limit, now)
                states.append(tenant_state)
            else:
                tenant_state = None

            allowed = all(state[3] for state in states)
            if allowed:
                for bucket_key, limit, _, _, retry in states:
                    bucket = self._buckets[bucket_key]
                    bucket.tokens = max(0.0, bucket.tokens - 1.0)
                    bucket.updated_at = now
                    bucket.last_used = now
                    del limit, retry

            remaining_candidates: list[int] = []
            for _, limit, tokens, is_allowed, _ in states:
                projected = math.floor(tokens - 1.0) if is_allowed else 0
                remaining_candidates.append(max(0, min(projected, limit)))
            remaining = min(remaining_candidates) if remaining_candidates else 0
            effective_limit = key_limit
            if tenant_limit > 0:
                effective_limit = min(effective_limit, tenant_limit)

            if allowed:
                if len(self._buckets) > self.MAX_BUCKETS:
                    self._cleanup(now)
                return RateLimitDecision(
                    allowed=True,
                    limit=effective_limit,
                    remaining=remaining,
                )

            if len(self._buckets) > self.MAX_BUCKETS:
                self._cleanup(now)
            denied_scope = "key"
            denied_limit = key_limit
            denied_retry = key_state[4]
            if tenant_state is not None and not tenant_state[3]:
                denied_scope = "tenant"
                denied_limit = tenant_limit
                denied_retry = tenant_state[4]
            return RateLimitDecision(
                allowed=False,
                limit=denied_limit,
                remaining=0,
                retry_after=max(1, math.ceil(denied_retry)),
                scope=denied_scope,
            )

    def _project(
        self, bucket_key: tuple[str, str], limit: int, now: float
    ) -> tuple[tuple[str, str], int, float, bool, float]:
        capacity = float(limit)
        rate_per_second = capacity / 60.0
        bucket = self._buckets.get(bucket_key)
        if bucket is None:
            bucket = _Bucket(tokens=capacity, updated_at=now, last_used=now)
            self._buckets[bucket_key] = bucket
        elapsed = max(0.0, now - bucket.updated_at)
        tokens = min(capacity, bucket.tokens + elapsed * rate_per_second)
        bucket.tokens = tokens
        bucket.updated_at = now
        bucket.last_used = now
        allowed = tokens >= 1.0
        retry_seconds = 0.0 if allowed else (1.0 - tokens) / rate_per_second
        return bucket_key, limit, tokens, allowed, retry_seconds

    def _cleanup(self, now: float) -> None:
        if len(self._buckets) <= self.MAX_BUCKETS:
            stale = [
                key
                for key, bucket in self._buckets.items()
                if now - bucket.last_used > self.IDLE_SECONDS
            ]
            for key in stale:
                self._buckets.pop(key, None)
        if len(self._buckets) <= self.MAX_BUCKETS:
            return
        ordered = sorted(self._buckets.items(), key=lambda item: item[1].last_used)
        excess = len(self._buckets) - self.MAX_BUCKETS
        for key, _ in ordered[:excess]:
            self._buckets.pop(key, None)

    async def ping(self) -> bool:
        return True

    async def aclose(self) -> None:
        self._buckets.clear()


_REDIS_SCRIPT = """
local function calc(key, limit, rate, now)
  local data = redis.call('HMGET', key, 'tokens', 'ts')
  local tokens = tonumber(data[1])
  local ts = tonumber(data[2])
  if not tokens or not ts then
    tokens = limit
    ts = now
  end
  tokens = math.min(limit, tokens + math.max(0, now - ts) * rate)
  local allowed = 0
  local retry = 0
  if tokens >= 1 then
    allowed = 1
  else
    retry = math.ceil(((1 - tokens) / rate) * 1000)
  end
  return {allowed, tokens, retry}
end

local now = tonumber(ARGV[1])
local key_limit = tonumber(ARGV[2])
local key_rate = tonumber(ARGV[3])
local tenant_limit = tonumber(ARGV[4])
local tenant_rate = tonumber(ARGV[5])

local key_state = calc(KEYS[1], key_limit, key_rate, now)
local tenant_state = nil
if tenant_limit > 0 then
  tenant_state = calc(KEYS[2], tenant_limit, tenant_rate, now)
end

local allowed = 1
if key_state[1] == 0 or (tenant_state and tenant_state[1] == 0) then
  allowed = 0
end

if allowed == 1 then
  redis.call('HSET', KEYS[1], 'tokens', key_state[2] - 1, 'ts', now)
  redis.call('PEXPIRE', KEYS[1], 300000)
  if tenant_state then
    redis.call('HSET', KEYS[2], 'tokens', tenant_state[2] - 1, 'ts', now)
    redis.call('PEXPIRE', KEYS[2], 300000)
  end
end

local remaining = math.floor(key_state[2] - 1)
local limit = key_limit
local scope = 'key'
local retry = key_state[3]
if tenant_state then
  local tenant_remaining = math.floor(tenant_state[2] - 1)
  if tenant_remaining < remaining then remaining = tenant_remaining end
  if tenant_limit < limit then limit = tenant_limit end
  if allowed == 0 and tenant_state[1] == 0 then
    scope = 'tenant'
    retry = tenant_state[3]
    limit = tenant_limit
  end
end
if remaining < 0 then remaining = 0 end
return {allowed, limit, remaining, retry, scope}
"""


class RedisRateLimiter:
    """Atomic Redis token buckets shared across workers and replicas."""

    def __init__(self, url: str) -> None:
        if Redis is None:
            raise RateLimitUnavailable(
                "the redis extra is required: install private-inference-gateway[redis]"
            )
        self._client = Redis.from_url(url, decode_responses=True)
        self._script = self._client.register_script(_REDIS_SCRIPT)

    async def check(
        self,
        *,
        key_id: str,
        tenant_id: str,
        key_limit_per_minute: int,
        tenant_limit_per_minute: int,
    ) -> RateLimitDecision:
        now = time.time()
        key_limit = max(1, key_limit_per_minute)
        tenant_limit = max(0, tenant_limit_per_minute)
        keys = [f"pai:gw:rl:key:{key_id}"]
        if tenant_limit > 0:
            keys.append(f"pai:gw:rl:tenant:{tenant_id}")
        else:
            keys.append(f"pai:gw:rl:unused:{key_id}")
        try:
            result = await self._script(
                keys=keys,
                args=[
                    now,
                    key_limit,
                    key_limit / 60.0,
                    tenant_limit,
                    tenant_limit / 60.0,
                ],
            )
        except RedisError as exc:
            raise RateLimitUnavailable("Redis rate limit backend is unavailable") from exc
        allowed, limit, remaining, retry_ms, scope = result
        return RateLimitDecision(
            allowed=bool(int(allowed)),
            limit=int(limit),
            remaining=int(remaining),
            retry_after=max(1, math.ceil(int(retry_ms) / 1000.0))
            if int(allowed) == 0
            else None,
            scope=str(scope) if int(allowed) == 0 else None,
        )

    async def ping(self) -> bool:
        try:
            return bool(await self._client.ping())
        except RedisError as exc:
            raise RateLimitUnavailable("Redis rate limit backend is unavailable") from exc

    async def aclose(self) -> None:
        await self._client.aclose()


def build_rate_limiter(settings: LimitsSettings) -> RateLimiter:
    if settings.rate_limit_backend == "memory":
        return InMemoryRateLimiter()
    url = settings.effective_redis_url
    if not url:
        raise RateLimitUnavailable("Redis rate limit backend requires REDIS_URL")
    return RedisRateLimiter(url)