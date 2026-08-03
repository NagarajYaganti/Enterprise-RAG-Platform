"""Real, automated proof that the Alembic migrations are actually
reversible -- not just manually verified once. Runs upgrade -> downgrade ->
upgrade against a dedicated, throwaway Postgres database (never the shared
`rag_platform` dev database every other test uses), via Alembic's own real
Python API (alembic.command), not a shelled-out CLI call.
"""

from collections.abc import Generator
from pathlib import Path

import psycopg
import pytest
from alembic import command
from alembic.config import Config
from sqlalchemy import create_engine, inspect

REPO_ROOT = Path(__file__).resolve().parents[2]
ALEMBIC_INI = REPO_ROOT / "alembic.ini"
ADMIN_DATABASE_URL = "postgresql://rag:rag@localhost:5432/rag_platform"
TEST_DB_NAME = "rag_platform_migration_test"
TEST_DATABASE_URL = f"postgresql+psycopg://rag:rag@localhost:5432/{TEST_DB_NAME}"

EXPECTED_TABLES = {
    "chat_turns",
    "chunks",
    "documents",
    "entities",
    "relations",
    "token_usage",
}


@pytest.fixture()
def alembic_test_db() -> Generator[None, None, None]:
    # A dedicated, throwaway database -- never the shared `rag_platform` dev
    # database every other test in this suite reads/writes, so this test's
    # real DROP TABLE/CREATE TABLE churn can never affect anything else.
    admin_conn = psycopg.connect(ADMIN_DATABASE_URL, autocommit=True)
    try:
        admin_conn.execute(f'DROP DATABASE IF EXISTS "{TEST_DB_NAME}"')
        admin_conn.execute(f'CREATE DATABASE "{TEST_DB_NAME}"')
    finally:
        admin_conn.close()

    yield

    admin_conn = psycopg.connect(ADMIN_DATABASE_URL, autocommit=True)
    try:
        admin_conn.execute(f'DROP DATABASE IF EXISTS "{TEST_DB_NAME}"')
    finally:
        admin_conn.close()


def _real_table_names() -> set[str]:
    engine = create_engine(TEST_DATABASE_URL)
    try:
        return set(inspect(engine).get_table_names())
    finally:
        engine.dispose()


def test_migrations_are_reversible_upgrade_downgrade_upgrade(
    alembic_test_db: None, monkeypatch: pytest.MonkeyPatch
) -> None:
    monkeypatch.setenv("DATABASE_URL", TEST_DATABASE_URL)
    config = Config(str(ALEMBIC_INI))

    command.upgrade(config, "head")
    tables_after_first_upgrade = _real_table_names()
    assert EXPECTED_TABLES <= tables_after_first_upgrade

    engine = create_engine(TEST_DATABASE_URL)
    try:
        unique_constraint_names = {
            uc["name"] for uc in inspect(engine).get_unique_constraints("documents")
        }
    finally:
        engine.dispose()
    assert "uq_documents_tenant_source_uri" in unique_constraint_names

    command.downgrade(config, "base")
    tables_after_downgrade = _real_table_names()
    # Only alembic's own bookkeeping table survives a real full downgrade --
    # every real schema table this platform uses must be genuinely gone.
    assert tables_after_downgrade - {"alembic_version"} == set()

    command.upgrade(config, "head")
    tables_after_second_upgrade = _real_table_names()
    assert EXPECTED_TABLES <= tables_after_second_upgrade
