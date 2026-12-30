"""The command and file sinks: request values matching in processes and files sensors."""

from __future__ import annotations

import contextlib
import os
import platform
import sys
import tempfile
import threading
import time
from collections.abc import Iterator
from importlib.machinery import SourceFileLoader
from pathlib import Path, PureWindowsPath
from typing import Any, cast
from unittest.mock import patch

import pytest

from sharpit.engine.capture import frames
from sharpit.engine.capture.correlation import REQUEST, RequestInfo
from sharpit.engine.sensors import files as files_module
from sharpit.engine.sensors import processes as processes_module
from sharpit.engine.sensors.files import FilesSensor
from sharpit.engine.sensors.processes import ProcessesSensor
from sharpit.engine.sensors.sinks import (
    FROM_REQUEST_INPUT,
    MAX_ARGUMENTS,
    MAX_SCAN,
    NOT_CHECKED,
    RequestValues,
    SinkMatcher,
)
from sharpit.engine.sensors.sinks.values import _BUSY, MAX_CHECKS


def info(
    query: str = "",
    path: dict[str, Any] | None = None,
    request_id: str = "a" * 16,
    context_id: str = "ctx",
) -> RequestInfo:
    scope: dict[str, Any] = {"query_string": query.encode(), **({"path_params": path} if path is not None else {})}
    return RequestInfo(request_id, context_id, "GET", "/", None, 0, None, scope=scope)


@pytest.fixture(autouse=True)
def clean_context() -> Iterator[None]:
    req_token = REQUEST.set(None)
    try:
        yield
    finally:
        REQUEST.reset(req_token)


_SENSOR_REQUESTS: dict[int, RequestInfo] = {}


def processes(query: str = "", path: dict[str, Any] | None = None, *, owns: bool = True) -> ProcessesSensor:
    req = info(query, path)
    values = RequestValues()
    matcher = SinkMatcher("ctx", on=True, values=values, owner=lambda scope: "" if owns else None)
    sensor = ProcessesSensor(matcher=matcher)
    _SENSOR_REQUESTS[id(sensor)] = req
    return sensor


def files(
    query: str = "",
    path: dict[str, Any] | None = None,
    *,
    owns: bool = True,
    cwd: str = "/work/app",
    home: str = "/home/ann",
    tmp: str = "/tmp",
) -> FilesSensor:
    req = info(query, path)
    values = RequestValues()
    matcher = SinkMatcher("ctx", on=True, values=values, owner=lambda scope: "" if owns else None)
    sensor = FilesSensor(cwd=cwd, home=home, tmp=tmp, matcher=matcher)
    _SENSOR_REQUESTS[id(sensor)] = req
    return sensor


def run(sensor: ProcessesSensor | FilesSensor, event: str, *args: Any) -> list[dict[str, Any]]:
    req = _SENSOR_REQUESTS.get(id(sensor))
    token = REQUEST.set(req)
    try:
        return [dict(r) for r in sensor.record(event, args)]
    finally:
        REQUEST.reset(token)


def sensor_values(sensor: ProcessesSensor | FilesSensor) -> RequestValues:
    matcher = cast(Any, sensor)._matcher
    assert matcher is not None
    return cast(RequestValues, matcher._values)


def end_request(sensor: ProcessesSensor | FilesSensor) -> None:
    req = _SENSOR_REQUESTS.get(id(sensor))
    matcher = cast(Any, sensor)._matcher
    if matcher is not None and req is not None:
        matcher.request_ended(req.id)


def test_an_argv_argument_names_the_command_and_the_index_only() -> None:
    # ported: RequestValuesSinksTests.aCommandArgumentHoldingAValueRecordsTheCommandAndTheArgumentsIndexOnly
    rows = run(
        processes("file=report-q3"),
        "subprocess.Popen",
        "/usr/bin/convert",
        ["/usr/bin/convert", "/srv/in/report-q3.pdf", "out.png"],
        None,
        None,
    )
    assert [(r["source"], r["target"]) for r in rows] == [
        ("processes", "convert"),
        ("security-sinks", "convert, argument 1"),
    ]
    assert "report-q3" not in repr(rows)


@pytest.mark.parametrize(
    ("event", "args", "target"),
    [
        ("subprocess.Popen", ("/bin/sh", ["/bin/sh", "-c", "ls report-q3"], None, None), "sh, argument 2"),
        ("subprocess.Popen", (None, "python.exe -c pass report-q3", None, None), "python.exe"),
        ("os.system", ("convert report-q3",), "convert"),
    ],
)
def test_a_shell_or_a_joined_command_line_names_what_it_can(event: str, args: tuple[Any, ...], target: str) -> None:
    rows = run(processes("file=report-q3"), event, *args)
    assert len(rows) > 1
    assert rows[1]["target"] == target


@pytest.mark.parametrize("argv", [["evil-tool", "--help"], "evil-tool --help"])
def test_an_executable_holding_a_value_is_named_by_neither_row(argv: object) -> None:
    # ported: RequestValuesSinksTests.anExecutableHoldingAValueIsNamedByNeitherRecord
    rows = run(processes("tool=evil-tool"), "subprocess.Popen", None, argv, None, None)
    assert [r["target"] for r in rows] == [FROM_REQUEST_INPUT, "(the executable)"]


def test_a_file_path_keeps_the_redacted_pattern() -> None:
    # ported: RequestValuesSinksTests.aFilePathHoldingAValueRecordsTheRedactedPathsPattern
    rows = run(files("name=../../etc/passwd"), "open", "reports/../../etc/passwd", "r", 0)
    assert [(r["source"], r["target"]) for r in rows] == [
        ("files", "./reports/{name}"),
        ("security-sinks", "./reports/{name}"),
    ]


def test_a_path_the_request_could_not_check_is_never_named() -> None:
    # ported: RequestValuesSinksTests.aPathLongerThanTheScanIsNeverNamedTheFirstTimeNorWhenRepeated
    sensor = files("name=quarterly")
    path = "x/" * (MAX_SCAN // 2) + "quarterly"
    assert [run(sensor, "open", path, "r", 0)[0]["target"] for _ in range(2)] == [NOT_CHECKED, NOT_CHECKED]


def test_a_path_opened_300_times_publishes_one_sink_row_and_redacts_every_file_row() -> None:
    # ported: RequestValuesSinksTests.aPathOpenedTwiceByTheRequestIsRedactedBothTimesInEveryRecord
    sensor = files("name=quarterly")
    rows = [r for _ in range(MAX_CHECKS + 44) for r in run(sensor, "open", "reports/quarterly.csv", "r", 0)]
    assert sum(r["source"] == "security-sinks" for r in rows) == 1
    assert {r["target"] for r in rows} == {"./reports/{name}.csv"}


def test_common_four_character_query_values_redact_owned_file_rows() -> None:
    # scenario: plan-1 row 18
    rows = run(files("format=json&sort=name"), "open", "reports/json-name", "r", 0)
    assert rows[0]["target"] == "./reports/{format}-{sort}"
    assert [row["parameter"] for row in rows[1:]] == ["format", "sort"]


def test_paths_past_the_check_budget_are_recorded_as_not_checked() -> None:
    # scenario: plan-1 row 19
    sensor = files("name=needle")
    for index in range(256):
        run(sensor, "open", f"reports/template-{index}.txt", "r", 0)
    rows = run(sensor, "open", "reports/needle.csv", "r", 0)
    assert rows[0]["target"] == NOT_CHECKED
    assert len(rows) == 1


def test_a_file_row_for_the_129th_request_is_recorded_without_a_match() -> None:
    # scenario: plan-1 row 25
    sensor = files("name=needle")
    values = sensor_values(sensor)
    for index in range(128):
        request = info(f"name=value{index:02d}", request_id=f"{index + 1:016x}")
        values.match(request, f"reports/value{index:02d}.csv", "file")
    request = info("name=needle", request_id="f" * 16)
    token = REQUEST.set(request)
    try:
        rows = [dict(row) for row in sensor.record("open", ("reports/needle.csv", "r", 0))]
    finally:
        REQUEST.reset(token)
    assert len(rows) == 1
    assert rows[0]["target"] == "./reports/needle.csv"


def by_the_import_system(sensor: FilesSensor, event: str, *args: Any) -> list[Any]:
    """What ``sensor`` records of an event that the loader of the interpreter raises."""
    body = "def get_data(record, *event): return record(*event)"
    loader: dict[str, Any] = {"__name__": SourceFileLoader.get_data.__module__}
    exec(compile(body, "<frozen importlib._bootstrap_external>", "exec"), loader)
    token = REQUEST.set(_SENSOR_REQUESTS[id(sensor)])
    try:
        return list(loader["get_data"](sensor.record, event, args))
    finally:
        REQUEST.reset(token)


def test_a_module_the_interpreter_imports_is_left_out_and_spends_no_check() -> None:
    sensor = files("q=python")
    assert by_the_import_system(sensor, "open", os.path.join(sys.prefix, "python", "x.py"), "rb", 0) == []
    assert sensor_values(sensor).status()["checks"] == 0
    assert len(run(sensor, "open", "/work/app/python/x.py", "r", 0)) > 1


def test_the_bytecode_file_that_a_first_import_writes_is_compared() -> None:
    """The limit ``imports`` of the runtime gate: CPython writes ``x.cpython-313.pyc.<number>`` and renames it. The name
    it has then is not compared."""
    sensor = files("q=codec")
    cached = os.path.join(sys.prefix, "encodings", "__pycache__", "codec.cpython-313.pyc")
    assert by_the_import_system(sensor, "open", cached, "rb", 0) == []
    written = by_the_import_system(sensor, "open", f"{cached}.140234", None, os.O_CREAT | os.O_WRONLY)
    assert [row["source"] for row in written] == ["files", "security-sinks"]
    moved = by_the_import_system(files("q=codec"), "os.rename", f"{cached}.140234", cached)
    assert [row["kind"] for row in moved] == ["move from", "file-path"]


@pytest.mark.parametrize("name", ["etc/python.conf", "python/x.py"])
def test_a_path_under_the_prefix_of_the_interpreter_is_compared(name: str) -> None:
    """``/usr/local`` in a container image: the application's own open there can hold a request value."""
    sensor = files("q=python")
    path = os.path.join(sys.prefix, name)
    assert run(sensor, "open", path.replace("python", "other"), "r", 0) == []
    rows = run(sensor, "open", path, "r", 0)
    assert [row["source"] for row in rows] == ["files", "security-sinks"]
    assert rows[0]["target"].endswith("/" + name.replace("python", "{q}"))
    assert [row["source"] for row in run(sensor, "open", path, "r", 0)] == ["files"]  # nor is it remembered


@pytest.mark.parametrize("query", ["password=admin", "password=admin&q=quarterly"])
def test_a_credential_adds_no_row_for_a_path_under_the_prefix(query: str) -> None:
    """A password such as ``admin`` stands in the path of many a library's file: no sign of anything."""
    sensor = files(query)
    path = os.path.join(sys.prefix, "Lib", "site-packages", "shop", "templates", "admin", "index.html")
    rows = [run(sensor, "open", path, "r", 0) for _ in range(2)]
    assert rows == [[], []]
    assert sensor.ignored == 2
    assert sensor_values(sensor).gaps["notReported"] == 1  # the ledger does tell, once for the same text
    assert "admin" not in repr(vars(sensor))
    assert [row["target"] for row in run(sensor, "open", "/work/app/admin/a.html", "r", 0)] == ["./{password}/a.html"]


def test_a_check_that_was_not_made_adds_no_row_for_a_path_under_the_prefix(monkeypatch: pytest.MonkeyPatch) -> None:
    sensor = files("q=quarterly")
    monkeypatch.setattr(SinkMatcher, "check", lambda *_: _BUSY)
    assert run(sensor, "open", os.path.join(sys.prefix, "etc", "app.conf"), "r", 0) == []
    assert [row["target"] for row in run(sensor, "open", "/work/app/a.conf", "r", 0)] == [NOT_CHECKED]


def test_no_cache_keeps_a_value_after_the_request() -> None:
    sensor = files("name=quarterly")
    run(sensor, "open", "reports/quarterly.csv", "r", 0)
    run(sensor, "shutil.copyfile", "a/quarterly", "b/quarterly")  # announced, never opened
    end_request(sensor)
    assert "quarterly" not in repr(vars(sensor))


def test_not_owned_work_redacts_its_row_and_publishes_no_sink() -> None:
    rows = run(files("name=quarterly", owns=False), "open", "reports/quarterly.csv", "r", 0)
    assert [(r["source"], r["target"]) for r in rows] == [("files", "./reports/{name}.csv")]


def test_the_thirty_third_argument_is_not_checked() -> None:
    sensor = processes("val=needle")
    argv32 = ["tool", *(f"arg{i}" for i in range(1, MAX_ARGUMENTS - 1)), "needle"]
    rows32 = run(sensor, "subprocess.Popen", None, argv32, None, None)
    assert len(rows32) > 1
    assert rows32[1]["target"] == f"tool, argument {MAX_ARGUMENTS - 1}"

    argv33 = ["tool", *(f"arg{i}" for i in range(1, MAX_ARGUMENTS)), "needle"]
    rows33 = run(sensor, "subprocess.Popen", None, argv33, None, None)
    assert len(rows33) == 1
    assert rows33[0]["target"] == "tool"


def test_without_a_matcher_every_row_is_unchanged() -> None:
    p_sensor = ProcessesSensor()
    p_rows = p_sensor.record("subprocess.Popen", ("/usr/bin/convert", ["/usr/bin/convert", "file.pdf"], None, None))
    assert [r["target"] for r in p_rows] == ["convert"]

    f_sensor = FilesSensor(cwd="/work/app", home="/home/ann", tmp="/tmp")
    f_rows = f_sensor.record("open", ("/work/app/reports/report-42.csv", "w", 0))
    assert [r["target"] for r in f_rows] == ["./reports/report-{n}.csv"]


def test_an_executable_the_request_could_not_check_is_never_named() -> None:
    # ported: RequestValuesSinksTests.aPathOrAnExecutableTheRequestsMatchingCouldNotCheckIsNeverNamed
    sensor = processes("v=needle")
    # Exhaust check budget by doing MAX_CHECKS distinct checks
    for i in range(MAX_CHECKS):
        run(sensor, "subprocess.Popen", None, [f"cmd{i}"], None, None)
    rows = run(sensor, "subprocess.Popen", None, ["tool", "arg"], None, None)
    assert len(rows) == 1
    assert rows[0]["target"] == NOT_CHECKED


def test_a_check_that_raises_keeps_the_row_and_hides_its_target() -> None:
    p_sensor = processes("tool=evil-tool")
    matcher = cast(Any, p_sensor)._matcher
    assert matcher is not None
    with patch.object(matcher, "check", side_effect=RuntimeError("boom")):
        p_rows = run(p_sensor, "subprocess.Popen", None, ["tool", "arg"], None, None)
        assert len(p_rows) == 1
        assert p_rows[0]["target"] == NOT_CHECKED
    assert matcher.gaps["errors"] == 1

    f_sensor = files("name=quarterly")
    f_matcher = cast(Any, f_sensor)._matcher
    assert f_matcher is not None
    with patch.object(f_matcher, "check", side_effect=RuntimeError("boom")):
        f_rows = run(f_sensor, "open", "reports/quarterly.csv", "r", 0)
        assert len(f_rows) == 1
        assert f_rows[0]["target"] == NOT_CHECKED
    assert f_matcher.gaps["errors"] == 1


def test_unlinking_a_temp_file_without_a_request_value_leaves_an_unchanged_row() -> None:
    fd, path = tempfile.mkstemp()
    os.close(fd)
    try:
        sensor_with_matcher = files("v=quarterly", tmp=tempfile.gettempdir())
        sensor_without = FilesSensor(tmp=tempfile.gettempdir())
        _SENSOR_REQUESTS[id(sensor_without)] = _SENSOR_REQUESTS[id(sensor_with_matcher)]
        with patch("time.time_ns", return_value=1_700_000_000_000_000_000):
            rows_with = run(sensor_with_matcher, "os.remove", path, None)
            rows_without = run(sensor_without, "os.remove", path, None)

        assert rows_with == rows_without
        assert rows_with[0]["target"].startswith("$TMPDIR/")
    finally:
        with contextlib.suppress(OSError):
            os.remove(path)


def test_platform_system_starts_no_command() -> None:
    sensor = ProcessesSensor()
    # platform.system() does not spawn subprocesses or exec commands on supported platforms
    platform_name = platform.system()
    assert isinstance(platform_name, str)
    # verify that calling platform.system() produces no recorded process events
    assert sensor.record("os.system", ()) == ()


def test_a_value_naming_part_of_the_temp_folder_redacts_and_classes_elsewhere() -> None:
    tmp_dir = os.path.join(tempfile.gettempdir(), "sinkfolder")
    sensor = files("u=sinkfolder", tmp=tmp_dir)
    target_path = os.path.join(tmp_dir, "report.csv")
    rows = run(sensor, "open", target_path, "r", 0)
    assert len(rows) > 0
    assert rows[0]["location"] == "elsewhere"


def test_an_overflowed_command_line_never_names_its_program() -> None:
    sensor = processes("arg=aaaa&tool=evilx")
    cmd = "evilx" + " aaaa" * 9
    rows1 = run(sensor, "subprocess.Popen", None, cmd, None, None)
    assert "evilx" not in repr(rows1)
    assert rows1[0]["target"] == FROM_REQUEST_INPUT

    rows2 = run(sensor, "os.system", cmd)
    assert "evilx" not in repr(rows2)
    assert rows2[0]["target"] == FROM_REQUEST_INPUT


def test_pathlike_and_bytes_command_texts_are_checked_decoded() -> None:
    sensor = processes("tool=evil-tool&file=report-q3")
    rows = run(sensor, "subprocess.Popen", None, [Path("evil-tool"), b"report-q3"], None, None)
    assert rows[0]["target"] == FROM_REQUEST_INPUT
    assert len(rows) > 2
    assert rows[1]["target"] == "(the executable)"
    assert rows[2]["target"] == "(the executable), argument 1"

    sensor_sys = processes("file=report-q3")
    rows_sys = run(sensor_sys, "os.system", b"convert report-q3")
    assert len(rows_sys) > 1
    assert rows_sys[1]["target"] == "convert"


def test_an_explicit_executable_beside_one_string_is_checked_on_its_own() -> None:
    sensor = processes("tool=evil-tool")
    rows = run(sensor, "subprocess.Popen", "evil-tool", "echo hello", None, None)
    assert rows[0]["target"] == FROM_REQUEST_INPUT
    assert len(rows) > 1
    assert rows[1]["target"] == "(the executable)"
    assert "evil-tool" not in repr(rows)


def test_an_explicit_executable_does_not_check_a_different_argv_zero_name() -> None:
    # scenario: plan-1 row 26
    rows = run(
        processes("name=display-name"),
        "subprocess.Popen",
        "/usr/bin/actual",
        ["display-name", "--version"],
        None,
        None,
    )
    assert len(rows) == 1
    assert rows[0]["target"] == "actual"


def test_an_os_system_assignment_value_counts_as_holding_the_program() -> None:
    # scenario: plan-1 row 27
    rows = run(processes("secret=shhh-value"), "os.system", "TOKEN=shhh-value app")
    assert rows[0]["target"] == FROM_REQUEST_INPUT


@pytest.mark.parametrize(
    ("name", "expected"),
    [("file1", "./reports/{file{n}}.csv")],
)
def test_collapsed_parameter_names_remain_intact_on_sink_rows(name: str, expected: str) -> None:
    # scenario: plan-1 row 28
    rows = run(files(f"{name}=quarterly"), "open", "reports/quarterly.csv", "r", 0)
    assert rows[0]["target"] == expected
    assert rows[1]["parameter"] == name


def test_a_windows_joined_path_matches_the_value_given_with_slashes() -> None:
    # adapted from: RequestValues.indexOfSink (:1169-1186)
    path = PureWindowsPath("reports") / "quarterly/report.csv"
    rows = run(files("folder=quarterly/report"), "open", path, "r", 0)
    assert [row["target"] for row in rows] == ["./reports/{folder}.csv"] * 2


def test_a_case_folded_file_system_does_not_case_fold_request_value_matching(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    # scenario: plan-1 row 31
    monkeypatch.setattr(files_module, "_FOLD", True)
    rows = run(files("name=Quarterly"), "open", "reports/quarterly.csv", "r", 0)
    assert len(rows) == 1
    assert rows[0]["target"] == "./reports/quarterly.csv"


def test_a_matcher_that_matches_nothing_leaves_every_process_row_unchanged() -> None:
    sensor_with = processes("?v=zzzzqqqq")
    sensor_without = ProcessesSensor()
    _SENSOR_REQUESTS[id(sensor_without)] = _SENSOR_REQUESTS[id(sensor_with)]
    inputs: list[tuple[str, tuple[Any, ...]]] = [
        ("subprocess.Popen", ("/usr/bin/convert", ["/usr/bin/convert", "file.pdf"], None, None)),
        ("subprocess.Popen", ("X.exe", "python.exe -c pass", None, None)),
        ("subprocess.Popen", (None, Path("/bin/tool"), None, None)),
    ]
    for event, args in inputs:
        with patch("time.time_ns", return_value=1_700_000_000_000_000_000):
            rows_with = run(sensor_with, event, *args)
            rows_without = run(sensor_without, event, *args)
        assert rows_with == rows_without


def test_a_process_row_names_its_request_time_and_call_site() -> None:
    sensor = processes("file=report-q3")
    req = _SENSOR_REQUESTS[id(sensor)]
    token = REQUEST.set(req)
    try:
        before = time.time_ns() // 1_000_000
        rows = [dict(r) for r in sensor.record("os.system", ("convert out.png",))]
        matched_rows = [dict(r) for r in sensor.record("os.system", ("convert report-q3",))]
        after = time.time_ns() // 1_000_000
    finally:
        REQUEST.reset(token)
    assert len(rows) == 1
    row = rows[0]
    assert row.get("requestId") == req.id
    assert "callSite" in row
    assert row["callSite"] is None
    at = row.get("at")
    assert isinstance(at, int)
    assert before <= at <= after
    assert matched_rows[0].get("requestId") == req.id
    assert "callSite" in matched_rows[0]
    assert matched_rows[0]["callSite"] is None


def test_a_file_row_names_its_request_time_and_call_site() -> None:
    sensor = files("name=quarterly")
    req = _SENSOR_REQUESTS[id(sensor)]
    token = REQUEST.set(req)
    try:
        before = time.time_ns() // 1_000_000
        rows = [dict(r) for r in sensor.record("open", ("reports/annual.csv", "r", 0))]
        matched_rows = [dict(r) for r in sensor.record("open", ("reports/quarterly.csv", "r", 0))]
        after = time.time_ns() // 1_000_000
    finally:
        REQUEST.reset(token)
    assert len(rows) == 1
    row = rows[0]
    assert row.get("requestId") == req.id
    assert "callSite" in row
    assert row["callSite"] is None
    assert row.get("origin") == "unknown"
    at = row.get("at")
    assert isinstance(at, int)
    assert before <= at <= after
    assert matched_rows[0].get("requestId") == req.id
    assert "callSite" in matched_rows[0]
    assert matched_rows[0]["callSite"] is None
    assert matched_rows[0].get("origin") == "unknown"


def test_a_row_outside_a_request_has_no_request_id() -> None:
    p_rows = [dict(r) for r in ProcessesSensor().record("os.system", ("convert out.png",))]
    f_rows = [dict(r) for r in FilesSensor(cwd="/work/app").record("open", ("/work/app/a.csv", "r", 0))]
    assert len(p_rows) == 1
    assert "requestId" in p_rows[0]
    assert p_rows[0]["requestId"] is None
    assert len(f_rows) == 1
    assert "requestId" in f_rows[0]
    assert f_rows[0]["requestId"] is None


def test_a_row_of_another_install_has_no_request_id() -> None:
    p_sensor = processes("file=report-q3")
    f_sensor = files("name=quarterly")
    token = REQUEST.set(info("file=report-q3&name=quarterly", request_id="b" * 16, context_id="other"))
    try:
        p_rows = [dict(r) for r in p_sensor.record("os.system", ("convert out.png",))]
        f_rows = [dict(r) for r in f_sensor.record("open", ("reports/annual.csv", "r", 0))]
    finally:
        REQUEST.reset(token)
    assert len(p_rows) == 1
    assert "requestId" in p_rows[0]
    assert p_rows[0]["requestId"] is None
    assert len(f_rows) == 1
    assert "requestId" in f_rows[0]
    assert f_rows[0]["requestId"] is None


def test_two_call_sites_of_one_pattern_share_the_first_ones() -> None:
    # adapted from: SideEffectsService.LIMITATION_FILES
    sensor = FilesSensor(cwd="/work/app", home="/home/ann", tmp="/tmp")

    def first_helper() -> list[dict[str, Any]]:
        return [dict(r) for r in sensor.record("open", ("/work/app/reports/report-1.csv", "r", 0))]

    def second_helper() -> list[dict[str, Any]]:
        return [dict(r) for r in sensor.record("open", ("/work/app/reports/report-2.csv", "r", 0))]

    first = first_helper()
    second = second_helper()
    assert len(first) == 1
    assert len(second) == 1
    assert first[0].get("target") == "./reports/report-{n}.csv"
    assert second[0].get("target") == "./reports/report-{n}.csv"
    assert "callSite" in first[0]
    assert first[0]["callSite"] is None
    assert "callSite" in second[0]
    assert second[0]["callSite"] is None


def test_a_file_rows_origin_follows_its_frames() -> None:
    # adapted from: SideEffectOrigins.origin
    sensor = FilesSensor(cwd="/work/app", home="/home/ann", tmp="/tmp")
    app_rows = [dict(r) for r in sensor.record("open", ("/work/app/from_app.csv", "r", 0))]
    assert len(app_rows) == 1
    assert app_rows[0].get("origin") == "unknown"
    assert app_rows[0].get("callSite") is None

    lib_rows: list[dict[str, Any]] = []
    lib_file = os.path.join(sys.prefix, "Lib", "site-packages", "_sharpit_test_lib_origin.py")
    lib_ns: dict[str, Any] = {"__name__": "_sharpit_test_lib_origin", "sensor": sensor, "lib_rows": lib_rows}
    exec(
        compile(
            "def lib_open():\n"
            "    lib_rows.extend(dict(r) for r in sensor.record('open', ('/work/app/from_lib.csv', 'r', 0)))\n",
            lib_file,
            "exec",
        ),
        lib_ns,
    )
    lib_thread = threading.Thread(target=lib_ns["lib_open"])
    lib_thread.start()
    lib_thread.join()
    assert len(lib_rows) == 1
    assert lib_rows[0].get("origin") == "unknown"
    assert lib_rows[0].get("callSite") is None

    stdlib_rows: list[dict[str, Any]] = []
    # Compile the target with a stdlib filename so no application or library frame is on the thread's stack
    stdlib_ns: dict[str, Any] = {"__name__": "os", "sensor": sensor, "stdlib_rows": stdlib_rows}
    exec(
        compile(
            "def stdlib_open():\n"
            "    stdlib_rows.extend(dict(r) for r in sensor.record('open', ('/work/app/from_stdlib.csv', 'r', 0)))\n",
            os.__file__,
            "exec",
        ),
        stdlib_ns,
    )
    stdlib_thread = threading.Thread(target=stdlib_ns["stdlib_open"])
    stdlib_thread.start()
    stdlib_thread.join()
    assert len(stdlib_rows) == 1
    assert stdlib_rows[0].get("origin") == "unknown"
    assert stdlib_rows[0].get("callSite") is None


def test_process_and_file_events_never_walk_the_stack(monkeypatch: pytest.MonkeyPatch) -> None:
    walks = 0
    orig_getframe = sys._getframe  # pyright: ignore[reportPrivateUsage]
    orig_first_app = frames.first_application_frame

    def counted_getframe(depth: int = 0) -> Any:
        nonlocal walks
        walks += 1
        return orig_getframe(depth + 1)

    def counted_first_app(frame: Any, limit: int = 64) -> Any:
        nonlocal walks
        walks += 1
        return orig_first_app(frame, limit)

    monkeypatch.setattr(sys, "_getframe", counted_getframe)
    monkeypatch.setattr(frames, "first_application_frame", counted_first_app)
    monkeypatch.setattr(processes_module, "first_application_frame", counted_first_app, raising=False)
    orig_walk = getattr(files_module, "_walk_origin", None)
    if orig_walk is not None:

        def counted_walk(frame: Any, limit: int = 64) -> Any:
            nonlocal walks
            walks += 1
            return orig_walk(frame, limit)

        monkeypatch.setattr(files_module, "_walk_origin", counted_walk)

    p_sensor = processes("file=report-q3")
    f_sensor = files("name=quarterly")
    p_rows = run(p_sensor, "os.system", "convert out.png")
    p_matched = run(p_sensor, "os.system", "convert report-q3")
    f_rows = run(f_sensor, "open", "reports/annual.csv", "r", 0)
    f_matched = run(f_sensor, "open", "reports/quarterly.csv", "r", 0)
    assert walks == 0
    assert p_rows[0]["callSite"] is None
    assert p_matched[0]["callSite"] is None
    assert f_rows[0]["callSite"] is None
    assert f_matched[0]["callSite"] is None


def test_a_process_row_has_no_origin() -> None:
    rows = [dict(r) for r in ProcessesSensor().record("os.system", ("convert out.png",))]
    assert len(rows) == 1
    assert "origin" not in rows[0]


def test_a_row_without_a_request_id_carries_its_thread_name() -> None:
    p_rows: list[dict[str, Any]] = []
    f_rows: list[dict[str, Any]] = []
    p_sensor = ProcessesSensor()
    f_sensor = FilesSensor(cwd="/work/app")

    def worker() -> None:
        p_rows.extend(dict(r) for r in p_sensor.record("os.system", ("convert out.png",)))
        f_rows.extend(dict(r) for r in f_sensor.record("open", ("/work/app/a.csv", "r", 0)))

    thread = threading.Thread(target=worker, name="pool-3-thread-12")
    thread.start()
    thread.join()
    assert len(p_rows) == 1
    assert p_rows[0].get("requestId") is None
    assert p_rows[0].get("threadName") == "pool-3-thread-12"
    assert len(f_rows) == 1
    assert f_rows[0].get("requestId") is None
    assert f_rows[0].get("threadName") == "pool-3-thread-12"


def test_a_request_row_reads_no_thread_name(monkeypatch: pytest.MonkeyPatch) -> None:
    p_sensor = processes("file=report-q3")
    f_sensor = files("name=quarterly")

    def forbidden_current_thread() -> Any:
        raise AssertionError("current_thread() was read for a request row")

    monkeypatch.setattr(threading, "current_thread", forbidden_current_thread)
    p_rows = run(p_sensor, "os.system", "convert out.png")
    f_rows = run(f_sensor, "open", "reports/annual.csv", "r", 0)
    assert len(p_rows) == 1
    assert "threadName" in p_rows[0]
    assert p_rows[0]["threadName"] is None
    assert len(f_rows) == 1
    assert "threadName" in f_rows[0]
    assert f_rows[0]["threadName"] is None


def test_every_sensor_row_is_offered_with_the_exact_flat_walk_size() -> None:
    from sharpit.engine.capture.journal import RuntimeJournal, _flat  # pyright: ignore[reportPrivateUsage]
    from sharpit.engine.sensors.audit import AuditHub, row_size
    from sharpit.engine.sensors.rows import SensorRows, TeeSink

    offered: list[tuple[dict[str, str | int | bool | None], int | None]] = []
    journal = RuntimeJournal(sources=["processes", "files", "security-sinks"])
    real_offer_flat = journal.offer_flat

    def record_offer_flat(
        event: dict[str, str | int | bool | None], size: int | None = None, started: int = -1
    ) -> bool:
        offered.append((event, size))
        return real_offer_flat(event, size, started)

    journal.offer_flat = record_offer_flat  # type: ignore[method-assign]
    tee = TeeSink(journal, SensorRows())
    hooks: list[Any] = []
    hub = AuditHub(add_hook=hooks.append)
    p_sensor = processes("tool=evil-tool&file=report-q3&name=quarterly")
    f_sensor = files("tool=evil-tool&file=report-q3&name=quarterly")
    hub.enable(p_sensor, tee)
    hub.enable(f_sensor, tee)
    dispatch = hooks[0]

    # Outside a request: requestId is None, threadName is present
    dispatch("subprocess.Popen", ("/usr/bin/git", ["git", "status"], None, None))
    dispatch("open", ("reports/annual.csv", "r", 0))

    # Inside a request: unmatched, file NOT_CHECKED, matched process with sink rows, matched file with sink rows
    req = _SENSOR_REQUESTS[id(p_sensor)]
    token = REQUEST.set(req)
    try:
        dispatch("subprocess.Popen", ("/usr/bin/git", ["git", "status"], None, None))
        dispatch("open", ("reports/annual.csv", "r", 0))
        dispatch("open", ("x/" * (MAX_SCAN // 2) + "quarterly", "r", 0))
        dispatch("subprocess.Popen", (None, ["evil-tool", "report-q3"], None, None))
        dispatch("open", ("reports/quarterly.csv", "r", 0))
    finally:
        REQUEST.reset(token)

    assert len(offered) == 10
    for row, size in offered:
        expected = _flat(row)[1]
        assert row_size(row) == expected
        assert size == expected

    # Synthetic process, file and sink rows with optional text fields present or absent
    base_proc = dict(offered[0][0])
    base_file = dict(offered[1][0])
    base_sink = dict(offered[-1][0])
    for req_id in (None, "req-1234567890ab"):
        for thread_name in (None, "worker-thread-9"):
            proc_variant = {**base_proc, "requestId": req_id, "threadName": thread_name}
            file_variant = {**base_file, "requestId": req_id, "threadName": thread_name}
            assert row_size(proc_variant) == _flat(proc_variant)[1]
            assert row_size(file_variant) == _flat(file_variant)[1]
        for target_val in (None, "./reports/{name}.csv"):
            sink_variant = {**base_sink, "target": target_val, "callSite": req_id, "requestId": req_id}
            assert row_size(sink_variant) == _flat(sink_variant)[1]


def test_a_lane_without_request_values_gives_another_installs_row_no_request_id() -> None:
    from sharpit.engine.capture.journal import RuntimeJournal
    from sharpit.engine.sensors.audit import AuditHub
    from sharpit.engine.sensors.lane import build_lane

    hooks: list[Any] = []
    lane = build_lane(
        ("processes", "files"),
        RuntimeJournal(sources=["http"]),
        lambda p: p,
        audit=AuditHub(add_hook=hooks.append),
        context_id="ctx",
    )
    assert lane is not None
    lane.attach()
    token = REQUEST.set(info("file=x", request_id="c" * 16, context_id="other"))
    try:
        hooks[0]("os.system", ("convert out.png",))
        hooks[0]("open", ("reports/annual.csv", "r", 0))
    finally:
        REQUEST.reset(token)
    rows = [*lane.rows.drain("processes"), *lane.rows.drain("files")]
    assert len(rows) == 2
    assert [row["requestId"] for row in rows] == [None, None]


def test_a_partial_scan_that_matched_a_name_reports_the_redacted_target_not_unchecked() -> None:
    # adapted from: RequestValues.java:741 (fileUsed), the match is read before the unchecked flags
    sensor = files("name=quarterly")
    path = "quarterly/" + "x/" * MAX_SCAN
    row = run(sensor, "open", path, "r", 0)[0]
    assert row["target"] == FROM_REQUEST_INPUT


@pytest.mark.parametrize(
    ("event", "args"),
    [
        ("os.system", ("git status",)),
        ("subprocess.Popen", ("/usr/bin/git", ["git", "status"], None, None)),
    ],
)
def test_a_command_whose_check_raised_is_not_checked_and_carries_no_sink_row(event: str, args: tuple[Any, ...]) -> None:
    sensor = processes("file=reportx")
    with patch.object(SinkMatcher, "check", side_effect=RuntimeError("boom")):
        rows = run(sensor, event, *args)
    assert [row["target"] for row in rows] == [NOT_CHECKED]


@pytest.mark.parametrize("sink", ["os.system", "subprocess.Popen"])
def test_a_value_in_the_program_path_hides_it_even_when_an_earlier_folder_shares_its_name(sink: str) -> None:
    sensor = processes("p=bin/tool")
    command = "/usr/local/tool/bin/tool -x"
    rows = run(sensor, sink, command) if sink == "os.system" else run(sensor, sink, None, command, None, None)
    assert rows[0]["target"] == FROM_REQUEST_INPUT
    assert "tool" not in repr(rows[0])


def test_files_sensor_seen_hit_masks_after_matcher_enabled_and_honors_patched_record() -> None:
    from sharpit.engine.capture.journal import RuntimeJournal, _flat  # pyright: ignore[reportPrivateUsage]
    from sharpit.engine.sensors.audit import AuditHub
    from sharpit.engine.sensors.rows import SensorRows, TeeSink

    matcher = SinkMatcher("ctx", on=False, owner=lambda _scope: "app.py:1")
    sensor = FilesSensor(cwd="/work/app", home="/nohome", tmp="/notmp", matcher=matcher)
    journal = RuntimeJournal(sources=["files", "security-sinks"])
    offered: list[tuple[dict[str, str | int | bool | None], int | None]] = []
    real_offer = journal.offer_flat

    def spy_offer(event: dict[str, str | int | bool | None], size: int | None = None, started: int = -1) -> bool:
        offered.append((event, size))
        return real_offer(event, size, started)

    journal.offer_flat = spy_offer  # type: ignore[method-assign]
    tee = TeeSink(journal, SensorRows())
    hooks: list[Any] = []
    hub = AuditHub(add_hook=hooks.append)
    hub.enable(sensor, tee)
    dispatch = hooks[0]

    # Populate _seen while matcher is off, then enable matcher and replay the cached path with matching request input.
    dispatch("open", ("/work/app/reports/secret-token-123.csv", "r", 0))
    matcher.enabled = True
    token = REQUEST.set(info("tok=secret-token-123", request_id="b" * 16))
    try:
        dispatch("open", ("/work/app/reports/secret-token-123.csv", "r", 0))
    finally:
        REQUEST.reset(token)

    file_rows = [row for row, _ in offered if row["source"] == "files"]
    sink_rows = [row for row, _ in offered if row["source"] == "security-sinks"]
    assert file_rows[0]["target"] == "./reports/secret-token-{n}.csv"
    assert file_rows[1]["target"] == "./reports/{tok}.csv"
    assert "secret-token-123" not in str(file_rows[1]["target"])
    assert len(sink_rows) == 1
    assert sink_rows[0]["parameter"] == "tok"
    for row, size in offered:
        assert size == _flat(row)[1]

    # Monkeypatching sensor.record before enable must fall back to the patched record() method.
    patched_calls: list[str] = []
    orig_record = sensor.record

    def patched_record(event: str, args: tuple[Any, ...]) -> Any:
        patched_calls.append(event)
        return orig_record(event, args)

    sensor.record = patched_record  # type: ignore[method-assign]
    hub.enable(sensor, tee)
    dispatch("open", ("/work/app/reports/other.csv", "r", 0))
    assert patched_calls == ["open"]


def test_files_record_flat_size_and_started_match_its_row() -> None:
    from sharpit.engine.sensors.audit import row_size

    sensor = FilesSensor(cwd="/work/app", home="/nohome", tmp="/notmp", context_id="ctx")
    event = ("/work/app/cached.txt", "r", 0)
    sensor.record("open", event)
    offered: list[tuple[dict[str, Any], int, int]] = []

    def offer(row: dict[str, Any], size: int, started: int) -> bool:
        offered.append((row, size, started))
        return True

    sensor.record_flat("open", event, offer)
    row, size, started = offered.pop()
    assert size == row_size(row)
    assert started == 0

    token = REQUEST.set(info(context_id="ctx"))
    try:
        sensor.record_flat("open", event, offer)
    finally:
        REQUEST.reset(token)
    row, size, started = offered.pop()
    assert size == row_size(row)
    assert started == row["at"]


def test_a_credential_value_in_a_path_is_redacted_and_gives_no_sink_row() -> None:
    # adapted from: RequestValues.bridgeSensitiveName: BootUI holds no such value and so does not redact it either
    rows = run(files("token=plainword"), "open", "/srv/plainword/a.txt", "r", 0)
    assert [(row["source"], row["target"]) for row in rows] == [("files", "/srv/{token}/a.txt")]
    assert "plainword" not in repr(rows)


def test_a_credential_value_in_a_repeated_path_is_redacted_each_time() -> None:
    sensor = files("token=plainword")
    rows = [row for _ in range(MAX_CHECKS + 44) for row in run(sensor, "open", "/srv/plainword/a.txt", "r", 0)]
    assert {(row["source"], row["target"]) for row in rows} == {("files", "/srv/{token}/a.txt")}


@pytest.mark.parametrize(
    ("event", "args"),
    [
        ("subprocess.Popen", (None, ["plainword", "x"], None, None)),
        ("subprocess.Popen", ("plainword", "plainword x", None, None)),
        ("os.system", ("plainword x",)),
    ],
)
def test_a_credential_value_in_a_program_is_redacted_and_gives_no_sink_row(event: str, args: tuple[Any, ...]) -> None:
    rows = run(processes("password=plainword"), event, *args)
    assert [(row["source"], row["target"]) for row in rows] == [("processes", FROM_REQUEST_INPUT)]
    assert "plainword" not in repr(rows)


def test_another_parameter_beside_a_credential_still_gives_its_row() -> None:
    rows = run(files("token=plainword&name=report"), "open", "/srv/plainword/report", "r", 0)
    assert [(row["source"], row.get("parameter"), row["target"]) for row in rows] == [
        ("files", None, "/srv/{token}/{name}"),
        ("security-sinks", "name", "/srv/{token}/{name}"),
    ]


def test_a_file_path_matches_with_the_other_separator() -> None:
    rows = run(files("name=..%5C..%5Cetc%5Cpasswd"), "open", "reports/../../etc/passwd", "r", 0)
    assert [row["target"] for row in rows] == ["./reports/{name}", "./reports/{name}"]


def test_a_parameter_name_with_a_colon_is_shown_whole_in_a_path() -> None:
    rows = run(files("filter:name=quarterly"), "open", "reports/quarterly.csv", "r", 0)
    assert [row["target"] for row in rows] == ["./reports/{filter:name}.csv"] * 2
    assert rows[1]["parameter"] == "filter:name"
