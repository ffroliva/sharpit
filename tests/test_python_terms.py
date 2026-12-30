"""Texts for users name what a Python application has: no term of Java persistence, transactions or packaging."""

from __future__ import annotations

import ast
import re
from pathlib import Path

import pytest

SRC = Path(__file__).resolve().parents[1] / "src" / "sharpit"
JAVA = re.compile(
    r"\b(?:JTA|XA|JDBC|JPA|JVM|JDK|CRaC|Hibernate|REQUIRES_NEW|shaded|DataSource|Spring Security|Spring stereotypes"
    r"|persistence contexts?|transaction[- ]managers?)\b"
)
# BootUI's value of the journal field ``propagation``, which the request timeline shows in words
CONTRACT_VALUES = {
    ("engine/capture/transaction_journal.py", "REQUIRES_NEW"),
    ("engine/capture/request_journal/timeline.py", "REQUIRES_NEW"),
}


def java_terms(source: str) -> list[str]:
    """Every string literal of ``source`` with a Java term, except the docstrings and other bare strings."""
    tree = ast.parse(source)
    bare = {id(node.value) for node in ast.walk(tree) if isinstance(node, ast.Expr)}
    literals = (n for n in ast.walk(tree) if isinstance(n, ast.Constant) and id(n) not in bare)
    return [n.value for n in literals if isinstance(n.value, str) and JAVA.search(n.value)]


def test_no_text_for_users_uses_a_java_term():
    found = [
        (path.relative_to(SRC).as_posix(), text)
        for path in sorted(SRC.rglob("*.py"))
        for text in java_terms(path.read_text(encoding="utf-8"))
    ]
    assert [item for item in found if item not in CONTRACT_VALUES] == []


@pytest.mark.parametrize("source", ['x = "a JDBC batch"', 'x = f"{n} Hibernate flushes"', 'f("a", ["JTA/XA work"])'])
def test_the_scan_finds_a_planted_term(source: str):
    assert len(java_terms(source)) == 1


def test_the_scan_skips_a_docstring():
    assert java_terms('"""BootUI reads the JDBC driver."""') == []
