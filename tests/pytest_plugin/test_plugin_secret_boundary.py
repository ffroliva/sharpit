"""A declared made-up secret passes one function before the plugin writes or sends anything (issue 488)."""

from __future__ import annotations

import ast
import json
import re
from pathlib import Path
from urllib.parse import quote

import pytest

from sharpit.engine.testsession import facts
from sharpit.engine.testsession.gates import Budget
from sharpit.pytest_plugin import secret_output
from sharpit.report.summary import render_summary

VALUE = "zq7Kwx9Lm4pT/v2+bN8 cR5-hJ3"
SHORT = VALUE[:8]  # eight letters and digits: also a file, class and fixture name
ENCODED = quote(VALUE, safe="")
EVERY_BYTE = "".join(f"%{ord(char):02x}" for char in VALUE)
INI = f"[pytest]\nsharpit_canaries =\n    api-token={VALUE}\n"
RUN = ("--sharpit", "--sharpit-report=report.json", "--sharpit-junit=junit.xml", "--sharpit-sarif=out.sarif")
ROOT = Path(__file__).resolve().parents[2]
DUMP = """
import json, pathlib
def pytest_testnodedown(node, error):
    sent = {key: value for key, value in node.workeroutput.items() if "sharpit" in key}
    pathlib.Path(f"sent-{node.gateway.id}.json").write_text(json.dumps(sent), encoding="utf-8")
"""


def _windows(text: str) -> list[str]:
    """Every eight characters of the value, or of its percent-encoded forms, that ``text`` holds."""
    forms = (VALUE, ENCODED, EVERY_BYTE)
    return [form[i : i + 8] for form in forms for i in range(len(form) - 7) if form[i : i + 8] in text]


def _outputs(pytester: pytest.Pytester, result: pytest.RunResult) -> dict[str, str]:
    """Everything sharpit wrote or sent; pytest's own lines (a failed test's id and output) are not sharpit's."""
    names = ("report.json", "junit.xml", "out.sarif", "base.json")
    found = {n: (pytester.path / n).read_text(encoding="utf-8") for n in names if (pytester.path / n).exists()}
    found |= {path.name: path.read_text(encoding="utf-8") for path in pytester.path.glob("sent-*.json")}
    found["step summary"] = render_summary(json.loads(found["report.json"]))
    out = result.stdout.str()
    found["terminal"] = out[out.index("= sharpit:") :].partition("\n===")[0]
    found["lines"] = "\n".join(x for x in (*result.outlines, *result.errlines) if x.startswith(("sharpit", "ERROR: ")))
    return found


@pytest.mark.parametrize("workers", [(), ("-n", "2")], ids=["serial", "xdist"])
@pytest.mark.parametrize("known", [True, False], ids=["baseline", "unknown"])
def test_no_output_holds_part_of_a_value(pytester: pytest.Pytester, workers: tuple[str, ...], known: bool) -> None:
    """The value sits in every place an application controls; ``known`` writes a baseline."""
    pytester.makeini(INI)
    pytester.makeconftest(DUMP)
    app = f"app_{SHORT}"
    module = f"""
        import logging, sharpit, sqlite3
        from fastapi import FastAPI
        app = FastAPI(title="title-mark {VALUE}")
        @app.get("/route-mark/{VALUE[:12]}/{ENCODED}/getThing")
        def get_thing(): return {{}}
        sharpit.install(app)
        class Error{SHORT}(TypeError): pass
        def swallow_{SHORT}():
            try: raise Error{SHORT}("swallowed")
            except Exception: pass
        def log(text):
            try: raise ValueError("message-mark " + text)
            except ValueError: logging.getLogger("app").exception("failed")
        def query():
            db = sqlite3.connect(":memory:")
            db.execute("create table sql_mark_{SHORT} (a)")
            for _ in range(6): db.execute("select a from sql_mark_{SHORT}").fetchall()
        """
    tests = f"""
        import pytest, {app} as app
        @pytest.fixture
        def fixture_mark_{SHORT}():
            def swallow():
                try: raise TypeError
                except Exception: pass
            return swallow
        @pytest.mark.parametrize("text", {[VALUE, VALUE[:8], VALUE[:12], ENCODED, EVERY_BYTE]!r})
        def test_id_mark(text, fixture_mark_{SHORT}):
            fixture_mark_{SHORT}()
            app.log(text)
            app.query()
            print(text)
        @pytest.mark.sharpit(allow_swallowed=True, reason="reason-mark {VALUE[:12]}")
        def test_accepted(): app.swallow_{SHORT}()
        def test_swallowed(): app.swallow_{SHORT}()
        """
    pytester.makepyfile(**{app: module, f"test_file_mark_{SHORT}": tests})
    status = f"--sharpit-expected-status=GET /route-mark/{VALUE}=200"
    unknown = (f"--sharpit-baseline=warning-mark-{SHORT}.json", "--sharpit-http-security", status)
    extra = ("--sharpit-write-baseline=base.json",) if known else unknown
    result = pytester.runpytest_subprocess(*RUN, "--sharpit-max-queries=2", *extra, *workers)
    found = _outputs(pytester, result)
    marks = ("title", "route", "message", "sql", "id", "file", "fixture", "reason")
    joined = "\n".join(found.values()).replace("\\", "")
    assert [m for m in (*marks, *(() if known else ("warning",))) if not re.search(rf"{m}[-_ ]mark", joined)] == []
    assert ("base.json" in found) is known
    assert ("sent-gw0.json" in found) is bool(workers)
    assert {name: _windows(text) for name, text in found.items() if _windows(text)} == {}


PASSING = "def test_a(): pass"
UNREADABLE = f"--sharpit-baseline={SHORT} --sharpit-write-baseline=b.json"
ERRORS = {  # what the message says -> the test module, the options
    "requires a reason for accepted findings": (
        f"@pytest.mark.parametrize('a', [{VALUE[:12]!r}])\n@pytest.mark.sharpit(allow_swallowed=True)\n"
        "def test_a(a): pass",
        "--sharpit-require-reason",
    ),
    "sharpit marker: unknown argument": (f"@pytest.mark.sharpit({SHORT}=1)\n{PASSING}", ""),
    "expected METHOD": (PASSING, f"--sharpit-http-security --sharpit-expected-status={VALUE[:14]}"),
    "could not convert": (PASSING, f"-o sharpit_max_unattributed={VALUE[:12]}"),
    "refusing to write baseline: unknown": (PASSING, UNREADABLE),
    "refusing to write baseline: partial": (f"import missing_{SHORT}", UNREADABLE),
}


@pytest.mark.parametrize("workers", ["", "-n1"], ids=["serial", "xdist"])
@pytest.mark.parametrize("says", ERRORS)
def test_no_error_message_holds_a_declared_value(pytester: pytest.Pytester, workers: str, says: str) -> None:
    body, options = ERRORS[says]
    pytester.makeini(INI)
    pytester.makepyfile(test_app=f"import pytest\n{body}\n")
    result = pytester.runpytest_subprocess(*f"--sharpit --sharpit-no-advisors -q {options} {workers}".split())
    lines = [line for line in (*result.outlines, *result.errlines) if says in line]
    assert result.ret != 0
    assert lines
    assert [_windows(line) for line in lines] == [[]] * len(lines)


@pytest.mark.parametrize("workers", [(), ("-n", "1")], ids=["serial", "xdist"])
def test_two_tests_whose_ids_mask_alike_stay_two_tests(pytester: pytest.Pytester, workers: tuple[str, ...]) -> None:
    pytester.makeini(INI)
    source = f"""
        import pytest
        @pytest.mark.parametrize("text", {[VALUE[:12], VALUE[4:16]]!r})
        def test_a(text):
            if not (FIXED and text.startswith("zq")):
                try: raise TypeError
                except Exception: pass
        """
    pytester.makepyfile(source.replace("FIXED", "False"))
    run = (*RUN, "--sharpit-no-advisors", "--sharpit-allow-unknown", "--sharpit-report-only", "-p", "no:cacheprovider")
    first = pytester.runpytest_subprocess(*run, "--sharpit-write-baseline=base.json", *workers)
    report = json.loads((pytester.path / "report.json").read_text(encoding="utf-8"))
    assert len({test["nodeId"] for test in report["tests"]}) == 1, "the two ids must mask alike"
    assert report["totals"]["tests"] == 2
    assert first.stdout.lines.count("swallowed exceptions: 1 clause, 2 tests") == 1
    assert [line for line in first.stdout.lines if "tests would fail" in line][0].startswith("sharpit report-only: 2 ")
    rows = json.loads((pytester.path / "base.json").read_text(encoding="utf-8"))["findings"]
    assert len({row["owner"] for row in rows}) == 2
    # the other kind of run reads the same baseline: the same tests, then one of them fixed
    other = () if workers else ("-n", "1")
    pytester.runpytest_subprocess(*run, "--sharpit-baseline=base.json", *other)
    same = json.loads((pytester.path / "report.json").read_text(encoding="utf-8"))["baseline"]
    assert [same[key] for key in ("existing", "new", "fixed", "inconclusive")] == [2, 0, 0, 0]
    pytester.makepyfile(source.replace("FIXED", "True "))
    pytester.runpytest_subprocess(*run, "--sharpit-baseline=base.json", *workers)
    then = json.loads((pytester.path / "report.json").read_text(encoding="utf-8"))["baseline"]
    assert [then[key] for key in ("existing", "new", "fixed", "inconclusive")] == [1, 0, 1, 0]


@pytest.mark.parametrize("workers", [(), ("-n", "1")], ids=["serial", "xdist"])
def test_routes_that_mask_alike_are_still_judged_apart(pytester: pytest.Pytester, workers: tuple[str, ...]) -> None:
    pytester.makeini(INI)
    good, bad = f"/{VALUE[:12]}", f"/{VALUE[4:13]}"
    pytester.makepyfile(
        f"""
        from fastapi import FastAPI
        from fastapi.testclient import TestClient
        app = FastAPI()
        app.get({good!r})(lambda: 1)
        app.get({bad!r}, status_code=202)(lambda: 1)
        def test_a(sharpit_http_observed):
            client = TestClient(sharpit_http_observed(app))
            assert [client.get({good!r}).status_code, client.get({bad!r}).status_code] == [200, 202]
        """
    )
    expected = [f"--sharpit-expected-status=GET {route}=200" for route in (good, bad)]
    pytester.runpytest_subprocess(*RUN, "--sharpit-http-security", *expected, *workers)
    report = json.loads((pytester.path / "report.json").read_text(encoding="utf-8"))
    advisor = next(a for a in report["advisors"] if a["advisor"] == "http-security")
    assert [finding["ruleId"] for finding in advisor["findings"]] == ["HTTP-SEC-002"]
    assert not [reason for reason in report["unknownReasons"] if "http-security" in reason]


LABELS = ("made-up-token", "exceptions", "sharpit.secret-output")
OWN_WORDS = {label: f"x-{label}-test-runtime-swallowed-declared-secret-y" for label in LABELS}


def test_a_value_of_sharpit_words_keeps_its_label_and_its_baseline_entry(pytester: pytest.Pytester) -> None:
    declared = "".join(f"    {label}={value}\n" for label, value in OWN_WORDS.items())
    pytester.makeini(f"[pytest]\nsharpit_canaries =\n{declared}")
    pytester.makepyfile(test_a=f"def test_a(): print({list(OWN_WORDS.values())!r})\n")
    run = (*RUN, "--sharpit-no-advisors", "--sharpit-allow-unknown", "--sharpit-report-only")
    pytester.runpytest_subprocess(*run, "--sharpit-write-baseline=base.json", "-n", "1")
    messages = [f["message"] for f in json.loads((pytester.path / "report.json").read_text("utf-8"))["findings"]]
    assert [label for label in LABELS if not any(f"'{label}'" in message for message in messages)] == []
    pytester.makepyfile(test_a="def test_a(): print('***')\n")
    pytester.runpytest_subprocess(*run, "--sharpit-baseline=base.json", "-n", "1")
    assert json.loads((pytester.path / "report.json").read_text("utf-8"))["baseline"]["fixed"] == len(LABELS)


def test_no_declared_value_can_mask_a_key_that_is_read_back() -> None:
    """Every key of the report and of a full worker payload, each one put into a declared value."""
    phase = facts.PhaseFacts(secret_outputs=[("a", "log")], swallowed=[facts.SwallowedFact("a", "b", True)])
    phase.unbounded_reads.append(facts.UnboundedReadFact("a", "b", "c", 1, 1, True, None))
    key, budget = facts.TestKey("a", "b", 1), Budget(1, True, 1)
    test = facts.TestFacts(key, {"call": phase}, budget=budget, owner="0", unrelaxed=[])
    gold = json.loads((ROOT / "tests/fixtures/pytest_undeclared_run.json").read_text(encoding="utf-8"))
    text = json.dumps(facts.SessionFacts("gw0", [test]).to_json()) + gold["report.json"] + gold["xdist sent-gw0.json"]
    keys = set(re.findall(r'"([A-Za-z_]{8,})": ', text))
    assert len(keys) > 50
    assert [key for key in keys if secret_output.redactor((("a", f"x{key}x"),))(key) != key] == []


def test_an_undeclared_run_writes_the_same_bytes(pytester: pytest.Pytester, monkeypatch: pytest.MonkeyPatch) -> None:
    """The golden file was written by the plugin as it was before the gate; the time and the version are cut."""
    monkeypatch.setenv("SHARPIT_IDENTITY_KEY", "0123456789abcdef" * 4)
    monkeypatch.setenv("COLUMNS", "80")
    pytester.makeini("[pytest]\n")
    pytester.makeconftest(DUMP)
    pytester.makepyfile(
        test_app="""
        import logging, sqlite3, pytest
        @pytest.fixture
        def broken(): raise OSError("setup")
        def test_pass(): print("token=made-up-token-0123456789")
        def test_skip(): pytest.skip("no database")
        def test_error(broken): pass
        def test_log():
            try: raise ValueError("header made-up-token-0123456789")
            except ValueError: logging.getLogger("app").exception("failed")
        @pytest.mark.parametrize("text", ["password=hunter2secret"])
        def test_queries(text):
            db = sqlite3.connect(":memory:")
            for _ in range(3): db.execute("select 1").fetchall()
        """
    )
    base = (*RUN, "--sharpit-no-advisors", "--sharpit-max-queries=2", "-p", "no:randomly")
    result = pytester.runpytest_subprocess(*base, "--sharpit-write-baseline=base.json")
    found = _outputs(pytester, result)
    result = pytester.runpytest_subprocess(*base, "--sharpit-baseline=base.json", "-n", "1")
    found |= {f"xdist {name}": text for name, text in _outputs(pytester, result).items() if name != "base.json"}
    volatile = r'(?<="generatedAt": )\d+|(?<="version": ")[^"]+|(?<=sharpit )\d+\.\d+\.\d+\w*'
    golden = json.loads((ROOT / "tests/fixtures/pytest_undeclared_run.json").read_text(encoding="utf-8"))
    assert found.keys() == golden.keys()
    for name, text in golden.items():
        assert re.sub(volatile, "0", found[name]) == text, name


def test_an_undeclared_run_searches_nothing(pytester: pytest.Pytester, monkeypatch: pytest.MonkeyPatch) -> None:
    called: list[str] = []
    monkeypatch.setattr(secret_output, "leaks", lambda *_: called.append("leaks") or [])
    monkeypatch.setattr(secret_output, "Redactor", lambda *_: called.append("Redactor") or (lambda x: x), raising=False)
    pytester.makepyfile("def test_a(): print('x')\ndef test_b(missing): pass\n")
    pytester.runpytest_inprocess("--sharpit", "--sharpit-no-advisors", "--sharpit-allow-unknown")
    assert called == []


# calls and assignments that put text outside the process, or into what pytest prints or sends
_CALLS = {
    *("open", "write", "writelines", "write_text", "write_bytes", "replace_text", "write_json", "write_junit"),
    *("write_sarif", "write_line", "write_sep", "write_raw", "section", "line", "print", "warn", "UsageError"),
    *("exit", "fail", "skip", "xfail"),
}
_TARGETS = {"workeroutput", "longrepr", "sections", "user_properties"}
# each takes what it writes through ``shown``, ``usage_error`` or its ``redact`` argument
BOUNDARY = {
    *("report_io.write_report", "report_io.write_report_files", "report_io._write_sarif", "report_io._write_baseline"),
    *("baseline.write", "session._finish_worker", "session.pytest_runtest_makereport", "secret_output.usage_error"),
    *("terminal.write_line", "terminal.write_sep"),
}
# each is given text that went through the boundary, or raises an error that its caller puts through ``usage_error``
BEHIND = {
    *("files.write_text", "files.replace_text", "report.write_json", "report.write_junit", "sarif.write_sarif"),
    *("terminal.pytest_terminal_summary", "terminal._write_summary", "terminal._write_swallowed"),
    *("terminal._write_coverage", "marker._marker_settings", "marker.budget_for", "session.pytest_sessionfinish"),
}


def _name(node: ast.AST) -> str:
    return node.attr if isinstance(node, ast.Attribute) else node.id if isinstance(node, ast.Name) else ""


def _writers(source: str, module: str) -> dict[str, set[str]]:
    """Each function that writes, with the names it calls."""
    found: dict[str, set[str]] = {}
    for function in ast.walk(ast.parse(source)):
        if not isinstance(function, ast.FunctionDef | ast.AsyncFunctionDef):
            continue
        nodes = list(ast.walk(function))
        calls = [node.func for node in nodes if isinstance(node, ast.Call)]
        stored = [part for node in nodes if isinstance(node, ast.Assign) for t in node.targets for part in ast.walk(t)]
        stored += [f.value for f in calls if isinstance(f, ast.Attribute) and f.attr in {"update", "append", "extend"}]
        called = {_name(call) for call in calls}
        if called & _CALLS or {_name(target) for target in stored} & _TARGETS:
            found[f"{module}.{function.name}"] = called
    return found


def test_each_writer_of_the_plugin_is_named_and_uses_the_boundary() -> None:
    """A new function that writes a file, a terminal line, an error or worker output fails here until it is named."""
    found: dict[str, set[str]] = {}
    for folder in ("pytest_plugin", "engine/testsession"):
        for path in sorted((ROOT / "src/sharpit" / folder).glob("*.py")):
            found |= _writers(path.read_text(encoding="utf-8"), path.stem)
    reads = {"baseline._read_bytes", "swallowed._file_sites"}
    assert found.keys() - reads == BOUNDARY | BEHIND
    assert {name for name in BOUNDARY if not found[name] & {"shown", "usage_error", "redact", "redactor"}} == set()


def test_the_writer_check_sees_a_planted_writer() -> None:
    planted = "def f(s): s.log.open('x')\ndef g(n, x): n.workeroutput['a'] = x\ndef h(x): return x\n"
    assert _writers(planted, "new").keys() == {"new.f", "new.g"}
