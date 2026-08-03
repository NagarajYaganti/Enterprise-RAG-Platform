import os
from collections.abc import AsyncIterator
from contextlib import asynccontextmanager

from arq import create_pool
from arq.connections import RedisSettings
from connectors.embeddings.sentence_transformers_provider import SentenceTransformersProvider
from connectors.guardrails.output_policy_guardrail import OutputPolicyGuardrail
from connectors.guardrails.presidio_guardrail import PresidioGuardrail
from connectors.guardrails.prompt_injection_guardrail import PromptInjectionGuardrail
from connectors.keyword.client import get_opensearch_client
from connectors.keyword.opensearch_index import OpenSearchIndex, ensure_index
from connectors.llm.anthropic_provider import AnthropicProvider
from connectors.llm.openai_provider import OpenAIChatProvider
from connectors.readiness import check_opensearch, check_postgres, check_qdrant
from connectors.rerankers.cross_encoder_reranker import CrossEncoderReranker
from connectors.vectorstores.client import get_qdrant_client
from connectors.vectorstores.migrations import ensure_qdrant_collection
from connectors.vectorstores.qdrant_store import QdrantVectorStore
from core.interfaces import LLMProvider
from core.middleware import RequestIdMiddleware, TenantContextMiddleware
from core.model_registry import (
    get_default_embedding_model,
    get_default_llm_model,
    get_default_reranker_model,
)
from fastapi import FastAPI, Request, Response
from fastapi.responses import JSONResponse
from prometheus_client import CONTENT_TYPE_LATEST, REGISTRY, generate_latest
from pydantic_settings import BaseSettings, SettingsConfigDict
from retrieval.pipeline import RetrievalDependencies
from retrieval.settings import RetrievalSettings
from starlette.concurrency import run_in_threadpool

from orchestrator.agent.tool_runtime import ToolRuntime
from orchestrator.api import _engine, router
from orchestrator.guardrail_pipeline import GuardrailPipeline
from orchestrator.model_router import ConfigModelRouter
from orchestrator.pipeline import OrchestrationDependencies
from orchestrator.semantic_cache import SemanticCache
from orchestrator.settings import OrchestratorSettings

# Same collection/index names as services/retrieval and services/embedding
# — orchestrator reads what they wrote, never a separate copy.
CHUNKS_COLLECTION_NAME = "chunks"
CHUNKS_INDEX_NAME = "chunks"
CACHE_COLLECTION_NAME = "semantic_cache"


class RedisConnectionSettings(BaseSettings):
    """Same REDIS_HOST/REDIS_PORT env vars as ingestion/embedding's own
    QueueSettings -- orchestrator isn't an arq producer/consumer (no
    queue.py of its own), but P3.14's rate limiter needs a real Redis
    connection, so this is scoped to exactly that one real need.
    """

    model_config = SettingsConfigDict(env_prefix="")

    redis_host: str = "localhost"
    redis_port: int = 6379


@asynccontextmanager
async def lifespan(app: FastAPI) -> AsyncIterator[None]:
    redis_settings = RedisConnectionSettings()
    app.state.redis_pool = await create_pool(
        RedisSettings(host=redis_settings.redis_host, port=redis_settings.redis_port)
    )

    embedding_model = get_default_embedding_model()
    reranker_model = get_default_reranker_model()

    qdrant_client = get_qdrant_client()
    ensure_qdrant_collection(
        qdrant_client, CHUNKS_COLLECTION_NAME, dimension=embedding_model["dimensions"]
    )
    vector_store = QdrantVectorStore(qdrant_client, CHUNKS_COLLECTION_NAME)
    app.state.qdrant_client = qdrant_client

    opensearch_client = get_opensearch_client()
    ensure_index(opensearch_client, CHUNKS_INDEX_NAME)
    keyword_index = OpenSearchIndex(opensearch_client, CHUNKS_INDEX_NAME)
    app.state.opensearch_client = opensearch_client

    embedding_provider = SentenceTransformersProvider(embedding_model["id"])
    reranker = CrossEncoderReranker(reranker_model["id"])

    # Query rewriting/decomposition (used internally by retrieval.pipeline
    # .retrieve) degrades to a heuristic pass-through without a key
    # configured — same stated behavior as services/retrieval's own main.py.
    # openai_base_url is optional (Phase-4 addition, only actually wired
    # here during the E2E smoke test): unset means the real OpenAI API,
    # unchanged; set means an OpenAI-compatible self-hosted endpoint
    # (vLLM/Ollama, or a real local stub server), proving the already-built
    # OpenAIChatProvider.base_url path for real instead of only via a
    # mocked HTTP response.
    rewrite_llm_provider = None
    rewrite_llm_model_id = ""
    openai_api_key = os.environ.get("OPENAI_API_KEY")
    openai_base_url = os.environ.get("OPENAI_BASE_URL")
    if openai_api_key:
        rewrite_llm_model = get_default_llm_model(provider="openai")
        rewrite_llm_provider = OpenAIChatProvider(api_key=openai_api_key, base_url=openai_base_url)
        rewrite_llm_model_id = rewrite_llm_model["id"]

    # Generation providers, keyed by provider name — ModelRouter can route
    # to ANY registered generation model regardless of vendor, so every
    # configured provider (not just one) needs an adapter instance ready.
    # A provider with no API key configured is simply absent from this
    # dict; orchestrate() raises LLMProviderNotConfiguredError (mapped to
    # HTTP 503) if ModelRouter ever routes to a model from a missing one.
    llm_providers: dict[str, LLMProvider] = {}
    if openai_api_key:
        llm_providers["openai"] = OpenAIChatProvider(
            api_key=openai_api_key, base_url=openai_base_url
        )
    anthropic_api_key = os.environ.get("ANTHROPIC_API_KEY")
    if anthropic_api_key:
        llm_providers["anthropic"] = AnthropicProvider(api_key=anthropic_api_key)

    orchestrator_settings = OrchestratorSettings()

    semantic_cache = None
    if orchestrator_settings.semantic_cache_enabled:
        ensure_qdrant_collection(
            qdrant_client, CACHE_COLLECTION_NAME, dimension=embedding_model["dimensions"]
        )
        semantic_cache = SemanticCache(
            qdrant_client,
            CACHE_COLLECTION_NAME,
            orchestrator_settings.cache_similarity_threshold,
            orchestrator_settings.cache_ttl_seconds,
        )

    guardrail_pipeline = GuardrailPipeline(
        pii_guardrail=PresidioGuardrail(languages=["en", "es", "fr", "de"]),
        injection_guardrail=PromptInjectionGuardrail(),
        output_policy_guardrail=OutputPolicyGuardrail(),
    )

    app.state.retrieval_settings = RetrievalSettings()
    app.state.orchestrator_settings = orchestrator_settings
    app.state.orchestration_dependencies = OrchestrationDependencies(
        retrieval=RetrievalDependencies(
            vector_store=vector_store,
            keyword_index=keyword_index,
            embedding_provider=embedding_provider,
            embedding_model_id=embedding_model["id"],
            reranker=reranker,
            entity_extractor=None,
            llm_provider=rewrite_llm_provider,
            llm_model_id=rewrite_llm_model_id,
        ),
        llm_providers=llm_providers,
        model_router=ConfigModelRouter(),
        guardrail_pipeline=guardrail_pipeline,
        semantic_cache=semantic_cache,
        cache_embedding_provider=embedding_provider,
        cache_embedding_model_id=embedding_model["id"],
    )

    # Agentic RAG: gated behind agent_mode_enabled (Plan v2 §A.11). No
    # concrete Tool adapters exist yet (a stated, deferred limitation — a
    # later phase adds domain-specific tools), so the registry starts
    # empty; every step call 404s/400s until tools are registered. Traces
    # live in-memory on app.state, not persisted — see orchestrator/api.py.
    app.state.tool_runtime = ToolRuntime({})
    app.state.agent_traces = {}

    yield

    # Production-readiness fix (caught during a real audit): this lifespan
    # previously had no shutdown cleanup at all -- every acquired
    # connection/client leaked on every real restart/redeploy instead of a
    # clean handoff.
    await app.state.redis_pool.aclose()
    _engine.dispose()
    qdrant_client.close()
    opensearch_client.close()


app = FastAPI(title="rag-platform-orchestrator", lifespan=lifespan)
app.add_middleware(TenantContextMiddleware)
# Added after TenantContextMiddleware so it wraps outermost (Starlette's
# add_middleware prepends -- confirmed against the installed Starlette),
# giving every request a request_id even ones TenantContextMiddleware
# itself rejects.
app.add_middleware(RequestIdMiddleware)
app.include_router(router)


@app.get("/health")
def health() -> dict[str, str]:
    return {"status": "ok"}


@app.get("/ready")
async def ready(request: Request) -> Response:
    """Production-readiness fix (caught during a real audit): `/health`
    was a liveness-only, dependency-blind check identical across all 5
    services -- no readiness probe existed anywhere. See ingestion.main
    .ready's own docstring for the full rationale.
    """
    postgres_ready, postgres_error = await run_in_threadpool(check_postgres, _engine)
    qdrant_ready, qdrant_error = await run_in_threadpool(
        check_qdrant, request.app.state.qdrant_client
    )
    opensearch_ready, opensearch_error = await run_in_threadpool(
        check_opensearch, request.app.state.opensearch_client
    )

    checks = {
        "postgres": {"ready": postgres_ready, "error": postgres_error},
        "qdrant": {"ready": qdrant_ready, "error": qdrant_error},
        "opensearch": {"ready": opensearch_ready, "error": opensearch_error},
    }
    all_ready = postgres_ready and qdrant_ready and opensearch_ready
    return JSONResponse(
        content={"status": "ready" if all_ready else "not_ready", "checks": checks},
        status_code=200 if all_ready else 503,
    )


@app.get("/metrics")
def metrics() -> Response:
    return Response(content=generate_latest(REGISTRY), media_type=CONTENT_TYPE_LATEST)
