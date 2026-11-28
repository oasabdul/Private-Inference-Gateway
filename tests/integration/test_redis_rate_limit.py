"""Optional Redis rate-limit test. Excluded from default runs."""

from __future__ import annotations

import os

import pytest

from private_inference_gateway.security.rate_limit import RedisRateLimiter


@pytest.mark.integration
@pytest.mark.asyncio
async def test_redis_rate_limiter_round_trip() -> None:
    url = os.environ.get("REDIS_URL")
    if not url:
        pytest.skip("REDIS_URL is not set")
    pytest.importorskip("redis")
    limiter = RedisRateLimiter(url)
    try:
        decision = await limiter.check(
            key_id="key-integration-test",
            tenant_id="tenant-integration",
            key_limit_per_minute=2,
            tenant_limit_per_minute=0,
        )
        assert decision.allowed
        await limiter.check(
            key_id="key-integration-test",
            tenant_id="tenant-integration",
            key_limit_per_minute=2,
            tenant_limit_per_minute=0,
        )
        denied = await limiter.check(
            key_id="key-integration-test",
            tenant_id="tenant-integration",
            key_limit_per_minute=2,
            tenant_limit_per_minute=0,
        )
        assert not denied.allowed
    finally:
        await limiter.aclose()