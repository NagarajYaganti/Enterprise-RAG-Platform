import time

import pytest
from core.circuit_breaker import CircuitBreaker, CircuitBreakerOpenError


def _boom() -> None:
    raise RuntimeError("boom")


def _ok() -> str:
    return "ok"


def test_closed_circuit_lets_calls_through() -> None:
    breaker = CircuitBreaker("test", failure_threshold=3)
    assert breaker.call(_ok) == "ok"
    assert breaker.state == "closed"


def test_circuit_opens_after_reaching_the_failure_threshold() -> None:
    breaker = CircuitBreaker("test", failure_threshold=3, reset_timeout=60.0)

    for _ in range(3):
        with pytest.raises(RuntimeError):
            breaker.call(_boom)

    assert breaker.state == "open"


def test_open_circuit_rejects_calls_without_invoking_the_function() -> None:
    breaker = CircuitBreaker("test", failure_threshold=1, reset_timeout=60.0)
    calls = {"n": 0}

    def _counting_boom() -> None:
        calls["n"] += 1
        raise RuntimeError("boom")

    with pytest.raises(RuntimeError):
        breaker.call(_counting_boom)
    assert breaker.state == "open"

    # The circuit is open -- the wrapped function must NOT be invoked again.
    with pytest.raises(CircuitBreakerOpenError):
        breaker.call(_counting_boom)
    assert calls["n"] == 1


def test_a_success_before_the_threshold_resets_the_failure_count() -> None:
    breaker = CircuitBreaker("test", failure_threshold=2, reset_timeout=60.0)

    with pytest.raises(RuntimeError):
        breaker.call(_boom)
    assert breaker.call(_ok) == "ok"

    # One more failure alone should not be enough to open a 2-threshold
    # breaker, since the prior success reset the count back to zero.
    with pytest.raises(RuntimeError):
        breaker.call(_boom)
    assert breaker.state == "closed"


def test_circuit_transitions_to_half_open_after_reset_timeout_and_a_success_closes_it() -> None:
    breaker = CircuitBreaker("test", failure_threshold=1, reset_timeout=0.05)

    with pytest.raises(RuntimeError):
        breaker.call(_boom)
    assert breaker.state == "open"

    time.sleep(0.06)
    assert breaker.state == "half_open"

    assert breaker.call(_ok) == "ok"
    assert breaker.state == "closed"


def test_a_failed_half_open_trial_call_reopens_the_circuit() -> None:
    breaker = CircuitBreaker("test", failure_threshold=1, reset_timeout=0.05)

    with pytest.raises(RuntimeError):
        breaker.call(_boom)
    time.sleep(0.06)
    assert breaker.state == "half_open"

    with pytest.raises(RuntimeError):
        breaker.call(_boom)
    assert breaker.state == "open"
