from unittest.mock import MagicMock

import pytest
from ingestion.worker import MAX_TRIES, WorkerSettings, on_shutdown


@pytest.mark.asyncio
async def test_on_shutdown_disposes_the_engine_and_closes_the_s3_client() -> None:
    """Production-readiness regression test: on_shutdown previously didn't
    exist at all -- a SIGTERM/redeploy leaked the Postgres connection pool
    and the S3 client's own connection pool instead of releasing them.
    """
    mock_engine = MagicMock()
    mock_s3_client = MagicMock()
    ctx = {"engine": mock_engine, "s3_client": mock_s3_client}

    await on_shutdown(ctx)

    mock_engine.dispose.assert_called_once()
    mock_s3_client.close.assert_called_once()


@pytest.mark.asyncio
async def test_on_shutdown_tolerates_a_ctx_missing_the_expected_keys() -> None:
    """A ctx without engine/s3_client (e.g. on_startup never ran, or a
    direct unit-level call) must not raise -- shutdown cleanup is
    best-effort, not a hard requirement for a clean process exit.
    """
    await on_shutdown({})


def test_worker_settings_sets_a_bounded_job_completion_wait() -> None:
    # arq's own real default is 0 (confirmed against the installed
    # version) -- a SIGTERM would cancel in-flight jobs immediately
    # without this.
    assert WorkerSettings.job_completion_wait > 0


def test_worker_settings_registers_on_shutdown() -> None:
    assert WorkerSettings.on_shutdown is on_shutdown


def test_worker_settings_max_tries_matches_the_dlq_threshold() -> None:
    # DLQ push (see ingestion.worker.parse_document) only fires on the
    # LAST allowed try -- WorkerSettings.max_tries must actually be the
    # same MAX_TRIES the DLQ push logic checks against, or the two would
    # silently drift apart.
    assert WorkerSettings.max_tries == MAX_TRIES
