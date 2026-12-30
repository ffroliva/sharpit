"""OpenTelemetry's global tracer provider, put back after a test module that sets it. A module of its own: the name
``conftest`` means another file once a run has collected a nested one."""

import sys
from collections.abc import Iterator
from contextlib import contextmanager


@contextmanager
def kept_tracer_provider() -> Iterator[None]:
    """FastAPI records a span per request while a provider is set, and every installed console adds a processor that the
    SDK cannot remove: one module that leaves its provider behind slows each request of all modules after it."""
    trace = sys.modules.get("opentelemetry.trace")
    before = getattr(trace, "_TRACER_PROVIDER", None)
    yield
    trace = sys.modules.get("opentelemetry.trace")
    once = getattr(trace, "_TRACER_PROVIDER_SET_ONCE", None)  # absent: not imported, or a stand-in of a test
    if trace is not None and once is not None and trace._TRACER_PROVIDER is not before:
        trace._TRACER_PROVIDER = before
        once._done = before is not None
