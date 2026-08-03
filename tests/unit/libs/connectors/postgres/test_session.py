from collections.abc import Generator

import pytest
from connectors.postgres.session import (
    DatabaseSettings,
    advisory_lock,
    get_engine,
    get_sessionmaker,
)
from sqlalchemy import text
from sqlalchemy.orm import Session

DATABASE_URL = "postgresql+psycopg://rag:rag@localhost:5432/rag_platform"


@pytest.fixture()
def session_a() -> Generator[Session, None, None]:
    engine = get_engine(DATABASE_URL)
    factory = get_sessionmaker(engine)
    sess = factory()
    yield sess
    sess.close()


@pytest.fixture()
def session_b() -> Generator[Session, None, None]:
    # A genuinely SEPARATE connection from session_a -- Postgres advisory
    # locks are scoped to the holding connection, not the Python process,
    # so testing real mutual exclusion requires two real connections, not
    # one session used twice.
    engine = get_engine(DATABASE_URL)
    factory = get_sessionmaker(engine)
    sess = factory()
    yield sess
    sess.close()


def _try_lock(session: Session, key: str) -> bool:
    return bool(
        session.execute(
            text("SELECT pg_try_advisory_lock(hashtext(:key))"), {"key": key}
        ).scalar()
    )


def _unlock(session: Session, key: str) -> None:
    session.execute(text("SELECT pg_advisory_unlock(hashtext(:key))"), {"key": key})


def test_advisory_lock_blocks_a_second_connection_holding_the_same_key(
    session_a: Session, session_b: Session
) -> None:
    key = "test-advisory-lock-key"
    with advisory_lock(session_a, key):
        # A second, real, separate connection cannot acquire the same key
        # while session_a holds it -- pg_try_advisory_lock (non-blocking)
        # returns False instead of hanging, so this is a fast, deterministic
        # proof of real mutual exclusion, not a timing-dependent one.
        assert _try_lock(session_b, key) is False

    # Released when the `with` block exits -- now session_b can acquire it.
    assert _try_lock(session_b, key) is True
    _unlock(session_b, key)


def test_advisory_lock_with_different_keys_does_not_contend(
    session_a: Session, session_b: Session
) -> None:
    with advisory_lock(session_a, "key-one"):
        assert _try_lock(session_b, "key-two") is True
        _unlock(session_b, "key-two")


def test_advisory_lock_releases_on_exception(session_a: Session, session_b: Session) -> None:
    key = "test-advisory-lock-exception-key"
    with pytest.raises(RuntimeError):
        with advisory_lock(session_a, key):
            raise RuntimeError("boom")

    # Still released even though the block raised -- the `finally` in
    # advisory_lock's own implementation guarantees this.
    assert _try_lock(session_b, key) is True
    _unlock(session_b, key)


def test_get_engine_applies_explicit_pool_settings_not_sqlalchemy_defaults() -> None:
    engine = get_engine(DATABASE_URL)
    try:
        # SQLAlchemy's own real defaults are pool_pre_ping=False and
        # pool_recycle=-1 (never) -- confirmed against the installed
        # SQLAlchemy package. A real connection succeeding proves
        # pool_pre_ping's "SELECT 1" probe doesn't break normal use.
        assert engine.pool._pre_ping is True
        assert engine.pool._recycle == 1800
        assert engine.pool.size() == 5  # type: ignore[attr-defined]
        with engine.connect() as conn:
            assert conn.execute(text("SELECT 1")).scalar() == 1
    finally:
        engine.dispose()


def test_get_engine_pool_settings_are_configurable_via_database_settings() -> None:
    engine = get_engine(
        DATABASE_URL, settings=DatabaseSettings(pool_size=2, max_overflow=1, pool_recycle=60)
    )
    try:
        assert engine.pool.size() == 2  # type: ignore[attr-defined]
        assert engine.pool._recycle == 60
    finally:
        engine.dispose()
