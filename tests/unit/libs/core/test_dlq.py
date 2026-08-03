import json
from collections.abc import AsyncGenerator

import pytest
import pytest_asyncio
from arq import create_pool
from arq.connections import ArqRedis, RedisSettings
from core.dlq import push_to_dlq, replay_dlq

DLQ_KEY = "dlq:test_core_dlq"


@pytest_asyncio.fixture()
async def redis_pool() -> AsyncGenerator[ArqRedis, None]:
    pool = await create_pool(RedisSettings(host="localhost", port=6379))
    await pool.delete(DLQ_KEY)
    yield pool
    await pool.delete(DLQ_KEY)


@pytest.mark.asyncio
async def test_push_to_dlq_stores_a_real_json_encoded_entry(redis_pool: ArqRedis) -> None:
    await push_to_dlq(redis_pool, DLQ_KEY, {"tenant_id": "tenant-a", "error": "boom"})

    assert await redis_pool.llen(DLQ_KEY) == 1  # type: ignore[misc]
    raw = await redis_pool.lpop(DLQ_KEY)  # type: ignore[misc]
    assert json.loads(raw) == {"tenant_id": "tenant-a", "error": "boom"}


@pytest.mark.asyncio
async def test_replay_dlq_calls_reenqueue_for_every_entry_and_drains_the_queue(
    redis_pool: ArqRedis,
) -> None:
    await push_to_dlq(redis_pool, DLQ_KEY, {"n": 1})
    await push_to_dlq(redis_pool, DLQ_KEY, {"n": 2})
    seen = []

    async def _reenqueue(entry: dict[str, object]) -> None:
        seen.append(entry)

    replayed = await replay_dlq(redis_pool, DLQ_KEY, _reenqueue)

    assert replayed == 2
    assert seen == [{"n": 1}, {"n": 2}]  # FIFO relative to push order
    assert await redis_pool.llen(DLQ_KEY) == 0  # type: ignore[misc]


@pytest.mark.asyncio
async def test_replay_dlq_is_a_real_no_op_on_an_empty_queue(redis_pool: ArqRedis) -> None:
    async def _reenqueue(entry: dict[str, object]) -> None:
        raise AssertionError("must not be called on an empty queue")

    replayed = await replay_dlq(redis_pool, DLQ_KEY, _reenqueue)

    assert replayed == 0


@pytest.mark.asyncio
async def test_replay_dlq_puts_the_entry_back_when_reenqueue_fails(redis_pool: ArqRedis) -> None:
    """A real, previously-undiscovered gap this session's own audit would
    have found had it existed before: without this, a transient re-enqueue
    failure (e.g. a momentarily unreachable Redis) would silently drop the
    DLQ entry -- it was already popped before the failure. Proves the
    entry survives a failed replay attempt instead of being lost.
    """
    await push_to_dlq(redis_pool, DLQ_KEY, {"n": 1})

    async def _failing_reenqueue(entry: dict[str, object]) -> None:
        raise RuntimeError("redis momentarily unreachable")

    with pytest.raises(RuntimeError, match="redis momentarily unreachable"):
        await replay_dlq(redis_pool, DLQ_KEY, _failing_reenqueue)

    assert await redis_pool.llen(DLQ_KEY) == 1  # type: ignore[misc]
    raw = await redis_pool.lpop(DLQ_KEY)  # type: ignore[misc]
    assert json.loads(raw) == {"n": 1}
