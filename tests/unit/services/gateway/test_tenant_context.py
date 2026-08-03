from fastapi.testclient import TestClient
from gateway.main import app

client = TestClient(app)


def test_health_does_not_require_auth() -> None:
    response = client.get("/health")
    assert response.status_code == 200
    assert response.json() == {"status": "ok"}


def test_metrics_does_not_require_auth() -> None:
    response = client.get("/metrics")
    assert response.status_code == 200
    assert "text/plain" in response.headers["content-type"]


def test_response_carries_a_real_request_id_header() -> None:
    """Production-readiness regression test, against the REAL app (both
    middlewares wired exactly as they run in production, not a synthetic
    test app): request_id had zero producers anywhere before this --
    proves RequestIdMiddleware is actually registered and working
    end-to-end on this service, not just unit-tested in isolation.
    """
    response = client.get("/health")
    assert response.headers["x-request-id"]


def test_two_requests_without_an_inbound_request_id_get_different_ids() -> None:
    response_a = client.get("/health")
    response_b = client.get("/health")
    assert response_a.headers["x-request-id"] != response_b.headers["x-request-id"]


def test_an_inbound_request_id_header_is_echoed_back_unchanged() -> None:
    response = client.get("/health", headers={"x-request-id": "caller-supplied-id"})
    assert response.headers["x-request-id"] == "caller-supplied-id"


def test_ready_does_not_require_auth() -> None:
    response = client.get("/ready")
    assert response.status_code == 200
    assert response.json() == {"status": "ready", "checks": {}}
