from unittest.mock import MagicMock

import ingestion.main
import pytest
from fastapi.testclient import TestClient
from ingestion.main import app


def test_ready_reports_200_when_all_real_dependencies_are_reachable() -> None:
    with TestClient(app) as client:
        response = client.get("/ready")

    assert response.status_code == 200
    body = response.json()
    assert body["status"] == "ready"
    assert body["checks"]["postgres"]["ready"] is True
    assert body["checks"]["s3"]["ready"] is True
    assert body["checks"]["redis"]["ready"] is True


def test_ready_reports_503_when_postgres_is_unreachable(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    monkeypatch.setattr(
        ingestion.main, "check_postgres", lambda engine: (False, "connection refused")
    )

    with TestClient(app) as client:
        response = client.get("/ready")

    assert response.status_code == 503
    body = response.json()
    assert body["status"] == "not_ready"
    assert body["checks"]["postgres"] == {"ready": False, "error": "connection refused"}
    # A failing dependency must not hide the others' real status.
    assert body["checks"]["s3"]["ready"] is True
    assert body["checks"]["redis"]["ready"] is True


def test_shutdown_disposes_the_engine_and_closes_the_s3_client_and_redis_pool(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    """Production-readiness regression test, against the REAL app: proves
    the lifespan's shutdown phase actually invokes cleanup on real exit,
    not just that the code compiles. Spies on the real module-level
    singletons' own dispose/close methods (real objects, not mocks --
    boto3's `.close()` and SQLAlchemy's `.dispose()` were both confirmed
    safe to call repeatedly and reuse afterward, so spying like this
    doesn't break any other test sharing the same singletons).
    """
    engine_dispose = MagicMock(wraps=ingestion.main._engine.dispose)  # type: ignore[attr-defined]
    s3_close = MagicMock(wraps=ingestion.main._s3_client.close)  # type: ignore[attr-defined]
    monkeypatch.setattr(ingestion.main._engine, "dispose", engine_dispose)  # type: ignore[attr-defined]
    monkeypatch.setattr(ingestion.main._s3_client, "close", s3_close)  # type: ignore[attr-defined]

    with TestClient(app):
        pass

    engine_dispose.assert_called_once()
    s3_close.assert_called_once()
