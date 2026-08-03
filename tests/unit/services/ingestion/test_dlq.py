import json
from collections.abc import Generator

import ingestion.worker
import pytest
import pytest_asyncio
from arq import create_pool
from arq.connections import ArqRedis, RedisSettings
from connectors.postgres.orm import Base
from connectors.postgres.session import get_engine, get_sessionmaker
from ingestion.queue import replay_parse_dlq
from ingestion.worker import DLQ_KEY, MAX_TRIES, parse_document
from sqlalchemy.orm import Session, sessionmaker

DATABASE_URL = "postgresql+psycopg://rag:rag@localhost:5432/rag_platform"
PARSE_QUEUE_NAME = "arq:queue"  # arq's own real default queue name


@pytest.fixture()
def session_factory() -> Generator[sessionmaker[Session], None, None]:
    engine = get_engine(DATABASE_URL)
    Base.metadata.create_all(engine)
    factory = get_sessionmaker(engine)
    with factory() as sess:
        for table in reversed(Base.metadata.sorted_tables):
            sess.execute(table.delete())
        sess.commit()
    yield factory


@pytest_asyncio.fixture()
async def redis_pool() -> ArqRedis:
    pool = await create_pool(RedisSettings(host="localhost", port=6379))
    await pool.delete(DLQ_KEY)
    return pool


@pytest.mark.asyncio
async def test_parse_document_pushes_to_dlq_only_on_final_try(
    session_factory: sessionmaker[Session],
    redis_pool: ArqRedis,
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    """A real, previously-undiscovered gap (caught during a production-
    readiness audit): unlike embedding's worker, ingestion's `parse_document`
    had no dead-letter queue at all -- an arq job that exhausted its
    retries after a chunking/persistence failure just vanished with no
    record. This proves the new DLQ push only fires on the LAST allowed
    try (mirroring embedding.worker.embed_chunks's own proven behavior),
    using a monkeypatched `process_document` to force a real exception
    without needing to drive an entire real parse pipeline to the
    chunking stage.
    """
    monkeypatch.setattr(
        ingestion.worker,
        "process_document",
        lambda *args, **kwargs: (_ for _ in ()).throw(RuntimeError("chunking exploded")),
    )
    ctx = {
        "session_factory": session_factory,
        "s3_client": None,
        "parser_registry": None,
        "language_detector": None,
        "redis": redis_pool,
        "job_try": 1,  # not the final try yet
    }

    with pytest.raises(RuntimeError, match="chunking exploded"):
        await parse_document(
            ctx, "tenant-a", "doc-1", "rag-documents", "some/key.pdf", "application/pdf"
        )

    assert await redis_pool.llen(DLQ_KEY) == 0  # type: ignore[misc]  # not pushed yet


@pytest.mark.asyncio
async def test_parse_document_pushes_to_dlq_on_final_try(
    session_factory: sessionmaker[Session],
    redis_pool: ArqRedis,
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    monkeypatch.setattr(
        ingestion.worker,
        "process_document",
        lambda *args, **kwargs: (_ for _ in ()).throw(RuntimeError("chunking exploded")),
    )
    ctx = {
        "session_factory": session_factory,
        "s3_client": None,
        "parser_registry": None,
        "language_detector": None,
        "redis": redis_pool,
        "job_try": MAX_TRIES,  # final allowed try
    }

    with pytest.raises(RuntimeError, match="chunking exploded"):
        await parse_document(
            ctx, "tenant-a", "doc-1", "rag-documents", "some/key.pdf", "application/pdf"
        )

    assert await redis_pool.llen(DLQ_KEY) == 1  # type: ignore[misc]
    raw = await redis_pool.lpop(DLQ_KEY)  # type: ignore[misc]
    entry = json.loads(raw)
    assert entry["tenant_id"] == "tenant-a"
    assert entry["document_id"] == "doc-1"
    assert entry["bucket"] == "rag-documents"
    assert entry["key"] == "some/key.pdf"
    assert entry["mime_type"] == "application/pdf"
    assert "chunking exploded" in entry["error"]


@pytest.mark.asyncio
async def test_replay_parse_dlq_reenqueues_every_entry_as_a_real_job(
    redis_pool: ArqRedis,
) -> None:
    await redis_pool.delete(PARSE_QUEUE_NAME)
    entries = [
        {
            "tenant_id": "tenant-a",
            "document_id": "doc-1",
            "bucket": "rag-documents",
            "key": "some/key.pdf",
            "mime_type": "application/pdf",
            "error": "boom",
        },
        {
            "tenant_id": "tenant-b",
            "document_id": "doc-2",
            "bucket": "rag-documents",
            "key": "other/key.pdf",
            "mime_type": "application/pdf",
            "error": "boom",
        },
    ]
    for entry in entries:
        await redis_pool.lpush(DLQ_KEY, json.dumps(entry))  # type: ignore[misc]

    replayed = await replay_parse_dlq(redis_pool, DLQ_KEY)

    assert replayed == 2
    assert await redis_pool.llen(DLQ_KEY) == 0  # type: ignore[misc]
    # A real job landed in arq's own queue (a Redis sorted set keyed by
    # queue name, confirmed against the installed arq's own enqueue_job
    # implementation) for each replayed entry -- not just "no exception."
    assert await redis_pool.zcard(PARSE_QUEUE_NAME) == 2


@pytest.mark.asyncio
async def test_replay_parse_dlq_is_a_real_no_op_on_an_empty_queue(redis_pool: ArqRedis) -> None:
    replayed = await replay_parse_dlq(redis_pool, DLQ_KEY)
    assert replayed == 0
