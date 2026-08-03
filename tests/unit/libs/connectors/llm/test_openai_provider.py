from unittest.mock import MagicMock

import httpx
import openai
import pytest
from connectors.llm.openai_provider import OpenAIChatProvider
from core.circuit_breaker import CircuitBreakerOpenError


def _mock_completion(text: str) -> MagicMock:
    response = MagicMock()
    response.choices = [MagicMock(message=MagicMock(content=text))]
    response.usage = MagicMock(prompt_tokens=10, completion_tokens=5, total_tokens=15)
    return response


def test_generate_returns_completion_from_response() -> None:
    provider = OpenAIChatProvider(api_key="fake-key")
    provider._client.chat.completions.create = MagicMock(  # type: ignore[method-assign]
        return_value=_mock_completion("rewritten query")
    )

    completion = provider.generate(
        [{"role": "user", "content": "hi"}],
        "gpt-5.6-luna",
        {"tenant_id": "tenant-acme"},
    )

    assert completion.tenant_id == "tenant-acme"
    assert completion.model_id == "gpt-5.6-luna"
    assert completion.text == "rewritten query"
    assert completion.usage == {"prompt_tokens": 10, "completion_tokens": 5, "total_tokens": 15}
    provider._client.chat.completions.create.assert_called_once_with(
        messages=[{"role": "user", "content": "hi"}], model="gpt-5.6-luna", temperature=0.0
    )


def test_base_url_defaults_to_none_unchanged_from_phase3() -> None:
    provider = OpenAIChatProvider(api_key="fake-key")
    assert provider._client.base_url is not None  # SDK fills in its own default


def test_base_url_is_passed_through_for_self_hosted_openai_compatible_endpoints() -> None:
    provider = OpenAIChatProvider(api_key="fake-key", base_url="http://localhost:8000/v1")
    # The SDK normalizes base_url with a trailing slash — verified against
    # the real installed client, not assumed.
    assert str(provider._client.base_url) == "http://localhost:8000/v1/"


def test_generate_raises_when_tenant_id_missing_from_params() -> None:
    provider = OpenAIChatProvider(api_key="fake-key")

    with pytest.raises(ValueError, match="tenant_id"):
        provider.generate([{"role": "user", "content": "hi"}], "gpt-5.6-luna", {})


def test_generate_retries_on_rate_limit_then_succeeds() -> None:
    provider = OpenAIChatProvider(api_key="fake-key")

    request = httpx.Request("POST", "https://api.openai.com/v1/chat/completions")
    body = {"error": {"message": "rate limited"}}
    response = httpx.Response(status_code=429, request=request, json=body)
    rate_limit_error = openai.RateLimitError(message="rate limited", response=response, body=body)

    provider._client.chat.completions.create = MagicMock(  # type: ignore[method-assign]
        side_effect=[rate_limit_error, _mock_completion("ok")]
    )

    completion = provider.generate(
        [{"role": "user", "content": "hi"}], "gpt-5.6-luna", {"tenant_id": "tenant-acme"}
    )

    assert completion.text == "ok"
    assert provider._client.chat.completions.create.call_count == 2


def test_client_defaults_to_an_explicit_thirty_second_timeout() -> None:
    provider = OpenAIChatProvider(api_key="fake-key")
    assert provider._client.timeout == 30.0


def test_client_timeout_is_configurable() -> None:
    provider = OpenAIChatProvider(api_key="fake-key", timeout=5.0)
    assert provider._client.timeout == 5.0


def test_generate_retries_on_connection_error_then_succeeds() -> None:
    provider = OpenAIChatProvider(api_key="fake-key")

    request = httpx.Request("POST", "https://api.openai.com/v1/chat/completions")
    connection_error = openai.APIConnectionError(request=request)

    provider._client.chat.completions.create = MagicMock(  # type: ignore[method-assign]
        side_effect=[connection_error, _mock_completion("ok")]
    )

    completion = provider.generate(
        [{"role": "user", "content": "hi"}], "gpt-5.6-luna", {"tenant_id": "tenant-acme"}
    )

    assert completion.text == "ok"
    assert provider._client.chat.completions.create.call_count == 2


def test_generate_opens_the_circuit_after_repeated_failures_then_rejects_fast() -> None:
    provider = OpenAIChatProvider(api_key="fake-key")
    # A non-retryable error (not in the tenacity retry tuple) fails
    # immediately -- each call counts as exactly one breaker failure, so 5
    # calls trip the default failure_threshold=5.
    provider._client.chat.completions.create = MagicMock(  # type: ignore[method-assign]
        side_effect=RuntimeError("downstream is down")
    )

    for _ in range(5):
        with pytest.raises(RuntimeError):
            provider.generate(
                [{"role": "user", "content": "hi"}], "gpt-5.6-luna", {"tenant_id": "tenant-acme"}
            )

    assert provider._client.chat.completions.create.call_count == 5

    # The circuit is now open -- the 6th call must be rejected WITHOUT
    # invoking the SDK client at all.
    with pytest.raises(CircuitBreakerOpenError):
        provider.generate(
            [{"role": "user", "content": "hi"}], "gpt-5.6-luna", {"tenant_id": "tenant-acme"}
        )
    assert provider._client.chat.completions.create.call_count == 5


def test_generate_retries_on_internal_server_error_then_succeeds() -> None:
    provider = OpenAIChatProvider(api_key="fake-key")

    request = httpx.Request("POST", "https://api.openai.com/v1/chat/completions")
    body = {"error": {"message": "internal error"}}
    response = httpx.Response(status_code=500, request=request, json=body)
    server_error = openai.InternalServerError(
        message="internal error", response=response, body=body
    )

    provider._client.chat.completions.create = MagicMock(  # type: ignore[method-assign]
        side_effect=[server_error, _mock_completion("ok")]
    )

    completion = provider.generate(
        [{"role": "user", "content": "hi"}], "gpt-5.6-luna", {"tenant_id": "tenant-acme"}
    )

    assert completion.text == "ok"
    assert provider._client.chat.completions.create.call_count == 2
