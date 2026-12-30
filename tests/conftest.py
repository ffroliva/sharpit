"""Shared fixtures: golden BootUI payloads and the no-side-effects guard."""

import ast
import asyncio
import builtins
import contextlib
import functools
import gc
import importlib.util
import io
import json
import linecache
import logging
import os
import secrets
import socket
import sqlite3
import sys
import tempfile
import tokenize
import tracemalloc
from collections import deque
from collections.abc import Callable, Iterator
from pathlib import Path
from typing import Any

import pytest

# Hypothesis caches constants under the working directory, and `no_side_effects` reads a file written there as a read
# that wrote one. Set before its import, so no run writes into the tree.
os.environ.setdefault("HYPOTHESIS_STORAGE_DIRECTORY", str(Path(tempfile.gettempdir()) / "sharpit-hypothesis"))
# pytest's session hooks run before function-scoped fixtures, so give them an out-of-tree state location too.
os.environ["SHARPIT_STATE_DIR"] = str(Path(tempfile.gettempdir()) / f"sharpit-pytest-{os.getpid()}")

from hypothesis import settings

import sharpit.settings as sharpit_settings
from _tracer_provider import kept_tracer_provider
from sharpit.engine import sqla
from sharpit.engine.appsource import SourceIndex
from sharpit.engine.capture import transactions
from sharpit.engine.sensors import gc_pauses
from sharpit.engine.sources import sqlite
from sharpit.engine.sqltext.identity import KEY_BYTES, KEY_NAME, load_key

pytest_plugins = ["pytester", "_shard"]  # _shard: SHARPIT_SHARD=i/n, the CI shards (tests/_shard.py)
_REPO_STATE_SNAPSHOT: dict[str, tuple[int, int] | None] = {}


# The property tests run the same examples on every run and every shard, and write no example database: a failure seen
# once is seen again, and a slow runner is not a failure (design section 8).
settings.register_profile("sharpit", derandomize=True, deadline=None, database=None, print_blob=False)
settings.load_profile("sharpit")


def _read_until_closed(self: Any, connection: socket.socket) -> str:
    received = b""
    while (byte := connection.recv(1)) != self.delim:
        if not byte:
            raise ConnectionError("the worker closed its connection")
        received += byte
    return received.decode()


# The oldest pytest-rerunfailures the `lowest` jobs install (14.0) reads a closed connection for ever: every worker of a
# run nested in a test left a thread at full load, and the tests after it took up to eight times as long. Later versions
# read with `_sock_recv_bytes` and stop as this does.
with contextlib.suppress(ImportError):
    from pytest_rerunfailures import SocketDB

    if not hasattr(SocketDB, "_sock_recv_bytes"):
        SocketDB._sock_recv = _read_until_closed


@pytest.fixture(autouse=True, scope="module")
def _own_tracer_provider() -> Iterator[None]:
    with kept_tracer_provider():
        yield


@pytest.fixture(autouse=True)
def isolated_default_state_dir(request: pytest.FixtureRequest) -> Iterator[None]:
    original_init = sharpit_settings.SharpitSettings.__init__

    def init(self: sharpit_settings.SharpitSettings, *args: Any, **kwargs: Any) -> None:
        if "state_dir" not in kwargs:  # most tests build no settings, and a folder for each cost more than the test
            kwargs["state_dir"] = str(request.getfixturevalue("tmp_path") / "state")
        original_init(self, *args, **kwargs)

    # its own MonkeyPatch, not the test's `monkeypatch` fixture: requesting that one here would set it up first and so
    # tear it down last, after the other fixtures' teardowns, which then ran while a test's patches were still applied
    with pytest.MonkeyPatch.context() as patch:
        patch.delenv("SHARPIT_STATE_DIR", raising=False)
        patch.setattr(sharpit_settings.SharpitSettings, "__init__", init)
        yield
    assert _snapshot(Path(__file__).parents[1] / ".sharpit") == _REPO_STATE_SNAPSHOT, (
        f"{request.node.nodeid} changed repo-root .sharpit state"
    )


@pytest.fixture
def pytester(pytester: pytest.Pytester, monkeypatch: pytest.MonkeyPatch) -> pytest.Pytester:
    """pytest's own, without hypothesis's plugin in the nested runs: its end-of-run summary imports all of hypothesis,
    a quarter of a child's CPU time, and no nested test draws an example."""
    monkeypatch.setenv("PYTEST_ADDOPTS", "-p no:hypothesispytest")
    return pytester


@pytest.fixture
def recorded_audit_hook(monkeypatch: pytest.MonkeyPatch) -> Iterator[list[Any]]:
    """Point the process audit hub at a recorder, so installing a sensor never arms the real hook."""
    from sharpit.engine.sensors import audit

    hooks: list[Any] = []
    monkeypatch.setattr(audit.hub, "_add_hook", hooks.append)
    monkeypatch.setattr(audit.hub, "_installed", False)
    yield hooks
    audit.hub.release()


@pytest.fixture
def no_early_sqlite(monkeypatch: pytest.MonkeyPatch) -> None:
    """Attach the sqlite3 source as in a fresh process: a connection another test left open is no gap here."""
    names = ("_preexisting", "_count_failed", "_early", "_left_out", "_used_again", "_out_of_sight", "_kept")
    for name in (*names, "_scanned_references"):
        monkeypatch.setattr(sqlite, name, getattr(sqlite, name))  # put back what the attach under test writes
    monkeypatch.setattr(sqlite, "_scanned_at", None)
    monkeypatch.setattr(sqlite, "_scan", lambda: (0, False, []))


@pytest.fixture(autouse=True)
def _real_audit_hook_not_armed() -> Iterator[None]:
    """Catch tests that permanently arm the process-wide audit hook."""
    from sharpit.engine.sensors import audit

    was_installed = audit.hub._installed
    uses_real_hook = audit.hub._add_hook is None
    yield
    if uses_real_hook and not was_installed and audit.hub._installed:
        pytest.fail(
            "test armed the process-wide real audit hook; use the hook fixture pattern "
            "(replace audit.hub._add_hook with a recorder and call audit.hub.release() on teardown)"
        )


@pytest.fixture(autouse=True)
def _no_sensor_left_on() -> Iterator[None]:
    """Fail the test that leaves a sensor on: the collector would switch it off inside a later test, and fail that."""
    from sharpit.engine.sensors import audit
    from sharpit.engine.sensors.sinks import watch

    watchers, subscriptions = dict(watch.hub._watchers), dict(audit.hub._subs)
    yield
    refs = [ref for key, ref in watch.hub._watchers.items() if ref is not watchers.get(key)]
    left: list[Any] = [watcher for ref in refs if (watcher := ref()) is not None]
    for watcher in left:
        watch.hub.disable(watcher)
    subscribed = [sub.sensor for key, sub in audit.hub._subs.items() if sub is not subscriptions.get(key)]
    for sensor in subscribed:
        audit.hub.release(sensor)
    names = sorted(type(sensor).__name__ for sensor in (*left, *subscribed))
    assert names == [], f"test left on {', '.join(names)} (call handle.uninstall_capture())"


FIXTURES = Path(__file__).parent / "fixtures" / "bootui"
_SKIP_DIRS = {".git", ".venv", "node_modules", "__pycache__", ".pytest_cache", ".ruff_cache", ".pyright"}
_BLOCKED = ("connect", "create_connection", "getaddrinfo", "gethostbyname")


_SQLALCHEMY_MODULES = {"sqlalchemy", "aiosqlite", "alembic", "greenlet"}
NEEDS_SQLALCHEMY_MISSING = "imports {} at module level without pytestmark = pytest.mark.needs_sqlalchemy"
SQLITE_LEFT_PATCHED = "left sqlite3.connect patched when it was collected: uninstall what it installs at import"
SQLITE_EARLY_NAME = "binds {} to sqlite3.connect, a gap in the report of every later test: use sqlite3.dbapi2.connect"


def sqlalchemy_imports_without_marker(source: str) -> list[str]:
    """Top-level imports of the optional SQLAlchemy stack in a module that lacks the ``needs_sqlalchemy`` mark.

    The no-sqlalchemy CI job runs ``-m "not needs_sqlalchemy"``: an unmarked module would fail at import there.
    """
    if not any(name in source for name in _SQLALCHEMY_MODULES):  # most: each worker parsed every module it collects
        return []
    tree = ast.parse(source)
    found: list[str] = []
    marked = False
    for node in tree.body:
        if isinstance(node, ast.Import):
            found += [a.name for a in node.names if a.name.split(".")[0] in _SQLALCHEMY_MODULES]
        elif isinstance(node, ast.ImportFrom) and node.level == 0 and node.module:
            found += [node.module] if node.module.split(".")[0] in _SQLALCHEMY_MODULES else []
        elif isinstance(node, ast.Assign) and any(
            isinstance(t, ast.Name) and t.id == "pytestmark" for t in node.targets
        ):
            marked = "needs_sqlalchemy" in ast.unparse(node.value)
    return [] if marked else found


def needs_sqlalchemy_marker(source: str) -> bool:
    return any(
        isinstance(node, ast.Assign)
        and any(isinstance(target, ast.Name) and target.id == "pytestmark" for target in node.targets)
        and "needs_sqlalchemy" in ast.unparse(node.value)
        for node in ast.parse(source).body
    )


class _CheckedModule(pytest.Module):
    """Checks the mark when pytest collects the module (before import), not for every sibling ``Dir.collect`` builds,
    and that the import left ``sqlite3.connect`` as it was: a file collected later would keep the patched function. Nor
    may the module keep a name for it: the scan of the sqlite3 source finds the name for as long as the process runs."""

    def collect(self) -> Any:
        found = sqlalchemy_imports_without_marker(self.path.read_text(encoding="utf-8"))
        if found:
            pytest.fail(f"{self.path.name} {NEEDS_SQLALCHEMY_MISSING.format(', '.join(found))}", pytrace=False)
        return super().collect()

    def _getobj(self) -> Any:  # imports the module; not in collect, before which an older pytest-asyncio imports it
        connect = sqlite3.connect
        try:
            module = super()._getobj()  # its own error is the one to show
        finally:
            if patched := sqlite3.connect is not connect:
                reset_sqlite_source()
                sqlite3.connect = connect  # the files collected after this one are not the ones at fault
        if patched:
            pytest.fail(f"{self.path.name} {SQLITE_LEFT_PATCHED}", pytrace=False)
        if early := [name for name, value in vars(module).items() if value is connect]:
            pytest.fail(f"{self.path.name} {SQLITE_EARLY_NAME.format(', '.join(early))}", pytrace=False)
        return module


def pytest_pycollect_makemodule(module_path: Path, parent: Any) -> pytest.Module:
    return _CheckedModule.from_parent(parent, path=module_path)


# The heap of a test process is large, so its own collections take 1 ms and more at any point of a test, and each would
# be a ``gc`` event in a journal whose events the test counts. The tests of the pauses set the shipped value again.
gc_pauses.THRESHOLD_NS = sys.maxsize

TIMING_MODULES = (
    "test_capture_overhead.py",
    "test_mask_error_overhead.py",  # masking redesign, Task 5
    "test_n_plus_one_overhead.py",
    "test_sql_trace_overhead.py",
    "test_sql_sink_overhead.py",  # lane L3.10a: SQL listener with security-sinks matching on
    "test_sqlite_overhead.py",
    "test_swallowed_overhead.py",
    "test_traces_overhead.py",
    "test_transactions_overhead.py",  # lane R-transactions
    "test_sink_overhead.py",  # lane P-sink-mask-memo
    "test_http_security_overhead.py",  # lane T1: the HTTP security observer, observed vs bare exchange
    "test_journal.py",  # lane W5a-J: the journal append budgets
    "test_sql_journal_overhead.py",  # lane W5a P-sql: journal on vs off per statement
    "test_sensors_overhead.py",  # lane W6-S3: the audit hook and processes sensor, per event
    "test_url_sink_overhead.py",  # lane L3.10b: security-sinks outbound URL subscribed-event budgets
    "test_security_checks_overhead.py",  # the security checks: a watched call, a request start and a request end
    "test_text_sink_overhead.py",  # the security-sinks text sinks: a compile event, ignored and matched
    "test_store_overhead.py",  # the Side Effects store: a new match when the table is full
    "test_http_journal_overhead.py",  # lane W5a P-http: journal on vs off per request
    "test_log_journal_overhead.py",  # lane W5a P-log: journal on vs off per WARN record
    "test_connection_journal_overhead.py",  # lane W5a P-connection: journal on vs off per released connection
    "test_orm_journal_overhead.py",  # the ORM session events: listeners on vs off per session
    "test_mail_overhead.py",  # lane W7 E: the sendmail wrapper, suspended
    "test_request_sampler_overhead.py",  # the request sampler: one decision below and above the threshold
    "test_sampling_overhead.py",  # request sampling: middleware decision and whole unsampled request
    "test_outbound_overhead.py",  # the wrap of an HTTP client, per call
    "test_gc_pause_overhead.py",  # the garbage-collection callback, per collection and per request end
    "test_live_activity_overhead.py",  # lane L3.13: the Live Activity read over a full journal, wall budget
)  # every module that times a budget (tests/test_overhead_harness.py keeps this complete)


def pytest_addoption(parser: pytest.Parser) -> None:
    parser.addoption("--live", action="store_true", help="collect tests/live: real database servers (the CI live job)")


def pytest_ignore_collect(collection_path: Path, config: pytest.Config) -> bool | None:
    """Without ``--live`` the live profile is not collected, so a default run has no live test and nothing to skip."""
    live = collection_path.name == "live" and collection_path.parent.name == "tests"
    if live and not config.getoption("--live"):
        return True
    if (
        importlib.util.find_spec("sqlalchemy") is None
        and collection_path.suffix == ".py"
        and needs_sqlalchemy_marker(collection_path.read_text(encoding="utf-8"))
    ):
        return True
    return None


def pytest_collection_modifyitems(config: pytest.Config, items: list[pytest.Item]) -> None:
    """Timing budgets run last: xdist hands out tests in this order, so they meet a draining pool, not 22 busy ones."""
    if not config.getoption("--live"):  # pytest does not ask pytest_ignore_collect for a path named on the command line
        live = [i for i in items if "live" in i.path.parts[-2:-1] and i.path.parent.parent.name == "tests"]
        config.hook.pytest_deselected(items=live)
        items[:] = [i for i in items if i not in live]
    coverage = sys.modules.get("coverage")
    if coverage is not None and coverage.Coverage.current() is not None:
        # skipped, not paused: coverage deadlocks on its own lock when a freed object calls back while it restarts
        for item in items:
            if item.get_closest_marker("uncovered"):
                item.add_marker(pytest.mark.skip(reason="coverage changes what this checks; it also runs without it"))
    items.sort(key=lambda item: item.path.name in TIMING_MODULES)  # stable: everything else keeps its order


def golden(name: str) -> dict[str, Any]:
    """Load the sanitised BootUI payload ``tests/fixtures/bootui/<name>.json``."""
    # vulnerabilities.json: NOT_SCANNED scannedAt is null (contract §8, BootUI controller); its 0 is a capture artefact.
    return json.loads((FIXTURES / f"{name}.json").read_text(encoding="utf-8"))


_PATH_PARAMS = {
    "file": "app.js",
    "id": "0123456789abcdef",
    "name": "nope",  # an unknown pool name (404)
    "rule_id": "RAPI-MAP-001",  # rest-api violations without a scanId: 400
    "eventId": "e1",
    "spanId": "0" * 16,  # an unknown AI chat span (404)
    "observation_id": "errors-behind-2xx:0000000000",  # an unknown runtime insight (200, available=false)
}  # a new path parameter fails collection until it gets a value here


def get_paths() -> list[str]:
    """Every sharpit GET path, read from the sample app's own sub-app route table, plus the bare mount path."""
    from examples.fastapi_sample.app import create_app
    from starlette.routing import Route

    from sharpit.fastapi.adapter import SharpitMount

    app = create_app(show_banner=False)
    app.state.sharpit.uninstall_capture()  # only the route table is read: called at import, no hook may outlive it
    mount = next(r for r in app.router.routes if isinstance(r, SharpitMount))
    assert all(isinstance(r, Route) for r in mount.routes)  # a Mount or WebSocketRoute would escape the sweep
    from safety import load, sample_params

    lanes = load()  # a lane's PATH_PARAMS apply to that lane's own routes only
    paths = ["/sharpit"]  # the bare mount path is the SharpitMount itself, not a sub-app route
    for route in mount.routes:
        if "GET" in (route.methods or ()):
            samples = sample_params("/sharpit" + route.path_format, lanes, _PATH_PARAMS)
            params = {name: samples[name] for name in route.param_convertors}
            paths.append("/sharpit" + route.path_format.format(**params))
    return paths


def _snapshot(root: Path) -> dict[str, tuple[int, int] | None]:
    """Every file and directory under root as path -> (mtime_ns, size); directories map to None."""
    snap: dict[str, tuple[int, int] | None] = {}
    pending = [str(root)]
    while pending:
        base = pending.pop()
        # pytest-cache-files-*: pytest's own atomic staging dir, which another xdist worker's cache writer may create in
        # the shared cwd mid-test; only that prefix is skipped, never a write the code under test makes
        staging = base == str(root)  # top level only: where pytest stages its cache next to the rootdir
        try:
            entries = list(os.scandir(base))
        except OSError:  # a missing root or a directory removed mid-walk: os.walk skipped it too
            continue
        for entry in entries:
            if entry.is_dir():
                if entry.name in _SKIP_DIRS or (staging and entry.name.startswith("pytest-cache-files-")):
                    continue
                snap[entry.path] = None
                if not entry.is_symlink():  # os.walk lists a symlinked directory but does not descend
                    pending.append(entry.path)
            else:
                st = entry.stat()  # the listing already carries the stat on Windows: no syscall per file
                snap[entry.path] = (st.st_mtime_ns, st.st_size)
    return snap


def pytest_sessionstart(session: pytest.Session) -> None:
    # Create the cache dir before xdist workers start: its first creation stages a pytest-cache-files-* dir in the cwd,
    # which a worker's no_side_effects snapshot would otherwise catch mid-test.
    cache = getattr(session.config, "cache", None)  # absent under -p no:cacheprovider
    if cache is not None:
        cache.mkdir("sharpit")
    _REPO_STATE_SNAPSHOT.update(_snapshot(Path(__file__).parents[1] / ".sharpit"))


def pytest_collection_finish(session: pytest.Session) -> None:
    """Leave the collected tests and their modules out of every collection and heap walk of the run.

    They live as long as the process, up to a million objects: each ``gc.collect()`` took 0.3 s, and so did each first
    installation of a test, which looks for the connections that exist. A run that holds a timing file keeps the heap
    its budgets were set with: a smaller one hides a cost that grows with the heap from a wall-clock budget, and halves
    the base time of a paired one, which doubles the share of the same overhead.
    """
    from _shard import timing_files  # not at the top: pytest_plugins below registers it for assertion rewriting

    root = Path(__file__).parents[1]
    timing = {root / name for name in timing_files()}
    if any(item.path in timing for item in session.items):
        return
    gc.collect()
    gc.freeze()


def _environ() -> dict[str, str]:
    return {k: v for k, v in os.environ.items() if k != "PYTEST_CURRENT_TEST"}  # pytest rewrites it per phase


def _levels() -> dict[str, int]:
    loggers = {n: lg.level for n, lg in logging.root.manager.loggerDict.items() if isinstance(lg, logging.Logger)}
    return {**loggers, "": logging.root.level}


def _interpreter_state() -> dict[str, object]:
    """What a read must not change (0.5.0 spec §4.4): tracing, gc hooks and tuning, trace/profile hooks, tool ids.

    Limit: ``sys.gettrace()``/``sys.getprofile()`` are per thread, so a hook set in a threadpool worker is not seen
    here; the static call-site rule (``test_interpreter_state_call_sites_only_in_session_modules``) covers ``src/``.
    """
    return {
        "tracemalloc tracing": tracemalloc.is_tracing(),
        "gc.callbacks": tuple(gc.callbacks),
        "gc enabled": gc.isenabled(),
        "gc threshold": gc.get_threshold(),
        "sys.settrace": sys.gettrace(),
        "sys.setprofile": sys.getprofile(),
        "sys.monitoring tool ids": tuple(sys.monitoring.get_tool(i) for i in range(6)),
    }


# spec §14: config's lazy getenv scan on its first GET is the one module allowed to read app source on a read
SOURCE_READ_EXEMPT = ("sharpit.engine.collectors.config",)
# every way a reader opens a file by name: open(), io.open (pathlib), tokenize.open's own reference to open, os.open
_OPENERS: tuple[tuple[Any, str], ...] = ((builtins, "open"), (io, "open"), (os, "open"), (tokenize, "_builtin_open"))


def _exempt_caller() -> bool:
    frame = sys._getframe(2)  # noqa: SLF001 - the spy's caller and up
    while frame is not None:
        name = str(frame.f_globals.get("__name__", ""))
        if any(name == e or name.startswith(e + ".") for e in SOURCE_READ_EXEMPT):
            return True
        frame = frame.f_back
    return False


_source_path = functools.cache(os.path.realpath)  # of the same few hundred source files, once per guarded test before


def _under(path: str, roots: list[str]) -> bool:
    for root in roots:
        try:
            if os.path.commonpath([path, root]) == root:
                return True
        except ValueError:  # another drive
            continue
    return False


class SideEffectGuard:
    """Blocks network access immediately; verify() reports filesystem, logger-level, environ and interpreter-state
    changes, and reads of watched app source (``watch_sources``)."""

    def __init__(self, state_dir: Path) -> None:
        self.state_dir = state_dir
        self.violations: list[str] = []
        self._originals: list[tuple[Any, str, Any]] = []
        self._runtime_originals: list[tuple[Any, str, Any]] = []
        self.cwd = Path.cwd()  # the test's cwd at setup; a later chdir does not move the snapshot
        self._source_roots: list[str] = []
        self._spies: list[tuple[Any, str, Any]] = []
        self.source_reads: list[str] = []
        self.finished = False
        self.rebaseline()

    def rebaseline(self, *, files: bool = True) -> None:
        """Compare with the state from now on; ``files=False`` keeps the file baseline: its walk reads the checkout."""
        self.violations.clear()
        if files:
            self._cwd_snap = _snapshot(self.cwd)
            self._state_snap = _snapshot(self.state_dir)
        self._levels = _levels()
        self._environ = _environ()
        self._interpreter = _interpreter_state()
        self.source_reads.clear()

    def watch_state_dir(self, state_dir: Path) -> None:
        """Watch a shared app's state_dir instead of the per-test one (only that small folder is snapshotted)."""
        self.state_dir = state_dir
        self._state_snap = _snapshot(state_dir)

    def installed(self) -> None:
        """Take ``gc.callbacks`` from now on: an installation registers its callback there, and only a read may not.
        Everything else, the collector's settings and the trace and profile hooks included, keeps its baseline."""
        self._interpreter["gc.callbacks"] = tuple(gc.callbacks)

    def block_network(self) -> None:
        for owner, attr in ((socket.socket, "connect"), *((socket, n) for n in _BLOCKED[1:])):
            self._originals.append((owner, attr, getattr(owner, attr)))
            setattr(owner, attr, self._blocker(f"socket.{attr}"))
        self._runtime_originals.append((sys, "addaudithook", sys.addaudithook))
        sys.addaudithook = self._runtime_spy("sys.addaudithook", sys.addaudithook)
        for attr in (
            "use_tool_id",
            "free_tool_id",
            "clear_tool_id",
            "set_events",
            "set_local_events",
            "register_callback",
            "restart_events",
        ):
            owner = sys.monitoring
            if not hasattr(owner, attr):
                continue
            original = getattr(owner, attr)
            self._runtime_originals.append((owner, attr, original))
            setattr(owner, attr, self._runtime_spy(f"sys.monitoring.{attr}", original))

    def _runtime_spy(self, what: str, original: Callable[..., Any]) -> Callable[..., Any]:
        def spy(*args: object, **kwargs: object) -> Any:
            caller = sys._getframe(1).f_code.co_filename.replace("\\", "/")
            try:
                coverage_tool = bool(
                    args and isinstance(args[0], int) and sys.monitoring.get_tool(args[0]) == "coverage.py"
                )
            except ValueError:
                coverage_tool = False
            if "/src/sharpit/" in caller and not coverage_tool:
                self.violations.append(what)
            return original(*args, **kwargs)

        return spy

    def _blocker(self, what: str) -> Callable[..., Any]:
        def blocked(*_args: object, **_kwargs: object) -> Any:
            self.violations.append(what)
            raise AssertionError(f"side effect: {what} called")

        return blocked

    def unblock_network(self) -> None:
        for owner, attr, original in reversed(self._originals):
            setattr(owner, attr, original)
        self._originals.clear()

    def restore_runtime_state(self) -> None:
        for owner, attr, original in reversed(self._runtime_originals):
            setattr(owner, attr, original)
        self._runtime_originals.clear()

    def watch_sources(self, root: Path) -> None:
        """Report every file opened under ``root`` (the app's source tree) until ``unwatch_sources``."""
        self._source_roots.append(os.path.realpath(root))
        # list() copies the keys in one step: other threads (FastAPI on a TestClient portal) write linecache meanwhile
        for name in [n for n in list(linecache.cache) if _under(_source_path(n), self._source_roots)]:
            del linecache.cache[name]  # a warm cache (FastAPI reads a host endpoint's source) would hide a later read
        if self._spies:
            return
        for owner, attr in _OPENERS:
            original = getattr(owner, attr)
            self._spies.append((owner, attr, original))
            setattr(owner, attr, self._open_spy(original))

    def _open_spy(self, original: Callable[..., Any]) -> Callable[..., Any]:
        def spy(file: Any, *args: Any, **kwargs: Any) -> Any:
            if isinstance(file, str | bytes | os.PathLike):
                path = os.path.realpath(os.fsdecode(file))  # pyright: ignore[reportUnknownArgumentType]
                if _under(path, self._source_roots) and not _exempt_caller():
                    self.source_reads.append(path)
            return original(file, *args, **kwargs)

        return spy

    def unwatch_sources(self) -> None:
        for owner, attr, original in reversed(self._spies):
            setattr(owner, attr, original)
        self._spies.clear()

    def verify(self) -> None:
        problems = list(self.violations)
        for label, before, root in (("cwd", self._cwd_snap, self.cwd), ("state dir", self._state_snap, self.state_dir)):
            after = _snapshot(root)
            problems.extend(
                f"{label} changed: {path}"
                for path in sorted(before.keys() | after.keys())
                if before.get(path, "absent") != after.get(path, "absent")
            )
        now = _levels()
        if any(now.get(n, 0) != self._levels.get(n, 0) for n in now.keys() | self._levels.keys()):
            problems.append("logger level changed")
        if _environ() != self._environ:
            problems.append("os.environ changed")
        now_state = _interpreter_state()
        known = self._interpreter
        problems.extend(f"interpreter state changed: {k}" for k, v in now_state.items() if v != known.get(k, v))
        problems.extend(f"app source read: {path}" for path in self.source_reads)
        assert not problems, "side effects detected: " + "; ".join(problems)

    def reads_done(self) -> None:
        """Check the reads now. The shutdown a test runs next takes the installation's callback out of ``gc.callbacks``;
        everything else is checked once more at the end of the test, so an effect a read left to a thread is seen."""
        self.verify()
        del self._interpreter["gc.callbacks"]

    def finish(self) -> None:
        """Check the reads now: the shutdown a test runs next releases what the installation held, and is no read."""
        self.verify()
        self.finished = True


def reset_sqlite_source() -> bool:
    """Detach the sqlite3 source between tests, keeping a clean scan cache; True when the test left it attached."""
    leaked = sqlite.is_attached()
    # a scan that counted a connection (a test's own early one) would make the next in-process run look incomplete
    sqlite.detach_all(keep_scan=sqlite.preexisting_connections() == 0)
    return leaked


@pytest.fixture(autouse=True)
def _no_sqlite3_patch_leak(request: pytest.FixtureRequest) -> Iterator[None]:
    """sqlite3 source tests detach what they attach: a leak fails them. Elsewhere install() without a lifespan leaks.

    shortcut: 230+ tests install an app and never run its shutdown (a supported use), so the leak is only asserted
    for the files that exercise the source itself; upgrade if those tests get a shared fixture that uninstalls.
    """
    reset_sqlite_source()
    sqla.detach_all()  # install() without shutdown leaves contexts; 2+ make routing outside a request ambiguous
    # Transactions route through their own table: a leaked context (some with a fake engine registry) broke routing.
    transactions.clear_contexts()
    yield
    leaked = reset_sqlite_source()
    strict = any(word in request.node.path.name for word in ("sqlite", "dispatch", "sources"))
    assert not (leaked and strict), (
        "the test left sqlite3.connect patched; detach it (uninstall_capture / sqlite.detach)"
    )


@pytest.fixture(scope="session")
def _state_files(tmp_path_factory: pytest.TempPathFactory) -> dict[str, bytes]:
    """What ``load_key`` leaves in a new folder, made once: its lock and atomic write are slow on Windows."""
    made = tmp_path_factory.mktemp("sharpit-state-files")
    assert load_key(made, create=True)
    return {path.name: path.read_bytes() for path in made.iterdir()}


@pytest.fixture
def tmp_state_dir(tmp_path_factory: pytest.TempPathFactory, _state_files: dict[str, bytes]) -> Path:
    """A folder with a key of its own, so install() finds it and writes nothing, under the strict no_side_effects."""
    state_dir = tmp_path_factory.mktemp("sharpit-state")
    for name, content in (_state_files | {KEY_NAME: secrets.token_bytes(KEY_BYTES)}).items():
        (state_dir / name).write_bytes(content)
    return state_dir


@pytest.fixture
def no_side_effects(tmp_state_dir: Path) -> Iterator[SideEffectGuard]:
    guard = SideEffectGuard(tmp_state_dir)
    guard.block_network()
    try:
        yield guard
    finally:
        guard.unblock_network()
        guard.unwatch_sources()
        try:
            if not guard.finished:
                guard.verify()
        finally:
            guard.restore_runtime_state()


# --- SSE streams held open on the ASGI app (TestClient buffers a body until the stream ends) -----------------------


def stream_scope(path: str) -> dict[str, Any]:
    return {
        "type": "http",
        "asgi": {"version": "3.0"},
        "http_version": "1.1",
        "method": "GET",
        "scheme": "http",
        "path": path,
        "raw_path": path.encode(),
        "root_path": "",
        "query_string": b"",
        "headers": [(b"host", b"localhost")],
        "client": ("127.0.0.1", 50000),
        "server": ("localhost", 80),
    }


class OpenStream:
    """One stream held open on the app (call inside a running loop): ``started`` once its response head went out."""

    def __init__(self, app: Any, path: str) -> None:
        self.sent: list[dict[str, Any]] = []
        self.started = asyncio.Event()

        async def receive() -> dict[str, Any]:
            await asyncio.Event().wait()
            raise AssertionError  # pragma: no cover

        async def send(message: dict[str, Any]) -> None:
            self.sent.append(message)
            if message["type"] == "http.response.start":
                self.started.set()

        self.task = asyncio.ensure_future(app(stream_scope(path), receive, send))

    @property
    def status(self) -> int:
        return self.sent[0]["status"]

    @property
    def body(self) -> str:
        return b"".join(m.get("body", b"") for m in self.sent).decode()


# Logging isolation for tests that run pytest in-process (``pytester.runpytest``). They share ``logging`` with every
# later test on the worker: a conftest calling ``basicConfig(level=INFO)`` once left root at INFO, so httpx's request
# lines landed in the log-tail tests. The guard fails the leaking test itself; ``restore_logging`` undoes a reconfigure.
# (Lives here, not in tests/pytest_plugin/: a second ``conftest`` module name collides without ``__init__.py``.)
_LOGGING_GUARDED = {"pytest_plugin", "testsession"}


def _logging_snapshot() -> dict[str, tuple[bool, int, bool, tuple[logging.Handler, ...]]]:
    loggers = [logging.root, *(lg for lg in logging.root.manager.loggerDict.values() if isinstance(lg, logging.Logger))]
    return {lg.name: (lg.disabled, lg.level, lg.propagate, tuple(lg.handlers)) for lg in loggers}


@pytest.fixture
def restore_logging() -> Iterator[None]:
    """Put every logger back as it was, for a test whose in-process run reconfigures logging."""
    saved = _logging_snapshot()
    yield
    for name, (disabled, level, propagate, handlers) in saved.items():
        lg = logging.getLogger(None if name == "root" else name)
        lg.disabled, lg.level, lg.propagate = disabled, level, propagate
        lg.handlers[:] = handlers


_RUNTIME_NAMES = ("addaudithook",)
_MONITORING_NAMES = ("use_tool_id", "free_tool_id", "clear_tool_id", "set_events", "set_local_events")
_MONITORING_NAMES += ("register_callback", "restart_events")
_RUNTIME_ORIGINALS = {f"sys.{n}": getattr(sys, n) for n in _RUNTIME_NAMES} | {
    f"sys.monitoring.{n}": getattr(sys.monitoring, n) for n in _MONITORING_NAMES if hasattr(sys.monitoring, n)
}


def leaked_runtime_spies() -> list[str]:
    """The SideEffectGuard runtime functions that are not the interpreter's own (a guard left its spy behind)."""
    owners = {"sys": sys, "sys.monitoring": sys.monitoring}
    return [
        name
        for name, original in _RUNTIME_ORIGINALS.items()
        if getattr(owners[name.rpartition(".")[0]], name.rpartition(".")[2]) is not original
    ]


@pytest.fixture(autouse=True)
def _no_runtime_spy_leak() -> Iterator[None]:
    yield
    assert leaked_runtime_spies() == [], "test left a SideEffectGuard spy installed (call restore_runtime_state)"


@pytest.fixture(autouse=True)
def _logging_unchanged(request: pytest.FixtureRequest) -> Iterator[None]:
    if not _LOGGING_GUARDED.intersection(request.path.parts):
        yield
        return
    before = _logging_snapshot()
    yield
    after = _logging_snapshot()
    changed = sorted(name for name in before if after.get(name) != before[name])
    assert changed == [], "test leaked logging state (use the restore_logging fixture)"


@pytest.fixture
def readable_source(monkeypatch: pytest.MonkeyPatch) -> None:
    """For apps built inside a test function: no module holds them, so their source would count as not evaluated."""
    monkeypatch.setattr("sharpit.engine.tools.pentesting_source_index", lambda _ctx: SourceIndex())


@pytest.fixture
def no_earlier_pools(monkeypatch: pytest.MonkeyPatch) -> None:
    """The connection pools of earlier tests are the process's: a finding lists them all."""
    from sharpit.engine.sqla import leases

    monkeypatch.setattr(leases, "_marks", {})
    monkeypatch.setattr(leases, "_gone", deque())
    monkeypatch.setattr(leases, "_left_out", False)
    monkeypatch.setattr(leases, "_lost", False)
    monkeypatch.setattr(leases, "_leaks", deque())
    monkeypatch.setattr(leases, "_leaks_lost", False)
