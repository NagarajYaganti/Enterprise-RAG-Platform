from datetime import datetime, timezone
from typing import Any

from sqlalchemy import JSON, DateTime, Integer, String, UniqueConstraint
from sqlalchemy.orm import DeclarativeBase, Mapped, mapped_column


class Base(DeclarativeBase):
    pass


class DocumentORM(Base):
    __tablename__ = "documents"
    # A real, previously-undiscovered concurrency gap (caught during a
    # production-readiness audit): the primary key (id) alone doesn't
    # protect against two DIFFERENT document_ids racing to claim the same
    # (tenant_id, source_uri) -- a real possibility, not hypothetical: the
    # plain upload endpoint derives id deterministically from
    # uuid5(tenant_id, filename), but SharePointConnector/BlobSourceConnector
    # use their OWN external item_id/key as document_id instead (see
    # connectors.sources.{sharepoint,blob}_connector) -- two sync runs (or a
    # sync run racing a direct upload) could otherwise create two rows for
    # what's logically the same document.
    __table_args__ = (
        UniqueConstraint("tenant_id", "source_uri", name="uq_documents_tenant_source_uri"),
    )

    id: Mapped[str] = mapped_column(String, primary_key=True)
    tenant_id: Mapped[str] = mapped_column(String, index=True, nullable=False)
    source_uri: Mapped[str] = mapped_column(String, nullable=False)
    mime_type: Mapped[str] = mapped_column(String, nullable=False)
    checksum: Mapped[str] = mapped_column(String, index=True, nullable=False)
    version: Mapped[int] = mapped_column(Integer, nullable=False)
    status: Mapped[str] = mapped_column(String, nullable=False)
    acl_principals: Mapped[list[str]] = mapped_column(JSON, default=list)
    failure_reason: Mapped[str | None] = mapped_column(String, nullable=True)
    created_at: Mapped[datetime] = mapped_column(
        DateTime(timezone=True), default=lambda: datetime.now(timezone.utc)
    )


class ChunkORM(Base):
    __tablename__ = "chunks"

    id: Mapped[str] = mapped_column(String, primary_key=True)
    tenant_id: Mapped[str] = mapped_column(String, index=True, nullable=False)
    document_id: Mapped[str] = mapped_column(String, index=True, nullable=False)
    text: Mapped[str] = mapped_column(String, nullable=False)
    position: Mapped[int] = mapped_column(Integer, nullable=False)
    language: Mapped[str] = mapped_column(String, nullable=False)
    version: Mapped[int] = mapped_column(Integer, nullable=False)
    status: Mapped[str] = mapped_column(String, nullable=False, default="active")
    acl_principals: Mapped[list[str]] = mapped_column(JSON, default=list)
    chunk_metadata: Mapped[dict[str, Any]] = mapped_column(JSON, default=dict)
    doc_type: Mapped[str | None] = mapped_column(String, nullable=True)
    department: Mapped[str | None] = mapped_column(String, nullable=True)
    date: Mapped[str | None] = mapped_column(String, nullable=True)
    original_text: Mapped[str | None] = mapped_column(String, nullable=True)
    search_analyzer: Mapped[str] = mapped_column(String, nullable=False, default="standard")


class ChatTurnORM(Base):
    """Phase-3 addition: one row per conversation turn, not a JSON blob —
    mirrors the Chunk/Document per-row pattern for queryability/audit.
    ChatSession is keyed by tenant + user + session (no separate "session"
    row is needed; the triple identifies a session implicitly via its
    turns' shared session_id).
    """

    __tablename__ = "chat_turns"

    id: Mapped[str] = mapped_column(String, primary_key=True)
    tenant_id: Mapped[str] = mapped_column(String, index=True, nullable=False)
    user_id: Mapped[str] = mapped_column(String, index=True, nullable=False)
    session_id: Mapped[str] = mapped_column(String, index=True, nullable=False)
    role: Mapped[str] = mapped_column(String, nullable=False)
    text: Mapped[str] = mapped_column(String, nullable=False)
    created_at: Mapped[datetime] = mapped_column(
        DateTime(timezone=True), default=lambda: datetime.now(timezone.utc)
    )


class EntityORM(Base):
    """Phase-3 addition (GraphRAG, optional/flagged-off). Storage lives in
    Postgres, not a graph database — docs/ARCHITECTURE.md's fixed local dev
    stack has none, and adding one would redesign that fixed contract
    without authorization.
    """

    __tablename__ = "entities"

    id: Mapped[str] = mapped_column(String, primary_key=True)
    tenant_id: Mapped[str] = mapped_column(String, index=True, nullable=False)
    document_id: Mapped[str] = mapped_column(String, index=True, nullable=False)
    chunk_id: Mapped[str] = mapped_column(String, index=True, nullable=False)
    name: Mapped[str] = mapped_column(String, index=True, nullable=False)
    label: Mapped[str] = mapped_column(String, nullable=False)


class RelationORM(Base):
    __tablename__ = "relations"

    id: Mapped[str] = mapped_column(String, primary_key=True)
    tenant_id: Mapped[str] = mapped_column(String, index=True, nullable=False)
    subject_entity_id: Mapped[str] = mapped_column(String, index=True, nullable=False)
    predicate: Mapped[str] = mapped_column(String, nullable=False)
    object_entity_id: Mapped[str] = mapped_column(String, index=True, nullable=False)
    chunk_id: Mapped[str] = mapped_column(String, index=True, nullable=False)


class TokenUsageORM(Base):
    """Phase-4 addition: per-tenant token usage, for the exit checklist's
    "per-tenant token usage recorded in DB" item.
    """

    __tablename__ = "token_usage"

    id: Mapped[str] = mapped_column(String, primary_key=True)
    tenant_id: Mapped[str] = mapped_column(String, index=True, nullable=False)
    model_id: Mapped[str] = mapped_column(String, index=True, nullable=False)
    prompt_tokens: Mapped[int] = mapped_column(Integer, nullable=False)
    completion_tokens: Mapped[int] = mapped_column(Integer, nullable=False)
    created_at: Mapped[datetime] = mapped_column(
        DateTime(timezone=True), default=lambda: datetime.now(timezone.utc)
    )
