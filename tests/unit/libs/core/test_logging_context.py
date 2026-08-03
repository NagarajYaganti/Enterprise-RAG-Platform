import logging

from core.logging_context import log_with_context
from core.request_context import set_current_request_id
from core.tenant_context import set_current_tenant_id
from observability.logging import get_json_logger


def _attach_capture_handler(logger_name: str) -> tuple[logging.Handler, list[logging.LogRecord]]:
    target_logger = logging.getLogger(logger_name)
    records: list[logging.LogRecord] = []
    handler = logging.Handler()
    handler.emit = records.append  # type: ignore[assignment]
    target_logger.addHandler(handler)
    return handler, records


def test_log_with_context_attaches_request_id_and_tenant_id_from_context() -> None:
    logger = get_json_logger("test_logging_context.a")
    handler, records = _attach_capture_handler(logger.name)
    set_current_request_id("req-123")
    set_current_tenant_id("tenant-acme")
    try:
        log_with_context(logger, logging.INFO, "some.event", model_id="gpt-5.6-luna")
    finally:
        logger.removeHandler(handler)
        set_current_request_id(None)
        set_current_tenant_id(None)

    assert len(records) == 1
    record = records[0]
    assert record.request_id == "req-123"  # type: ignore[attr-defined]
    assert record.tenant_id == "tenant-acme"  # type: ignore[attr-defined]
    assert record.model_id == "gpt-5.6-luna"  # type: ignore[attr-defined]


def test_log_with_context_defaults_to_none_when_no_context_is_set() -> None:
    logger = get_json_logger("test_logging_context.b")
    handler, records = _attach_capture_handler(logger.name)
    try:
        log_with_context(logger, logging.INFO, "some.event")
    finally:
        logger.removeHandler(handler)

    assert records[0].request_id is None  # type: ignore[attr-defined]
    assert records[0].tenant_id is None  # type: ignore[attr-defined]


def test_log_with_context_explicit_tenant_id_wins_over_ambient_context() -> None:
    """A worker processing a specific tenant's job outside any HTTP request
    context (no TenantContextMiddleware has run) has a real, more specific
    tenant_id in scope than whatever the ambient context var holds --
    proves the explicit kwarg always wins.
    """
    logger = get_json_logger("test_logging_context.c")
    handler, records = _attach_capture_handler(logger.name)
    set_current_tenant_id("tenant-from-context")
    try:
        log_with_context(logger, logging.INFO, "some.event", tenant_id="tenant-from-arg")
    finally:
        logger.removeHandler(handler)
        set_current_tenant_id(None)

    assert records[0].tenant_id == "tenant-from-arg"  # type: ignore[attr-defined]
