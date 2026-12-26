"""Requests per HTTP route over the whole run (BootUI ``JournalAggregates``, its route part): each request is counted
when it ends, so an event the journal evicts later is still in the counts."""

from __future__ import annotations

import time
from collections.abc import Mapping
from typing import NamedTuple

MAX_ROUTES = 500  # JournalAggregates.MAX_ROUTES


class RouteTotal(NamedTuple):
    """The requests of one route. ``route`` is ``METHOD template``; ``matched`` is false for the one row, last, that
    all requests without a matched route share. ``requests`` is 0 for a route that only a request which crossed the
    last clear asked for."""

    route: str | None
    matched: bool
    requests: int
    server_errors: int
    total_duration_ns: int
    max_duration_ns: int
    sampled: int


class RouteTotalsSnapshot(NamedTuple):
    """``overflow``: requests of the routes beyond ``MAX_ROUTES``, those that crossed the last clear included.
    ``since``: epoch milliseconds of the last clear, ``None`` while the totals cover the whole run.
    ``no_route``: how many of the unmatched requests reached no declared route for certain."""

    routes: tuple[RouteTotal, ...]
    overflow: int
    since: int | None
    no_route: int


class _Cell:
    __slots__ = ("longest", "requests", "sampled", "server_errors", "total")

    def __init__(self) -> None:
        self.requests = self.server_errors = self.total = self.longest = self.sampled = 0

    def total_of(self, route: str | None) -> RouteTotal:
        return RouteTotal(
            route, route is not None, self.requests, self.server_errors, self.total, self.longest, self.sampled
        )


class RouteTotals:
    """At most ``MAX_ROUTES`` rows and one for the unmatched requests, whatever a client sends. It has no lock: the
    caller holds the journal's for every method."""

    def __init__(self) -> None:
        self._reset(None)

    def _reset(self, since: int | None) -> None:
        self._cells: dict[tuple[str, str], _Cell] = {}
        self._unmatched = _Cell()  # outside the cap: a full table still tells these from an overflow
        self._overflow = self._no_route = 0
        self._since = since

    def record(
        self,
        method: str,
        route: str | None,
        status: int,
        duration_ns: int,
        sampled: bool,
        started_at: int,
        no_route: bool = False,
    ) -> None:
        """Count one finished request, unless it crossed the last clear. ``route`` is the matched template, never the
        request's path; ``started_at`` is epoch milliseconds; ``no_route``: the router looked and found none."""
        crossed = self._since is not None and (started_at <= self._since or duration_ns < 0)  # or may have
        if route is None:
            cell = self._unmatched
            self._no_route += no_route and not crossed
        else:
            cell = self._cell((method, route))
        if cell is None:
            self._overflow += 1
        elif not crossed:  # else the route keeps its label, and nothing more
            cell.requests += 1
            cell.server_errors += status >= 500
            if duration_ns > 0:  # no ``max()``: a call costs more than the rest of the row
                cell.total += duration_ns
                if duration_ns > cell.longest:
                    cell.longest = duration_ns
            cell.sampled += sampled

    def _cell(self, key: tuple[str, str]) -> _Cell | None:
        cell = self._cells.get(key)
        if cell is None and len(self._cells) < MAX_ROUTES:
            cell = self._cells[key] = _Cell()
        return cell

    def record_event(self, event: Mapping[str, object]) -> None:
        """``record`` for an ``http`` journal event; a field it lacks never raises, so the event is not lost."""
        route = event.get("routeTemplate")
        self.record(
            str(event.get("method") or "UNKNOWN"),
            route if isinstance(route, str) else None,
            _integer(event.get("status"), 0),
            _integer(event.get("durationNanos"), -1),
            event.get("childrenSampled") is not False,
            _integer(event.get("epochMillis"), 0),
            route is None and event.get("noRoute") is True,
        )

    def clear(self) -> None:
        """Drop every total; a request that has already begun is not counted when it ends. The boundary never moves
        back with the clock."""
        self._reset(max(time.time_ns() // 1_000_000, self._since or 0))

    def snapshot(self) -> RouteTotalsSnapshot:
        rows = [cell.total_of(f"{method} {route}") for (method, route), cell in self._cells.items()]
        if self._unmatched.requests:
            rows.append(self._unmatched.total_of(None))
        return RouteTotalsSnapshot(tuple(rows), self._overflow, self._since, self._no_route)


def _integer(value: object, unknown: int) -> int:
    return value if isinstance(value, int) else unknown
