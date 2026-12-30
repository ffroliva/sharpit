"""A declared made-up secret passes one function before the plugin writes or sends anything (issue 488)."""

from __future__ import annotations

import json
import re
from pathlib import Path
from typing import get_args
from urllib.parse import quote

import pytest
from tests.pytest_plugin.inprocess import without_driver_modules

from sharpit.engine.advisors.registry import ADVISORS
from sharpit.engine.testsession import baseline, facts, gate_apps, gates, outcome, redact, runtime_gate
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


@pytest.fixture(autouse=True)
def _isolated(monkeypatch: pytest.MonkeyPatch) -> None:
    """The nested runs share this process's modules. A run with ``-n`` has its controller here, and its workers are
    processes as ever: an interpreter for the controller alone costs more than most of these runs."""
    without_driver_modules(monkeypatch)


def _windows(text: str) -> list[str]:
    """Every eight characters of the value, or of its percent-encoded forms, that ``text`` holds."""
    forms = (VALUE, ENCODED, EVERY_BYTE)
    return [form[i : i + 8] for form in forms for i in range(len(form) - 7) if form[i : i + 8] in text]


_IGNORED_DIRS = frozenset({"__pycache__", ".pytest_cache"})
_CAPTURED_HEADER = re.compile(r"-+ Captured .+ -+")
_SECTION_HEADER = re.compile(r"[=_]+ .+ [=_]+")
_PLANTED_TITLE = re.compile(r"_+ test_id_mark\[.*\] _+")
_PLANTED_PROGRESS = re.compile(r"test_file_mark_\S+\.py\s+[.FEsex]+\s+\[\s*\d+%\]")


def _folder_files(root: Path) -> set[Path]:
    return {
        rel
        for path in root.rglob("*")
        if path.is_file() and not (_IGNORED_DIRS & set((rel := path.relative_to(root)).parts))
    }


def _non_planted_line(line: str) -> str | None:
    if _PLANTED_TITLE.fullmatch(line) or _PLANTED_PROGRESS.fullmatch(line):
        return None
    if line.startswith("FAILED test_file_mark_"):
        _, sep, tail = line.partition(" - ")
        return tail if sep else None
    return line


def _non_planted_stdout(lines: list[str]) -> str:
    """Every stdout line outside pytest's own echo of the test's planted filename, ids and captured output."""
    kept: list[str] = []
    in_captured = False
    for line in lines:
        if _CAPTURED_HEADER.fullmatch(line):
            in_captured = True
            continue
        if _SECTION_HEADER.fullmatch(line):
            in_captured = False
        if not in_captured and (shown := _non_planted_line(line)) is not None:
            kept.append(shown)
    return "\n".join(kept)


def _outputs(pytester: pytest.Pytester, result: pytest.RunResult, *, before: set[Path] | None = None) -> dict[str, str]:
    """Every file the run created and every stdout/stderr line where planted test output does not appear by design."""
    created = sorted(_folder_files(pytester.path) - (before or set()))
    found = {rel.as_posix(): (pytester.path / rel).read_text(encoding="utf-8", errors="replace") for rel in created}
    found["step summary"] = render_summary(json.loads(found["report.json"]))
    found["stdout"] = _non_planted_stdout(result.outlines)
    found["stderr"] = "\n".join(result.errlines)
    return found


def _golden_outputs(pytester: pytest.Pytester, result: pytest.RunResult, *, before: set[Path]) -> dict[str, str]:
    found = {k: v for k, v in _outputs(pytester, result, before=before).items() if k not in {"stdout", "stderr"}}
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
            (db := sqlite3.connect(":memory:")).execute("create table sql_mark_{SHORT} (a)")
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
    before = _folder_files(pytester.path)
    status = f"--sharpit-expected-status=GET /route-mark/{VALUE}=200"
    unknown = (f"--sharpit-baseline=warning-mark-{SHORT}.json", "--sharpit-http-security", status)
    extra = ("--sharpit-write-baseline=base.json",) if known else unknown
    result = pytester.runpytest_inprocess(*RUN, "--sharpit-max-queries=2", *extra, *workers)
    found = _outputs(pytester, result, before=before)
    marks = ("title", "route", "message", "sql", "id", "file", "fixture", "reason")
    joined = "\n".join(found.values()).replace("\\", "")
    assert [m for m in (*marks, *(() if known else ("warning",))) if not re.search(rf"{m}[-_ ]mark", joined)] == []
    assert ("base.json" in found) is known
    assert ("sent-gw0.json" in found) is bool(workers)
    assert {name: _windows(text) for name, text in found.items() if _windows(text)} == {}


REQUIRE = "--sharpit-require-reason"
PASSING = "def test_a(): pass"
UNREADABLE = f"--sharpit-baseline={SHORT} --sharpit-write-baseline=b.json"
ERRORS = {  # what the message says -> the test module, the options
    "requires a reason": (f"@pytest.mark.sharpit(allow_swallowed=True)\ndef test_{SHORT}(): pass", REQUIRE),
    "sharpit marker: unknown argument": (f"@pytest.mark.sharpit({SHORT}=1)\n{PASSING}", ""),
    "expected METHOD": (PASSING, f"--sharpit-http-security --sharpit-expected-status={VALUE[:14]}"),
    "could not convert": (PASSING, f"-o sharpit_max_unattributed={VALUE[:12]}"),
    "refusing to write baseline: unknown": (PASSING, UNREADABLE),
    "ERROR: sharpit: refusing": ("def test_a(): assert 0", UNREADABLE),  # said on stderr, the exit status is kept
}


@pytest.mark.parametrize("workers", ["", "-n1"], ids=["serial", "xdist"])
@pytest.mark.parametrize("says", ERRORS)
def test_no_error_message_holds_a_declared_value(pytester: pytest.Pytester, workers: str, says: str) -> None:
    body, options = ERRORS[says]
    pytester.makeini(INI)
    pytester.makepyfile(test_app=f"import pytest\n{body}\n")
    result = pytester.runpytest_inprocess(*f"--sharpit --sharpit-no-advisors -q {options} {workers}".split())
    lines = [line for line in (*result.outlines, *result.errlines) if says in line]
    assert result.ret != 0
    assert {tuple(_windows(line)) for line in lines} == {()}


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
    first = pytester.runpytest_inprocess(*run, "--sharpit-write-baseline=base.json", *workers)
    report = json.loads((pytester.path / "report.json").read_text(encoding="utf-8"))
    assert len({test["nodeId"] for test in report["tests"]}) == 1, "the two ids must mask alike"
    assert report["totals"]["tests"] == 2
    assert first.stdout.lines.count("swallowed exceptions: 1 clause, 2 tests") == 1
    assert [line for line in first.stdout.lines if "tests would fail" in line][0].startswith("sharpit report-only: 2 ")
    rows = json.loads((pytester.path / "base.json").read_text(encoding="utf-8"))["findings"]
    assert len({row["owner"] for row in rows}) == 2
    # the other kind of run reads the same baseline: the same tests, then one of them fixed
    other = () if workers else ("-n", "1")
    pytester.runpytest_inprocess(*run, "--sharpit-baseline=base.json", *other)
    same = json.loads((pytester.path / "report.json").read_text(encoding="utf-8"))["baseline"]
    assert [same[key] for key in ("existing", "new", "fixed", "inconclusive")] == [2, 0, 0, 0]
    pytester.makepyfile(source.replace("FIXED", "True"))
    pytester.runpytest_inprocess(*run, "--sharpit-baseline=base.json", *workers)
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
    pytester.runpytest_inprocess(*RUN, "--sharpit-http-security", *expected, *workers)
    report = json.loads((pytester.path / "report.json").read_text(encoding="utf-8"))
    advisor = next(a for a in report["advisors"] if a["advisor"] == "http-security")
    assert [finding["ruleId"] for finding in advisor["findings"]] == ["HTTP-SEC-002"]
    assert not [reason for reason in report["unknownReasons"] if "http-security" in reason]


LABELS = ("one", "two", "three")
WORDS = ("in its teardown", "exceptions", "sharpit.secret-output")
OWN_WORDS = [f"x-{word}-test-runtime-swallowed-declared-secret-y" for word in WORDS]


def test_a_value_of_sharpit_words_keeps_its_label_and_its_baseline_entry(pytester: pytest.Pytester) -> None:
    declared = "".join(f"    {label}={value}\n" for label, value in zip(LABELS, OWN_WORDS, strict=True))
    pytester.makeini(f"[pytest]\nsharpit_canaries =\n{declared}")
    pytester.makepyfile(test_a=f"def test_a(): print({OWN_WORDS!r})\n")
    run = (*RUN, "--sharpit-no-advisors", "--sharpit-allow-unknown", "--sharpit-report-only")
    pytester.runpytest_inprocess(*run, "--sharpit-write-baseline=base.json", "-n", "1")
    messages = [f["message"] for f in json.loads((pytester.path / "report.json").read_text("utf-8"))["findings"]]
    assert [label for label in LABELS if not any(f"'{label}'" in message for message in messages)] == []
    pytester.makepyfile(test_a="def test_a(): print('***')\n")
    pytester.runpytest_inprocess(*run, "--sharpit-baseline=base.json", "-n", "1")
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


def test_fixed_baseline_words_survive_an_overlapping_secret_while_the_secret_stays_masked() -> None:
    """Every fixed word a baseline needs to be read and compared again survives a secret that overlaps it; a secret
    equal to such a word is still masked so it never reaches the file."""
    fixed = (
        baseline.SCHEMA,
        "findings",
        "fingerprint",
        "observed",
        baseline.TEST_RUNTIME_PREFIX,
        gates.DECLARED_PREFIX,
        *(f"{gates.ADVISOR}:{gate}:" for gate in gates.GATE_IDS),
        *(f"{spec.id}:" for spec in ADVISORS),
    )
    masked: list[str] = []
    for word in fixed:
        secret = f"{word}-x12345" if len(word) < 12 else f"{word}-x1"
        redactor = secret_output.redactor((("db", secret),))
        assert redactor is not None
        if redactor(word) != word:
            masked.append(word)
        assert secret not in redactor(secret)
    assert masked == []
    equal = secret_output.redactor((("db", baseline.SCHEMA),))
    assert equal is not None
    assert baseline.SCHEMA not in equal(baseline.SCHEMA)


def test_a_secret_overlapping_the_baseline_schema_writes_a_readable_baseline(pytester: pytest.Pytester) -> None:
    secret = "sharpit-baseline-x1"
    pytester.makeini(f"[pytest]\nsharpit_canaries =\n    db={secret}\n")
    pytester.makepyfile(test_a=f"def test_a(): print({secret!r})\n")
    run = (*RUN, "--sharpit-no-advisors", "--sharpit-allow-unknown", "--sharpit-report-only")
    pytester.runpytest_inprocess(*run, "--sharpit-write-baseline=base.json")
    raw = (pytester.path / "base.json").read_text(encoding="utf-8")
    assert secret not in raw
    assert json.loads(raw)["schema"] == baseline.SCHEMA
    pytester.runpytest_inprocess(*run, "--sharpit-baseline=base.json")
    report = json.loads((pytester.path / "report.json").read_text(encoding="utf-8"))
    assert report["baseline"]["existing"] == 1
    assert not [reason for reason in report["unknownReasons"] if "baseline" in reason]


def test_of_the_runtime_gate_only_the_keys_of_its_section_are_exempt_from_masking() -> None:
    """A declared value stays masked in every other text of the gate: none of them is read back from a masked copy."""
    schema = json.loads(Path(facts.__file__).with_name("report.schema.json").read_text(encoding="utf-8"))
    section = schema["properties"]["runtimeGate"]
    keys = section["items"]["required"]
    lists = (runtime_gate.COUNTS, get_args(runtime_gate.Reason.__value__), get_args(runtime_gate.Status.__value__))
    texts = {runtime_gate.SINK_KIND, *gate_apps.NOTES, *gate_apps.NOTES.values(), section["description"]}
    texts |= {field["description"] for field in section["items"]["properties"].values() if "description" in field}
    words = {"runtimeGate", *keys, *texts, *(name for names in lists for name in names)}
    shown = {word for word in words if secret_output.redactor((("a", f"x{word}x"),))(word) == word}
    elsewhere = {"overflow", "interrupted", *outcome.DRIVER_DIALECTS}  # words of the payload and of its driver reasons
    long = {word for word in shown if len(word) >= redact.WINDOW}
    assert long - elsewhere == {"runtimeGate", "callSites", "affected"}


def test_an_undeclared_run_matches_the_golden_file(pytester: pytest.Pytester, monkeypatch: pytest.MonkeyPatch) -> None:
    """The golden file holds what a run writes that declares no value; the time and the version are cut.

    Each run has a process of its own: the report also tells which libraries its process has loaded.
    """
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
    before = _folder_files(pytester.path)
    result = pytester.runpytest_subprocess(*base, "--sharpit-write-baseline=base.json")
    found = _golden_outputs(pytester, result, before=before)
    result = pytester.runpytest_subprocess(*base, "--sharpit-baseline=base.json", "-n", "1")
    found |= {
        f"xdist {name}": text
        for name, text in _golden_outputs(pytester, result, before=before).items()
        if name != "base.json"
    }
    volatile = r'(?<="generatedAt": )\d+|(?<="version": ")[^"]+|(?<=sharpit )\d+\.\d+\.\d+\w*|(?<=(?:fail|pass) )=+'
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
