import os
from collections.abc import AsyncIterator
from contextlib import asynccontextmanager

from connectors.embeddings.sentence_transformers_provider import SentenceTransformersProvider
from connectors.keyword.client import get_opensearch_client
from connectors.keyword.opensearch_index import OpenSearchIndex, ensure_index
from connectors.llm.openai_provider import OpenAIChatProvider
from connectors.readiness import check_opensearch, check_postgres, check_qdrant
from connectors.rerankers.cross_encoder_reranker import CrossEncoderReranker
from connectors.vectorstores.client import get_qdrant_client
from connectors.vectorstores.migrations import ensure_qdrant_collection
from connectors.vectorstores.qdrant_store import QdrantVectorStore
from core.middleware import RequestIdMiddleware, TenantContextMiddleware
from core.model_registry import (
    get_default_embedding_model,
    get_default_llm_model,
    get_default_ner_model,
    get_default_reranker_model,
)
from fastapi import FastAPI, Request, Response
from fastapi.responses import JSONResponse
from prometheus_client import CONTENT_TYPE_LATEST, REGISTRY, generate_latest
from starlette.concurrency import run_in_threadpool

from retrieval.api import _engine, router
from retrieval.pipeline import RetrievalDependencies
from retrieval.settings import RetrievalSettings

# Same Qdrant collection / OpenSearch index names as services/embedding —
# retrieval reads what embedding wrote, not a separate copy.
COLLECTION_NAME = "chunks"
INDEX_NAME = "chunks"


@asynccontextmanager
async def lifespan(app: FastAPI) -> AsyncIterator[None]:
    # No model id is ever hardcoded here — every one comes from
    # config/models.yaml, same discipline as services/embedding's on_startup.
    embedding_model = get_default_embedding_model()
    reranker_model = get_default_reranker_model()

    qdrant_client = get_qdrant_client()
    ensure_qdrant_collection(
        qdrant_client, COLLECTION_NAME, dimension=embedding_model["dimensions"]
    )
    vector_store = QdrantVectorStore(qdrant_client, COLLECTION_NAME)
    app.state.qdrant_client = qdrant_client

    opensearch_client = get_opensearch_client()
    ensure_index(opensearch_client, INDEX_NAME)
    keyword_index = OpenSearchIndex(opensearch_client, INDEX_NAME)
    app.state.opensearch_client = opensearch_client

    embedding_provider = SentenceTransformersProvider(embedding_model["id"])
    # Local cross-encoder is the default reranker (free, no key needed),
    # mirroring the embedding provider's local-primary pattern. CohereReranker
    # exists and is tested but isn't wired as the default here — same
    # "implemented, not exercised as primary" scope boundary Phase 2 used
    # for pgvector.
    reranker = CrossEncoderReranker(reranker_model["id"])

    # Query rewriting/decomposition degrades to a heuristic pass-through
    # without a real key configured — stated explicitly in the Phase 3 plan,
    # not a silent failure. openai_base_url is optional (Phase-4 addition,
    # only actually wired here during the E2E smoke test): unset means the
    # real OpenAI API, unchanged; set means an OpenAI-compatible self-hosted
    # endpoint (vLLM/Ollama, or a real local stub server), proving the
    # already-built OpenAIChatProvider.base_url path for real instead of
    # only via a mocked HTTP response.
    llm_provider = None
    llm_model_id = ""
    openai_api_key = os.environ.get("OPENAI_API_KEY")
    openai_base_url = os.environ.get("OPENAI_BASE_URL")
    if openai_api_key:
        llm_model = get_default_llm_model()
        llm_provider = OpenAIChatProvider(api_key=openai_api_key, base_url=openai_base_url)
        llm_model_id = llm_model["id"]

    settings = RetrievalSettings()
    entity_extractor = None
    if settings.multi_hop_enabled:
        from connectors.graph.spacy_extractor import SpacyEntityExtractor

        ner_model = get_default_ner_model()
        entity_extractor = SpacyEntityExtractor(ner_model["id"])

    app.state.retrieval_settings = settings
    app.state.retrieval_dependencies = RetrievalDependencies(
        vector_store=vector_store,
        keyword_index=keyword_index,
        embedding_provider=embedding_provider,
        embedding_model_id=embedding_model["id"],
        reranker=reranker,
        entity_extractor=entity_extractor,
        llm_provider=llm_provider,
        llm_model_id=llm_model_id,
    )
    yield

    # Production-readiness fix (caught during a real audit): this lifespan
    # previously had no shutdown cleanup at all -- every acquired
    # connection/client leaked on every real restart/redeploy instead of a
    # clean handoff.
    _engine.dispose()
    qdrant_client.close()
    opensearch_client.close()


app = FastAPI(title="rag-platform-retrieval", lifespan=lifespan)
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
