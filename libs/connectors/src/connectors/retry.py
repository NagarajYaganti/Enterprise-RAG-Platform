"""Shared tenacity retry decorators for the Qdrant and OpenSearch adapters.

Production-readiness fix (caught during a real audit): neither store had
ANY retry or timeout handling at all -- a single dropped connection or a
transient 5xx from either store failed the caller's request outright. Each
decorator here retries only genuinely transient conditions (connection
failures, timeouts, and 5xx responses), never a client-shaped error like a
malformed query or a 404 -- retrying those would never fix them and would
just add latency to a real, already-final failure.
"""

from typing import Any

from opensearchpy.exceptions import ConnectionError as OpenSearchConnectionError
from opensearchpy.exceptions import ConnectionTimeout as OpenSearchConnectionTimeout
from opensearchpy.exceptions import TransportError as OpenSearchTransportError
from qdrant_client.http.exceptions import (
    ResponseHandlingException as QdrantResponseHandlingException,
)
from qdrant_client.http.exceptions import UnexpectedResponse as QdrantUnexpectedResponse
from tenacity import retry, retry_if_exception, stop_after_attempt, wait_exponential


def _is_transient_qdrant_error(exc: BaseException) -> bool:
    # ResponseHandlingException wraps a real connection-level failure (e.g.
    # httpx.ConnectError/ReadTimeout) -- confirmed against the installed
    # qdrant-client's own exception source. UnexpectedResponse is qdrant's
    # non-2xx wrapper; only a >=500 status is treated as transient, never a
    # 4xx (a malformed filter, a missing collection, etc. -- retrying those
    # would never fix them).
    if isinstance(exc, QdrantResponseHandlingException):
        return True
    if isinstance(exc, QdrantUnexpectedResponse):
        return exc.status_code is not None and exc.status_code >= 500
    return False


def _is_transient_opensearch_error(exc: BaseException) -> bool:
    # ConnectionError/ConnectionTimeout are real connection-level failures
    # -- confirmed against the installed opensearch-py's own exception
    # hierarchy (both subclass TransportError). A bare TransportError's
    # status_code is only treated as transient for a >=500 response; a 4xx
    # (bad query DSL, missing index, etc.) is a real, final client error.
    if isinstance(exc, (OpenSearchConnectionError, OpenSearchConnectionTimeout)):
        return True
    if isinstance(exc, OpenSearchTransportError):
        status_code = exc.status_code
        return isinstance(status_code, int) and status_code >= 500
    return False


def qdrant_retry(func: Any) -> Any:
    return retry(
        retry=retry_if_exception(_is_transient_qdrant_error),
        stop=stop_after_attempt(3),
        wait=wait_exponential(multiplier=1, min=1, max=10),
        reraise=True,
    )(func)


def opensearch_retry(func: Any) -> Any:
    return retry(
        retry=retry_if_exception(_is_transient_opensearch_error),
        stop=stop_after_attempt(3),
        wait=wait_exponential(multiplier=1, min=1, max=10),
        reraise=True,
    )(func)
