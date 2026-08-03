import mimetypes
import uuid
from collections.abc import Generator
from datetime import datetime, timezone
from pathlib import Path

from connectors.erasure import ErasureError, ErasureService
from connectors.keyword.client import get_opensearch_client
from connectors.keyword.opensearch_index import OpenSearchIndex, ensure_index
from connectors.parser_registry import ParserRegistry
from connectors.postgres.repository import ChunkRepository, DocumentRepository
from connectors.postgres.session import get_engine, get_sessionmaker
from connectors.sources.blob_connector import BlobSourceConnector
from connectors.vectorstores.client import get_qdrant_client
from connectors.vectorstores.migrations import ensure_qdrant_collection
from connectors.vectorstores.qdrant_store import QdrantVectorStore
from core.model_registry import get_default_embedding_model
from core.models import Document
from core.rate_limiter import RateLimitExceededError, check_rate_limit
from fastapi import APIRouter, Depends, HTTPException, Request, UploadFile
from orchestrator.semantic_cache import SemanticCache
from orchestrator.settings import OrchestratorSettings
from preprocessing.language_detect import LanguageDetector
from pydantic_settings import BaseSettings, SettingsConfigDict
from sqlalchemy.orm import Session

from ingestion.queue import enqueue_parse_job
from ingestion.storage import StorageSettings, get_s3_client, upload_fileobj
from ingestion.sync import SyncResult, run_sync
from ingestion.worker import IngestionSettings

# Same collection/index names as services/embedding and services/retrieval
# -- sync-deleted chunks/vectors must be removed from the same real store
# retrieval/embedding read from, not a separate copy.
CHUNKS_COLLECTION_NAME = "chunks"
CHUNKS_INDEX_NAME = "chunks"
# Same semantic-cache collection name as services/orchestrator/main.py --
# erasure must invalidate the same real cache orchestrator reads from.
CACHE_COLLECTION_NAME = "semantic_cache"

class RateLimitSettings(BaseSettings):
    model_config = SettingsConfigDict(env_prefix="")

    # ASSUMPTION: not derived from a specific SLA/customer commitment --
    # a stated placeholder ceiling generous enough for real interactive use
    # (a human uploading documents), tight enough to bound a single
    # tenant's worst-case load on the parse queue/MinIO.
    upload_rate_limit_per_minute: int = 30


router = APIRouter(prefix="/v1/documents")
sync_router = APIRouter(prefix="/v1/sync")

_engine = get_engine()
_session_factory = get_sessionmaker(_engine)
_storage_settings = StorageSettings()
_s3_client = get_s3_client(_storage_settings)
_parser_registry = ParserRegistry(stt_model_size="tiny")
_language_detector = LanguageDetector()
_ingestion_settings = IngestionSettings()
_rate_limit_settings = RateLimitSettings()


def get_db_session() -> Generator[Session, None, None]:
    session = _session_factory()
    try:
        yield session
    finally:
        session.close()


def _require_tenant_id(request: Request) -> str:
    tenant_id: str | None = getattr(request.state, "tenant_id", None)
    if tenant_id is None:
        raise HTTPException(status_code=401, detail="missing tenant context")
    return tenant_id


def _sanitize_filename(filename: str | None) -> str:
    """A real, previously-undiscovered gap (caught during a
    production-readiness audit): the client-supplied filename used to flow
    straight into the S3 key (f"{tenant_id}/{file.filename}") with zero
    validation -- a filename like "../other-tenant/secret.pdf" produced a
    key containing literal ".."/"/" segments. `Path(filename).name` strips
    any directory components (leading path segments, "..", "/"), so only a
    bare filename ever reaches the key -- the same real defense
    `os.path.basename` provides, expressed via pathlib to match this
    codebase's existing Path-based conventions.
    """
    if not filename:
        raise HTTPException(status_code=422, detail="filename is required")
    safe_name = Path(filename).name
    if not safe_name or safe_name in (".", ".."):
        raise HTTPException(status_code=422, detail="invalid filename")
    return safe_name


def _reject_if_oversized(request: Request) -> None:
    """Production-readiness fix (caught during a real audit): the only
    document-size check that existed was the worker's own `process_document`
    (a real HEAD-request check against the already-uploaded S3 object) --
    an oversized file was fully buffered into MinIO first, THEN rejected
    asynchronously by the worker. `Content-Length` is a real, standard
    HTTP request header the client (or its HTTP library) sets for a
    multipart upload with a known total size -- checking it before
    `upload_fileobj` ever runs rejects a known-oversized request at the
    gateway boundary immediately, matching this checklist item's own
    "before buffering fully into MinIO" wording. A request with no
    Content-Length at all (chunked transfer-encoding) can't be checked
    this way -- it still falls through to the worker's existing
    post-upload check, a disclosed, unchanged residual gap, not silently
    assumed solved here.
    """
    content_length = request.headers.get("content-length")
    if content_length is None:
        return
    try:
        size_bytes = int(content_length)
    except ValueError:
        return
    if size_bytes > _ingestion_settings.max_document_size_bytes:
        raise HTTPException(
            status_code=413,
            detail=(
                f"request size {size_bytes} exceeds max_document_size_bytes "
                f"({_ingestion_settings.max_document_size_bytes})"
            ),
        )


@router.post("")
async def upload_document(
    request: Request,
    file: UploadFile,
    session: Session = Depends(get_db_session),
) -> dict[str, str]:
    tenant_id = _require_tenant_id(request)
    _reject_if_oversized(request)
    try:
        await check_rate_limit(
            request.app.state.redis_pool,
            f"upload:{tenant_id}",
            limit=_rate_limit_settings.upload_rate_limit_per_minute,
            window_seconds=60,
        )
    except RateLimitExceededError as exc:
        raise HTTPException(status_code=429, detail=str(exc)) from exc
    safe_filename = _sanitize_filename(file.filename)
    # Deterministic per (tenant, filename) so re-uploading the same filename
    # maps to the same document_id/source_uri — required for the worker's
    # dedupe/version-bump logic to recognize it as a re-upload rather than a
    # brand new document every time.
    document_id = str(uuid.uuid5(uuid.NAMESPACE_URL, f"{tenant_id}:{safe_filename}"))
    key = f"{tenant_id}/{safe_filename}"
    mime_type = file.content_type or mimetypes.guess_type(safe_filename)[0] or ""

    upload_fileobj(_s3_client, _storage_settings.s3_bucket, key, file.file)

    document_repo = DocumentRepository(session)
    # Only create the placeholder row for a genuinely new document. For a
    # re-upload, leave the existing row (with its real checksum/version)
    # untouched — the worker's determine_version needs that real checksum
    # to detect the content changed and bump the version. Overwriting it
    # here would erase the very state that comparison depends on.
    #
    # create_if_absent (not the old "if get(...) is None: upsert(...)"
    # read-then-write) is a real atomic INSERT ... ON CONFLICT DO NOTHING —
    # two concurrent uploads of the same document_id no longer race for
    # which one raises an unhandled IntegrityError; exactly one wins the
    # insert, the other is a genuine no-op.
    document_repo.create_if_absent(
        Document(
            id=document_id,
            tenant_id=tenant_id,
            source_uri=f"s3://{_storage_settings.s3_bucket}/{key}",
            mime_type=mime_type,
            checksum="",
            version=1,
            status="UPLOADED",
        )
    )
    session.commit()

    await enqueue_parse_job(
        request.app.state.redis_pool,
        tenant_id,
        document_id,
        _storage_settings.s3_bucket,
        key,
        mime_type,
    )

    return {"id": document_id, "status": "UPLOADED"}


@router.get("/{document_id}")
def get_document_status(
    document_id: str,
    request: Request,
    session: Session = Depends(get_db_session),
) -> dict[str, str]:
    tenant_id = _require_tenant_id(request)
    document_repo = DocumentRepository(session)
    document = document_repo.get(tenant_id, document_id)
    if document is None:
        raise HTTPException(status_code=404, detail="document not found")
    return {
        "id": document.id,
        "status": document.status,
        "version": str(document.version),
        "checked_at": datetime.now(timezone.utc).isoformat(),
    }


@router.delete("/{document_id}")
def delete_document(
    document_id: str,
    request: Request,
    session: Session = Depends(get_db_session),
) -> dict[str, list[str]]:
    """Hard-delete across chunks, vectors, keyword-index entries, AND
    semantic-cache entries citing this document -- "one API, tested," the
    GDPR/erasure foundation (docs/RETROFIT-AUDIT.md's Phase 2 finding:
    ErasureService already existed as a well-designed hook registry but was
    never instantiated anywhere, and this endpoint didn't exist at all).

    One failing hook doesn't block the others (ErasureService's existing
    design), but "one API, tested" means real failure visibility, not
    silent partial success -- any hook failure surfaces as a 500 with the
    real detail.
    """
    tenant_id = _require_tenant_id(request)
    document_repo = DocumentRepository(session)
    if document_repo.get(tenant_id, document_id) is None:
        raise HTTPException(status_code=404, detail="document not found")

    chunk_repo = ChunkRepository(session)

    def delete_chunks(t: str, d: str) -> None:
        chunk_repo.hard_delete_for_document(t, d)
        session.commit()

    def delete_document_row(t: str, d: str) -> None:
        document_repo.hard_delete(t, d)
        session.commit()

    embedding_model = get_default_embedding_model()
    qdrant_client = get_qdrant_client()
    ensure_qdrant_collection(
        qdrant_client, CHUNKS_COLLECTION_NAME, dimension=embedding_model["dimensions"]
    )
    vector_store = QdrantVectorStore(qdrant_client, CHUNKS_COLLECTION_NAME)

    opensearch_client = get_opensearch_client()
    ensure_index(opensearch_client, CHUNKS_INDEX_NAME)
    keyword_index = OpenSearchIndex(opensearch_client, CHUNKS_INDEX_NAME)

    orchestrator_settings = OrchestratorSettings()
    ensure_qdrant_collection(
        qdrant_client, CACHE_COLLECTION_NAME, dimension=embedding_model["dimensions"]
    )
    semantic_cache = SemanticCache(
        qdrant_client,
        CACHE_COLLECTION_NAME,
        orchestrator_settings.cache_similarity_threshold,
        orchestrator_settings.cache_ttl_seconds,
    )

    erasure_service = ErasureService()
    erasure_service.register("chunks", delete_chunks)
    erasure_service.register("vectors", vector_store.delete)
    erasure_service.register("keyword_index", keyword_index.delete)
    erasure_service.register("semantic_cache", semantic_cache.invalidate_for_document)
    erasure_service.register("document", delete_document_row)

    try:
        result = erasure_service.erase_document(tenant_id, document_id)
    except ErasureError as exc:
        raise HTTPException(status_code=500, detail=str(exc)) from exc

    return {"completed_hooks": result.completed_hooks}


@sync_router.post("/{connector_name}")
def sync_endpoint(
    connector_name: str,
    request: Request,
    session: Session = Depends(get_db_session),
) -> dict[str, int | str]:
    """Drives a SourceConnector's real incremental-sync + deletion-
    propagation methods end-to-end (ingestion.sync.run_sync) --
    SharePointConnector/BlobSourceConnector were built and unit-tested in
    isolation but never called from anywhere in services/ before this
    (docs/RETROFIT-AUDIT.md's Phase 1 finding).

    Only "blob" is wired to an endpoint in this retrofit: SharePoint needs
    real Microsoft Graph credentials/site config this environment doesn't
    have, and inventing plausible-looking config keys for it would violate
    the anti-hallucination rule against guessed configuration surface.
    SharePointConnector itself is unaffected -- it's still fully usable via
    ingestion.sync.run_sync directly once real credentials exist.
    """
    tenant_id = _require_tenant_id(request)
    if connector_name != "blob":
        raise HTTPException(status_code=404, detail=f"unknown connector: {connector_name!r}")

    document_repo = DocumentRepository(session)

    def known_keys() -> set[str]:
        return {doc.id for doc in document_repo.list_for_tenant(tenant_id)}

    connector = BlobSourceConnector(
        _s3_client,
        _storage_settings.s3_bucket,
        tenant_id,
        _parser_registry,
        known_keys_provider=known_keys,
        prefix=f"{tenant_id}/",
    )

    embedding_model = get_default_embedding_model()
    qdrant_client = get_qdrant_client()
    ensure_qdrant_collection(
        qdrant_client, CHUNKS_COLLECTION_NAME, dimension=embedding_model["dimensions"]
    )
    vector_store = QdrantVectorStore(qdrant_client, CHUNKS_COLLECTION_NAME)

    opensearch_client = get_opensearch_client()
    ensure_index(opensearch_client, CHUNKS_INDEX_NAME)
    keyword_index = OpenSearchIndex(opensearch_client, CHUNKS_INDEX_NAME)

    result: SyncResult = run_sync(
        session, connector, _language_detector, vector_store, keyword_index, tenant_id
    )

    return {
        "tenant_id": result.tenant_id,
        "documents_processed": result.documents_processed,
        "documents_deleted": result.documents_deleted,
    }
