"""Tests for append-only ``.gitignore`` rule management."""

from __future__ import annotations

from pathlib import Path

from sharpit.engine.ignore_rules import ensure_ignored


def test_ensure_ignored_separates_rules_from_a_file_without_trailing_newline(tmp_path: Path) -> None:
    ignore = tmp_path / ".gitignore"
    ignore.write_bytes(b"local-rule")

    ensure_ignored(tmp_path, ["/overrides.env"])

    assert ignore.read_bytes() == b"local-rule\n/overrides.env\n"


def test_ensure_ignored_treats_crlf_lines_as_matches(tmp_path: Path) -> None:
    ignore = tmp_path / ".gitignore"
    ignore.write_bytes(b"/overrides.env\r\n")

    ensure_ignored(tmp_path, ["/overrides.env"])

    assert ignore.read_bytes() == b"/overrides.env\r\n"


def test_ensure_ignored_appends_a_pattern_after_a_later_negation(tmp_path: Path) -> None:
    ignore = tmp_path / ".gitignore"
    ignore.write_text("/overrides.env\n!/overrides.env\n", encoding="utf-8")

    ensure_ignored(tmp_path, ["/overrides.env"])

    assert ignore.read_text(encoding="utf-8") == "/overrides.env\n!/overrides.env\n/overrides.env\n"


def test_ensure_ignored_does_not_append_a_rule_twice(tmp_path: Path) -> None:
    ensure_ignored(tmp_path, ["/overrides.env"])

    ensure_ignored(tmp_path, ["/overrides.env"])

    assert (tmp_path / ".gitignore").read_bytes() == b"/overrides.env\n"
