from collections.abc import Generator

import pytest
from fastapi.testclient import TestClient
from orchestrator.main import app


@pytest.fixture(scope="module")
def client() -> Generator[TestClient, None, None]:
    # Module-scoped: the real lifespan loads real embedding/reranker/PII
    # models and ensures the Qdrant collections / OpenSearch index exist —
    # amortize that cost across this file's tests rather than repeating it.
    with TestClient(app) as c:
        yield c


def test_health_does_not_require_auth(client: TestClient) -> None:
    response = client.get("/health")
    assert response.status_code == 200
    assert response.json() == {"status": "ok"}


def test_metrics_does_not_require_auth(client: TestClient) -> None:
    response = client.get("/metrics")
    assert response.status_code == 200
    assert "text/plain" in response.headers["content-type"]


def test_ready_does_not_require_auth_and_reports_200_when_dependencies_are_up(
    client: TestClient,
) -> None:
    response = client.get("/ready")
    assert response.status_code == 200
    body = response.json()
    assert body["status"] == "ready"
    assert body["checks"]["postgres"]["ready"] is True
    assert body["checks"]["qdrant"]["ready"] is True
    assert body["checks"]["opensearch"]["ready"] is True


def test_ready_reports_503_when_opensearch_is_unreachable(
    client: TestClient, monkeypatch: pytest.MonkeyPatch
) -> None:
    import orchestrator.main

    monkeypatch.setattr(
        orchestrator.main, "check_opensearch", lambda client: (False, "connection refused")
    )

    response = client.get("/ready")

    assert response.status_code == 503
    body = response.json()
    assert body["status"] == "not_ready"
    assert body["checks"]["opensearch"] == {"ready": False, "error": "connection refused"}
    assert body["checks"]["postgres"]["ready"] is True
