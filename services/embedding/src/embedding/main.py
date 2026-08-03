from collections.abc import AsyncIterator
from contextlib import asynccontextmanager

from connectors.keyword.client import get_opensearch_client
from connectors.postgres.session import get_engine
from connectors.readiness import check_opensearch, check_postgres, check_qdrant, check_redis
from connectors.vectorstores.client import get_qdrant_client
from core.middleware import RequestIdMiddleware, TenantContextMiddleware
from fastapi import FastAPI, Request, Response
from fastapi.responses import JSONResponse
from prometheus_client import CONTENT_TYPE_LATEST, REGISTRY, generate_latest
from starlette.concurrency import run_in_threadpool

from embedding.queue import get_redis_pool


@asynccontextmanager
async def lifespan(app: FastAPI) -> AsyncIterator[None]:
    """This FastAPI app is a thin sidecar (health/metrics/readiness) next
    to the real work, which happens in the separate `embedding.worker`
    arq process -- it owns no vector-store/keyword-index business logic
    of its own. These clients exist ONLY to answer `/ready` truthfully
    for THIS process/pod's own network path to each real dependency the
    worker also needs, not to duplicate the worker's own client lifecycle.
    """
    app.state.engine = get_engine()
    app.state.qdrant_client = get_qdrant_client()
    app.state.opensearch_client = get_opensearch_client()
    app.state.redis_pool = await get_redis_pool()
    yield
    # Production-readiness fix (caught during a real audit): shutdown
    # previously only closed the Redis pool -- the other three clients
    # were never released, leaking connections on every real
    # restart/redeploy instead of a clean handoff.
    await app.state.redis_pool.aclose()
    app.state.engine.dispose()
    app.state.qdrant_client.close()
    app.state.opensearch_client.close()


app = FastAPI(title="rag-platform-embedding", lifespan=lifespan)
app.add_middleware(TenantContextMiddleware)
# Added after TenantContextMiddleware so it wraps outermost (Starlette's
# add_middleware prepends -- confirmed against the installed Starlette),
# giving every request a request_id even ones TenantContextMiddleware
# itself rejects.
app.add_middleware(RequestIdMiddleware)


@app.get("/health")
def health() -> dict[str, str]:
    return {"status": "ok"}


@app.get("/ready")
async def ready(request: Request) -> Response:
    """Production-readiness fix (caught during a real audit): `/health`
    was a liveness-only, dependency-blind check identical across all 5
    services -- no readiness probe existed anywhere. See ingestion.main
    .ready's own docstring for the full rationale.
    """
    postgres_ready, postgres_error = await run_in_threadpool(
        check_postgres, request.app.state.engine
    )
    qdrant_ready, qdrant_error = await run_in_threadpool(
        check_qdrant, request.app.state.qdrant_client
    )
    opensearch_ready, opensearch_error = await run_in_threadpool(
        check_opensearch, request.app.state.opensearch_client
    )
    redis_ready, redis_error = await check_redis(request.app.state.redis_pool)

    checks = {
        "postgres": {"ready": postgres_ready, "error": postgres_error},
        "qdrant": {"ready": qdrant_ready, "error": qdrant_error},
        "opensearch": {"ready": opensearch_ready, "error": opensearch_error},
        "redis": {"ready": redis_ready, "error": redis_error},
    }
    all_ready = postgres_ready and qdrant_ready and opensearch_ready and redis_ready
    return JSONResponse(
        content={"status": "ready" if all_ready else "not_ready", "checks": checks},
        status_code=200 if all_ready else 503,
    )


@app.get("/metrics")
def metrics() -> Response:
    return Response(content=generate_latest(REGISTRY), media_type=CONTENT_TYPE_LATEST)
