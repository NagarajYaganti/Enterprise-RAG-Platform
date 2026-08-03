import asyncio
import uuid
from collections.abc import AsyncGenerator

import pytest
import pytest_asyncio
from arq import create_pool
from arq.connections import ArqRedis, RedisSettings
from core.rate_limiter import RateLimitExceededError, check_rate_limit


@pytest_asyncio.fixture()
async def redis_pool() -> AsyncGenerator[ArqRedis, None]:
    pool = await create_pool(RedisSettings(host="localhost", port=6379))
    yield pool
    await pool.aclose()


@pytest.mark.asyncio
async def test_requests_within_the_limit_are_allowed(redis_pool: ArqRedis) -> None:
    key = f"test-{uuid.uuid4().hex[:8]}"

    for _ in range(5):
        await check_rate_limit(redis_pool, key, limit=5, window_seconds=60)


@pytest.mark.asyncio
async def test_a_request_over_the_limit_raises(redis_pool: ArqRedis) -> None:
    key = f"test-{uuid.uuid4().hex[:8]}"

    for _ in range(3):
        await check_rate_limit(redis_pool, key, limit=3, window_seconds=60)

    with pytest.raises(RateLimitExceededError):
        await check_rate_limit(redis_pool, key, limit=3, window_seconds=60)


@pytest.mark.asyncio
async def test_different_keys_do_not_share_a_counter(redis_pool: ArqRedis) -> None:
    key_a = f"test-{uuid.uuid4().hex[:8]}"
    key_b = f"test-{uuid.uuid4().hex[:8]}"

    for _ in range(3):
        await check_rate_limit(redis_pool, key_a, limit=3, window_seconds=60)

    # key_b's own counter starts fresh -- key_a being at its limit must not
    # affect a genuinely different tenant/endpoint scope.
    await check_rate_limit(redis_pool, key_b, limit=3, window_seconds=60)


@pytest.mark.asyncio
async def test_the_window_resets_after_it_naturally_expires(redis_pool: ArqRedis) -> None:
    """Proves the real Redis TTL (EXPIRE ... NX) actually resets the
    counter -- not just that the code compiles.
    """
    key = f"test-{uuid.uuid4().hex[:8]}"

    await check_rate_limit(redis_pool, key, limit=1, window_seconds=1)
    with pytest.raises(RateLimitExceededError):
        await check_rate_limit(redis_pool, key, limit=1, window_seconds=1)

    await asyncio.sleep(1.2)

    # A fresh window -- must be allowed again.
    await check_rate_limit(redis_pool, key, limit=1, window_seconds=1)


@pytest.mark.asyncio
async def test_rate_limit_exceeded_error_carries_the_real_key_limit_and_window() -> None:
    error = RateLimitExceededError("tenant-acme:generate", limit=60, window_seconds=60)
    assert error.key == "tenant-acme:generate"
    assert error.limit == 60
    assert error.window_seconds == 60
    assert "tenant-acme:generate" in str(error)
