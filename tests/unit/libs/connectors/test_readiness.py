from unittest.mock import MagicMock

import pytest
from connectors.postgres.session import get_engine
from connectors.readiness import (
    check_opensearch,
    check_postgres,
    check_qdrant,
    check_redis,
    check_s3,
)
from opensearchpy import OpenSearch
from qdrant_client import QdrantClient

DATABASE_URL = "postgresql+psycopg://rag:rag@localhost:5432/rag_platform"


def test_check_postgres_is_ready_against_the_real_database() -> None:
    engine = get_engine(DATABASE_URL)
    ready, error = check_postgres(engine)
    assert ready is True
    assert error is None


def test_check_postgres_reports_not_ready_on_a_real_connection_failure() -> None:
    # A real, unreachable port -- not mocked -- proves the check surfaces a
    # genuine connection failure, not just a happy-path smoke test.
    engine = get_engine("postgresql+psycopg://rag:rag@localhost:1/rag_platform")
    ready, error = check_postgres(engine)
    assert ready is False
    assert error is not None


def test_check_qdrant_is_ready_against_the_real_cluster() -> None:
    client = QdrantClient(url="http://localhost:6333")
    ready, error = check_qdrant(client)
    assert ready is True
    assert error is None


def test_check_qdrant_reports_not_ready_on_a_real_connection_failure() -> None:
    client = QdrantClient(url="http://localhost:1", timeout=1)
    ready, error = check_qdrant(client)
    assert ready is False
    assert error is not None


def test_check_opensearch_is_ready_against_the_real_cluster() -> None:
    client = OpenSearch(
        hosts=[{"host": "localhost", "port": 9200}], use_ssl=False, verify_certs=False
    )
    ready, error = check_opensearch(client)
    assert ready is True
    assert error is None


def test_check_opensearch_reports_not_ready_when_ping_returns_false() -> None:
    client = MagicMock(spec=OpenSearch)
    client.ping.return_value = False
    ready, error = check_opensearch(client)
    assert ready is False
    assert error == "ping returned false"


@pytest.mark.asyncio
async def test_check_redis_is_ready_against_the_real_instance() -> None:
    from arq import create_pool
    from arq.connections import RedisSettings

    pool = await create_pool(RedisSettings(host="localhost", port=6379))
    ready, error = await check_redis(pool)
    assert ready is True
    assert error is None
    await pool.aclose()


@pytest.mark.asyncio
async def test_check_redis_reports_not_ready_on_a_real_connection_failure() -> None:
    from arq import ArqRedis

    unreachable = ArqRedis(host="localhost", port=1, socket_connect_timeout=1)
    ready, error = await check_redis(unreachable)
    assert ready is False
    assert error is not None


def test_check_s3_is_ready_when_the_bucket_call_succeeds() -> None:
    client = MagicMock()
    client.head_bucket.return_value = {}
    ready, error = check_s3(client, "rag-documents")
    assert ready is True
    assert error is None
    client.head_bucket.assert_called_once_with(Bucket="rag-documents")


def test_check_s3_reports_not_ready_when_the_bucket_call_fails() -> None:
    client = MagicMock()
    client.head_bucket.side_effect = RuntimeError("bucket not found")
    ready, error = check_s3(client, "rag-documents")
    assert ready is False
    assert error == "bucket not found"
