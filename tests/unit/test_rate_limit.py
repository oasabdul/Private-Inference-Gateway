"""Token-bucket rate limiter tests."""

from __future__ import annotations

import pytest

from private_inference_gateway.config import LimitsSettings
from private_inference_gateway.security import rate_limit as rate_limit_module
from private_inference_gateway.security.rate_limit import (
    InMemoryRateLimiter,
    RateLimitUnavailable,
    build_rate_limiter,
)


class FakeClock:
    def __init__(self) -> None:
        self.now = 1000.0

    def __call__(self) -> float:
        return self.now

    def advance(self, seconds: float) -> None:
        self.now += seconds


@pytest.mark.asyncio
async def test_key_bucket_allows_capacity_then_denies() -> None:
    clock = FakeClock()
    limiter = InMemoryRateLimiter(clock=clock)
    for index in range(60):
        decision = await limiter.check(
            key_id="key-a",
            tenant_id="tenant-a",
            key_limit_per_minute=60,
            tenant_limit_per_minute=0,
        )
        assert decision.allowed
        assert decision.limit == 60
        assert decision.remaining == 59 - index
    denied = await limiter.check(
        key_id="key-a",
        tenant_id="tenant-a",
        key_limit_per_minute=60,
        tenant_limit_per_minute=0,
    )
    assert not denied.allowed
    assert denied.scope == "key"
    assert denied.retry_after is not None and denied.retry_after >= 1
    assert denied.headers()["Retry-After"] == str(denied.retry_after)
    await limiter.aclose()


@pytest.mark.asyncio
async def test_bucket_refills_over_time() -> None:
    clock = FakeClock()
    limiter = InMemoryRateLimiter(clock=clock)
    for _ in range(10):
        await limiter.check(
            key_id="key-a",
            tenant_id="tenant-a",
            key_limit_per_minute=10,
            tenant_limit_per_minute=0,
        )
    denied = await limiter.check(
        key_id="key-a",
        tenant_id="tenant-a",
        key_limit_per_minute=10,
        tenant_limit_per_minute=0,
    )
    assert not denied.allowed
    clock.advance(6.0)  # 10 rpm = one token every six seconds
    allowed = await limiter.check(
        key_id="key-a",
        tenant_id="tenant-a",
        key_limit_per_minute=10,
        tenant_limit_per_minute=0,
    )
    assert allowed.allowed
    await limiter.aclose()


@pytest.mark.asyncio
async def test_tenant_bucket_is_enforced_independently() -> None:
    clock = FakeClock()
    limiter = InMemoryRateLimiter(clock=clock)
    for index in range(2):
        decision = await limiter.check(
            key_id=f"key-{index}",
            tenant_id="tenant-shared",
            key_limit_per_minute=100,
            tenant_limit_per_minute=2,
        )
        assert decision.allowed
        assert decision.limit == 2
    denied = await limiter.check(
        key_id="key-new",
        tenant_id="tenant-shared",
        key_limit_per_minute=100,
        tenant_limit_per_minute=2,
    )
    assert not denied.allowed
    assert denied.scope == "tenant"
    await limiter.aclose()


@pytest.mark.asyncio
async def test_per_key_isolation_and_bounded_cleanup() -> None:
    clock = FakeClock()
    limiter = InMemoryRateLimiter(clock=clock)
    limiter.MAX_BUCKETS = 5
    limiter.CLEANUP_EVERY = 1
    for index in range(20):
        await limiter.check(
            key_id=f"key-{index}",
            tenant_id="tenant-a",
            key_limit_per_minute=10,
            tenant_limit_per_minute=0,
        )
    assert len(limiter._buckets) <= 5  # bounded-memory check
    first = await limiter.check(
        key_id="key-other",
        tenant_id="tenant-a",
        key_limit_per_minute=10,
        tenant_limit_per_minute=0,
    )
    second = await limiter.check(
        key_id="key-other-2",
        tenant_id="tenant-a",
        key_limit_per_minute=10,
        tenant_limit_per_minute=0,
    )
    assert first.allowed and second.allowed
    await limiter.aclose()


def test_rate_limit_decision_headers() -> None:
    from private_inference_gateway.security.rate_limit import RateLimitDecision

    allowed = RateLimitDecision(allowed=True, limit=10, remaining=9)
    assert allowed.headers() == {"X-RateLimit-Limit": "10", "X-RateLimit-Remaining": "9"}
    denied = RateLimitDecision(allowed=False, limit=10, remaining=0, retry_after=7)
    assert denied.headers()["Retry-After"] == "7"


def test_build_memory_limiter() -> None:
    limiter = build_rate_limiter(LimitsSettings())
    assert isinstance(limiter, InMemoryRateLimiter)


def test_redis_backend_requires_extra_when_missing(monkeypatch: pytest.MonkeyPatch) -> None:
    if rate_limit_module.Redis is not None:
        pytest.skip("redis extra is installed in this environment")
    monkeypatch.setenv("REDIS_URL", "redis://127.0.0.1:6379/0")
    settings = LimitsSettings(
        rate_limit_backend="redis",
        redis_url="redis://127.0.0.1:6379/0",
    )
    with pytest.raises(RateLimitUnavailable, match="redis extra"):
        build_rate_limiter(settings)