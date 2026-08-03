import threading
import time
import uuid
from collections.abc import Generator
from pathlib import Path
from typing import Any

import boto3
import ingestion.worker
import pytest
from botocore.config import Config
from connectors.parser_registry import ParserRegistry
from connectors.postgres.orm import Base
from connectors.postgres.repository import ChunkRepository, DocumentRepository
from connectors.postgres.session import get_engine, get_sessionmaker
from core.models import Document, ParsedDocument
from ingestion.worker import IngestionSettings, process_document, process_parsed_document
from preprocessing.language_detect import LanguageDetector
from sqlalchemy.orm import Session

DATABASE_URL = "postgresql+psycopg://rag:rag@localhost:5432/rag_platform"
FIXTURES = Path(__file__).resolve().parents[3] / "fixtures" / "documents"
BUCKET = "rag-worker-test"


@pytest.fixture()
def session() -> Generator[Session, None, None]:
    engine = get_engine(DATABASE_URL)
    Base.metadata.create_all(engine)
    factory = get_sessionmaker(engine)
    sess = factory()
    for table in reversed(Base.metadata.sorted_tables):
        sess.execute(table.delete())
    sess.commit()
    yield sess
    sess.close()


@pytest.fixture()
def s3_client() -> Any:
    client = boto3.client(
        "s3",
        endpoint_url="http://localhost:9000",
        aws_access_key_id="ragadmin",
        aws_secret_access_key="ragadminsecret",
        config=Config(signature_version="s3v4", s3={"addressing_style": "path"}),
        region_name="us-east-1",
    )
    try:
        client.create_bucket(Bucket=BUCKET)
    except client.exceptions.BucketAlreadyOwnedByYou:
        pass
    client.upload_file(str(FIXTURES / "sample.html"), BUCKET, "sample.html")
    client.upload_file(str(FIXTURES / "sample_corrupt.pdf"), BUCKET, "sample_corrupt.pdf")
    client.upload_file(str(FIXTURES / "sample_encrypted.pdf"), BUCKET, "sample_encrypted.pdf")
    client.upload_file(str(FIXTURES / "sample.txt"), BUCKET, "sample.txt")
    return client


def _seed_uploaded_document(session: Session, tenant_id: str, document_id: str) -> None:
    # Mirrors what ingestion.api's upload endpoint does before enqueueing --
    # process_document's new failure paths update this existing row rather
    # than building a fresh Document (parsed.checksum doesn't exist yet on
    # a parsing-stage failure).
    DocumentRepository(session).upsert(
        Document(
            id=document_id,
            tenant_id=tenant_id,
            source_uri=f"s3://{BUCKET}/{document_id}",
            mime_type="application/octet-stream",
            checksum="",
            version=1,
            status="UPLOADED",
        )
    )
    session.commit()


@pytest.fixture(scope="module")
def parser_registry() -> ParserRegistry:
    return ParserRegistry(stt_model_size="tiny")


@pytest.fixture(scope="module")
def language_detector() -> LanguageDetector:
    return LanguageDetector()


def test_process_document_parses_and_persists(
    session: Session,
    s3_client: Any,
    parser_registry: ParserRegistry,
    language_detector: LanguageDetector,
) -> None:
    document = process_document(
        session,
        s3_client,
        parser_registry,
        language_detector,
        "tenant-acme",
        "doc-1",
        BUCKET,
        "sample.html",
        "text/html",
    )

    assert document.status == "PARSED"
    assert document.version == 1
    assert document.tenant_id == "tenant-acme"

    chunk_repo = ChunkRepository(session)
    chunks = chunk_repo.list_for_document("tenant-acme", "doc-1")
    assert len(chunks) > 0
    assert any("Onboarding Runbook" in c.text for c in chunks)
    assert all(c.language == "en" for c in chunks)
    assert all(c.version == 1 for c in chunks)


def test_process_document_reupload_same_checksum_is_idempotent(
    session: Session,
    s3_client: Any,
    parser_registry: ParserRegistry,
    language_detector: LanguageDetector,
) -> None:
    process_document(
        session,
        s3_client,
        parser_registry,
        language_detector,
        "tenant-acme",
        "doc-2",
        BUCKET,
        "sample.html",
        "text/html",
    )
    first_chunks = ChunkRepository(session).list_for_document("tenant-acme", "doc-2")

    document = process_document(
        session,
        s3_client,
        parser_registry,
        language_detector,
        "tenant-acme",
        "doc-2",
        BUCKET,
        "sample.html",
        "text/html",
    )
    second_chunks = ChunkRepository(session).list_for_document("tenant-acme", "doc-2")

    assert document.version == 1
    assert len(first_chunks) == len(second_chunks)


def test_process_document_redelivery_after_crash_before_chunks_committed_self_heals(
    session: Session,
    s3_client: Any,
    parser_registry: ParserRegistry,
    language_detector: LanguageDetector,
) -> None:
    """A real, previously-undiscovered idempotency bug (caught during a
    production-readiness audit, not by any prior test): process_parsed_document
    does two separate commits -- (1) the document row with its real checksum,
    then (2) the chunks plus status=PARSED. If a worker is killed between the
    two (a real process crash, not a caught exception), arq redelivers the
    identical job. Before the fix, determine_version's checksum match alone
    was enough to treat the redelivery as "already handled" (is_exact_duplicate
    short-circuit), permanently marking the document PARSED with zero chunks --
    unrecoverable by any future run, since every later attempt sees the same
    matching checksum.

    Simulates the crash directly (a real process-kill can't be injected via
    an exception wrapper here, since nothing in process_parsed_document's
    control flow between the two commits is an injectable seam) by manually
    reproducing the exact intermediate DB state a real crash would leave:
    document row committed with its real checksum, status still PARSING,
    zero chunks persisted.
    """
    document = process_document(
        session,
        s3_client,
        parser_registry,
        language_detector,
        "tenant-acme",
        "doc-crash-recovery",
        BUCKET,
        "sample.html",
        "text/html",
    )
    assert document.status == "PARSED"
    real_checksum = document.checksum
    assert real_checksum != ""

    # Reproduce the crash: chunks are gone (as if the second commit never
    # ran), but the document row keeps its real, already-persisted checksum
    # and reverts to PARSING (the status a real mid-flight crash would leave
    # behind, since the flip to PARSED only happens in that same, never-run
    # second commit).
    ChunkRepository(session).hard_delete_for_document("tenant-acme", "doc-crash-recovery")
    DocumentRepository(session).upsert(
        Document(**{**document.model_dump(), "status": "PARSING"})
    )
    session.commit()
    assert ChunkRepository(session).list_for_document("tenant-acme", "doc-crash-recovery") == []

    # "Redelivery": the identical job runs again against the exact same
    # source content (same checksum) -- this must self-heal, not silently
    # stay stuck.
    healed = process_document(
        session,
        s3_client,
        parser_registry,
        language_detector,
        "tenant-acme",
        "doc-crash-recovery",
        BUCKET,
        "sample.html",
        "text/html",
    )

    assert healed.status == "PARSED"
    assert healed.checksum == real_checksum
    healed_chunks = ChunkRepository(session).list_for_document(
        "tenant-acme", "doc-crash-recovery"
    )
    assert len(healed_chunks) > 0
    assert any("Onboarding Runbook" in c.text for c in healed_chunks)


def test_process_parsed_document_concurrent_calls_for_same_document_do_not_double_chunks(
    language_detector: LanguageDetector, monkeypatch: pytest.MonkeyPatch
) -> None:
    """A real, previously-undiscovered concurrency gap (caught during a
    production-readiness audit, not by any prior test): two workers
    processing the same document_id concurrently (e.g. a redelivered arq
    job racing the original) used to each independently supersede+insert a
    full chunk set, doubling active chunks -- nothing serialized them.

    Simulates two real concurrent callers with two SEPARATE database
    connections/sessions (not one session shared across threads, which
    would just be a different, unrealistic bug) racing to process the
    exact same new document. The advisory lock in
    connectors.postgres.session.advisory_lock must serialize them: exactly
    one real chunk set should exist afterward, not two.

    Thread scheduling alone is not a reliable way to force two threads to
    actually be inside the critical section at the same moment (verified
    empirically: without any delay, both threads' real DB round-trips can
    happen to run sequentially anyway, passing even with the lock removed
    -- a false negative, not proof the lock matters). A deliberate delay
    injected into the FIRST call's chunking step gives the second thread a
    real, guaranteed window to run its own full sequence while the first
    is still in-flight -- the exact interleaving a real crash-and-redeliver
    or a genuine double-enqueue would risk.
    """
    tenant_id = "tenant-acme"
    engine = get_engine(DATABASE_URL)
    session_factory = get_sessionmaker(engine)

    def _parsed_for(document_id: str) -> ParsedDocument:
        return ParsedDocument(
            tenant_id=tenant_id,
            document_id=document_id,
            raw_text="Section One heading and a short paragraph of body text under it.",
            structural_elements=[
                {"category": "Title", "text": "One"},
                {"text": "a"},
                {"text": "b"},
            ],
            mime_type="text/html",
            source_uri=f"s3://rag-worker-test/{document_id}",
            checksum="concurrent-race-checksum",
            acl_principals=["public"],
        )

    # A fresh, unique id per test run (not a fixed literal) -- this test
    # doesn't use the module's shared `session` fixture (which wipes every
    # table before each test), so a fixed id risks colliding with leftover
    # rows from a prior manual/interrupted run of this same test.
    run_id = uuid.uuid4().hex[:8]

    # Control: one real, single, sequential run -- the real chunk count a
    # correct concurrent run must ALSO produce, not a hardcoded/guessed
    # number (this codebase's own chunking strategy determines it).
    control_id = f"doc-concurrent-race-control-{run_id}"
    control_session = session_factory()
    try:
        process_parsed_document(
            control_session,
            language_detector,
            tenant_id,
            control_id,
            "text/html",
            _parsed_for(control_id).source_uri,
            _parsed_for(control_id),
        )
        expected_chunk_count = len(
            ChunkRepository(control_session).list_for_document(
                tenant_id, control_id, active_only=True
            )
        )
    finally:
        control_session.close()
    assert expected_chunk_count > 0

    # The real race: two separate connections/sessions processing the same
    # NEW document_id concurrently. A deliberate delay on the FIRST call to
    # actually reach the chunking step guarantees the second call gets a
    # real window to run its own full sequence while the first is
    # in-flight -- applied only now (after the control run above already
    # used the real, undelayed run_pipeline) so it affects exactly the two
    # concurrent calls below.
    call_lock = threading.Lock()
    call_count = {"n": 0}
    real_run_pipeline = ingestion.worker.run_pipeline  # type: ignore[attr-defined]

    def _delayed_run_pipeline(*args: Any, **kwargs: Any) -> Any:
        with call_lock:
            call_count["n"] += 1
            is_first_call = call_count["n"] == 1
        if is_first_call:
            time.sleep(1.0)
        return real_run_pipeline(*args, **kwargs)

    monkeypatch.setattr(ingestion.worker, "run_pipeline", _delayed_run_pipeline)

    document_id = f"doc-concurrent-race-{run_id}"
    parsed = _parsed_for(document_id)
    errors: list[BaseException] = []

    def _run() -> None:
        thread_session = session_factory()
        try:
            process_parsed_document(
                thread_session,
                language_detector,
                tenant_id,
                document_id,
                "text/html",
                parsed.source_uri,
                parsed,
            )
        except BaseException as exc:  # noqa: BLE001 - captured for the main thread to assert on
            errors.append(exc)
        finally:
            thread_session.close()

    t1 = threading.Thread(target=_run)
    t2 = threading.Thread(target=_run)
    t1.start()
    t2.start()
    t1.join(timeout=30)
    t2.join(timeout=30)

    assert errors == []

    verify_session = session_factory()
    try:
        active_chunks = ChunkRepository(verify_session).list_for_document(
            tenant_id, document_id, active_only=True
        )
        all_chunks = ChunkRepository(verify_session).list_for_document(
            tenant_id, document_id, active_only=False
        )
        assert len(active_chunks) == expected_chunk_count
        # The stronger assertion: TOTAL rows (active + superseded) must also
        # match the single-run control exactly. Checking active-only alone
        # is a false-negative trap -- verified empirically: two real,
        # unsynchronized concurrent writers each insert a full chunk set,
        # but supersede_for_document's "flip whatever's currently active"
        # logic makes the SECOND writer's supersede call silently flip the
        # FIRST writer's already-inserted chunks to "superseded" before
        # inserting its own -- so active_only's count alone still matches
        # the control by coincidence, while real superseded-garbage rows
        # from a document's very first (never-before-superseded) run leak
        # in underneath, which the control (a real first-ever run) proves
        # should be zero.
        assert len(all_chunks) == expected_chunk_count
        document = DocumentRepository(verify_session).get(tenant_id, document_id)
        assert document is not None
        assert document.status == "PARSED"
    finally:
        verify_session.close()


def test_process_document_reupload_different_content_bumps_version_and_supersedes(
    session: Session,
    s3_client: Any,
    parser_registry: ParserRegistry,
    language_detector: LanguageDetector,
) -> None:
    process_document(
        session,
        s3_client,
        parser_registry,
        language_detector,
        "tenant-acme",
        "doc-3",
        BUCKET,
        "sample.html",
        "text/html",
    )

    modified_html = (
        b"<html><body><h1>Changed Runbook</h1><p>Different content now.</p></body></html>"
    )
    s3_client.put_object(Bucket=BUCKET, Key="sample.html", Body=modified_html)

    document = process_document(
        session,
        s3_client,
        parser_registry,
        language_detector,
        "tenant-acme",
        "doc-3",
        BUCKET,
        "sample.html",
        "text/html",
    )

    assert document.version == 2

    doc_repo = DocumentRepository(session)
    chunk_repo = ChunkRepository(session)
    active_chunks = chunk_repo.list_for_document("tenant-acme", "doc-3", active_only=True)
    all_chunks = chunk_repo.list_for_document("tenant-acme", "doc-3", active_only=False)

    assert any("Changed Runbook" in c.text for c in active_chunks)
    assert any(c.status == "superseded" for c in all_chunks)
    stored_document = doc_repo.get("tenant-acme", "doc-3")
    assert stored_document is not None
    assert stored_document.checksum != ""

    # restore original content for any later test relying on it
    s3_client.upload_file(str(FIXTURES / "sample.html"), BUCKET, "sample.html")


def test_process_document_unsupported_mime_type_reaches_unsupported_status(
    session: Session,
    s3_client: Any,
    parser_registry: ParserRegistry,
    language_detector: LanguageDetector,
) -> None:
    _seed_uploaded_document(session, "tenant-acme", "doc-unsupported")

    document = process_document(
        session,
        s3_client,
        parser_registry,
        language_detector,
        "tenant-acme",
        "doc-unsupported",
        BUCKET,
        "sample.html",
        "application/x-totally-unknown-format",
    )

    assert document.status == "UNSUPPORTED"
    assert document.failure_reason is not None
    assert "application/x-totally-unknown-format" in document.failure_reason


def test_process_document_corrupt_file_reaches_failed_parse_not_stuck_at_uploaded(
    session: Session,
    s3_client: Any,
    parser_registry: ParserRegistry,
    language_detector: LanguageDetector,
) -> None:
    # The real bug found during planning: before this retrofit, an
    # exception during parsing happened before any try/except existed,
    # leaving the document stuck at UPLOADED forever. This proves it now
    # reaches a real terminal status instead.
    _seed_uploaded_document(session, "tenant-acme", "doc-corrupt")

    document = process_document(
        session,
        s3_client,
        parser_registry,
        language_detector,
        "tenant-acme",
        "doc-corrupt",
        BUCKET,
        "sample_corrupt.pdf",
        "application/pdf",
    )

    assert document.status == "FAILED_PARSE"
    assert document.failure_reason is not None


def test_process_document_password_protected_pdf_reaches_quarantined_status(
    session: Session,
    s3_client: Any,
    parser_registry: ParserRegistry,
    language_detector: LanguageDetector,
) -> None:
    _seed_uploaded_document(session, "tenant-acme", "doc-quarantined")

    document = process_document(
        session,
        s3_client,
        parser_registry,
        language_detector,
        "tenant-acme",
        "doc-quarantined",
        BUCKET,
        "sample_encrypted.pdf",
        "application/pdf",
    )

    assert document.status == "QUARANTINED"
    assert document.failure_reason == "password-protected file"


def test_process_document_oversized_file_reaches_unsupported_without_downloading(
    session: Session,
    s3_client: Any,
    parser_registry: ParserRegistry,
    language_detector: LanguageDetector,
) -> None:
    # A real object in MinIO, checked against a deliberately tiny ceiling --
    # proves the pre-flight HEAD-based size check (not a mock) actually
    # rejects it before any download/parse is attempted.
    _seed_uploaded_document(session, "tenant-acme", "doc-oversized")
    real_size = s3_client.head_object(Bucket=BUCKET, Key="sample.html")["ContentLength"]
    tiny_ceiling = IngestionSettings(max_document_size_bytes=real_size - 1)

    document = process_document(
        session,
        s3_client,
        parser_registry,
        language_detector,
        "tenant-acme",
        "doc-oversized",
        BUCKET,
        "sample.html",
        "text/html",
        settings=tiny_ceiling,
    )

    assert document.status == "UNSUPPORTED"
    assert document.failure_reason is not None
    assert "max_document_size_bytes" in document.failure_reason


def test_process_document_routes_low_density_plain_text_through_chunking_policy(
    session: Session,
    s3_client: Any,
    parser_registry: ParserRegistry,
    language_detector: LanguageDetector,
) -> None:
    # Proves worker.py actually CALLS ChunkingPolicy and routes to its
    # outcome, not just that decide_chunking_strategy() works in isolation.
    # sample.txt has no structural_elements at all (PlainTextParser always
    # returns []), so heading_density is 0.0 -> config/policies/chunking
    # .yaml's "plain_or_low_structure" rule -> fixed_size, NOT the
    # previously-hardcoded StructureAwareChunker. FixedSizeChunker's chunks
    # never set a page_number key at all; StructureAwareChunker's always
    # do (even if None) -- a real, observable difference between the two.
    document = process_document(
        session,
        s3_client,
        parser_registry,
        language_detector,
        "tenant-acme",
        "doc-plain-text",
        BUCKET,
        "sample.txt",
        "text/plain",
    )

    assert document.status == "PARSED"
    chunks = ChunkRepository(session).list_for_document("tenant-acme", "doc-plain-text")
    assert len(chunks) > 0
    assert all("page_number" not in c.metadata for c in chunks)
