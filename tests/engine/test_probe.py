"""HTTP Probe validation (ported from BootUI ``HttpProbeServiceTests`` / ``HttpProbeLimitsTests``)."""

from __future__ import annotations

import asyncio
import contextlib
import contextvars
import gc
import warnings
from typing import Any

import pytest

from sharpit.engine.paging import BadRequest
from sharpit.engine.probe import RESTRICTED_HEADERS, ProbeSlots, await_host, validate_probe


@pytest.mark.parametrize(
    ("body", "message"),
    [
        ({"method": "G" * 33, "path": "/"}, "HTTP Probe request method exceeds the maximum of 32 bytes"),
        (
            {"method": "TRACE", "path": "/"},
            "HTTP Probe request method must be one of GET, HEAD, POST, PUT, PATCH, DELETE, OPTIONS",
        ),
        ({"method": "GET", "path": "/" + "x" * 2048}, "HTTP Probe request path exceeds the maximum of 2048 bytes"),
        ({"method": "GET", "path": "owners"}, "HTTP Probe request path must start with '/'"),
        ({"method": "GET", "path": "//evil.example/a"}, "HTTP Probe request path must not include a host"),
        ({"method": "GET", "path": "/a/../b"}, "HTTP Probe request path must not contain '..' segments"),
        (
            {"method": "POST", "path": "/", "body": "x" * (64 * 1024 + 1)},
            "HTTP Probe request body exceeds the maximum of 65536 bytes",
        ),
        (
            {"method": "GET", "path": "/", "headers": {f"X-{i}": "v" for i in range(51)}},
            "HTTP Probe request exceeds the maximum of 50 request headers",
        ),
        (
            {"method": "GET", "path": "/", "headers": {"X" * 257: "v"}},
            "HTTP Probe request header name exceeds the maximum of 256 bytes",
        ),
        (
            {"method": "GET", "path": "/", "headers": {"X-Big": "v" * 8193}},
            "HTTP Probe request header value exceeds the maximum of 8192 bytes",
        ),
        (
            {"method": "GET", "path": "/", "headers": {"X-" + str(i): "v" * 4096 for i in range(8)}},
            "HTTP Probe request headers exceed the maximum total of 32768 bytes",
        ),
        ({"method": "GET", "path": "/", "headers": {"bad name": "v"}}, "HTTP Probe request header name is invalid"),
        (
            {"method": "GET", "path": "/", "headers": {"X-Test": "bad\rvalue"}},
            "HTTP Probe request header value contains a forbidden character",
        ),
    ],
)
# ported: HttpProbeServiceTests.requestBodyOverTheLimitIsRejectedWithACanonicalMessage,
# pathOverTheLimitIsRejected, methodOverTheLimitIsRejected, headerCountOverTheLimitIsRejected,
# headerNameOverTheLimitIsRejected, headerValueOverTheLimitIsRejected, combinedHeaderSizeOverTheLimitIsRejected
def test_validate_probe_limits_and_messages(body, message):
    with pytest.raises(BadRequest, match=".") as exc:
        validate_probe(body, "/sharpit")
    assert str(exc.value) == message


@pytest.mark.parametrize(
    "path",
    [
        "/sharpit/api/panels",
        "/sharpit%2Fapi/panels",
        "/%73harpit/api/panels",
    ],
)
def test_validate_probe_refuses_normalized_sharpit_paths(path):
    with pytest.raises(BadRequest, match="HTTP Probe cannot target sharpit itself"):
        validate_probe({"method": "GET", "path": path}, "/sharpit")


def test_validate_probe_allows_host_route_with_sharpit_segment():
    request = validate_probe({"method": "GET", "path": "/blog/sharpit/intro"}, "/sharpit")
    assert request.path == "/blog/sharpit/intro"


def test_validate_probe_refuses_sharpit_under_host_root_path():
    with pytest.raises(BadRequest, match="HTTP Probe cannot target sharpit itself"):
        validate_probe({"path": "/app/sharpit/api/panels"}, "/sharpit", "/app")


# ported: HttpProbeServiceTests.lowercaseMethodNormalizedToUppercase
def test_validate_probe_normalizes_method_strips_restricted_headers_and_preserves_query():
    request = validate_probe(
        {"method": "get", "path": "/owners?password=hunter2", "headers": {"X-Custom": "ok", "Host": "evil"}},
        "/sharpit",
    )
    assert request.method == "GET"
    assert request.path == "/owners?password=hunter2"
    assert request.headers == {"x-custom": "ok"}
    assert "host" in RESTRICTED_HEADERS


def test_validate_probe_ignores_null_header_values():
    request = validate_probe({"path": "/", "headers": {"X-Empty": None}}, "/sharpit")
    assert request.headers == {}


def test_validate_probe_strips_user_supplied_probe_tag_header():
    request = validate_probe({"path": "/", "headers": {"X-Sharpit-Probe": "forged"}}, "/sharpit")
    assert "x-sharpit-probe" not in request.headers


@pytest.mark.parametrize("body", [{"path": "/echo\ud800"}, {"method": "POST", "body": "x\ud800"}])
# Adapted from: HttpProbeServiceTests.unpairedSurrogatesAreChargedTheWorstCaseReplacementSize
def test_validate_probe_rejects_unpaired_surrogates_before_encoding(body):
    with pytest.raises(BadRequest):
        validate_probe(body, "/sharpit")


def test_probe_slots_are_bounded_and_release():
    slots = ProbeSlots()
    assert [slots.acquire() for _ in range(5)] == [True, True, True, True, False]
    assert slots.count == 4
    slots.release()
    assert slots.acquire()
    assert slots.count == 4


@pytest.mark.parametrize("caller_first", [False, True])
@pytest.mark.parametrize("late", ["an answer", ValueError("a failure")])
def test_a_caller_cancelled_in_the_turn_the_budget_expires_stays_cancelled(caller_first: bool, late: object):
    async def run() -> tuple[bool, bool, int]:
        budgets: list[asyncio.Timeout] = []

        async def host() -> object:
            try:
                await asyncio.Event().wait()
            except asyncio.CancelledError:
                if isinstance(late, Exception):
                    raise late from None
                return late

        async def caller() -> object:
            async with asyncio.timeout(None) as budget:
                budgets.append(budget)
                return await await_host(host(), budget)

        task = asyncio.create_task(caller())
        for _ in range(3):  # turns until the host waits
            await asyncio.sleep(0)
        loop = asyncio.get_running_loop()
        steps = [lambda: budgets[0].reschedule(loop.time()), lambda: loop.call_soon(task.cancel)]
        for step in reversed(steps) if caller_first else steps:
            step()
        await asyncio.wait({task})
        return budgets[0].expired(), task.cancelled(), task.cancelling()

    assert asyncio.run(run()) == (True, True, 1)


def test_a_cancellation_that_the_caller_swallowed_before_does_not_count_at_the_time_limit():
    # characterization; mutant: caller.cancelling() > 1, without the requests from before the call
    async def host() -> str:
        try:
            await asyncio.Event().wait()
        except asyncio.CancelledError:
            return "late answer"
        return "in time"

    async def caller() -> str:
        task = asyncio.current_task()
        assert task is not None
        task.cancel()
        with contextlib.suppress(asyncio.CancelledError):
            await asyncio.sleep(0)
        async with asyncio.timeout(0.01) as budget:
            return await await_host(host(), budget)

    assert asyncio.run(caller()) == "late answer"


def test_a_host_call_that_the_end_of_the_loop_cancels_before_its_first_step_is_not_reported():
    ended: list[bool] = []

    async def host_check() -> None:
        raise AssertionError("the loop ends first")

    async def caller() -> None:
        async with asyncio.timeout(None) as budget:
            await await_host(host_check(), budget, lambda: ended.append(True))

    async def main() -> None:  # returns at once: asyncio.run() then cancels the caller and the unstarted host task
        _task = asyncio.create_task(caller())

    gc.collect()  # what earlier tests left behind must not warn in here
    with warnings.catch_warnings(record=True) as caught:
        warnings.simplefilter("always")
        asyncio.run(main())
        gc.collect()

    assert [str(warning.message) for warning in caught] == []
    assert ended == [True]


_CALLER = contextvars.ContextVar("caller", default="unset")


class _PlainAwaitable:
    def __await__(self) -> Any:
        yield
        return _CALLER.get()


async def _coroutine() -> str:
    seen = _CALLER.get()
    _CALLER.set("host")
    return seen


def _future() -> asyncio.Future[str]:
    future = asyncio.get_running_loop().create_future()
    asyncio.get_running_loop().call_soon(future.set_result, "caller")
    return future


@pytest.mark.parametrize("call", [_coroutine, _PlainAwaitable, _future])
def test_await_host_takes_any_awaitable_and_keeps_the_callers_context(call: Any):
    # characterization; mutant: a coroutine is the only accepted awaitable
    async def run() -> tuple[str, str, list[bool]]:
        ended: list[bool] = []
        _CALLER.set("caller")
        async with asyncio.timeout(5) as budget:
            result = await await_host(call(), budget, lambda: ended.append(True))
        await asyncio.sleep(0)
        return result, _CALLER.get(), ended

    assert asyncio.run(run()) == ("caller", "caller", [True])


def test_await_host_refuses_a_future_of_another_loop_at_once():
    # characterization; mutant: asyncio.ensure_future(call), which waits for the whole budget
    other = asyncio.new_event_loop()
    ended: list[bool] = []

    async def run() -> None:
        async with asyncio.timeout(0.2) as budget:
            await await_host(other.create_future(), budget, lambda: ended.append(True))

    try:
        coro = run()
        with pytest.raises(RuntimeError, match="attached to a different loop"):
            asyncio.run(coro)
    finally:
        other.close()
    assert ended == [True]
