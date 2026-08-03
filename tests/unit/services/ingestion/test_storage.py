from typing import Any, cast

from ingestion.storage import StorageSettings, get_s3_client


def test_get_s3_client_sets_explicit_connect_and_read_timeouts() -> None:
    """Production-readiness regression test: get_s3_client previously built
    a Config with no timeout at all -- botocore's own real defaults are 60s
    connect / 60s read (confirmed against the installed botocore's
    `Config.OPTION_DEFAULTS`), which could stall an ingestion worker on one
    hung request far longer than reasonable for a local/regional store.
    """
    client = cast(Any, get_s3_client())

    assert client.meta.config.connect_timeout == 10
    assert client.meta.config.read_timeout == 30


def test_get_s3_client_enables_standard_retry_mode() -> None:
    client = cast(Any, get_s3_client())

    assert client.meta.config.retries["mode"] == "standard"


def test_get_s3_client_uses_provided_settings() -> None:
    client = cast(
        Any, get_s3_client(StorageSettings(s3_bucket="custom-bucket", s3_region="eu-west-1"))
    )

    assert client.meta.region_name == "eu-west-1"
