"""One sampling decision per request: what a request that is left out still leaves, and which ones are kept anyway.

Most tests put their own sampler into the journal; the ones about the settings read what ``install`` made of them.
"""

from __future__ import annotations

import asyncio
import contextlib
import json
import time
from collections.abc import AsyncIterator, Iterator
from typing import Any

import pytest
from fastapi.testclient import TestClient
from starlette.responses import StreamingResponse
from starlette.types import Message

from fastapi import Depends, FastAPI, HTTPException, WebSocket
from sharpit import install
from sharpit.engine.capture.correlation import REQUEST, RequestInfo
from sharpit.engine.capture.exchanges import failed_or_slow
from sharpit.engine.capture.journal import RuntimeJournal
from sharpit.engine.capture.request_sampler import RequestSampler, SamplingSettings
from sharpit.engine.sources import dispatch

SLOW_MS = 50
NEVER_SLOW_MS = 3_600_000  # a stalled machine does not turn a routine request into a slow one


class Fixed(RequestSampler):
    """Answers each request the same, and remembers what it was asked and which request was current then."""

    def __init__(self, answer: bool) -> None:
        super().__init__(SamplingSettings())
        self.answer = answer
        self.asked: list[tuple[str, str]] = []
        self.current: list[RequestInfo | None] = []

    def sample(self, method: str, path: str) -> bool:
        self.asked.append((method, path))
        self.current.append(REQUEST.get())
        return self.answer


class World:
    def __init__(self, sampler: RequestSampler | None, slow_ms: int = NEVER_SLOW_MS, **options: Any) -> None:
        self.app = FastAPI()
        self.seen: dict[str, bool | None] = {}
        self._decision_routes()
        self._outcome_routes()
        self.handle = install(
            self.app,
            enabled="ON",
            show_banner=False,
            config_scan=False,
            activity_request_slow_threshold_ms=slow_ms,
            **options,
        )
        journal = self.handle.context.capture.journal
        assert journal is not None
        self.journal: RuntimeJournal = journal
        self.journal.sampler = sampler
        self.client = TestClient(
            self.app, base_url="http://localhost", client=("127.0.0.1", 50000), raise_server_exceptions=False
        )

    def see(self, where: str) -> None:
        info = REQUEST.get()
        self.seen[where] = None if info is None else info.sampled

    def _decision_routes(self) -> None:
        app = self.app

        def dependency() -> None:
            self.see("dependency")

        @app.get("/async", dependencies=[Depends(dependency)])
        async def endpoint() -> dict[str, bool]:  # pyright: ignore[reportUnusedFunction]
            self.see("endpoint")

            async def child() -> None:
                self.see("task")

            await asyncio.create_task(child())
            return {"ok": True}

        @app.get("/thread")
        def threaded() -> dict[str, bool]:  # pyright: ignore[reportUnusedFunction]
            self.see("thread")
            return {"ok": True}

        @app.websocket("/ws")
        async def ws(websocket: WebSocket) -> None:  # pyright: ignore[reportUnusedFunction]
            await websocket.accept()
            await websocket.close()

    def _outcome_routes(self) -> None:
        app = self.app

        @app.get("/items/{item_id}")
        async def item(item_id: str) -> dict[str, str]:  # pyright: ignore[reportUnusedFunction]
            return {"id": item_id}

        @app.get("/status/{code}")
        async def status(code: int) -> None:  # pyright: ignore[reportUnusedFunction]
            raise HTTPException(code)

        @app.get("/raise")
        async def fails() -> None:  # pyright: ignore[reportUnusedFunction]
            raise RuntimeError("no")

        @app.get("/raise-late")
        async def fails_late() -> StreamingResponse:  # pyright: ignore[reportUnusedFunction]
            async def body() -> AsyncIterator[bytes]:
                yield b"part"
                raise RuntimeError("no")

            return StreamingResponse(body())

        @app.get("/slow")
        async def slow() -> dict[str, bool]:  # pyright: ignore[reportUnusedFunction]
            await asyncio.sleep((SLOW_MS + 50) / 1_000)
            return {"ok": True}

        @app.get("/events")
        async def events() -> StreamingResponse:  # pyright: ignore[reportUnusedFunction]
            return StreamingResponse(iter([b"data: 1\n\n"]), media_type="text/event-stream")

    def http(self) -> list[dict[str, Any]]:
        return list(self.journal.records("http"))

    def reserved(self) -> list[bool]:
        """Whether each request's event is one the journal keeps longest."""
        return [
            flagged
            for event, *_, flagged in self.journal._events  # pyright: ignore[reportPrivateUsage]
            if event["source"] == "http"
        ]

    def exchanges(self) -> list[dict[str, Any]]:
        buffer = self.handle.context.capture.exchanges
        assert buffer is not None
        return buffer.rows()

    def totals(self) -> dict[str | None, tuple[int, int]]:
        """The requests and the sampled requests of each route."""
        return {row.route: (row.requests, row.sampled) for row in self.journal.route_totals().routes}


@pytest.mark.parametrize("answer", [True, False])
@pytest.mark.parametrize(
    ("path", "places"), [("/async", ["dependency", "endpoint", "task"]), ("/thread", ["thread"])], ids=["async", "sync"]
)
def test_the_decision_is_seen_wherever_the_request_is(path: str, places: list[str], answer: bool) -> None:
    world = World(Fixed(answer))
    world.client.get(path)
    assert world.seen == dict.fromkeys(places, answer)


def test_the_decision_is_taken_once_and_before_the_request_is_current() -> None:
    sampler = Fixed(True)
    world = World(sampler)
    world.client.get("/async")
    assert sampler.asked == [("GET", "/async")]
    assert sampler.current == [None]


def test_an_unsampled_routine_request_leaves_no_event_and_no_row_but_is_counted() -> None:
    world = World(Fixed(False))
    for i in range(3):
        assert world.client.get(f"/items/{i}").status_code == 200
    assert world.http() == []
    assert world.exchanges() == []
    assert world.totals() == {"GET /items/{item_id}": (3, 0)}
    assert world.client.get("/sharpit/api/activity").json()["entries"] == []


def test_an_unsampled_request_of_an_unknown_path_is_counted_without_the_path() -> None:
    world = World(Fixed(False))
    world.client.get("/nowhere/1")
    assert world.totals() == {None: (1, 0)}


@pytest.mark.parametrize(
    ("path", "status"),
    [("/status/503", 503), ("/raise", 500), ("/raise-late", 200), ("/slow", 200)],
    ids=["5xx", "raised", "raised-after-the-status", "slow"],
)
def test_an_unsampled_request_that_failed_or_was_slow_is_kept(path: str, status: int) -> None:
    world = World(Fixed(False), slow_ms=SLOW_MS if path == "/slow" else NEVER_SLOW_MS)
    world.client.get(path)
    assert [(e["status"], e.get("childrenSampled")) for e in world.http()] == [(status, False)]
    assert [row["status"] for row in world.exchanges()] == [status]
    assert world.reserved() == [True]
    assert [sampled for _, sampled in world.totals().values()] == [0]


def test_an_unsampled_client_error_is_routine() -> None:
    world = World(Fixed(False))
    world.client.get("/status/404")
    assert world.http() == []
    assert world.totals() == {"GET /status/{code}": (1, 0)}


def _scope(path: str) -> dict[str, Any]:
    return {
        "type": "http",
        "method": "GET",
        "path": path,
        "root_path": "",
        "query_string": b"",
        "headers": [],
        "client": ("127.0.0.1", 50000),
    }


async def _wait_for_ever() -> Message:
    await asyncio.sleep(3_600)
    return {"type": "http.disconnect"}


async def _ignore(_message: Message) -> None:
    return None


def _with_endpoint(world: World, endpoint: Any) -> Any:
    """The installed middleware around ``endpoint``, an ASGI application."""
    from sharpit.fastapi.capture import CaptureMiddleware

    return CaptureMiddleware(endpoint, ctx=world.handle.context)


def test_an_unsampled_request_that_is_cancelled_is_kept() -> None:
    world = World(Fixed(False))

    async def endpoint(_scope: Any, _receive: Any, _send: Any) -> None:
        await asyncio.sleep(3_600)

    async def main() -> None:
        task = asyncio.create_task(_with_endpoint(world, endpoint)(_scope("/x"), _wait_for_ever, _ignore))
        await asyncio.sleep(0.01)
        task.cancel()
        with contextlib.suppress(asyncio.CancelledError):
            await task

    asyncio.run(main())
    assert [(e["status"], e.get("childrenSampled")) for e in world.http()] == [(499, False)]
    assert world.reserved() == [True]


@pytest.mark.parametrize(("leaves_early", "kept"), [(True, 1), (False, 0)])
def test_an_unsampled_request_is_kept_when_the_client_left_before_the_answer_was_whole(
    leaves_early: bool, kept: int
) -> None:
    """A disconnect read after the last chunk is how every connection ends, not a client that gave up."""
    world = World(Fixed(False))

    async def endpoint(_scope: Any, receive: Any, send: Any) -> None:
        await send({"type": "http.response.start", "status": 200, "headers": []})
        if leaves_early:
            await receive()
        await send({"type": "http.response.body", "body": b"x", "more_body": False})
        await receive()

    async def gone() -> Message:
        return {"type": "http.disconnect"}

    asyncio.run(_with_endpoint(world, endpoint)(_scope("/x"), gone, _ignore))
    assert len(world.http()) == kept


def test_an_unsampled_request_is_only_counted_when_nothing_reads_that_the_client_left() -> None:
    world = World(Fixed(False))

    async def endpoint(_scope: Any, _receive: Any, send: Any) -> None:
        await send({"type": "http.response.start", "status": 200, "headers": []})
        await send({"type": "http.response.body", "body": b"x", "more_body": False})

    async def gone() -> Message:
        return {"type": "http.disconnect"}

    asyncio.run(_with_endpoint(world, endpoint)(_scope("/x"), gone, _ignore))
    assert world.http() == []
    assert world.totals() == {None: (1, 0)}


def test_requests_to_sharpit_itself_do_not_reach_the_sampler() -> None:
    sampler = Fixed(False)
    world = World(sampler)
    assert world.client.get("/sharpit/api/overview").status_code == 200
    world.client.get("/sharpit")
    assert sampler.asked == []


def test_a_websocket_and_the_lifespan_do_not_reach_the_sampler() -> None:
    sampler = Fixed(False)
    world = World(sampler)
    with world.client as client, client.websocket_connect("/ws"):
        pass
    assert sampler.asked == []


@pytest.mark.parametrize("accept", ["text/event-stream", " Text/Event-Stream "])
def test_a_request_for_an_event_stream_is_sampled_without_asking(accept: str) -> None:
    sampler = Fixed(False)
    world = World(sampler)
    world.client.get("/events", headers={"accept": accept})
    assert sampler.asked == []
    assert [e.get("childrenSampled", "absent") for e in world.http()] == ["absent"]


@pytest.mark.parametrize(
    "accepts",
    [["application/json, text/event-stream"], ["text/event-stream;q=0.5"], ["text/event-stream", "application/json"]],
    ids=["beside-another", "with-a-parameter", "two-headers"],
)
def test_a_request_that_accepts_an_event_stream_among_others_reaches_the_sampler(accepts: list[str]) -> None:
    """A client of the Model Context Protocol accepts both types on every call."""
    sampler = Fixed(False)
    world = World(sampler)
    world.client.get("/items/1", headers=[("accept", accept) for accept in accepts])
    assert sampler.asked == [("GET", "/items/1")]
    assert world.http() == []


def test_a_request_of_the_http_probe_is_recorded_in_full_without_asking() -> None:
    sampler = Fixed(False)
    world = World(sampler)
    answer = world.client.post("/sharpit/api/http-probe", json={"method": "GET", "path": "/items/1"}).json()
    assert sampler.asked == []
    assert [row["id"] for row in world.exchanges()] == [answer["headers"]["x-sharpit-request-id"]]
    assert [e.get("childrenSampled", "absent") for e in world.http()] == ["absent"]


def test_an_unsampled_request_answered_with_an_event_stream_is_kept_as_a_routine_one() -> None:
    world = World(Fixed(False))
    world.client.get("/events", headers={"accept": "*/*"})
    assert [e.get("childrenSampled") for e in world.http()] == [False]
    assert world.reserved() == [False]


@pytest.mark.parametrize("sampler", [None, Fixed(True)], ids=["no-sampler", "sampled"])
def test_a_sampled_request_is_recorded_as_without_a_sampler(sampler: RequestSampler | None) -> None:
    world = World(sampler)
    world.client.get("/items/1")
    (event,) = world.http()
    assert "childrenSampled" not in event
    assert world.totals() == {"GET /items/{item_id}": (1, 1)}
    assert len(world.exchanges()) == 1


def test_no_sampler_is_installed_by_default() -> None:
    journal = install(FastAPI(), enabled="ON", show_banner=False).context.capture.journal
    assert journal is not None
    assert journal.sampler is None


def _installed(**options: Any) -> RuntimeJournal:
    journal = install(FastAPI(), enabled="ON", show_banner=False, **options).context.capture.journal
    assert journal is not None
    return journal


def test_the_setting_installs_a_sampler_with_its_defaults() -> None:
    status = _installed(runtime_journal_sampling_enabled=True).status()
    keys = ("adaptiveSamplingActive", "samplingThresholdPerSecond", "sampledRequests", "unsampledRequests")
    assert [status[key] for key in keys] == [False, 100, 0, 0]


@pytest.mark.parametrize(
    ("threshold", "target", "floor", "used"),
    [
        (80, 40, 3, (80, 40, 3)),
        (80, 40, 0, (80, 40, 0)),
        (40, 80, 3, (40, 40, 3)),
        (40, 80, 90, (40, 40, 40)),
    ],
    ids=["as-set", "zero-floor", "target-above-the-threshold", "floor-above-the-target"],
)
def test_the_sampler_has_the_rates_that_are_set(threshold: int, target: int, floor: int, used: object) -> None:
    sampler = _installed(
        runtime_journal_sampling_enabled=True,
        runtime_journal_sampling_threshold_per_second=threshold,
        runtime_journal_sampling_target_per_second=target,
        runtime_journal_sampling_per_route_floor_per_second=floor,
    ).sampler
    assert sampler is not None
    rates = sampler.settings
    shown = (rates.threshold_per_second, rates.target_per_second, rates.per_route_floor_per_second)
    assert shown == used


def test_a_paused_journal_does_not_ask_the_sampler() -> None:
    # BootUI: RuntimeJournal.sampleRequest, which answers true while the journal is paused
    sampler = Fixed(False)
    world = World(sampler)
    world.journal.suspend()
    world.client.get("/items/1")
    assert sampler.asked == []
    assert len(world.exchanges()) == 1


@pytest.mark.parametrize("answer", [True, False], ids=["sampled", "unsampled"])
def test_a_request_during_which_the_journal_is_paused_keeps_its_exchange(answer: bool) -> None:
    world = World(Fixed(answer))

    @world.app.get("/pauses")
    async def pauses() -> None:  # pyright: ignore[reportUnusedFunction]
        world.journal.suspend()

    world.client.get("/pauses")
    assert [row["path"] for row in world.exchanges()] == ["/pauses"]
    assert world.journal.status()["dropped"] == {"http": 1}
    assert world.totals() == {}


def test_an_unsampled_request_is_a_drop_when_the_journal_records_no_requests() -> None:
    world = World(Fixed(False), runtime_journal_sources=("sql",))
    world.client.get("/items/1")
    assert world.totals() == {}
    assert world.journal.status()["dropped"] == {"http": 1}


def test_a_request_that_a_clear_crossed_is_not_counted() -> None:
    world = World(Fixed(False))

    @world.app.get("/clears")
    async def clears() -> None:  # pyright: ignore[reportUnusedFunction]
        await asyncio.sleep(0.005)
        world.journal.discard()

    world.client.get("/clears")
    assert world.totals() == {"GET /clears": (0, 0)}


# ported: SpringAdaptiveSamplingIntegrationTest.shedsRoutineCaptureAboveThresholdWhileKeepingRouteTotalsOtelAlignmentAndErrorRescue  # noqa: E501
def test_above_the_threshold_routine_requests_are_left_out_and_a_failure_is_kept() -> None:
    now = [0]

    def clock() -> int:
        now[0] += 1_000_000  # 1,000 requests a second
        return now[0]

    while True:  # the slots come from a random key: one where the three routes have their own
        sampler = RequestSampler(SamplingSettings(5, 2, 1), clock)
        if len({sampler.slot("GET", p) for p in ("/items/x", "/thread", "/raise")}) == 3:
            break
    world = World(sampler)
    for _ in range(30):
        assert world.client.get("/items/x").status_code == 200
    assert world.client.get("/thread").status_code == 200
    assert world.client.get("/raise").status_code == 500

    assert sampler.active is True
    assert sampler.unsampled > 15
    assert sampler.sampled + sampler.unsampled == 32
    requests, sampled = world.totals()["GET /items/{item_id}"]
    assert requests == 30
    assert sampled < 30
    assert [e["status"] for e in world.http() if e["path"] == "/raise"] == [500]
    assert [row["status"] for row in world.exchanges() if row["path"] == "/raise"] == [500]
    assert "GET /thread" in {e["route"] for e in world.http()}  # the floor of a route with little traffic


@pytest.fixture
def _session_sink() -> Iterator[None]:
    """What the pytest plugin sets for the whole run."""
    before = dispatch.session_sink()
    dispatch.set_session_sink(_Sink())  # type: ignore[arg-type]
    yield
    dispatch.set_session_sink(before)


class _Sink:
    runtime_gate = None

    def __getattr__(self, name: str) -> Any:
        def nothing(*_args: Any, **_kwargs: Any) -> None:
            return None

        return nothing


@pytest.mark.usefixtures("_session_sink")
def test_no_request_is_left_out_while_the_pytest_plugin_records() -> None:
    sampler = Fixed(False)
    world = World(sampler)
    world.client.get("/items/1")
    assert sampler.asked == []
    assert len(world.http()) == 1


@pytest.mark.usefixtures("_session_sink")
def test_the_status_says_that_sampling_is_off_while_the_pytest_plugin_records() -> None:
    assert _installed(runtime_journal_sampling_enabled=True).status()["samplingThresholdPerSecond"] == 0


def test_the_pytest_plugin_records_each_of_300_requests_in_a_second(pytester: pytest.Pytester) -> None:
    pytester.makepyfile(
        """
        import json, pathlib
        from fastapi import FastAPI
        from fastapi.testclient import TestClient
        from sharpit import install
        from sharpit.engine.capture.request_sampler import RequestSampler, SamplingSettings

        def test_many():
            app = FastAPI()
            app.get("/items/{item_id}")(lambda item_id: {"id": item_id})
            options = {"runtime_journal_sampling_enabled": True}
            journal = install(app, enabled="ON", show_banner=False, **options).context.capture.journal
            installed = journal.sampler is not None
            journal.sampler = RequestSampler(SamplingSettings(), iter(range(0, 10**9, 10**6)).__next__)
            client = TestClient(app)
            for i in range(300):
                assert client.get(f"/items/{i}").status_code == 200
            pathlib.Path("seen.json").write_text(json.dumps([installed, len(journal.records("http"))]))
        """
    )
    pytester.runpytest_subprocess("--sharpit", "--sharpit-no-advisors", "--sharpit-allow-unknown", "-q", "-n", "0")
    assert json.loads((pytester.path / "seen.json").read_text("utf-8")) == [False, 300]


def test_an_unsampled_request_skips_the_row_and_the_event(monkeypatch: pytest.MonkeyPatch) -> None:
    """It costs less than a recorded one because neither is built, not because they are dropped afterwards."""
    from sharpit.fastapi import capture

    built: list[str] = []
    for name in ("exchange_row", "http_event"):
        original = getattr(capture, name)

        def spy(*args: Any, _name: str = name, _original: Any = original, **kwargs: Any) -> Any:
            built.append(_name)
            return _original(*args, **kwargs)

        monkeypatch.setattr(capture, name, spy)
    world = World(Fixed(False))
    world.client.get("/items/1")
    left_out = list(built)
    world.client.get("/raise")
    assert left_out == []
    assert built == ["exchange_row", "http_event"]


@pytest.mark.parametrize("path", ["/items/1", "/events", "/raise"])
@pytest.mark.parametrize("answer", [True, False], ids=["sampled", "unsampled"])
def test_how_a_request_ended_is_judged_once(monkeypatch: pytest.MonkeyPatch, path: str, answer: bool) -> None:
    from sharpit.fastapi import capture

    judged: list[int] = []

    def spy(status: int, duration_ms: int, threshold_ms: int) -> bool:
        judged.append(status)
        return failed_or_slow(status, duration_ms, threshold_ms)

    monkeypatch.setattr(capture, "failed_or_slow", spy)
    World(Fixed(answer)).client.get(path)
    assert len(judged) == 1


def test_the_time_of_an_unsampled_request_is_added_to_its_route() -> None:
    world = World(Fixed(False))
    started = time.perf_counter_ns()
    world.client.get("/items/1")
    elapsed = time.perf_counter_ns() - started
    (row,) = world.journal.route_totals().routes
    assert 0 < row.total_duration_ns <= elapsed
