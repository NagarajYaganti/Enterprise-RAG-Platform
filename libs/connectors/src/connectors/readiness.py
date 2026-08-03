"""Real dependency-ping helpers for each service's `/ready` endpoint.

Production-readiness fix (caught during a real audit): `/health` across
all 5 services was a liveness-only, identical, dependency-blind check --
`return {"status": "ok"}` regardless of whether Postgres/Qdrant/
OpenSearch/Redis/S3 were actually reachable. No readiness probe existed
at all. Each function here makes one real, cheap call against an
already-constructed client (never opens a new connection of its own) and
returns (is_ready, error_message) rather than raising -- a single
`/ready` handler checking several dependencies must not let the first
failure hide the rest.
"""

from typing import Any

from arq import ArqRedis
from opensearchpy import OpenSearch
from qdrant_client import QdrantClient
from sqlalchemy import Engine, text


def check_postgres(engine: Engine) -> tuple[bool, str | None]:
    try:
        with engine.connect() as conn:
            conn.execute(text("SELECT 1"))
        return True, None
    except Exception as exc:  # noqa: BLE001
        return False, str(exc)


def check_qdrant(client: QdrantClient) -> tuple[bool, str | None]:
    try:
        client.get_collections()
        return True, None
    except Exception as exc:  # noqa: BLE001
        return False, str(exc)


def check_opensearch(client: OpenSearch) -> tuple[bool, str | None]:
    try:
        if not client.ping():
            return False, "ping returned false"
        return True, None
    except Exception as exc:  # noqa: BLE001
        return False, str(exc)


async def check_redis(redis_pool: ArqRedis) -> tuple[bool, str | None]:
    try:
        await redis_pool.ping()
        return True, None
    except Exception as exc:  # noqa: BLE001
        return False, str(exc)


def check_s3(client: Any, bucket: str) -> tuple[bool, str | None]:
    try:
        client.head_bucket(Bucket=bucket)
        return True, None
    except Exception as exc:  # noqa: BLE001
        return False, str(exc)
