from core.request_context import get_current_request_id, set_current_request_id


def test_contextvar_roundtrip() -> None:
    assert get_current_request_id() is None
    set_current_request_id("req-123")
    assert get_current_request_id() == "req-123"
    set_current_request_id(None)
