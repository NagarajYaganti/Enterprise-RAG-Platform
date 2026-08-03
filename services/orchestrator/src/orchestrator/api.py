import uuid
from collections.abc import Generator
from datetime import datetime, timezone
from typing import Any

from connectors.postgres.repository import ChatSessionRepository
from connectors.postgres.session import get_engine, get_sessionmaker
from core.models import AgentTrace, ChatTurn, Query, RetrievalFilters
from core.rate_limiter import RateLimitExceededError, check_rate_limit
from fastapi import APIRouter, Depends, HTTPException, Request
from pydantic import BaseModel, Field
from pydantic_settings import BaseSettings, SettingsConfigDict
from sqlalchemy.orm import Session
from starlette.concurrency import run_in_threadpool

from orchestrator.agent.tool_runtime import (
    MaxIterationsExceededError,
    StepNotPendingApprovalError,
    ToolNotFoundError,
    TraceCompletedError,
)
from orchestrator.pipeline import LLMProviderNotConfiguredError, orchestrate
from orchestrator.settings import OrchestratorSettings


class RateLimitSettings(BaseSettings):
    model_config = SettingsConfigDict(env_prefix="")

    # ASSUMPTION: not derived from a specific SLA/customer commitment --
    # generous enough for real interactive use (a chat session), tight
    # enough to bound a single tenant's worst-case load on the LLM
    # provider/vector store this endpoint fans out to.
    generate_rate_limit_per_minute: int = 60


router = APIRouter(prefix="/v1")

_engine = get_engine()
_session_factory = get_sessionmaker(_engine)
_rate_limit_settings = RateLimitSettings()


def get_db_session() -> Generator[Session, None, None]:
    session = _session_factory()
    try:
        yield session
    finally:
        session.close()


def _require_tenant_id(request: Request) -> str:
    # Same rule as retrieval/ingestion's APIs: tenant_id comes ONLY from
    # request.state (set by TenantContextMiddleware), never from the body.
    tenant_id: str | None = getattr(request.state, "tenant_id", None)
    if tenant_id is None:
        raise HTTPException(status_code=401, detail="missing tenant context")
    return tenant_id


class GenerateFilterRequest(BaseModel):
    language: str | None = None
    doc_type: str | None = None
    department: str | None = None
    date_from: str | None = None
    date_to: str | None = None


class GenerateRequest(BaseModel):
    """Production-readiness fix (caught during a real audit): every field
    here was previously unconstrained -- an unbounded `text` (a
    multi-megabyte body would reach the LLM provider before any check
    fired), an unbounded/negative `top_k` (e.g. -1 or 10_000_000 reaching
    the vector/keyword store search calls directly), and an unbounded/
    negative `budget` (ModelRouter's own `_within_budget` treats a
    negative ceiling as "nothing fits," but that's a confusing 404-shaped
    failure for what should be a 422 input-validation error at the
    boundary). FastAPI/Pydantic reject a violating request with a 422
    before any handler code runs -- these are real request-time checks,
    not documentation.

    `max_length=8000` on `text` is a stated ASSUMPTION (not derived from a
    specific SLA or a specific LLM's real context window) -- generously
    sized for a real user query/prompt, not a full document (ingestion's
    own 50MB document ceiling is a separate, already-existing check for a
    completely different payload shape). `top_k` bounds (1-100) match
    every VectorStore/KeywordIndex adapter's own real `top_k: int = 10`
    default magnitude -- 100 comfortably covers any real reranking fan-in
    this codebase's reranker stage uses, without allowing a request to
    force an unbounded store scan.
    """

    text: str = Field(min_length=1, max_length=8000)
    session_id: str
    user_id: str = ""
    top_k: int = Field(default=10, ge=1, le=100)
    domain: str = "common"
    language: str = "en"
    filters: GenerateFilterRequest = Field(default_factory=GenerateFilterRequest)
    principals: list[str] = Field(default_factory=list)
    budget: float | None = Field(default=None, ge=0)


class GenerateResponse(BaseModel):
    query_id: str
    rewritten_query: str
    answer_text: str
    cited_chunk_ids: list[str]
    model_id: str | None
    from_cache: bool
    blocked: bool
    blocked_reason: str | None


@router.post("/generate", response_model=GenerateResponse)
async def generate_endpoint(
    request: Request,
    body: GenerateRequest,
    session: Session = Depends(get_db_session),
) -> GenerateResponse:
    tenant_id = _require_tenant_id(request)
    # Production-readiness fix (caught during a real audit): no rate
    # limiting existed anywhere. This endpoint is now `async def` (it used
    # to be a plain sync `def`, which FastAPI ran in a worker thread) so
    # the rate-limit check can genuinely await the shared, persistent
    # `app.state.redis_pool` on the event loop it was actually created on
    # -- a real redis.asyncio connection is bound to the event loop it was
    # first used on, so calling it via `asyncio.run()` from a fresh worker
    # thread each request (the first approach tried here) closed that
    # connection's loop out from under it on the very next request,
    # confirmed via a real `RuntimeError: Event loop is closed` failure.
    # orchestrate()'s own chain of blocking Qdrant/OpenSearch/LLM-provider
    # calls is explicitly run via `run_in_threadpool` below, preserving
    # the same non-blocking-event-loop guarantee the old sync `def` gave
    # for free.
    try:
        await check_rate_limit(
            request.app.state.redis_pool,
            f"generate:{tenant_id}",
            limit=_rate_limit_settings.generate_rate_limit_per_minute,
            window_seconds=60,
        )
    except RateLimitExceededError as exc:
        raise HTTPException(status_code=429, detail=str(exc)) from exc

    deps = request.app.state.orchestration_dependencies
    retrieval_settings = request.app.state.retrieval_settings
    orchestrator_settings: OrchestratorSettings = request.app.state.orchestrator_settings

    query = Query(
        id=str(uuid.uuid4()),
        tenant_id=tenant_id,
        session_id=body.session_id,
        text=body.text,
        user_id=body.user_id,
    )
    filters = RetrievalFilters(**body.filters.model_dump())

    chat_repo = ChatSessionRepository(session)
    history = chat_repo.get_history(tenant_id, body.user_id, body.session_id)

    try:
        result = await run_in_threadpool(
            orchestrate,
            session,
            deps,
            query,
            body.principals,
            filters,
            retrieval_settings,
            orchestrator_settings,
            history,
            body.domain,
            body.language,
            body.top_k,
            body.budget,
        )
    except LLMProviderNotConfiguredError as exc:
        raise HTTPException(status_code=503, detail=str(exc)) from exc

    # Recorded AFTER orchestrate() so it doesn't influence the rewrite of
    # its own turn, matching retrieval/api.py's ordering. A blocked
    # exchange isn't recorded as an assistant turn — the model never said
    # anything, so it shouldn't shape future pronoun resolution.
    chat_repo.append_turn(
        ChatTurn(
            id=str(uuid.uuid4()),
            tenant_id=tenant_id,
            user_id=body.user_id,
            session_id=body.session_id,
            role="user",
            text=body.text,
            created_at=datetime.now(timezone.utc),
        )
    )
    if not result.blocked:
        chat_repo.append_turn(
            ChatTurn(
                id=str(uuid.uuid4()),
                tenant_id=tenant_id,
                user_id=body.user_id,
                session_id=body.session_id,
                role="assistant",
                text=result.answer_text,
                created_at=datetime.now(timezone.utc),
            )
        )
    session.commit()

    return GenerateResponse(
        query_id=result.query_id,
        rewritten_query=result.rewritten_query,
        answer_text=result.answer_text,
        cited_chunk_ids=result.cited_chunk_ids,
        model_id=result.model_id,
        from_cache=result.from_cache,
        blocked=result.blocked,
        blocked_reason=result.blocked_reason,
    )


# --- Agentic RAG: permission-scoped tools + human approval gates ---------
# Gated behind agent_mode_enabled (off by default). Traces are kept
# in-memory on app.state for this phase — no AgentTrace/AgentStep
# persistence layer has been built yet (a stated, deferred limitation:
# traces don't survive a process restart). ToolRuntime itself only executes
# ONE caller-chosen tool call at a time; it never decides which tool to
# call next, so there is deliberately no "autonomous loop" endpoint here.


def _require_agent_mode(request: Request) -> None:
    settings: OrchestratorSettings = request.app.state.orchestrator_settings
    if not settings.agent_mode_enabled:
        raise HTTPException(status_code=404, detail="agent mode is not enabled")


class AgentTraceCreateRequest(BaseModel):
    query_id: str
    max_iterations: int = 10


class AgentStepResponse(BaseModel):
    id: str
    tool_name: str
    input: dict[str, Any]
    output: Any | None
    requires_approval: bool
    approved_by: str | None


class AgentTraceResponse(BaseModel):
    id: str
    tenant_id: str
    query_id: str
    steps: list[AgentStepResponse]
    max_iterations: int
    completed: bool


class AgentStepRequest(BaseModel):
    tool_name: str
    input: dict[str, Any] = Field(default_factory=dict)
    principals: list[str] = Field(default_factory=list)


class AgentResumeRequest(BaseModel):
    approved_by: str
    principals: list[str] = Field(default_factory=list)


def _trace_response(trace: Any) -> AgentTraceResponse:
    return AgentTraceResponse(
        id=trace.id,
        tenant_id=trace.tenant_id,
        query_id=trace.query_id,
        steps=[_step_response(s) for s in trace.steps],
        max_iterations=trace.max_iterations,
        completed=trace.completed,
    )


def _step_response(step: Any) -> AgentStepResponse:
    return AgentStepResponse(
        id=step.id,
        tool_name=step.tool_name,
        input=step.input,
        output=step.output,
        requires_approval=step.requires_approval,
        approved_by=step.approved_by,
    )


def _get_owned_trace(request: Request, trace_id: str, tenant_id: str) -> Any:
    trace = request.app.state.agent_traces.get(trace_id)
    if trace is None or trace.tenant_id != tenant_id:
        raise HTTPException(status_code=404, detail="trace not found")
    return trace


@router.post("/agent/traces", response_model=AgentTraceResponse)
def create_trace_endpoint(request: Request, body: AgentTraceCreateRequest) -> AgentTraceResponse:
    tenant_id = _require_tenant_id(request)
    _require_agent_mode(request)

    trace = AgentTrace(
        id=str(uuid.uuid4()),
        tenant_id=tenant_id,
        query_id=body.query_id,
        max_iterations=body.max_iterations,
    )
    request.app.state.agent_traces[trace.id] = trace
    return _trace_response(trace)


@router.get("/agent/traces/{trace_id}", response_model=AgentTraceResponse)
def get_trace_endpoint(trace_id: str, request: Request) -> AgentTraceResponse:
    tenant_id = _require_tenant_id(request)
    _require_agent_mode(request)
    trace = _get_owned_trace(request, trace_id, tenant_id)
    return _trace_response(trace)


@router.post("/agent/traces/{trace_id}/steps", response_model=AgentStepResponse)
def execute_step_endpoint(
    trace_id: str, request: Request, body: AgentStepRequest
) -> AgentStepResponse:
    tenant_id = _require_tenant_id(request)
    _require_agent_mode(request)
    trace = _get_owned_trace(request, trace_id, tenant_id)
    runtime = request.app.state.tool_runtime

    try:
        step = runtime.execute_step(trace, body.tool_name, body.input, body.principals)
    except ToolNotFoundError as exc:
        raise HTTPException(status_code=400, detail=str(exc)) from exc
    except (MaxIterationsExceededError, TraceCompletedError) as exc:
        raise HTTPException(status_code=409, detail=str(exc)) from exc
    return _step_response(step)


@router.post("/agent/traces/{trace_id}/steps/{step_id}/resume", response_model=AgentStepResponse)
def resume_step_endpoint(
    trace_id: str, step_id: str, request: Request, body: AgentResumeRequest
) -> AgentStepResponse:
    tenant_id = _require_tenant_id(request)
    _require_agent_mode(request)
    trace = _get_owned_trace(request, trace_id, tenant_id)
    runtime = request.app.state.tool_runtime

    try:
        step = runtime.resume_step(trace, step_id, body.approved_by, body.principals)
    except (ToolNotFoundError, StepNotPendingApprovalError) as exc:
        raise HTTPException(status_code=400, detail=str(exc)) from exc
    return _step_response(step)
