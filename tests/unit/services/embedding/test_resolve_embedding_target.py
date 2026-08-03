import logging
from unittest.mock import MagicMock

import embedding.worker
import pytest
from core.request_context import set_current_request_id
from core.tenant_context import set_current_tenant_id
from embedding.worker import _resolve_embedding_target


def _attach_capture_handler(logger_name: str) -> tuple[logging.Handler, list[logging.LogRecord]]:
    target_logger = logging.getLogger(logger_name)
    records: list[logging.LogRecord] = []
    handler = logging.Handler()
    handler.emit = records.append  # type: ignore[assignment]
    target_logger.addHandler(handler)
    return handler, records


def test_model_mismatch_fallback_log_carries_request_id_and_tenant_id(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    """Production-readiness regression test: this was one of 4 log call
    sites in the whole codebase missing request_id/tenant_id entirely
    (caught during a real audit). Forces the model-mismatch branch via a
    monkeypatched decide_embedding_route (deterministic, no real policy
    config coupling needed) and proves the log line now carries both.
    """
    monkeypatch.setattr(
        embedding.worker,
        "decide_embedding_route",
        lambda mime_type, language, tenant_id=None: {
            "model_id": "some-other-model",
            "model_version": "1",
            "collection_name": "chunks",
            "index_name": "chunks",
        },
    )
    handler, records = _attach_capture_handler("embedding.worker")
    set_current_request_id("req-abc123")
    set_current_tenant_id("tenant-acme")
    default_store = MagicMock()
    default_index = MagicMock()
    try:
        result = _resolve_embedding_target(
            "text/html",
            "en",
            "bound-model",
            384,
            default_store,
            default_index,
            None,
            None,
            {},
            tenant_id="tenant-acme",
        )
    finally:
        logging.getLogger("embedding.worker").removeHandler(handler)
        set_current_request_id(None)
        set_current_tenant_id(None)

    assert result == (default_store, default_index)
    mismatch_records = [
        r for r in records if r.getMessage() == "embedding_policy.model_mismatch_fallback"
    ]
    assert len(mismatch_records) == 1
    record = mismatch_records[0]
    assert record.request_id == "req-abc123"  # type: ignore[attr-defined]
    assert record.tenant_id == "tenant-acme"  # type: ignore[attr-defined]
    assert record.routed_model_id == "some-other-model"  # type: ignore[attr-defined]


def test_no_client_for_alt_collection_fallback_log_carries_request_id_and_tenant_id(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    monkeypatch.setattr(
        embedding.worker,
        "decide_embedding_route",
        lambda mime_type, language, tenant_id=None: {
            "model_id": "bound-model",
            "model_version": "1",
            "collection_name": "alt_collection",
            "index_name": "alt_index",
        },
    )
    handler, records = _attach_capture_handler("embedding.worker")
    set_current_request_id("req-xyz789")
    set_current_tenant_id("tenant-acme")
    default_store = MagicMock()
    default_index = MagicMock()
    try:
        result = _resolve_embedding_target(
            "text/html",
            "en",
            "bound-model",
            384,
            default_store,
            default_index,
            None,  # no qdrant_client
            None,  # no opensearch_client
            {},
            tenant_id="tenant-acme",
        )
    finally:
        logging.getLogger("embedding.worker").removeHandler(handler)
        set_current_request_id(None)
        set_current_tenant_id(None)

    assert result == (default_store, default_index)
    fallback_records = [
        r
        for r in records
        if r.getMessage() == "embedding_policy.no_client_for_alt_collection_fallback"
    ]
    assert len(fallback_records) == 1
    record = fallback_records[0]
    assert record.request_id == "req-xyz789"  # type: ignore[attr-defined]
    assert record.tenant_id == "tenant-acme"  # type: ignore[attr-defined]
    assert record.collection_name == "alt_collection"  # type: ignore[attr-defined]
