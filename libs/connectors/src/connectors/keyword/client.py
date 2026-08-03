from opensearchpy import OpenSearch
from pydantic_settings import BaseSettings, SettingsConfigDict


class OpenSearchSettings(BaseSettings):
    model_config = SettingsConfigDict(env_prefix="")

    opensearch_host: str = "localhost"
    opensearch_port: int = 9200
    # Production-readiness fix (caught during a real audit): the client was
    # constructed with no explicit timeout -- the installed opensearch-py's
    # own real default is 10s (confirmed in
    # `opensearchpy/connection/base.py`); 30s here is a stated ASSUMPTION
    # (not derived from a specific SLA), chosen for bulk indexing calls.
    # `retry_on_timeout=True` (opensearch-py's own real transport-level
    # retry, `max_retries` already defaults to 3) was never enabled before,
    # so a single slow node previously failed the whole request immediately
    # instead of retrying against another/the same node.
    opensearch_timeout: int = 30


def get_opensearch_client(
    host: str | None = None, port: int | None = None, settings: OpenSearchSettings | None = None
) -> OpenSearch:
    settings = settings or OpenSearchSettings()
    resolved_host = host or settings.opensearch_host
    resolved_port = port or settings.opensearch_port
    return OpenSearch(
        hosts=[{"host": resolved_host, "port": resolved_port}],
        use_ssl=False,
        verify_certs=False,
        timeout=settings.opensearch_timeout,
        retry_on_timeout=True,
    )
