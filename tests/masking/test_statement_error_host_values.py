"""A ``StatementError`` around an error of the host shows class names only while value capture is off.

A column type, a bind processor or a ``default=`` can raise with the bound value in its text, and SQLAlchemy copies that
text into its own error. Every error here is one SQLAlchemy raised on SQLite.
"""

from __future__ import annotations

import logging
import sqlite3
import sys
import traceback
from collections.abc import Callable, Iterator
from types import SimpleNamespace
from typing import Any

import pytest
from fastapi.testclient import TestClient

from fastapi import FastAPI
from sharpit import install
from sharpit.engine.capture.exceptions import ExceptionStore
from sharpit.engine.collectors import data
from sharpit.engine.masking import Exposure, Masker
from sharpit.engine.sqltext import Dialect, error_text, mask_error
from sharpit.fastapi.adapter import SharpitHandle

pytestmark = pytest.mark.needs_sqlalchemy
sa = pytest.importorskip("sqlalchemy")
from sqlalchemy.types import String, TypeDecorator, UserDefinedType  # noqa: E402

MASKER = Masker(Exposure.MASKED, True)
CAPTURING = Masker(Exposure.MASKED, True, capture_parameters=True)
VALUE, SECOND, NUMBER = "hostvalue-plain", "second-plain", 99887766
OUTER = "sqlalchemy.exc.StatementError"
WRAPPED = f"{OUTER}: (builtins.ValueError)"
log = logging.getLogger("host.app")


class HostError(ValueError):
    pass


class DataError(ValueError):
    """A host class with the name of a DB-API one."""


def _plain(value: object) -> None:
    raise ValueError(f"bad value {value}")


def _chained(value: object) -> None:
    try:
        raise LookupError(f"no entry {SECOND}")
    except LookupError as missing:
        raise ValueError(f"bad value {value}") from missing


def _in_context(value: object) -> None:
    try:
        raise LookupError(f"no entry {SECOND}")
    except LookupError:
        raise ValueError(f"bad value {value}")  # noqa: B904 - the implicit link is the case


def _multi_line(value: object) -> None:
    raise ValueError(f"bad\nvalue {value}\nend")


def _noted(value: object) -> None:
    error = ValueError(f"bad value {value}")
    error.add_note(f"note {SECOND}")
    raise error


def _grouped(value: object) -> None:
    raise ExceptionGroup(f"many {value}", [ValueError(f"bad value {value}"), LookupError(SECOND)])


def _host_class(value: object) -> None:
    raise HostError(f"bad value {value}")


class Orders:
    class NestedError(ValueError):
        pass


def _nested_class(value: object) -> None:
    raise Orders.NestedError(f"bad value {value}")


def _local_class(value: object) -> None:
    class LocalError(ValueError):
        pass

    raise LocalError(f"bad value {value}")


def _named_as_a_driver(value: object) -> None:
    raise DataError(NUMBER, value)


def _of_sqlalchemy(value: object) -> None:
    raise sa.exc.InvalidRequestError(f"bad value {value}")


def _over_a_driver_error(value: object) -> None:
    try:
        sqlite3.connect(":memory:").execute("nonsense")
    except sqlite3.Error as failed:
        raise ValueError(NUMBER, value) from failed


RAISERS: dict[str, tuple[Callable[[object], None], str]] = {
    "plain": (_plain, "builtins.ValueError"),
    "chained": (_chained, "builtins.ValueError"),
    "in_context": (_in_context, "builtins.ValueError"),
    "multi_line": (_multi_line, "builtins.ValueError"),
    "noted": (_noted, "builtins.ValueError"),
    "grouped": (_grouped, "builtins.ExceptionGroup"),
    "host_class": (_host_class, f"{__name__}.HostError"),
    "nested_class": (_nested_class, f"{__name__}.NestedError"),
    "local_class": (_local_class, f"{__name__}.LocalError"),
    "named_as_a_driver": (_named_as_a_driver, f"{__name__}.DataError"),
    "of_sqlalchemy": (_of_sqlalchemy, "sqlalchemy.exc.InvalidRequestError"),
    "over_a_driver_error": (_over_a_driver_error, "builtins.ValueError"),
}


def _type(fail: Callable[[object], None]) -> Any:
    class Refusing(TypeDecorator[str]):
        impl = String
        cache_ok = True

        def process_bind_param(self, value: str | None, dialect: Any) -> Any:
            return fail(value)

    return Refusing()


class _Processor(UserDefinedType[str]):
    cache_ok = True

    def bind_processor(self, dialect: Any) -> Any:
        return _plain


def _statement(fail: Callable[[object], None] = _plain) -> Any:
    return sa.select(sa.bindparam("a", VALUE, type_=_type(fail)))


def _execute(statement: Any, parameters: Any = None) -> None:
    with sa.create_engine("sqlite://").connect() as connection:
        connection.execute(statement, parameters)


def _raised(run: Callable[[], None]) -> Any:
    with pytest.raises(sa.exc.StatementError) as caught:
        run()
    return caught.value


def _host_error(fail: Callable[[object], None] = _plain) -> Any:
    return _raised(lambda: _execute(_statement(fail)))


def _again(suppress: bool = False, fail: Callable[[object], None] = _plain) -> ValueError:
    """The wrapped error, raised again without its wrapper."""
    try:
        try:
            _execute(_statement(fail))
        except sa.exc.StatementError as error:
            if suppress:
                raise error.orig from None
            raise error.orig  # noqa: B904 - the implicit link is the case
    except ValueError as inner:
        return inner
    raise AssertionError("nothing was raised")


def _detail(error: BaseException, masker: Masker = MASKER) -> dict[str, Any]:
    store = ExceptionStore(10, 5, 20, masker, application=lambda: Dialect.SQLITE)
    store.record(error, "t", None, None)  # type: ignore[arg-type]
    found = store.detail(store.report()["groups"][0]["id"])
    assert found is not None
    return found


def _messages(detail: dict[str, Any]) -> list[str | None]:
    return [detail["group"]["message"], *(cause["message"] for cause in detail["causes"])]


def _hidden(shown: object) -> None:
    text = repr(shown)
    assert VALUE not in text
    assert SECOND not in text
    assert str(NUMBER) not in text


@pytest.mark.parametrize("case", RAISERS)
@pytest.mark.parametrize("dialect", [Dialect.SQLITE, Dialect.UNSUPPORTED], ids=lambda d: d.value)
def test_the_error_shows_both_class_names_only(case: str, dialect: Dialect) -> None:
    fail, inner = RAISERS[case]
    assert error_text(MASKER, _host_error(fail), dialect) == f"{OUTER}: ({inner})"


@pytest.mark.parametrize("case", ["bind_processor", "default", "executemany"])
def test_every_way_to_a_bound_value_is_hidden(case: str) -> None:
    table = sa.Table("t", sa.MetaData(), sa.Column("a", _type(_plain)), sa.Column("b", String))
    filled = sa.Table("d", sa.MetaData(), sa.Column("a", String, default=lambda: _plain(VALUE)), sa.Column("b", String))
    runs: dict[str, Callable[[], None]] = {
        "bind_processor": lambda: _execute(sa.select(sa.bindparam("a", VALUE, type_=_Processor()))),
        "default": lambda: _execute(filled.insert(), {"b": "x"}),
        "executemany": lambda: _execute(table.insert(), [{"a": VALUE}, {"a": SECOND}]),
    }
    assert error_text(MASKER, _raised(runs[case]), Dialect.SQLITE) == WRAPPED


@pytest.mark.parametrize("case", RAISERS)
def test_the_cause_chain_shows_class_names_only(case: str) -> None:
    fail, inner = RAISERS[case]
    messages = _messages(_detail(_host_error(fail)))
    _hidden(messages)
    assert messages[:2] == [f"{OUTER}: ({inner})", f"({inner})"]


def test_an_error_of_the_host_around_it_stays_readable() -> None:
    outer = RuntimeError("order failed")
    outer.__cause__ = _host_error(_chained)
    assert _messages(_detail(outer)) == ["order failed", WRAPPED, "(builtins.ValueError)", "(builtins.LookupError)"]


@pytest.mark.parametrize("suppress", [False, True])
def test_the_inner_error_raised_again_is_recognized(suppress: bool) -> None:
    error = _again(suppress)
    assert error_text(MASKER, error, Dialect.SQLITE) == "(builtins.ValueError)"
    _hidden(_messages(_detail(error)))


@pytest.mark.parametrize("order", ["wrapper_first", "inner_first", "other_first"])
def test_an_exception_group_that_holds_both_hides_both(order: str) -> None:
    error = _host_error()
    members = {
        "wrapper_first": [error, error.orig],
        "inner_first": [error.orig, error],
        "other_first": [RuntimeError("order failed"), error.orig, error],
    }[order]
    messages = _messages(_detail(ExceptionGroup("batch", members)))
    _hidden(messages)
    assert WRAPPED in messages
    assert ("order failed" in messages) == (order == "other_first")


# a stated limit: what the host was handling when the statement ran is the inner error's context, as a lookup that
# failed inside the column type is, so both are hidden
def test_an_error_handled_while_the_statement_ran_is_hidden_too() -> None:
    def fall_back() -> None:
        try:
            raise LookupError("cache is cold")
        except LookupError:
            _execute(_statement())

    assert _messages(_detail(_raised(fall_back)))[-1] == "(builtins.LookupError)"


def _driver_error() -> Any:
    statement = sa.text("SELECT * FROM missing")
    with pytest.raises(sa.exc.OperationalError) as caught:
        _execute(statement)
    return caught.value


def _after_a_driver_error() -> Any:
    def fall_back() -> None:
        try:
            _execute(sa.text("SELECT * FROM missing"))
        except sa.exc.OperationalError:
            _execute(_statement())

    return _raised(fall_back)


def _trace(error: BaseException) -> str:
    return "".join(traceback.format_exception(error))


def _outer_text() -> str:
    error = _host_error()
    outer = RuntimeError(f"order failed: {error}")
    outer.__cause__ = error
    return _trace(outer)


TEXTS: dict[str, Callable[[], str]] = {
    "text": lambda: str(_host_error()),
    "sentence": lambda: f"insert failed: {_host_error()}",
    "status": lambda: f"StatementError: {_host_error()}",
    "repr": lambda: f"insert failed: {_host_error()!r}",
    "after_a_driver_error": lambda: _trace(_after_a_driver_error()),
    "two": lambda: f"insert failed: {_host_error()}\nthen: {_host_error()}",
    "cut": lambda: _trace(_host_error()).partition("\n[SQL: ")[0],
    "traceback": lambda: _trace(_host_error()),
    "chained_traceback": lambda: _trace(_host_error(_chained)),
    "multi_line": lambda: str(_host_error(_multi_line)),
    "multi_line_traceback": lambda: _trace(_host_error(_multi_line)),
    "noted_traceback": lambda: _trace(_host_error(_noted)),
    "of_sqlalchemy": lambda: str(_host_error(_of_sqlalchemy)),
    "raised_again_traceback": lambda: _trace(_again()),
    "outer_traceback": _outer_text,
}


@pytest.mark.parametrize("dialect", [Dialect.SQLITE, Dialect.POSTGRESQL, Dialect.UNSUPPORTED], ids=lambda d: d.value)
@pytest.mark.parametrize("case", TEXTS)
def test_its_text_shows_no_value(case: str, dialect: Dialect) -> None:
    _hidden(mask_error(MASKER, TEXTS[case](), dialect))


@pytest.mark.parametrize("case", [c for c in TEXTS if c != "of_sqlalchemy"])
def test_its_text_keeps_the_inner_class(case: str) -> None:
    assert "(builtins.ValueError)" in (mask_error(MASKER, TEXTS[case](), Dialect.SQLITE) or "")


@pytest.mark.parametrize("case", RAISERS)
def test_the_traceback_of_every_kind_shows_no_value(case: str) -> None:
    fail, _ = RAISERS[case]
    error = _host_error(fail)
    for text in (_trace(error), f"insert failed: {error!r}"):
        _hidden(mask_error(MASKER, text, Dialect.SQLITE))


@pytest.mark.parametrize("case", ["plain", "nested_class", "local_class", "named_as_a_driver"])
def test_the_traceback_of_an_inner_error_raised_again_shows_no_value(case: str) -> None:
    _hidden(mask_error(MASKER, _trace(_again(fail=RAISERS[case][0])), Dialect.SQLITE))


def test_a_traceback_keeps_its_frames_classes_and_statement() -> None:
    table = sa.Table("t", sa.MetaData(), sa.Column("a", _type(_plain)))
    error = _raised(lambda: _execute(table.insert(), {"a": VALUE}))
    shown = mask_error(MASKER, _trace(error), Dialect.SQLITE) or ""
    _hidden(shown)
    assert "in _plain" in shown
    assert "\nValueError\n" in shown
    assert f"\n{WRAPPED}\n[SQL: INSERT INTO t (a) VALUES (?)]" in shown


def test_what_is_not_this_error_stays_readable() -> None:
    assert error_text(MASKER, ValueError(f"bad value {VALUE}"), Dialect.SQLITE) == f"bad value {VALUE}"
    for text in (
        f"ValueError: bad value {VALUE}",
        f"step (app.loader) failed for {VALUE}",
        f"(sqlite3.OperationalError) no such function (app.loader) {VALUE}\n[SQL: SELECT 1]",
        f"(driver.Error) no such table {VALUE}\n[SQL: SELECT 1]",
        f"(psycopg2.errors.UniqueViolation) duplicate key {VALUE}\n[SQL: SELECT 1]",
    ):
        assert VALUE in (mask_error(MASKER, text, Dialect.SQLITE) or "")


def test_a_class_name_with_the_shape_of_a_secret_stays_hidden() -> None:
    token = "eyJhbGciOiJI.eyJzdWIiOiIx.SflKxwRJSMeKKF2Q"
    assert mask_error(MASKER, f"({token}) x\n[SQL: SELECT a]", Dialect.SQLITE) == "(******)\n[SQL: SELECT a]"


def test_a_call_in_the_text_is_no_wrapped_class() -> None:
    text = f"{_driver_error()}\n\nThe above exception was the direct cause of the following exception:\n"
    text += "\nTraceback (most recent call last):\nRuntimeError: str(exc.orig) is empty\n[SQL: SELECT 1]"
    assert "RuntimeError: str(exc.orig) is empty" in (mask_error(MASKER, text, Dialect.SQLITE) or "")


def test_a_driver_error_inside_a_statement_error_keeps_its_text() -> None:
    error = _driver_error()
    shown = "(sqlite3.OperationalError) SQLITE_ERROR"
    assert error_text(MASKER, error, Dialect.SQLITE) == f"{shown}\n[SQL: SELECT * FROM missing]"
    made = sa.exc.StatementError("x", "SELECT 1", (), error.orig)
    assert error_text(MASKER, made, Dialect.SQLITE) == f"{shown}\n[SQL: SELECT ?]"


def test_capture_on_shows_the_text_as_before() -> None:
    error = _host_error()
    assert error_text(CAPTURING, error, Dialect.SQLITE) == f"(builtins.ValueError) bad value {VALUE}"
    assert mask_error(CAPTURING, str(error), Dialect.SQLITE) == str(error)
    assert _messages(_detail(error, CAPTURING))[1] == f"bad value {VALUE}"


def test_metadata_only_shows_nothing() -> None:
    assert error_text(Masker(Exposure.METADATA_ONLY, True), _host_error(), Dialect.SQLITE) is None


def test_equal_errors_share_one_group() -> None:
    store = ExceptionStore(10, 5, 20, MASKER, application=lambda: Dialect.SQLITE)
    for _ in range(2):
        store.record(_host_error(), "t", None, None)
    assert [(g["count"], g["message"]) for g in store.report()["groups"]] == [(2, WRAPPED)]


@pytest.fixture
def client() -> Iterator[TestClient]:
    from opentelemetry.sdk.trace import TracerProvider
    from sqlalchemy.ext.asyncio import create_async_engine

    engine = sa.create_engine("sqlite://", poolclass=sa.pool.StaticPool)
    refused = _host_error()

    def refuse() -> Any:
        raise refused

    broken = sa.create_engine("sqlite://", creator=refuse, poolclass=sa.pool.NullPool)
    tracer = TracerProvider().get_tracer("host")
    app = FastAPI()

    @app.get("/fail")
    def fail() -> None:
        with tracer.start_as_current_span("work"), engine.begin() as connection:
            connection.execute(_statement())

    @app.get("/async")
    async def fail_async() -> None:
        other = create_async_engine("sqlite+aiosqlite://")
        try:
            async with other.begin() as connection:
                await connection.execute(_statement())
        finally:
            await other.dispose()

    @app.get("/logged")
    def logged() -> None:
        try:
            with engine.begin() as connection:
                connection.execute(_statement())
        except sa.exc.StatementError as error:
            log.exception("insert failed: %s", error)

    handle: SharpitHandle = install(app, enabled="ON", show_banner=False, engines=[engine, broken], mcp_enabled="ON")
    with TestClient(app, base_url="http://localhost", client=("127.0.0.1", 5), raise_server_exceptions=False) as found:
        yield found
    handle.uninstall_capture()
    engine.dispose()


def _tool(client: TestClient, name: str) -> list[str]:
    call: dict[str, Any] = {
        "jsonrpc": "2.0",
        "id": 1,
        "method": "tools/call",
        "params": {"name": name, "arguments": {}},
    }
    asked = client.post("/sharpit/api/mcp", json=call), client.post(f"/sharpit/api/cli/tools/{name}", json={})
    return [answer.text for answer in asked]


@pytest.mark.parametrize("path", ["/fail", "/async"])
def test_a_request_that_fails_on_it(client: TestClient, path: str) -> None:
    assert client.get(path).status_code == 500
    api = "/sharpit/api"
    group = client.get(f"{api}/exceptions").json()["groups"][0]["id"]
    texts = [client.get(f"{api}{p}").text for p in ("/exceptions", f"/exceptions/{group}", "/activity")]
    texts += [*_tool(client, "get_exceptions"), *_tool(client, "get_live_activity")]
    if path == "/fail":
        texts += [client.get(f"{api}/transactions").text, *_tool(client, "get_transactions")]
    for text in texts:
        assert "(builtins.ValueError)" in text
        assert VALUE not in text


def test_a_logged_statement_error(client: TestClient) -> None:
    client.get("/logged")
    for text in (client.get("/sharpit/api/log-tail/recent").text, *_tool(client, "get_log_tail")):
        assert "insert failed: (builtins.ValueError)" in text
        assert VALUE not in text


@pytest.mark.parametrize("path", ["/health/check", "/database-advisor/scan"])
def test_a_read_of_sharpit_that_fails_on_it(client: TestClient, path: str) -> None:
    shown = client.post(f"/sharpit/api{path}").text + client.get(f"/sharpit/api{path.rpartition('/')[0]}").text
    assert "(builtins.ValueError)" in shown
    assert VALUE not in shown


def test_the_data_panel_reason() -> None:
    ctx = SimpleNamespace(masker=MASKER, capture=SimpleNamespace(raw_sqlite_seen=True, engine_registry=None))
    assert data._masked(ctx, "x", _host_error()) == WRAPPED  # type: ignore[arg-type]  # pyright: ignore[reportPrivateUsage]


def test_a_statement_that_succeeds_never_reaches_the_rule(client: TestClient) -> None:
    entered: set[str] = set()
    with sa.create_engine("sqlite://").connect() as connection:
        assert client.get("/sharpit/api/sql-trace").json()["entries"] == []
        sys.setprofile(lambda frame, event, arg: entered.add(frame.f_code.co_name) if event == "call" else None)
        try:
            connection.execute(sa.text("SELECT 1"))
        finally:
            sys.setprofile(None)
    assert len(client.get("/sharpit/api/sql-trace").json()["entries"]) == 1  # the listener recorded it
    assert not entered & {"host_error_text", "_wrapped_host_error", "_reachable", "_host_class_end", "is_driver_class"}
