import json
from collections.abc import Awaitable, Callable
from typing import Any

from arq import ArqRedis
from observability.logging import get_json_logger

logger = get_json_logger(__name__)


async def push_to_dlq(redis_pool: ArqRedis, dlq_key: str, entry: dict[str, Any]) -> None:
    """Push one failed-job entry onto a Redis-list-backed dead-letter queue.
    Shared by both services' workers (ingestion, embedding) -- previously
    only embedding had this (hand-built, since arq itself has no built-in
    DLQ, confirmed against the installed version); ingestion had none at
    all. A thin wrapper, not much logic, but keeping the LPUSH/JSON-encoding
    shape in one place means both DLQs are guaranteed structurally
    compatible with `replay_dlq` below.
    """
    # redis-py's async client methods are typed as `Awaitable[T] | T` (a
    # stub artifact shared with the sync client, confirmed against the
    # installed redis-py); the real object returned here is always a real
    # awaitable at runtime.
    await redis_pool.lpush(dlq_key, json.dumps(entry))  # type: ignore[misc]


async def replay_dlq(
    redis_pool: ArqRedis,
    dlq_key: str,
    reenqueue: Callable[[dict[str, Any]], Awaitable[Any]],
) -> int:
    """Production-readiness fix (caught during a real audit): neither DLQ
    had any replay mechanism at all -- entries could accumulate in Redis
    forever with no way to retry them short of hand-crafting `redis-cli`
    commands. Pops each entry one at a time via RPOP (FIFO relative to
    `push_to_dlq`'s LPUSH) and calls `reenqueue` with the parsed dict --
    the caller supplies the actual re-enqueue call (`enqueue_parse_job`/
    `enqueue_embed_job`) since the two DLQs carry different job argument
    shapes.

    Popping one at a time (not LRANGE + a single DEL) is deliberate: if the
    process crashes mid-replay, whatever hasn't been popped yet is still
    safely in the DLQ for a future replay attempt, instead of having
    already been wholesale-deleted before every entry was confirmed
    re-enqueued.
    """
    replayed = 0
    while True:
        raw = await redis_pool.rpop(dlq_key)  # type: ignore[misc]
        if raw is None:
            break
        entry = json.loads(raw)
        try:
            await reenqueue(entry)
        except Exception:
            # Put it back (LPUSH -- our own head, matching where a fresh
            # failure would land) so a transient re-enqueue error (e.g. a
            # momentarily unreachable Redis) doesn't silently drop the
            # entry -- it's still replayable on a future attempt.
            logger.exception("dlq.replay_reenqueue_failed", extra={"dlq_key": dlq_key})
            await redis_pool.lpush(dlq_key, json.dumps(entry))  # type: ignore[misc]
            raise
        replayed += 1
    return replayed
