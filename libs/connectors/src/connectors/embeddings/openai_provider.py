import openai
from core.circuit_breaker import CircuitBreaker
from core.interfaces import EmbeddingProvider
from core.models import Vector
from tenacity import retry, retry_if_exception_type, stop_after_attempt, wait_exponential


class OpenAIEmbeddingProvider(EmbeddingProvider):
    """EmbeddingProvider adapter for OpenAI, gated behind an API key.

    Two-layer retry: the OpenAI SDK itself retries transient/network errors
    internally (max_retries=2, verified against the installed SDK). The
    outer tenacity retry here is a separate, app-level budget specifically
    for openai.RateLimitError that survives past the SDK's own retries —
    not a duplicate of the SDK's retry logic.

    Production-readiness fixes (caught during a real audit): an explicit
    `timeout` (the SDK's own real default is 10 minutes total / 5s connect;
    30s here is a stated ASSUMPTION, not a specific SLA), and the retry now
    also catches `openai.APIConnectionError` (covers `APITimeoutError`, a
    real subclass) and `openai.InternalServerError` (5xx) — real,
    genuinely transient conditions, previously not retried at the app
    level at all.

    Production-readiness fix: a `CircuitBreaker` (core.circuit_breaker)
    wraps the retry-decorated call, tripping only once the retry budget
    above is fully exhausted.
    """

    def __init__(self, api_key: str, sdk_max_retries: int = 2, timeout: float = 30.0) -> None:
        self._client = openai.OpenAI(api_key=api_key, max_retries=sdk_max_retries, timeout=timeout)
        self._breaker = CircuitBreaker("embeddings:openai")

    def embed(self, texts: list[str], model_id: str) -> list[Vector]:
        # Intermediate annotated variable: tenacity's `@retry` erases
        # `_embed_with_retry`'s static return type to `Any` under this
        # project's mypy configuration (same issue as the LLM providers).
        result: list[Vector] = self._breaker.call(lambda: self._embed_with_retry(texts, model_id))
        return result

    @retry(
        retry=retry_if_exception_type(
            (openai.RateLimitError, openai.APIConnectionError, openai.InternalServerError)
        ),
        stop=stop_after_attempt(3),
        wait=wait_exponential(multiplier=1, min=1, max=10),
        reraise=True,
    )
    def _embed_with_retry(self, texts: list[str], model_id: str) -> list[Vector]:
        response = self._client.embeddings.create(input=texts, model=model_id)
        return [item.embedding for item in response.data]
