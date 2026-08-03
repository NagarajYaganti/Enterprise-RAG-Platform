import datetime

from core.circuit_breaker import CircuitBreaker
from core.interfaces import VectorStore
from core.models import EmbeddingRecord, VectorSearchHit
from qdrant_client import QdrantClient
from qdrant_client.models import (
    DatetimeRange,
    FieldCondition,
    Filter,
    MatchAny,
    MatchValue,
    PointStruct,
)

from connectors.retry import qdrant_retry
from connectors.vectorstores.errors import TenantMismatchError


class QdrantVectorStore(VectorStore):
    """VectorStore adapter for Qdrant. tenant_id is always applied as a
    mandatory filter — impossible to query/delete without it, matching the
    Postgres repository pattern from Phase 1.

    Production-readiness fix (caught during a real audit): every method
    below is now wrapped in `qdrant_retry` (see connectors.retry), which
    retries only genuine connection failures and 5xx responses -- there was
    previously zero retry handling for this store at all. A single
    `CircuitBreaker` (core.circuit_breaker) shared across all methods on
    this instance wraps each retry-decorated call, tripping only once the
    retry budget for a given call is fully exhausted -- one breaker per
    instance (not per method) since a real Qdrant outage affects every
    operation against it identically.
    """

    def __init__(self, client: QdrantClient, collection_name: str) -> None:
        self._client = client
        self._collection_name = collection_name
        self._breaker = CircuitBreaker("vectorstore:qdrant")

    def upsert(self, tenant_id: str, records: list[EmbeddingRecord]) -> None:
        for record in records:
            if record.tenant_id != tenant_id:
                raise TenantMismatchError(
                    f"record {record.id} belongs to tenant {record.tenant_id}, "
                    f"not the upsert call's tenant_id {tenant_id}"
                )
        self._breaker.call(lambda: self._upsert_with_retry(tenant_id, records))

    @qdrant_retry
    def _upsert_with_retry(self, tenant_id: str, records: list[EmbeddingRecord]) -> None:
        points = [
            PointStruct(
                id=record.id,
                vector=record.vector,
                payload={
                    "tenant_id": record.tenant_id,
                    "document_id": record.document_id,
                    "chunk_id": record.chunk_id,
                    "model_id": record.model_id,
                    "model_version": record.model_version,
                    "status": record.status,
                    "acl_principals": record.acl_principals,
                    "language": record.language,
                    "doc_type": record.doc_type,
                    "department": record.department,
                    "date": record.date,
                },
            )
            for record in records
        ]
        self._client.upsert(self._collection_name, points=points)

    def search(
        self,
        tenant_id: str,
        query_vector: list[float],
        principals: list[str],
        top_k: int = 10,
        status: str = "active",
        language: str | None = None,
        doc_type: str | None = None,
        department: str | None = None,
        date_from: str | None = None,
        date_to: str | None = None,
    ) -> list[VectorSearchHit]:
        # Intermediate annotated variable: tenacity's `@retry` on
        # `_search_with_retry` erases its static return type to `Any`
        # under this project's mypy configuration (same issue as the LLM
        # providers -- see their own comments for the confirmed repro).
        result: list[VectorSearchHit] = self._breaker.call(
            lambda: self._search_with_retry(
                tenant_id,
                query_vector,
                principals,
                top_k,
                status,
                language,
                doc_type,
                department,
                date_from,
                date_to,
            )
        )
        return result

    @qdrant_retry
    def _search_with_retry(
        self,
        tenant_id: str,
        query_vector: list[float],
        principals: list[str],
        top_k: int = 10,
        status: str = "active",
        language: str | None = None,
        doc_type: str | None = None,
        department: str | None = None,
        date_from: str | None = None,
        date_to: str | None = None,
    ) -> list[VectorSearchHit]:
        must: list[FieldCondition] = [
            FieldCondition(key="tenant_id", match=MatchValue(value=tenant_id)),
            FieldCondition(key="status", match=MatchValue(value=status)),
            FieldCondition(key="acl_principals", match=MatchAny(any=principals)),
        ]
        # Metadata filters: a dimension left as None is unconstrained, never
        # translated into a condition — a provided value is an exact/range
        # match that excludes points missing that field. Verified empirically
        # against the real running Qdrant that DatetimeRange filters plain
        # ISO date strings correctly with no special encoding needed.
        if language is not None:
            must.append(FieldCondition(key="language", match=MatchValue(value=language)))
        if doc_type is not None:
            must.append(FieldCondition(key="doc_type", match=MatchValue(value=doc_type)))
        if department is not None:
            must.append(FieldCondition(key="department", match=MatchValue(value=department)))
        if date_from is not None or date_to is not None:
            must.append(
                FieldCondition(
                    key="date",
                    range=DatetimeRange(
                        gte=datetime.date.fromisoformat(date_from) if date_from else None,
                        lte=datetime.date.fromisoformat(date_to) if date_to else None,
                    ),
                )
            )
        query_filter = Filter(must=must)  # type: ignore[arg-type]
        result = self._client.query_points(
            self._collection_name, query=query_vector, query_filter=query_filter, limit=top_k
        )
        return [
            VectorSearchHit(
                chunk_id=point.payload["chunk_id"],  # type: ignore[index]
                document_id=point.payload["document_id"],  # type: ignore[index]
                score=point.score,
                model_id=point.payload["model_id"],  # type: ignore[index]
            )
            for point in result.points
        ]

    def delete(self, tenant_id: str, document_id: str) -> None:
        self._breaker.call(lambda: self._delete_with_retry(tenant_id, document_id))

    @qdrant_retry
    def _delete_with_retry(self, tenant_id: str, document_id: str) -> None:
        self._client.delete(
            self._collection_name,
            points_selector=Filter(
                must=[
                    FieldCondition(key="tenant_id", match=MatchValue(value=tenant_id)),
                    FieldCondition(key="document_id", match=MatchValue(value=document_id)),
                ]
            ),
        )

    def supersede_by_model(self, tenant_id: str, document_id: str, model_id: str) -> None:
        """Cutover step for re-embedding: flip status=superseded on every
        record for this document that was embedded with the given (old)
        model_id, without deleting them outright. Not part of the fixed
        VectorStore ABC (only Qdrant needs this operation shape) — an
        additive capability on the concrete adapter.
        """
        self._breaker.call(
            lambda: self._supersede_by_model_with_retry(tenant_id, document_id, model_id)
        )

    @qdrant_retry
    def _supersede_by_model_with_retry(
        self, tenant_id: str, document_id: str, model_id: str
    ) -> None:
        self._client.set_payload(
            self._collection_name,
            payload={"status": "superseded"},
            points=Filter(
                must=[
                    FieldCondition(key="tenant_id", match=MatchValue(value=tenant_id)),
                    FieldCondition(key="document_id", match=MatchValue(value=document_id)),
                    FieldCondition(key="model_id", match=MatchValue(value=model_id)),
                ]
            ),
        )
