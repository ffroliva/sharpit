"""The test-session sink (0.3.0 spec §6.4): receives SQL events and exceptions, attributes them to the running test.

Only counts and masked, normalised text are kept: bound parameters are dropped on arrival, and no gate reads a
duration (spec §6.4, B4 and B8).
"""

from __future__ import annotations

import functools
import hashlib
import inspect
import threading
import weakref
from collections import Counter
from collections.abc import Callable, Iterable, Mapping
from dataclasses import dataclass
from typing import cast

from sharpit.engine import sqltext
from sharpit.engine.advisors.http_security import HeaderExpectation, StatusExpectation
from sharpit.engine.capture.exceptions import fingerprint
from sharpit.engine.capture.sqltrace import category_of
from sharpit.engine.masking import Masker
from sharpit.engine.sources.dispatch import SqlEvent, TestTag
from sharpit.engine.spi import ApiModel
from sharpit.engine.sqla.dialect_source import ExceptionDialectSource, event_dialect
from sharpit.engine.sqltext import Dialect, DialectContext, resolve
from sharpit.engine.testsession.facts import PHASES, PhaseFacts, SessionFacts, TestFacts, TestKey
from sharpit.engine.testsession.filters import filtered_rule
from sharpit.settings import SharpitSettings

MAX_UNATTRIBUTED_STATEMENTS = 500  # distinct masked statements kept for the top list; the count stays exact
HOOK_FAILURE_WARNING = "a sharpit session hook failed ({}); some facts may be missing"
_MASKING_OFF = ("false", "0", "no", "off")


def report_masker() -> Masker:
    """The masker every report string goes through: default policy, whatever the environment says."""
    defaults = SharpitSettings()
    return Masker(defaults.expose_values, defaults.mask_secrets)


def report_masker_warnings(environ: Mapping[str, str]) -> list[str]:
    """Why the report ignored the console's settings, when the environment asks for something looser."""
    warnings: list[str] = []
    if environ.get("SHARPIT_EXPOSE_VALUES", "").strip().upper() == "FULL":
        warnings.append("report ignores SHARPIT_EXPOSE_VALUES=FULL")
    if environ.get("SHARPIT_MASK_SECRETS", "").strip().lower() in _MASKING_OFF:
        warnings.append("report ignores SHARPIT_MASK_SECRETS=false")
    return warnings


def _finalizer_on_stack() -> bool:
    """Finalizer logs can happen during any test; do not assign them to the active test window."""
    frame = inspect.currentframe()
    try:
        frame = frame.f_back if frame is not None else None
        for _ in range(64):
            if frame is None:
                return False
            name = frame.f_code.co_name
            module = frame.f_globals.get("__name__", "")
            if name in {"__del__", "_finalize_fairy"} or (
                "weakref" in module and ("callback" in name.lower() or name == "__call__")
            ):
                return True
            frame = frame.f_back
        return False
    finally:
        del frame


@dataclass
class _Registration:
    ref: weakref.ref[object]
    snapshot: tuple[str, ApiModel] | None = None  # (title, model), the latest one taken
    route_token: tuple[str, tuple[tuple[object, ...], ...]] | None = None


class TestSessionSink:
    __test__ = False  # not a pytest test class

    def __init__(self, worker: str, masker: Masker | None = None, *, runtime_gate: bool = False) -> None:
        self.runtime_gate = None
        if runtime_gate:  # imported only for a session that asked for it
            from sharpit.engine.testsession.gate_apps import RuntimeGate

            self.runtime_gate = RuntimeGate()
        self.facts = SessionFacts(worker)
        self.current_test: TestFacts | None = None  # the test last begun (its window is open until ``end_test``)
        self._masker = masker or report_masker()
        # SQL repeats all session; per sink, so one masker's results never reach another's
        self._shape = functools.lru_cache(maxsize=1024)(functools.partial(sqltext.statement_shape, self._masker))
        self._lock = threading.RLock()
        self._attempts: Counter[str] = Counter()
        self._window: tuple[str, int] | None = None
        self._seen: dict[int, tuple[BaseException, str, str]] = {}  # id -> (strong ref, phase, group)
        self._escaped: dict[int, BaseException] = {}
        self._group_refs: Counter[tuple[str, str]] = Counter()
        self._unattributed_by_key: dict[str, str] = {}  # group key -> masked statement
        self._registrations: list[_Registration] = []
        self._exception_ids: dict[int, BaseException] = {}
        self._orphan_snapshots: dict[str, tuple[str, ApiModel]] = {}
        self._models_by_signature: dict[tuple[str, tuple[tuple[object, ...], ...]], ApiModel] = {}
        self._http_keys: frozenset[tuple[str, str]] = frozenset()
        self._http_headers: frozenset[str] = frozenset()
        self._failure_texts: dict[str, str] = {}  # exception class name -> the masked warning recorded for it

    def configure_http(self, headers: Iterable[HeaderExpectation], statuses: Iterable[StatusExpectation]) -> None:
        """Name the only routes and headers the observer keeps (the configured expectations)."""
        self._http_keys = frozenset((e.method, e.route) for e in (*headers, *statuses))
        self._http_headers = frozenset(e.header for e in headers)

    def on_http(self, method: str, state: str, route: str, status: int, header_names: Iterable[str]) -> None:
        """One finished HTTP exchange of the host's own tests: the running attempt's, else unassociated."""
        # The body lives in its own method: a ``try`` whose body holds a ``with`` block after a failing call stalls
        # CPython 3.12-3.14 while a ``sys.monitoring`` EXCEPTION_HANDLED callback is active (#343).
        try:
            self._record_http(method, state, route, status, header_names)
        except Exception as exc:  # noqa: BLE001
            self.record_failure(exc)

    def _record_http(self, method: str, state: str, route: str, status: int, header_names: Iterable[str]) -> None:
        if state == "matched" and (method, route) not in self._http_keys:
            return
        present = tuple(self._http_headers.intersection(name.lower() for name in header_names))
        with self._lock:
            running = self.current_test if self._window is not None else None
            facts = self.facts.http_unassociated if running is None else running.http
            facts.record(method, state, route, status, present)

    @property
    def masker(self) -> Masker:
        return self._masker

    def set_identity_key(self, key: bytes | None) -> None:
        self._masker.identity_key = key
        self._shape.cache_clear()

    def _mask(self, text: str) -> str:
        return self._masker.mask_text(text) or ""

    def record_failure(self, exc: BaseException) -> str:
        """A broken hook costs missing facts and a known run, never the host's query or the session.

        Returns the masked text recorded; a repeated exception type returns it without masking again.
        """
        name = type(exc).__name__
        with self._lock:
            known = self._failure_texts.get(name)
        if known is not None:
            return known
        text = self.record_lost(HOOK_FAILURE_WARNING.format(name))
        with self._lock:
            return self._failure_texts.setdefault(name, text)

    def record_lost(self, reason: str) -> str:
        """Capture lost facts: say so once, and mark the plugin's own source unattached so the run is `unknown`."""
        try:
            reason = self._mask(reason)
        # a failing masker must not reach the host, and the unmasked reason is never kept
        except Exception as exc:  # noqa: BLE001
            reason = HOOK_FAILURE_WARNING.format(type(exc).__name__)
        with self._lock:
            if reason not in self.facts.warnings:
                self.facts.warnings.append(reason)
            # A plain loop, not a generator expression: first entry into a generator at the recursion limit, with
            # another sys.monitoring tool (coverage's sysmon core) beside EXCEPTION_HANDLED, stalls CPython 3.12-3.13.
            for source in self.facts.sources:
                if source["name"] == "pytest-plugin":
                    break
            else:
                self.facts.sources.append(
                    {"name": "pytest-plugin", "attached": False, "reason": reason, "limitations": []}
                )
        return reason

    def begin_test(self, node_id: str) -> int:
        with self._lock:
            self._attempts[node_id] += 1
            attempt = self._attempts[node_id]
            self.current_test = TestFacts(TestKey(node_id, self.facts.worker, attempt))
            self.facts.tests.append(self.current_test)
            self._window = (node_id, attempt)
            self._seen.clear()
            self._exception_ids.clear()
            self._escaped.clear()
            self._group_refs.clear()
            return attempt

    def end_test(self) -> None:
        with self._lock:
            self._window = None
            self._seen.clear()
            self._exception_ids.clear()
            self._escaped.clear()

    def _phase_of(self, test: TestTag | None) -> PhaseFacts | None:
        """The phase a tagged event counts against: only the running test's own attempt, else None (unattributed)."""
        window, current = self._window, self.current_test
        if test is None or window is None or current is None:
            return None
        if test[0] != window[0] or test[1] != window[1] or test[2] not in PHASES:
            return None
        return current.phases.setdefault(test[2], PhaseFacts())

    def on_sql(self, event: SqlEvent, test: TestTag | None) -> None:
        # the body is a method of its own (#343, see on_http)
        try:
            self._record_sql(event, test)
        except Exception as exc:  # noqa: BLE001
            self.record_failure(exc)

    def _record_sql(self, event: SqlEvent, test: TestTag | None) -> None:
        # a statement without text is one statement with empty text, as the SQLAlchemy error path records it
        sql = event.sql if isinstance(cast("object", event.sql), str) else ""
        rule = filtered_rule(sql)
        # The test-session sink resolves with no application fallback (`lambda: None`),
        # so it does not share the recorder's fallback behavior (owner ruling, 2026-11-06).
        dialect = event_dialect(event, lambda: None)
        shape = None if rule else self._shape(sql, dialect)
        with self._lock:
            self.facts.sqlite_seen |= dialect is Dialect.SQLITE
            phase = self._phase_of(test)
            if shape is None:
                self.facts.filtered += 1
                if phase is not None:
                    phase.filtered += 1
                return
            key = shape.fingerprint
            if key is None:
                if phase is not None:
                    phase.queries += 1
                else:
                    self.facts.unattributed += 1
                return
            if phase is None:
                self._count_unattributed(key, shape.text)
                return
            phase.queries += 1
            if category_of(sql) == "SELECT":
                phase.selects[key] += 1
                phase.sql_of.setdefault(key, shape.text)

    def _count_unattributed(self, key: str, sql: str) -> None:
        self.facts.unattributed += 1
        top = self.facts.top_unattributed
        if key not in self._unattributed_by_key:
            if len(self._unattributed_by_key) >= MAX_UNATTRIBUTED_STATEMENTS:
                return
            self._unattributed_by_key[key] = sql
        masked = self._unattributed_by_key[key]
        top[masked] = top.get(masked, 0) + 1

    def on_exception(self, exc: BaseException, source: str, test: TestTag | None) -> None:
        # the body is a method of its own (#343, see on_http)
        try:
            self._record_exception(exc, source, test)
        except Exception as error:  # noqa: BLE001
            self.record_failure(error)

    def _record_exception(self, exc: BaseException, source: str, test: TestTag | None) -> None:
        if source == "log" and _finalizer_on_stack():
            test = None
        with self._lock:
            identity = id(exc)
            if identity in self._exception_ids:
                return
            self._exception_ids[identity] = exc
            phase = self._phase_of(test)
            if phase is None or test is None:
                self.facts.unattributed_exceptions += 1
                return
            if identity in self._seen or identity in self._escaped:
                return
            group = fingerprint(exc)
            try:
                dialect = resolve(exc, (ExceptionDialectSource(),), DialectContext(lambda: None))
                message = sqltext.error_text(self._masker, exc, dialect) or ""
                message = self._masker.scrub_literals(message) or ""  # every report writer reads this text back
                if message in ("", sqltext.MASK):  # nothing shown: say whether the text could be read at all
                    try:
                        str(exc)
                    except Exception:
                        message = f"<unprintable {type(exc).__name__}>"
            except Exception:
                message = f"<unprintable {type(exc).__name__}>"
            phase.exception_groups.setdefault(group, (type(exc).__name__, message))
            phase.exceptions += 1
            self._seen[identity] = (exc, test[2], group)
            self._group_refs[test[2], group] += 1

    def on_escaped(self, exc: BaseException) -> None:
        try:
            with self._lock:
                identity = id(exc)
                self._escaped[identity] = exc
                counted = self._seen.pop(identity, None)
                if counted is None or self.current_test is None:
                    return
                _, phase_name, group = counted
                phase = self.current_test.phases[phase_name]
                phase.exceptions -= 1
                self._group_refs[phase_name, group] -= 1
                if self._group_refs[phase_name, group] <= 0:
                    phase.exception_groups.pop(group, None)
        except Exception as error:  # noqa: BLE001
            self.record_failure(error)

    def register_app(self, app: object) -> None:
        try:
            with self._lock:
                self._registrations.append(_Registration(weakref.ref(app)))
        except Exception as exc:  # noqa: BLE001
            self.record_failure(exc)

    def _live_registrations(self) -> list[_Registration]:
        """The registrations whose app is alive; a dead one keeps its last snapshot as an orphan."""
        with self._lock:
            registrations = list(self._registrations)
            for registration in registrations:
                if registration.ref() is None and registration.snapshot is not None:
                    title, model = registration.snapshot
                    digest = hashlib.sha256(repr(model).encode("utf-8")).hexdigest()[:8]
                    self._orphan_snapshots.setdefault(f"{title}#{digest}", registration.snapshot)
            self._registrations = [r for r in self._registrations if r.ref() is not None]
        return registrations

    def _signature(self, app: object) -> tuple[str, tuple[tuple[object, ...], ...]]:
        """The title and routes that decide whether an app's model must be taken again."""
        routes = getattr(getattr(app, "router", None), "routes", ())
        title = self._mask(str(getattr(app, "title", type(app).__name__)))
        return title, tuple(
            (
                getattr(route, "path", None),
                tuple(sorted(getattr(route, "methods", None) or ())),
                # the code object: per-test apps from one factory share it, different handlers do not
                getattr(getattr(route, "endpoint", None), "__code__", None),
                repr(getattr(route, "response_model", None)),
                getattr(route, "status_code", None),
            )
            for route in routes
        )

    def snapshot_apps(self, model_of: Callable[[object], ApiModel], *, force: bool = False) -> None:
        """Take the model of every registered app that is still alive; the latest snapshot per registration is kept."""
        for registration in self._live_registrations():
            app = registration.ref()
            if app is None:
                continue
            try:
                signature = self._signature(app)
                if not force and registration.snapshot is not None and registration.route_token == signature:
                    continue
                model = None if force else self._models_by_signature.get(signature)
                if model is None:
                    model = model_of(app)
                    self._models_by_signature[signature] = model
                registration.snapshot = (signature[0], model)
                registration.route_token = signature
            except Exception as exc:  # noqa: BLE001
                self.record_failure(exc)

    def app_snapshots(self) -> list[tuple[str, ApiModel]]:
        """``(identity, model)`` per distinct content, identity ``"<title>#<8 hex of sha256 of the model>"``."""
        found: dict[str, ApiModel] = {}
        with self._lock:
            snapshots = [
                *self._orphan_snapshots.values(),
                *(r.snapshot for r in self._registrations if r.snapshot is not None),
            ]
        for title, model in snapshots:
            digest = hashlib.sha256(repr(model).encode("utf-8")).hexdigest()[:8]
            found.setdefault(f"{title}#{digest}", model)
        return list(found.items())
