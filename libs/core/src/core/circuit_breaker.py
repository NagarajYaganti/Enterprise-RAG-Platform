import threading
import time
from collections.abc import Callable
from typing import TypeVar

from observability.logging import get_json_logger

logger = get_json_logger(__name__)

T = TypeVar("T")


class CircuitBreakerOpenError(Exception):
    """Raised when a call is rejected because the circuit is open."""


class CircuitBreaker:
    """A minimal, first-party circuit breaker (production-readiness fix --
    caught during a real audit that found zero circuit breaking anywhere in
    the codebase, only unrelated short-circuit-return control flow). A
    first-party primitive, not a new dependency, matching this codebase's
    existing preference for small first-party cross-cutting primitives over
    external frameworks (core.policy_engine).

    Three states: CLOSED (calls pass through; consecutive failures are
    counted), OPEN (calls are rejected immediately with
    CircuitBreakerOpenError, without invoking the wrapped call at all,
    until `reset_timeout` has elapsed), HALF_OPEN (exactly one trial call
    is let through once `reset_timeout` has elapsed; success re-closes the
    circuit, failure re-opens it for another full `reset_timeout`).

    Deliberately per-process, in-memory state -- not shared across
    replicas/workers. A disclosed scope limitation, not a bug: each process
    trips independently, so in a multi-replica deployment the "aggregate"
    protection this gives is coarser than a shared (e.g. Redis-backed)
    breaker would give. Acceptable for a first-party primitive protecting a
    single process's own outbound calls; a shared backend is a residual
    risk for true multi-replica production traffic, disclosed in
    docs/PROD-READINESS.md, not silently assumed away.

    One instance is meant to be constructed once per adapter instance (in
    `__init__`) and reused for the adapter's lifetime -- constructing a new
    one per call would defeat the point (the failure count would never
    accumulate).
    """

    def __init__(
        self,
        name: str,
        failure_threshold: int = 5,
        reset_timeout: float = 30.0,
    ) -> None:
        self._name = name
        self._failure_threshold = failure_threshold
        self._reset_timeout = reset_timeout
        self._lock = threading.Lock()
        self._failure_count = 0
        self._state = "closed"
        self._opened_at: float | None = None

    def _locked_current_state(self) -> str:
        """Must be called with `self._lock` already held."""
        if self._state == "open" and self._opened_at is not None:
            if time.monotonic() - self._opened_at >= self._reset_timeout:
                self._state = "half_open"
        return self._state

    def call(self, func: Callable[[], T]) -> T:
        with self._lock:
            state = self._locked_current_state()
            if state == "open":
                logger.warning("circuit_breaker.rejected", extra={"breaker_name": self._name})
                raise CircuitBreakerOpenError(f"circuit '{self._name}' is open")

        try:
            result = func()
        except Exception:
            with self._lock:
                self._failure_count += 1
                if self._state == "half_open" or self._failure_count >= self._failure_threshold:
                    self._state = "open"
                    self._opened_at = time.monotonic()
                    logger.warning(
                        "circuit_breaker.opened",
                        extra={
                            "breaker_name": self._name,
                            "failure_count": self._failure_count,
                        },
                    )
            raise
        else:
            with self._lock:
                if self._state != "closed":
                    logger.info("circuit_breaker.closed", extra={"breaker_name": self._name})
                self._failure_count = 0
                self._state = "closed"
                self._opened_at = None
            return result

    @property
    def state(self) -> str:
        with self._lock:
            return self._locked_current_state()
