"""
Request-scoped monotonic deadline propagation for bounded webhook HTTP timeouts.
"""
from contextlib import contextmanager
from contextvars import ContextVar
import time

_request_deadline: ContextVar = ContextVar("request_deadline", default=None)
MIN_HTTP_TIMEOUT = 0.5


@contextmanager
def request_deadline(budget_seconds):
    """Set a monotonic deadline for outbound HTTP requests within the current context."""
    deadline = time.monotonic() + float(budget_seconds)
    token = _request_deadline.set(deadline)
    try:
        yield deadline
    finally:
        _request_deadline.reset(token)


def get_request_deadline():
    """Return the active monotonic deadline float, or None if unbounded."""
    return _request_deadline.get()


def capped_timeout(default_timeout):
    """Cap default_timeout to the remaining request deadline, raising TimeoutError if expired."""
    deadline = _request_deadline.get()
    if deadline is None:
        return default_timeout
    remaining = deadline - time.monotonic()
    if remaining <= 0:
        raise TimeoutError("Webhook deadline exceeded")
    return min(float(default_timeout), max(MIN_HTTP_TIMEOUT, remaining))
