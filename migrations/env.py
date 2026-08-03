import sys
from logging.config import fileConfig
from pathlib import Path

from alembic import context
from sqlalchemy import engine_from_config, pool

# The real, shared ORM schema every service already reads/writes via
# Base.metadata.create_all() (services never had any real migration path
# before this) -- connectors.postgres is a workspace member, not installed
# system-wide, so its src/ dir must be on sys.path for this standalone
# script to import it, same as pyproject.toml's own [tool.pytest.ini_options]
# pythonpath list already does for the test suite.
sys.path.insert(0, str(Path(__file__).resolve().parents[1] / "libs" / "connectors" / "src"))

from connectors.postgres.orm import Base  # noqa: E402
from connectors.postgres.session import DatabaseSettings  # noqa: E402

# this is the Alembic Config object, which provides
# access to the values within the .ini file in use.
config = context.config

# Interpret the config file for Python logging.
# This line sets up loggers basically.
#
# Bug fix (caught during a full-suite production-readiness test run):
# logging.config.fileConfig()'s real default is disable_existing_loggers=
# True -- it disables every Logger instance that already existed at call
# time (confirmed against the stdlib), not just ones it (re)configures.
# Running Alembic in-process (as tests/integration/test_migrations.py
# does, and as any future admin/replay tooling importing this module
# would) silently killed every other already-created logger
# (core.policy_engine, observability's JSONFormatter-backed loggers, etc.)
# for the rest of that process -- surfaced as `evaluate_policy`'s own
# tests losing their captured log records only when run in the same
# pytest session as an Alembic-driven integration test, never in
# isolation. disable_existing_loggers=False scopes this to configuring
# alembic.ini's OWN loggers, without silencing anyone else's.
if config.config_file_name is not None:
    fileConfig(config.config_file_name, disable_existing_loggers=False)

# The real, shared metadata every service's Base.metadata.create_all() call
# already builds from -- autogenerate diffs against this, not a
# hand-maintained copy that could drift from the real ORM models.
target_metadata = Base.metadata

# Same DATABASE_URL env var (default matching DatabaseSettings' own real
# default) every service already reads via connectors.postgres.session
# .get_engine() -- migrations must run against the same real connection
# target the app itself uses, not a second, independently-configured one.
config.set_main_option("sqlalchemy.url", DatabaseSettings().database_url)

# other values from the config, defined by the needs of env.py,
# can be acquired:
# my_important_option = config.get_main_option("my_important_option")
# ... etc.


def run_migrations_offline() -> None:
    """Run migrations in 'offline' mode.

    This configures the context with just a URL
    and not an Engine, though an Engine is acceptable
    here as well.  By skipping the Engine creation
    we don't even need a DBAPI to be available.

    Calls to context.execute() here emit the given string to the
    script output.

    """
    url = config.get_main_option("sqlalchemy.url")
    context.configure(
        url=url,
        target_metadata=target_metadata,
        literal_binds=True,
        dialect_opts={"paramstyle": "named"},
    )

    with context.begin_transaction():
        context.run_migrations()


def run_migrations_online() -> None:
    """Run migrations in 'online' mode.

    In this scenario we need to create an Engine
    and associate a connection with the context.

    """
    connectable = engine_from_config(
        config.get_section(config.config_ini_section, {}),
        prefix="sqlalchemy.",
        poolclass=pool.NullPool,
    )

    with connectable.connect() as connection:
        context.configure(
            connection=connection, target_metadata=target_metadata
        )

        with context.begin_transaction():
            context.run_migrations()


if context.is_offline_mode():
    run_migrations_offline()
else:
    run_migrations_online()
