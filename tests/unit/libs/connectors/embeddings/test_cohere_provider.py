from unittest.mock import MagicMock

import cohere
import pytest
from connectors.embeddings.cohere_provider import CohereEmbeddingProvider
from core.circuit_breaker import CircuitBreakerOpenError


def test_embed_returns_vectors_from_response() -> None:
    provider = CohereEmbeddingProvider(api_key="fake-key")

    mock_response = MagicMock()
    mock_response.embeddings.float_ = [[0.1, 0.2, 0.3], [0.4, 0.5, 0.6]]
    provider._client.embed = MagicMock(return_value=mock_response)  # type: ignore[method-assign]

    result = provider.embed(["hello", "world"], "embed-v4.0")

    assert result == [[0.1, 0.2, 0.3], [0.4, 0.5, 0.6]]
    provider._client.embed.assert_called_once_with(
        model="embed-v4.0",
        texts=["hello", "world"],
        input_type="search_document",
        embedding_types=["float"],
    )


def test_embed_retries_on_rate_limit_then_succeeds() -> None:
    provider = CohereEmbeddingProvider(api_key="fake-key")

    mock_response = MagicMock()
    mock_response.embeddings.float_ = [[0.1, 0.2, 0.3]]

    rate_limit_error = cohere.TooManyRequestsError(body={"message": "rate limited"})

    provider._client.embed = MagicMock(  # type: ignore[method-assign]
        side_effect=[rate_limit_error, mock_response]
    )

    result = provider.embed(["hello"], "embed-v4.0")

    assert result == [[0.1, 0.2, 0.3]]
    assert provider._client.embed.call_count == 2


def test_client_defaults_to_an_explicit_thirty_second_timeout() -> None:
    provider = CohereEmbeddingProvider(api_key="fake-key")
    # timeout lives on the SDK's internal client wrapper, not a public
    # attribute on ClientV2 itself — confirmed via the installed SDK.
    assert provider._client._client_wrapper.get_timeout() == 30.0


def test_embed_retries_on_internal_server_error_then_succeeds() -> None:
    provider = CohereEmbeddingProvider(api_key="fake-key")

    mock_response = MagicMock()
    mock_response.embeddings.float_ = [[0.1, 0.2, 0.3]]

    server_error = cohere.InternalServerError(body={"message": "internal error"})

    provider._client.embed = MagicMock(  # type: ignore[method-assign]
        side_effect=[server_error, mock_response]
    )

    result = provider.embed(["hello"], "embed-v4.0")

    assert result == [[0.1, 0.2, 0.3]]
    assert provider._client.embed.call_count == 2


def test_embed_opens_the_circuit_after_repeated_failures_then_rejects_fast() -> None:
    provider = CohereEmbeddingProvider(api_key="fake-key")
    provider._client.embed = MagicMock(  # type: ignore[method-assign]
        side_effect=RuntimeError("downstream is down")
    )

    for _ in range(5):
        with pytest.raises(RuntimeError):
            provider.embed(["hello"], "embed-v4.0")

    assert provider._client.embed.call_count == 5

    with pytest.raises(CircuitBreakerOpenError):
        provider.embed(["hello"], "embed-v4.0")
    assert provider._client.embed.call_count == 5


def test_embed_retries_on_service_unavailable_then_succeeds() -> None:
    provider = CohereEmbeddingProvider(api_key="fake-key")

    mock_response = MagicMock()
    mock_response.embeddings.float_ = [[0.1, 0.2, 0.3]]

    unavailable_error = cohere.ServiceUnavailableError(body={"message": "unavailable"})

    provider._client.embed = MagicMock(  # type: ignore[method-assign]
        side_effect=[unavailable_error, mock_response]
    )

    result = provider.embed(["hello"], "embed-v4.0")

    assert result == [[0.1, 0.2, 0.3]]
    assert provider._client.embed.call_count == 2
