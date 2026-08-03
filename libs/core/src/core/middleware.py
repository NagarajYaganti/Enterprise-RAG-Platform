import uuid
from collections.abc import Awaitable, Callable

from fastapi import Request, Response
from starlette.middleware.base import BaseHTTPMiddleware

from core.request_context import set_current_request_id
from core.tenant_context import decode_stub_token, set_current_tenant_id

RequestResponseEndpoint = Callable[[Request], Awaitable[Response]]

EXEMPT_PATHS = frozenset({"/health", "/metrics", "/ready"})

REQUEST_ID_HEADER = "x-request-id"


class RequestIdMiddleware(BaseHTTPMiddleware):
    """Production-readiness fix (caught during a real audit): request_id
    had zero producers anywhere in the codebase -- `observability.logging
    .JSONFormatter` already reads a top-level "request_id" field from every
    log line's `extra`, but nothing ever set it, so it was always null.

    Registered OUTERMOST (added after TenantContextMiddleware in every
    service's main.py -- Starlette's own `add_middleware` prepends, so the
    LAST-added middleware wraps everyone else, confirmed against the
    installed Starlette): a request_id exists even for requests that
    TenantContextMiddleware itself rejects (missing/invalid bearer token),
    so those 401 responses are still correlatable via request_id, unlike
    tenant_id which genuinely doesn't exist yet at that point.

    Reuses an inbound `X-Request-Id` header when the caller/an upstream
    gateway already supplied one (a real, common reverse-proxy convention,
    not invented here) rather than always minting a fresh one -- lets a
    single request keep the same id across service hops. Echoes it back on
    the response so a caller can correlate their own logs with this
    service's, same rationale as the header being read on the way in.
    """

    async def dispatch(self, request: Request, call_next: RequestResponseEndpoint) -> Response:
        request_id = request.headers.get(REQUEST_ID_HEADER) or str(uuid.uuid4())
        request.state.request_id = request_id
        set_current_request_id(request_id)
        try:
            response = await call_next(request)
        finally:
            set_current_request_id(None)
        response.headers[REQUEST_ID_HEADER] = request_id
        return response


class TenantContextMiddleware(BaseHTTPMiddleware):
    """INSECURE STUB — extracts tenant_id from an unsigned bearer token.
    No signature verification. Replaced by real OIDC/JWT validation in Phase 5.

    Shared across services (relocated here from services/gateway in Phase 1
    so services/ingestion can reuse it without duplicating the stub).
    """

    async def dispatch(self, request: Request, call_next: RequestResponseEndpoint) -> Response:
        if request.url.path in EXEMPT_PATHS:
            return await call_next(request)

        auth_header = request.headers.get("authorization", "")
        if not auth_header.lower().startswith("bearer "):
            return Response(content="missing bearer token", status_code=401)

        token = auth_header.split(" ", 1)[1]
        tenant_id = decode_stub_token(token)
        if tenant_id is None:
            return Response(content="invalid token", status_code=401)

        request.state.tenant_id = tenant_id
        set_current_tenant_id(tenant_id)
        try:
            response = await call_next(request)
        finally:
            set_current_tenant_id(None)
        return response
