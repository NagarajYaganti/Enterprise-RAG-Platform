from unittest.mock import MagicMock

import pytest
from embedding.worker import MAX_TRIES, WorkerSettings, on_shutdown


@pytest.mark.asyncio
async def test_on_shutdown_disposes_the_engine_and_closes_the_store_clients() -> None:
    """Production-readiness regression test: on_shutdown previously didn't
    exist at all -- a SIGTERM/redeploy leaked the Postgres connection
    pool and the Qdrant/OpenSearch clients' own connections instead of
    releasing them.
    """
    mock_engine = MagicMock()
    mock_qdrant_client = MagicMock()
    mock_opensearch_client = MagicMock()
    ctx = {
        "engine": mock_engine,
        "qdrant_client": mock_qdrant_client,
        "opensearch_client": mock_opensearch_client,
    }

    await on_shutdown(ctx)

    mock_engine.dispose.assert_called_once()
    mock_qdrant_client.close.assert_called_once()
    mock_opensearch_client.close.assert_called_once()


@pytest.mark.asyncio
async def test_on_shutdown_tolerates_a_ctx_missing_the_expected_keys() -> None:
    await on_shutdown({})


def test_worker_settings_sets_a_bounded_job_completion_wait() -> None:
    # arq's own real default is 0 (confirmed against the installed
    # version) -- a SIGTERM would cancel in-flight jobs immediately
    # without this.
    assert WorkerSettings.job_completion_wait > 0


def test_worker_settings_registers_on_shutdown() -> None:
    assert WorkerSettings.on_shutdown is on_shutdown


def test_worker_settings_max_tries_matches_the_dlq_threshold() -> None:
    assert WorkerSettings.max_tries == MAX_TRIES
