import embedding.main
import pytest
from embedding.main import app
from fastapi.testclient import TestClient

client = TestClient(app)


def test_health_does_not_require_auth() -> None:
    response = client.get("/health")
    assert response.status_code == 200
    assert response.json() == {"status": "ok"}


def test_metrics_does_not_require_auth() -> None:
    response = client.get("/metrics")
    assert response.status_code == 200
    assert "text/plain" in response.headers["content-type"]


def test_ready_reports_200_when_all_real_dependencies_are_reachable() -> None:
    with TestClient(app) as lifespan_client:
        response = lifespan_client.get("/ready")

    assert response.status_code == 200
    body = response.json()
    assert body["status"] == "ready"
    assert body["checks"]["postgres"]["ready"] is True
    assert body["checks"]["qdrant"]["ready"] is True
    assert body["checks"]["opensearch"]["ready"] is True
    assert body["checks"]["redis"]["ready"] is True


def test_ready_reports_503_when_qdrant_is_unreachable(monkeypatch: pytest.MonkeyPatch) -> None:
    monkeypatch.setattr(
        embedding.main, "check_qdrant", lambda client: (False, "connection refused")
    )

    with TestClient(app) as lifespan_client:
        response = lifespan_client.get("/ready")

    assert response.status_code == 503
    body = response.json()
    assert body["status"] == "not_ready"
    assert body["checks"]["qdrant"] == {"ready": False, "error": "connection refused"}
    assert body["checks"]["postgres"]["ready"] is True
