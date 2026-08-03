from collections.abc import Generator
from contextlib import contextmanager

from pydantic_settings import BaseSettings, SettingsConfigDict
from sqlalchemy import Engine, create_engine, text
from sqlalchemy.orm import Session, sessionmaker


class DatabaseSettings(BaseSettings):
    model_config = SettingsConfigDict(env_prefix="")

    database_url: str = "postgresql+psycopg://rag:rag@localhost:5432/rag_platform"
    # Production-readiness fix (caught during a real audit): create_engine()
    # was called with zero pool configuration -- SQLAlchemy's own real
    # defaults (pool_size=5, max_overflow=10, pool_pre_ping=False,
    # pool_recycle=-1 i.e. never, confirmed against the installed SQLAlchemy
    # package) mean a connection dropped by the DB/a load balancer/a cloud
    # provider's idle-connection reaper is only discovered when a query
    # against it fails, and there is no bound on how many concurrent
    # sessions each of the 5 services can open. Explicit values here (still
    # small, single-instance-appropriate defaults, not derived from a
    # specific load test -- a stated ASSUMPTION) plus pool_pre_ping=True
    # (issues a cheap "SELECT 1" before handing out a pooled connection,
    # transparently reconnecting if it's gone stale) close both gaps.
    pool_size: int = 5
    max_overflow: int = 10
    pool_timeout: int = 30
    pool_recycle: int = 1800


def get_engine(database_url: str | None = None, settings: DatabaseSettings | None = None) -> Engine:
    settings = settings or DatabaseSettings()
    url = database_url or settings.database_url
    return create_engine(
        url,
        pool_pre_ping=True,
        pool_size=settings.pool_size,
        max_overflow=settings.max_overflow,
        pool_timeout=settings.pool_timeout,
        pool_recycle=settings.pool_recycle,
    )


def get_sessionmaker(engine: Engine) -> sessionmaker[Session]:
    return sessionmaker(bind=engine, expire_on_commit=False)


@contextmanager
def session_scope(session_factory: sessionmaker[Session]) -> Generator[Session, None, None]:
    session = session_factory()
    try:
        yield session
        session.commit()
    except Exception:
        session.rollback()
        raise
    finally:
        session.close()


@contextmanager
def advisory_lock(session: Session, key: str) -> Generator[None, None, None]:
    """A real, previously-undiscovered concurrency gap (caught during a
    production-readiness audit): two arq workers processing the same
    document_id concurrently (e.g. a redelivered job racing the original,
    or two independently-enqueued jobs for the same upload) could each
    independently supersede+insert a full chunk set, doubling active
    chunks -- nothing in ChunkRepository/DocumentRepository takes any lock.

    A session-level Postgres advisory lock, keyed by `hashtext(key)` (a
    real Postgres builtin, not a hand-rolled hash -- guarantees the same
    hash Postgres itself would use, avoiding any risk of a Python-side hash
    disagreeing with a future direct-SQL caller), serializes concurrent
    callers using the same key: the second caller blocks at
    `pg_advisory_lock` until the first releases, then proceeds against
    whatever state the first left behind -- turning a silent double-write
    race into a safe, sequential retry.

    Session-level (not the lighter `pg_advisory_xact_lock`) because the
    critical section this protects spans multiple separate commits, not
    one transaction -- released explicitly in `finally`, not implicitly at
    commit time.
    """
    session.execute(text("SELECT pg_advisory_lock(hashtext(:key))"), {"key": key})
    try:
        yield
    finally:
        session.execute(text("SELECT pg_advisory_unlock(hashtext(:key))"), {"key": key})
