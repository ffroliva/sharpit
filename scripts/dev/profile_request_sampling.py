"""Measure request-sampling overhead across arrival rates and SQL statement counts.

Usage: ``python -m scripts.dev.profile_request_sampling [--quick]``
"""

from __future__ import annotations

import argparse
import asyncio
import itertools
import platform
import statistics
import sys
import tempfile
import time
from collections.abc import Callable
from typing import Any

import sqlalchemy as sa
import starlette
from starlette.authentication import SimpleUser
from starlette.responses import PlainTextResponse
from starlette.types import Message

import fastapi
import sharpit
from sharpit import install
from sharpit.engine import sqla
from sharpit.engine.capture import transactions
from sharpit.engine.capture.journal import RuntimeJournal
from sharpit.engine.capture.request_sampler import RequestSampler, SamplingSettings
from sharpit.fastapi.adapter import SharpitHandle
from sharpit.fastapi.capture import _sampled, wiring_of  # pyright: ignore[reportPrivateUsage]

SECOND_NS, NEVER_SLOW_MS, STATEMENTS = 1_000_000_000, 3_600_000, 10
SETTINGS = SamplingSettings()
SQL_STMT = sa.text("select * from (select 1 as n) where n = :n")
PATH_0, PATH_10 = "/api/v1/owners/42", "/api/v1/sql/42"
# (dec_rounds, dec_calls, http_rounds, http_reqs, sql_rounds, sql_reqs, warmup)
DEFAULT_CFG = (40, 1_000, 30, 80, 24, 40, 200)
QUICK_CFG = (8, 300, 4, 20, 4, 10, 105)
Side = tuple[fastapi.FastAPI, SharpitHandle | None, sa.Engine | None]
# (name, rounds, a_best, b_best, b_med, best_d, med_d, spread, noise, sampled)
Row = tuple[str, int, float, float, float, float, float, float, float, str]


def _scope(path: str) -> dict[str, Any]:
    return {
        "type": "http", "asgi": {"version": "3.0"}, "http_version": "1.1", "method": "GET", "scheme": "http",
        "path": path, "raw_path": path.encode("ascii"), "root_path": "", "query_string": b"",
        "headers": [(b"host", b"localhost"), (b"user-agent", b"bench"), (b"accept", b"*/*")],
        "client": ("127.0.0.1", 50000), "server": ("localhost", 80), "user": SimpleUser("bench"),
    }  # fmt: skip


async def _receive() -> Message:
    return {"type": "http.request", "body": b"", "more_body": False}


async def _send(_message: Message) -> None:
    return None


def _attach(handle: SharpitHandle | None, attached: bool) -> None:
    wiring = None if handle is None else wiring_of(handle.context)
    if handle is None or wiring is None:
        return
    if attached and wiring.detached:
        wiring.on_startup(handle.context)
    elif not attached and not wiring.detached:
        wiring.detach(handle.context)


def _close(side: Side) -> None:
    if side[1] is not None:
        side[1].uninstall_capture()
    if side[2] is not None:
        side[2].dispose()


def _build(with_sharpit: bool, with_sql: bool, step_ns: int | None, state_dir: str) -> Side:
    app = fastapi.FastAPI()
    sa_kw: dict[str, Any] = {"poolclass": sa.pool.StaticPool, "connect_args": {"check_same_thread": False}}
    engine = sa.create_engine("sqlite://", **sa_kw) if with_sql else None

    @app.get("/api/v1/sql/{owner_id}" if with_sql else "/api/v1/owners/{owner_id}")
    async def endpoint(owner_id: int) -> PlainTextResponse:  # pyright: ignore[reportUnusedFunction]
        del owner_id
        if engine is not None:
            with engine.begin() as conn:
                for i in range(STATEMENTS):
                    conn.execute(SQL_STMT, {"n": i})
        return PlainTextResponse("ok")

    if not with_sharpit:
        return app, None, engine
    handle = install(
        app, enabled="ON", show_banner=False, config_scan=False, state_dir=state_dir,
        engines=[engine] if engine is not None else [], runtime_journal_sampling_enabled=step_ns is not None,
        activity_request_slow_threshold_ms=NEVER_SLOW_MS, sql_trace_slow_query_threshold_millis=NEVER_SLOW_MS,
        transactions_slow_transaction_threshold_millis=NEVER_SLOW_MS,
    )  # fmt: skip
    journal = handle.context.capture.journal
    if step_ns is not None and journal is not None and journal.sampler is not None:
        journal.sampler = RequestSampler(journal.sampler.settings, clock=itertools.count(0, step_ns).__next__)
    return app, handle, engine


def _alternate(run_a: Callable[[], float], run_b: Callable[[], float], rounds: int) -> tuple[list[float], list[float]]:
    a_us: list[float] = []
    b_us: list[float] = []
    for i in range(rounds):
        even = i % 2 == 0
        v1, v2 = (run_a(), run_b()) if even else (run_b(), run_a())
        a_us.append(v1 if even else v2)
        b_us.append(v2 if even else v1)
    return a_us, b_us


def _counts(handle: SharpitHandle | None) -> tuple[int, int] | None:
    journal = None if handle is None else handle.context.capture.journal
    if journal is None or journal.sampler is None:
        return None
    status = journal.status()
    return int(status["sampledRequests"]), int(status["unsampledRequests"])


def _verify(
    name: str, step_ns: int | None, before: tuple[int, int] | None, after: tuple[int, int] | None, total: int
) -> str:
    if step_ns is None:
        return "off"
    if before is None or after is None:
        raise RuntimeError(f"{name}: sampler missing")
    sampled, unsampled = after[0] - before[0], after[1] - before[1]
    limit = SECOND_NS // SETTINGS.threshold_per_second
    bad_zero = step_ns == 0 and sampled != 0
    bad_below = step_ns > limit and unsampled != 0
    bad_above = 0 < step_ns < limit and unsampled == 0
    if sampled + unsampled != total or bad_zero or bad_below or bad_above:
        raise RuntimeError(f"{name}: unexpected decisions sampled={sampled} unsampled={unsampled} total={total}")
    return f"{100.0 * sampled / total:.1f}%"


def _summarize(name: str, a_us: list[float], b_us: list[float], sampled: str) -> Row:
    diffs = [b - a for a, b in zip(a_us, b_us, strict=True)]
    a_best, b_best, half = min(a_us), min(b_us), len(a_us) // 2
    noise = max(abs(min(s[:half]) - min(s[half:])) for s in (a_us, b_us)) if half else 0.0
    return (
        name, len(a_us), a_best, b_best, statistics.median(b_us),
        b_best - a_best, statistics.median(diffs), max(diffs) - min(diffs), noise, sampled,
    )  # fmt: skip


async def _batch_http(app: fastapi.FastAPI, scope: dict[str, Any], count: int) -> float:
    started = time.perf_counter_ns()
    for _ in range(count):
        await app(dict(scope), _receive, _send)
    return (time.perf_counter_ns() - started) / count / 1_000.0


def _time_http(
    name: str, a_spec: tuple[bool, int | None], b_spec: tuple[bool, int | None],
    with_sql: bool, rounds: int, reqs: int, warmup: int, state_dir: str,
) -> Row:  # fmt: skip
    sqla.detach_all()
    transactions.clear_contexts()
    scope = _scope(PATH_10 if with_sql else PATH_0)
    side_a = _build(a_spec[0], with_sql, a_spec[1], state_dir)
    side_b = _build(b_spec[0], with_sql, b_spec[1], state_dir)
    loop = asyncio.new_event_loop()
    try:
        _attach(side_a[1], False)
        _attach(side_b[1], False)
        for side in (side_a, side_b):
            _attach(side[1], True)
            loop.run_until_complete(_batch_http(side[0], scope, warmup))
            _attach(side[1], False)
        before_b = _counts(side_b[1])

        def run(active: Side, other: Side) -> float:
            _attach(other[1], False)
            _attach(active[1], True)
            return loop.run_until_complete(_batch_http(active[0], scope, reqs))

        a_us, b_us = _alternate(lambda: run(side_a, side_b), lambda: run(side_b, side_a), rounds)
        return _summarize(name, a_us, b_us, _verify(name, b_spec[1], before_b, _counts(side_b[1]), rounds * reqs))
    finally:
        loop.close()
        _close(side_a)
        _close(side_b)
        sqla.detach_all()
        transactions.clear_contexts()


def _batch_decision(journal: RuntimeJournal, scope: dict[str, Any], calls: int) -> float:
    started = time.perf_counter_ns()
    for _ in range(calls):
        _ = journal.sampler is None or _sampled(journal, scope, PATH_0)
    return (time.perf_counter_ns() - started) / calls / 1_000.0


def _time_decision(name: str, a_step: int | None, b_step: int | None, cfg: tuple[int, ...], state_dir: str) -> Row:
    dec_rounds, dec_calls, warmup = cfg[0], cfg[1], cfg[6]
    scope = _scope(PATH_0)
    side_a, side_b = _build(True, False, a_step, state_dir), _build(True, False, b_step, state_dir)
    try:
        ja = side_a[1].context.capture.journal  # type: ignore[union-attr]
        jb = side_b[1].context.capture.journal  # type: ignore[union-attr]
        assert ja is not None
        assert jb is not None
        _batch_decision(ja, scope, warmup)
        _batch_decision(jb, scope, warmup)
        before_b = _counts(side_b[1])
        a_us, b_us = _alternate(
            lambda: _batch_decision(ja, scope, dec_calls), lambda: _batch_decision(jb, scope, dec_calls), dec_rounds
        )
        return _summarize(name, a_us, b_us, _verify(name, b_step, before_b, _counts(side_b[1]), dec_rounds * dec_calls))
    finally:
        _close(side_a)
        _close(side_b)


def run_all(cfg: tuple[int, ...]) -> list[Row]:
    t = SETTINGS.threshold_per_second
    rates = (("0.5x", SECOND_NS // (t // 2)), ("2x", SECOND_NS // (t * 2)), ("20x", SECOND_NS // (t * 20)))
    dec_specs = [("A/A decision (on vs on)", rates[0][1], rates[0][1])] + [
        (f"Decision {lbl} (off vs on)", None, step) for lbl, step in rates
    ]
    http_specs: list[tuple[str, tuple[bool, int | None], tuple[bool, int | None], bool]] = [
        ("A/A 0 SQL (off vs off)", (True, None), (True, None), False),
        ("A/A 10 SQL (off vs off)", (True, None), (True, None), True),
        *[(f"{lbl} 0 SQL (off vs on)", (True, None), (True, step), False) for lbl, step in rates],
        *[(f"{lbl} 10 SQL (off vs on)", (True, None), (True, step), True) for lbl, step in rates],
        ("Unsampled 0 SQL (bare vs unsamp)", (False, None), (True, 0), False),
        ("Sampled 0 SQL (bare vs samp)", (False, None), (True, None), False),
        ("Unsampled 10 SQL (bare vs unsamp)", (False, None), (True, 0), True),
        ("Sampled 10 SQL (bare vs samp)", (False, None), (True, None), True),
    ]
    with tempfile.TemporaryDirectory(prefix="sharpit-sampling-profile-") as state_dir:
        rows = [_time_decision(n, a, b, cfg, state_dir) for n, a, b in dec_specs]
        for name, a_spec, b_spec, with_sql in http_specs:
            rounds, reqs = (cfg[4], cfg[5]) if with_sql else (cfg[2], cfg[3])
            rows.append(_time_http(name, a_spec, b_spec, with_sql, rounds, reqs, cfg[6], state_dir))
        return rows


def _ratio(num: float, den: float) -> str:
    return "n/a" if den <= 0.0 else f"{num / den:.2f}x"


def _print_table(rows: list[Row], cfg: tuple[int, ...], elapsed_s: float) -> None:
    s = SETTINGS
    print(
        f"Python {platform.python_version()} ({sys.platform}) | sharpit {sharpit.__version__} | "
        f"fastapi {fastapi.__version__} | starlette {starlette.__version__} | sqlalchemy {sa.__version__}"
    )
    print(
        f"Settings: threshold={s.threshold_per_second}/s target={s.target_per_second}/s "
        f"floor={s.per_route_floor_per_second}/s | warmup={cfg[6]} discarded | "
        f"rounds: dec={cfg[0]}x{cfg[1]}, 0sql={cfg[2]}x{cfg[3]}, 10sql={cfg[4]}x{cfg[5]}"
    )
    hdr = "{:<34} {:>3} {:>8} {:>8} {:>8} {:>8} {:>8} {:>7} {:>7}".format(
        "Scenario", "Rnd", "A best", "B best", "Best d", "Med d", "Spread", "Noise", "Sampled"
    )
    print(f"{hdr}\n{'-' * len(hdr)}")
    for name, rnd, a_best, b_best, _, best_d, med_d, spread, noise, sampled in rows:
        print(
            f"{name:<34} {rnd:>3d} {a_best:>8.2f} {b_best:>8.2f} "
            f"{best_d:>+8.2f} {med_d:>+8.2f} {spread:>8.2f} {noise:>7.2f} {sampled:>7}"
        )
    print("Units: us/op (Best d = min(B)-min(A), Med d = median(B-A), Spread = max(B-A)-min(B-A), Noise = split-half).")
    aa = [
        f"{r[0][4:]} |best d|={abs(r[5]):.2f} us (|med d|={abs(r[6]):.2f}, spread={r[7]:.2f})"
        for r in rows
        if r[0].startswith("A/A ")
    ]
    print("A/A control (a difference smaller than this is no result): " + "; ".join(aa) + ".")
    by = {r[0]: r for r in rows}
    u10, s10 = by["Unsampled 10 SQL (bare vs unsamp)"], by["Sampled 10 SQL (bare vs samp)"]
    print(
        f"10-SQL unsampled/sampled ratio: capture overhead best={_ratio(u10[5], s10[5])} "
        f"median={_ratio(u10[6], s10[6])}; total request best={_ratio(u10[3], s10[3])} "
        f"median={_ratio(u10[4], s10[4])}. Elapsed: {elapsed_s:.1f} s."
    )


def main(argv: list[str] | None = None) -> int:
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("--quick", action="store_true", help="short proof pass (under 20 s)")
    cfg = QUICK_CFG if parser.parse_args(argv).quick else DEFAULT_CFG
    started = time.perf_counter()
    _print_table(run_all(cfg), cfg, time.perf_counter() - started)
    return 0


if __name__ == "__main__":
    sys.exit(main())
