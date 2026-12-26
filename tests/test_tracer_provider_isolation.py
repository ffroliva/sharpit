"""A test module that sets OpenTelemetry's global tracer provider does not leave it to the modules after it."""

import pytest
from tests._tracer_provider import kept_tracer_provider

trace = pytest.importorskip("opentelemetry.trace")
sdk = pytest.importorskip("opentelemetry.sdk.trace")


def test_a_provider_set_inside_is_gone_afterwards_and_the_next_one_can_be_set() -> None:
    before = trace._TRACER_PROVIDER
    for _ in range(2):  # the API accepts one provider per process: a second round needs its flag back too
        provider = sdk.TracerProvider()
        with kept_tracer_provider():
            trace.set_tracer_provider(provider)
            assert trace._TRACER_PROVIDER is provider
        assert trace._TRACER_PROVIDER is before


def test_every_test_module_runs_inside_it(request: pytest.FixtureRequest) -> None:
    assert "_own_tracer_provider" in request.fixturenames
