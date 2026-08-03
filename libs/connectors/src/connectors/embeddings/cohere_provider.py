import cohere
from core.circuit_breaker import CircuitBreaker
from core.interfaces import EmbeddingProvider
from core.models import Vector
from tenacity import retry, retry_if_exception_type, stop_after_attempt, wait_exponential


class CohereEmbeddingProvider(EmbeddingProvider):
    """EmbeddingProvider adapter for Cohere, gated behind an API key.

    Two-layer retry, same rationale as OpenAIEmbeddingProvider: the SDK
    retries transient errors internally; the outer tenacity retry is a
    separate app-level budget for cohere.TooManyRequestsError specifically.

    Production-readiness fixes (caught during a real audit): an explicit
    `timeout` (the installed SDK's `ClientV2.__init__` defaults this to
    `None`, i.e. no timeout at all -- confirmed via `inspect.signature`;
    30s here is a stated ASSUMPTION, not a specific SLA), and the retry
    now also catches `cohere.InternalServerError` (5xx),
    `cohere.ServiceUnavailableError` (503), and `cohere.GatewayTimeoutError`
    (504) -- all real subclasses of `cohere.core.api_error.ApiError`,
    confirmed against the installed SDK -- genuinely transient conditions,
    not `BadRequestError`/`UnauthorizedError`/etc., which retrying would
    never fix. Cohere's SDK has no distinct connection/timeout exception
    class of its own (unlike openai/anthropic); those surface as raw
    `httpx` exceptions, out of scope for this app-level retry layer.

    Production-readiness fix: a `CircuitBreaker` (core.circuit_breaker)
    wraps the retry-decorated call, tripping only once the retry budget
    above is fully exhausted.
    """

    def __init__(self, api_key: str, sdk_max_retries: int = 2, timeout: float = 30.0) -> None:
        self._client = cohere.ClientV2(
            api_key=api_key, max_retries=sdk_max_retries, timeout=timeout
        )
        self._breaker = CircuitBreaker("embeddings:cohere")

    def embed(self, texts: list[str], model_id: str) -> list[Vector]:
        # Intermediate annotated variable: tenacity's `@retry` erases
        # `_embed_with_retry`'s static return type to `Any` under this
        # project's mypy configuration (same issue as the LLM providers).
        result: list[Vector] = self._breaker.call(lambda: self._embed_with_retry(texts, model_id))
        return result

    @retry(
        retry=retry_if_exception_type(
            (
                cohere.TooManyRequestsError,
                cohere.InternalServerError,
                cohere.ServiceUnavailableError,
                cohere.GatewayTimeoutError,
            )
        ),
        stop=stop_after_attempt(3),
        wait=wait_exponential(multiplier=1, min=1, max=10),
        reraise=True,
    )
    def _embed_with_retry(self, texts: list[str], model_id: str) -> list[Vector]:
        response = self._client.embed(
            model=model_id,
            texts=texts,
            input_type="search_document",
            embedding_types=["float"],
        )
        floats = response.embeddings.float_
        assert floats is not None
        return list(floats)
