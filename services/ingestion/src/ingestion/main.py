from collections.abc import AsyncIterator
from contextlib import asynccontextmanager

from connectors.readiness import check_postgres, check_redis, check_s3
from core.middleware import RequestIdMiddleware, TenantContextMiddleware
from fastapi import FastAPI, Request, Response
from fastapi.responses import JSONResponse
from prometheus_client import CONTENT_TYPE_LATEST, REGISTRY, generate_latest
from starlette.concurrency import run_in_threadpool

from ingestion.api import _engine, _s3_client, _storage_settings, router, sync_router
from ingestion.queue import get_redis_pool
from ingestion.storage import ensure_bucket


@asynccontextmanager
async def lifespan(app: FastAPI) -> AsyncIterator[None]:
    ensure_bucket(_s3_client, _storage_settings.s3_bucket)
    app.state.redis_pool = await get_redis_pool()
    yield
    # Production-readiness fix (caught during a real audit): shutdown
    # previously only closed the Redis pool -- the Postgres engine and S3
    # client were never released, leaking connections on every real
    # restart/redeploy instead of a clean handoff.
    await app.state.redis_pool.aclose()
    _engine.dispose()
    _s3_client.close()  # type: ignore[attr-defined]


app = FastAPI(title="rag-platform-ingestion", lifespan=lifespan)
app.add_middleware(TenantContextMiddleware)
# Added after TenantContextMiddleware so it wraps outermost (Starlette's
# add_middleware prepends -- confirmed against the installed Starlette),
# giving every request a request_id even ones TenantContextMiddleware
# itself rejects.
app.add_middleware(RequestIdMiddleware)
app.include_router(router)
app.include_router(sync_router)


@app.get("/health")
def health() -> dict[str, str]:
    return {"status": "ok"}


@app.get("/ready")
async def ready(request: Request) -> Response:
    """Production-readiness fix (caught during a real audit): `/health`
    was a liveness-only, dependency-blind check identical across all 5
    services -- no readiness probe existed anywhere. Pings this process's
    own already-constructed Postgres/S3/Redis clients (never opens new
    connections) so an orchestrator (k8s, compose healthcheck, etc.) can
    tell "process is up" (/health) apart from "process can actually serve
    real requests" (/ready) -- this service specifically needs all three
    to accept an upload.
    """
    postgres_ready, postgres_error = await run_in_threadpool(check_postgres, _engine)
    s3_ready, s3_error = await run_in_threadpool(
        check_s3, _s3_client, _storage_settings.s3_bucket
    )
    redis_ready, redis_error = await check_redis(request.app.state.redis_pool)

    checks = {
        "postgres": {"ready": postgres_ready, "error": postgres_error},
        "s3": {"ready": s3_ready, "error": s3_error},
        "redis": {"ready": redis_ready, "error": redis_error},
    }
    all_ready = postgres_ready and s3_ready and redis_ready
    return JSONResponse(
        content={"status": "ready" if all_ready else "not_ready", "checks": checks},
        status_code=200 if all_ready else 503,
    )


@app.get("/metrics")
def metrics() -> Response:
    return Response(content=generate_latest(REGISTRY), media_type=CONTENT_TYPE_LATEST)
