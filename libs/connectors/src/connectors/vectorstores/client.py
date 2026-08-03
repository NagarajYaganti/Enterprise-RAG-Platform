from pydantic_settings import BaseSettings, SettingsConfigDict
from qdrant_client import QdrantClient


class QdrantSettings(BaseSettings):
    model_config = SettingsConfigDict(env_prefix="")

    qdrant_url: str = "http://localhost:6333"
    # Production-readiness fix (caught during a real audit): the client was
    # constructed with no explicit timeout at all (confirmed via
    # `inspect.signature(QdrantClient.__init__)` that `timeout` defaults to
    # `None`, i.e. left to the underlying HTTP client's own default rather
    # than a value this codebase controls). 30s here is a stated ASSUMPTION
    # (not derived from a specific SLA), chosen to comfortably cover a bulk
    # `upsert` of many points.
    qdrant_timeout: int = 30


def get_qdrant_client(
    url: str | None = None, settings: QdrantSettings | None = None
) -> QdrantClient:
    settings = settings or QdrantSettings()
    return QdrantClient(url=url or settings.qdrant_url, timeout=settings.qdrant_timeout)
