"""Declared routes no completed request reached (BootUI v2.5.0 NotExercisedRoutes)."""

import functools
import re
from collections.abc import Callable, Collection, Iterator, Sequence

from sharpit.engine.capture.journal import FAILED, REENTRANT
from sharpit.engine.capture.route_totals import MAX_ROUTES, RouteTotalsSnapshot
from sharpit.engine.capture.securitylogs import CAPTURE_UNAVAILABLE_REASON
from sharpit.engine.collectors.insights.snapshot import Snapshot
from sharpit.engine.collectors.insights.text import counted
from sharpit.engine.spi import RouteInfo

UNRECORDED = (
    "The runtime journal does not record the http source (SHARPIT_RUNTIME_JOURNAL_SOURCES), "
    "so the routes no request reached are not listed."
)
INVENTORY_UNAVAILABLE = (
    "The application's declared routes could not be read, so the routes no request reached are not listed: "
    "that does not mean every route was exercised."
)
CLEARED = (
    "The recording was cleared during this run, so declared routes absent from the remaining counts "
    "cannot be classified as not exercised."
)


def _read_declared(declared: Callable[[], Sequence[RouteInfo] | None]) -> Sequence[RouteInfo] | None:
    try:
        return declared()
    except Exception:  # noqa: BLE001 - an inventory failure must never crash the host
        return None


def _note_unsupported(routes: Sequence[RouteInfo], limitations: list[str]) -> None:
    unsupported = sum(application_route(r) and not r.exercise_supported for r in routes)
    if unsupported:
        noun = "route is" if unsupported == 1 else "routes are"
        limitations.append(
            f"{unsupported} declared HTTP {noun} left out because its captured route template is not available."
        )


def list_for(
    snapshot: Snapshot,
    declared: Callable[[], Sequence[RouteInfo] | None],
    limitations: list[str],
    *,
    metadata_only: bool = False,
) -> list[str]:
    totals = snapshot.route_totals
    if (reason := refusal(snapshot)) or totals is None:
        limitations.append(reason or UNRECORDED)
        return []
    if snapshot.ids_withheld or metadata_only:
        limitations.append(
            "Request ids are withheld at METADATA_ONLY exposure, so declared routes cannot be classified as "
            "not exercised (SHARPIT_EXPOSE_VALUES)."
        )
        return []
    if reason := _uncounted(snapshot, totals):
        limitations.append(reason)
        return []
    routes = _read_declared(declared)
    if routes is None:
        limitations.append(INVENTORY_UNAVAILABLE)
        return []
    _note_unsupported(routes, limitations)
    if any(_unmatched_declared(r, routes) for r in snapshot.records.get("http", ())):
        limitations.append(
            "Some completed HTTP requests have no captured route template, so declared routes "
            "cannot be classified as not exercised."
        )
        return []
    # a template-less label is the request path, not a declaration (``/a/`` redirected is labelled ``/a``)
    exercised = {str(r["route"]) for r in snapshot.records.get("http", ()) if r.get("route") and _templated(r)}
    exercised.update(row.route for row in totals.routes if row.route)
    if any("******" in label for label in exercised):
        limitations.append(
            "Some captured route labels were masked and could not be matched to declarations, so "
            "routes listed as not exercised may have been reached."
        )
    if reason := _unseen(snapshot, totals):
        limitations.append(reason)
    return of(routes, exercised)


def refusal(snapshot: Snapshot) -> str | None:
    if "http" in snapshot.unarmed:  # enabled, but a too-late install added no capture middleware
        return f"{CAPTURE_UNAVAILABLE_REASON}, so the routes no request reached are not listed."
    if not snapshot.journaled("http"):
        return UNRECORDED
    if "http" in snapshot.hidden:
        return "The http-exchanges panel is disabled, so the routes no request reached are not listed."
    if snapshot.http_suspended:
        return "HTTP recording was suspended during this run, so declared routes cannot be classified as not exercised."
    if snapshot.clears:
        return CLEARED
    if snapshot.dropped("http"):
        return (
            "The http source dropped completion events, so declared routes absent from its counts "
            "cannot be classified as not exercised."
        )
    if key := next((k for k in (FAILED, REENTRANT) if snapshot.dropped(k)), None):
        return (
            f"The journal dropped events of an unknown source ({key}), so declared routes "
            "cannot be classified as not exercised."
        )
    return None


def _uncounted(snapshot: Snapshot, totals: RouteTotalsSnapshot) -> str | None:
    """Why the run's counts name too few routes: some went beyond the counted ones, and events are missing."""
    records = snapshot.records.get("http", ())
    held = sum(map(_templated, records))
    counted_apart = sum(row.requests for row in totals.routes if row.matched)
    if totals.overflow and (lost := counted_apart + totals.overflow - held) > 0:
        return (
            f"{counted(totals.overflow, 'request')} went to routes beyond the {MAX_ROUTES} this run counts one by one "
            f"(a method and a route together are one), and {counted(lost, 'request')} with a matched "
            f"route {'has' if lost == 1 else 'have'} no recorded event left, so declared routes cannot be classified "
            "as not exercised. Restart the application with a larger journal (SHARPIT_RUNTIME_JOURNAL_MAX_EVENTS, "
            "SHARPIT_RUNTIME_JOURNAL_MAX_BYTES) and run again: clearing the recording does not bring the list back."
        )
    return None


def _unseen(snapshot: Snapshot, totals: RouteTotalsSnapshot) -> str | None:
    """The requests that may have reached a listed route: no matched route, and no event that shows their path."""
    held = sum(not _templated(r) and not _no_route(r) for r in snapshot.records.get("http", ()))
    unseen = sum(row.requests for row in totals.routes if not row.matched) - totals.no_route - held
    if unseen <= 0:
        return None
    return (
        f"{counted(unseen, 'request')} without a matched route {'has' if unseen == 1 else 'have'} no recorded event "
        "left to compare with the declared routes, so a route listed as not exercised may have been reached by "
        f"{'it' if unseen == 1 else 'one of them'}."
    )


def of(declared: Sequence[RouteInfo], exercised: Collection[str]) -> list[str]:
    labels = {label.split(" (", 1)[0] for label in exercised}
    paths = {label.partition(" ")[2] for label in labels}
    listed = (route for route in declared if application_route(route) and route.exercise_supported)
    return sorted({label for route in listed for label in _unreached(route, labels, paths)})


def _unreached(route: RouteInfo, labels: Collection[str], paths: Collection[str]) -> Iterator[str]:
    """The labels of ``route`` no captured label matches: per method, or by path alone for an any-method route."""
    for method in route.methods or ("ANY",):
        method = method.strip().upper()
        if method in {"", "ANY", "*"}:
            if route.path not in paths:
                yield f"ANY {route.path}"
        elif method != "WS" and (label := f"{method} {route.path}") not in labels:
            yield label


def _templated(record: dict[str, object]) -> bool:
    return record.get("routeTemplate") is not None


def _no_route(record: dict[str, object]) -> bool:
    return record.get("noRoute") is True


def _unmatched_declared(record: dict[str, object], declared: Sequence[RouteInfo]) -> bool:
    """A completed request with no captured template whose path a listed route could have answered (an included
    router's prefix lost at capture). A masked path cannot be matched, so it counts; other traffic (a CORS preflight,
    a static file, a redirect, a plain Starlette route) is ignored, as a 404 that no route gave is."""
    if _templated(record) or _no_route(record):
        return False
    path, method = record.get("path"), str(record.get("method") or "").upper()
    if not isinstance(path, str) or "******" in path:
        return True
    return any(
        application_route(r)
        and r.exercise_supported
        and _answers(r, method)
        and _template_regex(r.path).fullmatch(path)
        for r in declared
    )


def _answers(route: RouteInfo, method: str) -> bool:
    methods = {m.strip().upper() for m in route.methods} or {"ANY"}
    return method in methods or not methods.isdisjoint({"ANY", "*", ""})


@functools.lru_cache(maxsize=1024)  # templates come from the host's code, never from a request
def _template_regex(template: str) -> re.Pattern[str]:
    # a parameter matches any one segment, looser than its converter: a doubtful match refuses, never lists
    parts = re.split(r"\{[^}]*\}", template)
    return re.compile("[^/]+".join(re.escape(p) for p in parts))


def application_route(route: RouteInfo) -> bool:
    return (
        route.path.startswith("/")
        and "*" not in (route.declared or route.path)  # as written: the mask is made of asterisks
        and ":path}" not in route.path
        and not route.handler.startswith(("fastapi.", "starlette."))
        and route.handler != "custom route"
        and (bool(route.methods) or not route.path.endswith("/{path}"))
        and route.methods != ("WS",)
    )
