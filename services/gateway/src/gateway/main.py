from core.middleware import RequestIdMiddleware, TenantContextMiddleware
from fastapi import FastAPI, Response
from prometheus_client import CONTENT_TYPE_LATEST, REGISTRY, generate_latest

app = FastAPI(title="rag-platform-gateway")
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
def ready() -> dict[str, object]:
    """This service doesn't yet route to any downstream service or hold
    any real dependency of its own (a prior, user-confirmed scope
    decision -- services/gateway still doesn't route). A real /ready
    (matching every other service's dependency-pinging one) would have
    nothing to actually check; returning 200 unconditionally here is
    honest, not a stub disguised as a real check -- it will need to
    change to real downstream checks once routing exists.
    """
    return {"status": "ready", "checks": {}}


@app.get("/metrics")
def metrics() -> Response:
    return Response(content=generate_latest(REGISTRY), media_type=CONTENT_TYPE_LATEST)
