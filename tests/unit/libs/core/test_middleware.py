import base64
import json

from core.middleware import REQUEST_ID_HEADER, RequestIdMiddleware, TenantContextMiddleware
from core.request_context import get_current_request_id
from fastapi import FastAPI, Request
from fastapi.testclient import TestClient


def _make_token(payload: dict[str, object]) -> str:
    raw = json.dumps(payload).encode()
    return base64.urlsafe_b64encode(raw).decode().rstrip("=")


def _build_test_app() -> FastAPI:
    test_app = FastAPI()
    test_app.add_middleware(TenantContextMiddleware)

    @test_app.get("/whoami")
    def whoami(request: Request) -> dict[str, str | None]:
        return {"tenant_id": getattr(request.state, "tenant_id", None)}

    return test_app


def test_request_with_valid_token_sets_tenant_state() -> None:
    test_client = TestClient(_build_test_app())
    token = _make_token({"tenant_id": "tenant-acme"})

    response = test_client.get("/whoami", headers={"Authorization": f"Bearer {token}"})

    assert response.status_code == 200
    assert response.json() == {"tenant_id": "tenant-acme"}


def test_request_with_invalid_token_is_rejected() -> None:
    test_client = TestClient(_build_test_app())

    response = test_client.get(
        "/whoami", headers={"Authorization": "Bearer not-valid-base64!!!"}
    )

    assert response.status_code == 401


def test_request_missing_bearer_prefix_is_rejected() -> None:
    test_client = TestClient(_build_test_app())

    response = test_client.get("/whoami", headers={"Authorization": "not-a-bearer-token"})

    assert response.status_code == 401


def test_second_tenant_gets_isolated_state() -> None:
    test_client = TestClient(_build_test_app())
    token_a = _make_token({"tenant_id": "tenant-a"})
    token_b = _make_token({"tenant_id": "tenant-b"})

    response_a = test_client.get("/whoami", headers={"Authorization": f"Bearer {token_a}"})
    response_b = test_client.get("/whoami", headers={"Authorization": f"Bearer {token_b}"})

    assert response_a.json() == {"tenant_id": "tenant-a"}
    assert response_b.json() == {"tenant_id": "tenant-b"}


def _build_request_id_test_app() -> FastAPI:
    test_app = FastAPI()
    test_app.add_middleware(RequestIdMiddleware)

    @test_app.get("/whoami")
    def whoami() -> dict[str, str | None]:
        # Read the contextvar from *inside* a handler -- proves the value
        # is genuinely available to application code via context, not just
        # stashed on the response header.
        return {"request_id": get_current_request_id()}

    return test_app


def test_request_without_a_request_id_header_gets_one_minted() -> None:
    test_client = TestClient(_build_request_id_test_app())

    response = test_client.get("/whoami")

    assert response.status_code == 200
    minted = response.json()["request_id"]
    assert minted is not None
    assert response.headers[REQUEST_ID_HEADER] == minted


def test_request_with_an_inbound_request_id_header_is_reused_not_replaced() -> None:
    test_client = TestClient(_build_request_id_test_app())

    response = test_client.get("/whoami", headers={REQUEST_ID_HEADER: "caller-supplied-id"})

    assert response.json()["request_id"] == "caller-supplied-id"
    assert response.headers[REQUEST_ID_HEADER] == "caller-supplied-id"


def test_request_id_is_cleared_after_the_request_completes() -> None:
    test_client = TestClient(_build_request_id_test_app())

    test_client.get("/whoami")

    assert get_current_request_id() is None


def test_two_requests_get_different_minted_request_ids() -> None:
    test_client = TestClient(_build_request_id_test_app())

    response_a = test_client.get("/whoami")
    response_b = test_client.get("/whoami")

    assert response_a.json()["request_id"] != response_b.json()["request_id"]
