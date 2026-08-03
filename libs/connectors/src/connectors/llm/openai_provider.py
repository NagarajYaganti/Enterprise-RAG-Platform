from typing import Any

import openai
from core.circuit_breaker import CircuitBreaker
from core.interfaces import LLMProvider
from core.models import Completion
from tenacity import retry, retry_if_exception_type, stop_after_attempt, wait_exponential


class OpenAIChatProvider(LLMProvider):
    """LLMProvider adapter for OpenAI, gated behind an API key.

    Two-layer retry, same rationale as OpenAIEmbeddingProvider: the SDK
    retries transient errors internally; the outer tenacity retry is a
    separate app-level budget for openai.RateLimitError specifically.

    The fixed LLMProvider ABC's generate(messages, model_id, params)
    signature has no tenant_id slot, but Completion requires one (every
    record in this codebase carries tenant_id from day one) — params must
    include "tenant_id" or this raises, rather than silently defaulting to
    an empty string.

    Phase-4 addition: base_url (optional). vLLM and Ollama both expose an
    OpenAI-compatible /v1/chat/completions route, so the self-hosted/OSS
    path from Section 4 Phase 4's task text is this same class pointed at a
    different base_url, not a new adapter — the wire protocol is identical.
    No local model server is run in this sandbox (real disk-pressure risk,
    documented in Phase 4's plan) — this is proven via a mocked HTTP
    response, same as every other provider this session.

    Production-readiness fixes (caught during a real audit, not
    hypothetical): (1) `timeout` was never set explicitly -- the SDK's own
    real default is 10 minutes total / 5s connect (confirmed against the
    installed package), which lets one slow/hung request stall this
    adapter far longer than any real caller should wait; 30s is a stated
    ASSUMPTION (not derived from a specific SLA), not the library default.
    (2) the retry only ever caught `openai.RateLimitError` -- a connection
    error, timeout, or the vendor's own 5xx never retried at the app level
    at all, exhausting only the SDK's own silent `max_retries` before
    raising straight through. Now also retries `openai.APIConnectionError`
    (covers `APITimeoutError`, a real subclass, confirmed against the
    installed package) and `openai.InternalServerError` (5xx) -- genuinely
    transient conditions, not `AuthenticationError`/`BadRequestError`/etc.,
    which retrying would never fix.

    Production-readiness fix: a `CircuitBreaker` (core.circuit_breaker)
    wraps the retry-decorated call -- previously there was no circuit
    breaking anywhere in the codebase. It trips only after the retry
    budget above is fully exhausted (the breaker wraps `_generate_with_
    retry` as a whole, not each individual attempt), so a genuinely down
    OpenAI endpoint fails fast on subsequent calls instead of paying the
    full retry+backoff cost every time.
    """

    def __init__(
        self,
        api_key: str,
        sdk_max_retries: int = 2,
        base_url: str | None = None,
        timeout: float = 30.0,
    ) -> None:
        self._client = openai.OpenAI(
            api_key=api_key, max_retries=sdk_max_retries, base_url=base_url, timeout=timeout
        )
        self._breaker = CircuitBreaker("llm:openai")

    def generate(
        self, messages: list[dict[str, str]], model_id: str, params: dict[str, Any]
    ) -> Completion:
        if "tenant_id" not in params:
            raise ValueError("params must include tenant_id")

        # The intermediate annotated variable (not a bare `return
        # self._breaker.call(...)`) is deliberate: tenacity's `@retry`
        # decorator applied below erases `_generate_with_retry`'s static
        # return type to `Any` under this project's mypy configuration
        # (confirmed via a minimal repro), which would otherwise trip
        # `no-any-return` here despite the real runtime type being correct.
        result: Completion = self._breaker.call(
            lambda: self._generate_with_retry(messages, model_id, params)
        )
        return result

    @retry(
        retry=retry_if_exception_type(
            (openai.RateLimitError, openai.APIConnectionError, openai.InternalServerError)
        ),
        stop=stop_after_attempt(3),
        wait=wait_exponential(multiplier=1, min=1, max=10),
        reraise=True,
    )
    def _generate_with_retry(
        self, messages: list[dict[str, str]], model_id: str, params: dict[str, Any]
    ) -> Completion:
        response = self._client.chat.completions.create(
            messages=messages,  # type: ignore[arg-type]
            model=model_id,
            temperature=params.get("temperature", 0.0),
        )
        text = response.choices[0].message.content or ""
        usage = (
            {
                "prompt_tokens": response.usage.prompt_tokens,
                "completion_tokens": response.usage.completion_tokens,
                "total_tokens": response.usage.total_tokens,
            }
            if response.usage is not None
            else {}
        )
        return Completion(
            tenant_id=params["tenant_id"],
            model_id=model_id,
            text=text,
            usage=usage,
        )
