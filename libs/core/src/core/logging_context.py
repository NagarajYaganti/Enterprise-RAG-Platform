import logging
from typing import Any

from core.request_context import get_current_request_id
from core.tenant_context import get_current_tenant_id


def log_with_context(
    logger: logging.Logger,
    level: int,
    event: str,
    *,
    tenant_id: str | None = None,
    **extra: Any,
) -> None:
    """Production-readiness fix (caught during a real audit): only 6
    `logger.*()` call sites existed in the entire codebase, and none of
    them set request_id; tenant_id was only ever attached at the 2
    call sites inside core.policy_engine itself (a prior session's fix),
    leaving 4 other real call sites (2 in embedding.worker, 2 in
    orchestrator.model_router) with neither.

    A thin wrapper, not a new logging framework: it just fills in
    request_id/tenant_id from context (core.request_context /
    core.tenant_context, both populated by the two request-scoped
    middlewares in core.middleware) so callers don't have to thread
    either value through every function signature themselves. An explicit
    `tenant_id=` kwarg (for callers that already have a real, more
    specific tenant_id in scope than whatever the ambient request context
    holds -- e.g. a worker processing a specific tenant's job outside any
    HTTP request context at all) always wins over the context value.
    """
    resolved_tenant_id = tenant_id if tenant_id is not None else get_current_tenant_id()
    logger.log(
        level,
        event,
        extra={
            "request_id": get_current_request_id(),
            "tenant_id": resolved_tenant_id,
            **extra,
        },
    )
