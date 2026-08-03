from contextvars import ContextVar

# Same ContextVar-per-request pattern as core.tenant_context's own
# _tenant_id_var -- request-scoped, not thread-local, so it works correctly
# under FastAPI/Starlette's async request handling (a plain thread-local
# would leak across concurrently-handled requests on the same event loop).
_request_id_var: ContextVar[str | None] = ContextVar("request_id", default=None)


def get_current_request_id() -> str | None:
    return _request_id_var.get()


def set_current_request_id(request_id: str | None) -> None:
    _request_id_var.set(request_id)
