"""SEC-SRC-002: a call of hashlib's MD5 or SHA-1 in the app source, resolved through Python's name scopes."""

from __future__ import annotations

import ast
import time
from collections.abc import Callable
from pathlib import Path
from textwrap import dedent

import pytest

from fastapi import FastAPI
from sharpit.engine.collectors.security import weak_digest
from sharpit.engine.collectors.security.report import RULES

RULE = "SEC-SRC-002"
RuleRun = Callable[..., list[tuple[str, str]]]
WITHOUT = "without usedforsecurity=False."


@pytest.fixture
def found(run_rule: RuleRun, tmp_path: Path) -> Callable[..., list[tuple[str, str]]]:
    """``found(source, **files)``: the rule's (target, message) pairs for a package ``shop`` holding ``mod.py``."""

    def run(source: str, files: dict[str, str] | None = None) -> list[tuple[str, str]]:
        return run_rule(RULE, FastAPI(), source=_package(tmp_path, source, files))

    return run


def _package(root: Path, source: str, files: dict[str, str] | None = None) -> Path:
    package = root / "shop"
    for name, text in {"__init__.py": "", "mod.py": source, **(files or {})}.items():
        path = package / name
        path.parent.mkdir(parents=True, exist_ok=True)
        path.write_text(dedent(text), encoding="utf-8")
    return package


def _lines(violations: list[tuple[str, str]]) -> list[int]:
    return [int(target.removeprefix("shop/mod.py:")) for target, _ in violations]


# ---- the call forms --------------------------------------------------------------------------------------------


@pytest.mark.parametrize(
    ("source", "message"),
    [
        pytest.param("import hashlib\nhashlib.md5(b'')\n", "hashlib.md5 is called", id="md5"),
        pytest.param("import hashlib\nhashlib.sha1()\n", "hashlib.sha1 is called", id="sha1"),
        pytest.param("import hashlib as h\nh.md5()\n", "hashlib.md5 is called", id="module-alias"),
        pytest.param("import os, hashlib\nhashlib.md5()\n", "hashlib.md5 is called", id="second-in-import"),
        pytest.param("from hashlib import md5\nmd5()\n", "hashlib.md5 is called", id="member"),
        pytest.param("from hashlib import sha1 as m\nm()\n", "hashlib.sha1 is called", id="member-alias"),
        pytest.param("from hashlib import *\nmd5()\n", "hashlib.md5 is called", id="star"),
        pytest.param("import hashlib\nhashlib.new('md5')\n", "hashlib.new is called for MD5", id="new"),
        pytest.param("import hashlib\nhashlib.new(name='sha1')\n", "hashlib.new is called for SHA-1", id="new-name"),
        pytest.param("from hashlib import new as n\nn('MD5', b'')\n", "hashlib.new is called for MD5", id="new-alias"),
    ],
)
def test_a_weak_digest_call_is_reported_through_every_import_form(found, source: str, message: str):
    assert found(source) == [("shop/mod.py:2", f"shop/mod.py line 2: {message} {WITHOUT}")]


@pytest.mark.parametrize(
    "name",
    ["MD5", "md5", "MD2", "SHA-1", "sha1", "SHA", "OID.1.3.14.3.2.26", "1.2.840.113549.2.5", "1.2.840.113549.2.2"],
)
def test_new_reads_bootui_weak_names(found, name: str):
    # ported: SecuritySinksTests.weakDigestsAreToldApartFromStrongOnesCaseInsensitively
    assert _lines(found(f"import hashlib\nhashlib.new({name!r})\n")) == [2]


@pytest.mark.parametrize("name", ["SHA-256", "SHA-512", "SHA3-256", "SHA-224", "MD5x", "", "SHA-", "OID."])
def test_new_leaves_other_names_alone(found, name: str):
    # ported: SecuritySinksTests.weakDigestsAreToldApartFromStrongOnesCaseInsensitively
    assert found(f"import hashlib\nhashlib.new({name!r})\n") == []


def test_calls_in_sync_async_and_nested_code_are_reported(found):
    source = """\
        import hashlib

        async def endpoint():
            return hashlib.md5(b"").hexdigest()

        def endpoint2(tag=hashlib.sha1(b"")):
            return f"{hashlib.md5(b'')}", lambda: hashlib.sha1(b"")

        class Token:
            seed = hashlib.md5(b"")

            def value(self):
                return [hashlib.sha1(b) for b in hashlib.md5(b"").digest()]
        """
    assert _lines(found(source)) == [4, 6, 7, 10, 13]


def test_two_calls_on_one_line_are_one_finding(found):
    assert _lines(found("import hashlib\nx = hashlib.md5(b''), hashlib.sha1(b'')\n")) == [2]


def test_findings_follow_the_source_order(found):
    source = "import hashlib\nx = hashlib.md5\\\n(b'')\nhashlib.sha1(\n  hashlib.md5(b'').digest())\n"
    assert _lines(found(source)) == [2, 4, 5]


def test_a_decorator_comes_before_the_body_it_decorates(found):
    source = "import hashlib\n@tagged(hashlib.md5())\ndef a():\n    return hashlib.sha1()\n"
    assert _lines(found(source)) == [2, 4]


# ---- usedforsecurity -------------------------------------------------------------------------------------------


@pytest.mark.parametrize(
    "call",
    [
        "hashlib.md5(b'', usedforsecurity=False)",
        "hashlib.sha1(usedforsecurity=False)",
        "hashlib.new('md5', usedforsecurity=False)",
        "hashlib.md5(b'', usedforsecurity=False, **options)",
    ],
)
def test_a_call_marked_as_not_for_security_is_not_reported(found, call: str):
    assert found(f"import hashlib\n{call}\n") == []


@pytest.mark.parametrize("value", ["True", "0", "None"])
def test_only_the_literal_false_exempts_a_call(found, value: str):
    [(_, message)] = found(f"import hashlib\nhashlib.md5(b'', usedforsecurity={value})\n")
    assert message == f"shop/mod.py line 2: hashlib.md5 is called {WITHOUT}"


@pytest.mark.parametrize("value", ["flag", "not flag", "settings.FIPS"])
def test_a_flag_that_is_not_a_literal_is_reported_with_the_reason(found, value: str):
    [(_, message)] = found(f"import hashlib\nhashlib.md5(b'', usedforsecurity={value})\n")
    assert message == "shop/mod.py line 2: hashlib.md5 is called with a usedforsecurity value that is not a literal."


def test_unpacked_arguments_are_reported_with_the_reason(found):
    [(_, message)] = found("import hashlib\nhashlib.new('md5', **options)\n")
    assert message == (
        "shop/mod.py line 2: hashlib.new is called for MD5 with unpacked arguments that may hold usedforsecurity."
    )


# ---- what is no call of hashlib --------------------------------------------------------------------------------


@pytest.mark.parametrize(
    "source",
    [
        pytest.param("def md5(x): return x\nmd5(b'')\n", id="local-function"),
        pytest.param("import hashlib\nx = 'hashlib.md5()'  # hashlib.md5()\n", id="string-and-comment"),
        pytest.param("import hashlib\nhashlib.sha256(b'')\n", id="strong"),
        pytest.param("import hashlib\nhashlib.md5\n", id="no-call"),
        pytest.param("import hashlib\nclient.md5()\nself.hashlib.md5()\n", id="other-object"),
        pytest.param("import hashlib\nimport passlib.hash as h\nh.md5()\n", id="other-module"),
        pytest.param("from .hashlib import md5\nimport hashlib\nmd5()\n", id="own-module-named-hashlib"),
        pytest.param("import hashlib\nfrom shop.fast import md5\nmd5()\n", id="other-md5"),
    ],
)
def test_other_names_are_not_reported(found, source: str):
    assert found(source) == []


def test_library_source_is_not_reported(found):
    weak = "import hashlib\nhashlib.md5()\n"
    files = {f"{folder}/lib/mod.py": weak for folder in ("site-packages", ".venv", "node_modules")}
    assert [target for target, _ in found(weak, files)] == ["shop/mod.py:2"]


# ---- shadowed names, and the genuine call beside each ----------------------------------------------------------


@pytest.mark.parametrize(
    ("source", "lines"),
    [
        pytest.param(
            """\
            from hashlib import md5
            def a(md5): return md5(b"")
            def b(): return md5(b"")
            """,
            [3],
            id="parameter",
        ),
        pytest.param(
            """\
            import hashlib
            def a(*, hashlib=None, **kw): return hashlib.md5()
            def b(*args): return hashlib.md5()
            """,
            [3],
            id="module-parameter",
        ),
        pytest.param(
            """\
            from hashlib import md5
            def a():
                def md5(x): return x
                return md5(b"")
            async def b(): return md5(b"")
            """,
            [5],
            id="nested-function",
        ),
        pytest.param(
            """\
            from hashlib import md5
            md5(b"")
            def md5(x): return x
            md5(b"")
            def a(): return md5(b"")
            """,
            [2],
            id="redefined",
        ),
        pytest.param(
            """\
            from hashlib import md5
            md5 = md5(b"").hexdigest()
            md5(b"")
            """,
            [2],
            id="assigned-from-its-own-call",
        ),
        pytest.param(
            """\
            def a():
                from hashlib import md5
                return md5(b"")
            def md5(x): return x
            def b(): return md5(b"")
            """,
            [3],
            id="import-in-one-function",
        ),
        pytest.param(
            """\
            from hashlib import md5
            a = [md5(b"") for md5 in codecs]
            b = {md5(k): md5(v) for md5 in codecs}
            c = [md5(x) for x in rows]
            """,
            [4],
            id="comprehension",
        ),
        pytest.param(
            """\
            from hashlib import md5
            class A:
                def md5(self): return md5(b"")
                def b(self): return self.md5()
            """,
            [3],
            id="method-of-that-name",
        ),
        pytest.param(
            """\
            from hashlib import md5
            for md5 in codecs:
                pass
            def a():
                for md5 in codecs: md5(b"")
            def b(): return lambda md5: md5(b"")
            def c(): return lambda x: md5(x)
            """,
            [7],
            id="loop-target-and-lambda",
        ),
        pytest.param(
            """\
            from hashlib import md5
            md5(b"")
            from fasthash import md5
            md5(b"")
            """,
            [2],
            id="imported-from-elsewhere",
        ),
        pytest.param(
            """\
            import hashlib
            def a(hashlib=hashlib.md5()):
                return hashlib.md5()
            def b(): return hashlib.md5()
            """,
            [2, 4],
            id="default-named-like-the-parameter",
        ),
    ],
)
def test_a_shadowed_name_is_not_reported_and_the_genuine_call_is(found, source: str, lines: list[int]):
    assert _lines(found(source)) == lines


@pytest.mark.parametrize(
    ("source", "lines"),
    [
        pytest.param(
            """\
            try:
                from hashlib import md5
            except ImportError:
                md5 = None
            md5(b"")
            """,
            [5],
            id="fallback-after-failed-import",
        ),
        pytest.param(
            """\
            try:
                from fasthash import md5
            except ImportError:
                from hashlib import md5
            def a(): return md5(b"")
            """,
            [5],
            id="hashlib-is-the-fallback",
        ),
        pytest.param(
            """\
            from hashlib import md5
            if FAST:
                from fasthash import md5
            def a(): return md5(b"")
            """,
            [4],
            id="conditional-replacement",
        ),
        pytest.param(
            """\
            hashlib = None
            def load():
                global hashlib
                import hashlib
            def a(): return hashlib.md5(b"")
            """,
            [5],
            id="lazy-global-import",
        ),
        pytest.param(
            """\
            import hashlib
            def fake():
                global hashlib
                hashlib = None
            def a(): return hashlib.md5(b"")
            """,
            [5],
            id="replaced-by-a-function",
        ),
        pytest.param(
            """\
            def a(): return md5(b"")
            from hashlib import md5
            """,
            [1],
            id="defined-above-the-import",
        ),
    ],
)
def test_a_name_that_may_still_be_hashlib_is_reported(found, source: str, lines: list[int]):
    assert _lines(found(source)) == lines


@pytest.mark.parametrize(
    "function",
    [
        pytest.param("def a(md5, /): return md5(b'')", id="positional-only"),
        pytest.param("def a(*md5): return md5(b'')", id="args"),
        pytest.param("def a(**md5): return md5(b'')", id="kwargs"),
        pytest.param("def a[md5](x): return md5(b'')", id="type-parameter"),
        pytest.param("def a():\n    class md5: pass\n    return md5(b'')", id="class"),
        pytest.param("def a():\n    try: b()\n    except E as md5: md5(b'')", id="except"),
        pytest.param("def a(x):\n    match x:\n        case md5: md5(b'')", id="match-name"),
        pytest.param("def a(x):\n    match x:\n        case [*md5]: md5(b'')", id="match-star"),
        pytest.param("def a(x):\n    match x:\n        case {**md5}: md5(b'')", id="match-rest"),
        pytest.param("a = {md5(b'') for md5 in codecs}", id="set"),
        pytest.param("a = list(md5(b'') for md5 in codecs)", id="generator"),
    ],
)
def test_each_way_to_bind_a_name_hides_hashlib_only_in_its_own_scope(found, function: str):
    last = function.count("\n") + 3
    assert _lines(found(f"from hashlib import md5\n{function}\nmd5(b'')\n")) == [last]


@pytest.mark.parametrize(
    "source",
    [
        pytest.param("a = [b for md5 in md5(b'').digest()]", id="comprehension-over-its-own-name"),
        pytest.param("class A:\n    md5: str\n    a = md5(b'')", id="annotation-in-a-class"),
        pytest.param("md5: Callable\na = md5(b'')", id="annotation-in-a-module"),
        pytest.param("a: md5(b'')", id="call-in-an-annotation"),
        pytest.param("a[md5(b'')]: int", id="call-in-an-annotated-target"),
        pytest.param("for md5 in codecs: pass\nmd5(b'')", id="after-a-loop-that-may-not-run"),
        pytest.param("with suppress(E), a() as md5: pass\nmd5(b'')", id="after-a-with-that-may-fail"),
    ],
)
def test_a_genuine_call_beside_a_name_like_it_is_reported(found, source: str):
    assert _lines(found(f"from hashlib import md5\n{source}\n")) == [source.count("\n") + 2]


def test_a_module_in_a_loop_over_another_name_is_reported(found):
    assert _lines(found("import hashlib\nfor h in x: hashlib.md5(h)\n")) == [2]


@pytest.mark.parametrize(("name", "lines"), [("f", 0), ("md5", 20_000)])
def test_a_name_bound_again_on_every_line_does_not_slow_the_scan(name: str, lines: int):
    tree = ast.parse("from hashlib import md5\nif a:\n" + f" {name} = {name}(b'')\n" * 20_000)
    start = time.process_time()  # the time of this process only: another one on the machine does not count
    found = [call for call in weak_digest._calls(tree) if weak_digest._function(*call)]
    assert time.process_time() - start < 10  # well under 1 s; a search through all bindings per call takes far longer
    assert len(found) == lines


@pytest.mark.parametrize("member", ["md5", "a{}"])
def test_repeated_imports_of_one_name_do_not_pile_up(member: str):
    imports = "".join(f" from hashlib import {member.format(i)} as md5\n" for i in range(50))
    [(_, scope, order)] = weak_digest._calls(ast.parse(f"from hashlib import md5\nif a:\n{imports}md5(b'')\n"))
    assert scope.held("md5", order) == ("md5",)


def test_a_module_that_does_not_import_hashlib_is_not_walked(found, monkeypatch: pytest.MonkeyPatch):
    walked: list[int] = []

    def calls(tree: ast.Module) -> list[object]:
        walked.append(len(tree.body))
        return []

    monkeypatch.setattr(weak_digest, "_calls", calls)
    found("import hashlib\nhashlib.md5()\n", {"other.py": "import os\nx = 1\ny = 2\n"})
    assert walked == [2]


def test_a_deeply_nested_expression_does_not_stop_the_rule(found):
    chain = " + ".join(["x"] * 2000)
    assert _lines(found(f"import hashlib\ny = {chain}\nhashlib.md5()\n")) == [3]


# ---- the algorithm the source does not settle ------------------------------------------------------------------


@pytest.mark.parametrize("arguments", ["algorithm", "name=algorithm", "*args", "**options", "f'md{n}'"])
def test_an_algorithm_that_is_not_a_literal_is_unknown(check_rule, tmp_path: Path, arguments: str):
    package = _package(tmp_path, f"import hashlib\nhashlib.new({arguments})\nhashlib.new(other)\n")
    outcome = check_rule(RULE, FastAPI(), source=package)
    assert outcome.targets == []
    assert outcome.reason == (
        "hashlib.new takes an algorithm that is not a literal (first at shop/mod.py line 2),"
        " so whether it is weak is unknown."
    )


def test_an_unknown_algorithm_keeps_the_proven_finding(check_rule, tmp_path: Path):
    package = _package(tmp_path, "import hashlib\nhashlib.new(algorithm)\nhashlib.md5()\n")
    outcome = check_rule(RULE, FastAPI(), source=package)
    assert outcome.targets == ["shop/mod.py:3"]
    assert outcome.evaluation.evidence["limitations"] == []
    assert (RULE, "*") not in outcome.evaluation.coverage.concluded


@pytest.mark.parametrize("name", [pytest.param(f"0x{'f' * 5000}", id="5000-digits"), "b'md5'"])
def test_a_literal_that_is_no_string_is_unknown_and_keeps_the_proven_finding(
    inputs_of, service_for, tmp_path: Path, name: str
):
    package = _package(tmp_path, f"import hashlib\nhashlib.new({name})\nhashlib.md5()\n")
    report = service_for(lambda: inputs_of(FastAPI(), source=package)).scan()
    samples = [row["sampleViolations"] for row in report["results"] if row["id"] == RULE]
    assert samples == [[f"shop/mod.py line 3: hashlib.md5 is called {WITHOUT}"]]


@pytest.mark.parametrize("name", ["b'md5'", "5"])
def test_a_literal_that_is_no_string_is_an_unknown_algorithm(check_rule, tmp_path: Path, name: str):
    package = _package(tmp_path, f"import hashlib\nhashlib.new({name})\n")
    assert not check_rule(RULE, FastAPI(), source=package).evaluated


def test_an_unknown_algorithm_marked_as_not_for_security_is_settled(check_rule, tmp_path: Path):
    package = _package(tmp_path, "import hashlib\nhashlib.new(algorithm, usedforsecurity=False)\n")
    outcome = check_rule(RULE, FastAPI(), source=package)
    assert outcome.targets == []
    assert outcome.evaluated


def test_an_unknown_algorithm_makes_the_scan_partial_without_showing_a_secret_in_the_path(
    inputs_of, service_for, tmp_path: Path
):
    package = _package(tmp_path, "", {"token=abc12345678/mod.py": "import hashlib\nhashlib.new(algorithm)\n"})
    report = service_for(lambda: inputs_of(FastAPI(), source=package)).scan()
    assert report["scan"]["status"] == "PARTIAL"
    assert "hashlib.new takes an algorithm that is not a literal" in repr(report)
    assert "abc12345678" not in repr(report)


# ---- the report ------------------------------------------------------------------------------------------------


def test_the_rule_is_low_and_needs_source():
    [entry] = [r for r in RULES if r.definition.id == RULE]
    assert entry.definition.severity == "LOW"
    assert entry.needs_source


@pytest.mark.parametrize("argument", ["", "usedforsecurity=token"])
def test_the_message_survives_masking(inputs_of, service_for, tmp_path: Path, argument: str):
    package = _package(tmp_path, "", {"token.py": f"import hashlib\nhashlib.md5({argument})\n"})
    results = service_for(lambda: inputs_of(FastAPI(), source=package)).scan()["results"]
    samples = [row["sampleViolations"] for row in results if row["id"] == RULE]
    tail = "with a usedforsecurity value that is not a literal." if argument else WITHOUT
    assert samples == [[f"shop/token.py line 2: hashlib.md5 is called {tail}"]]
