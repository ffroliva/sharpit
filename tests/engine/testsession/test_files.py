"""The writer shared by the SARIF log and the baseline: whole or not at all, and never through something planted."""

from __future__ import annotations

import os
import sys
from pathlib import Path

import pytest

from sharpit.engine.testsession import files


def _refusal(path: Path) -> str:
    """Why the write was refused; empty when the file was written."""
    try:
        files.write_text(path, "new")
    except OSError as exc:
        return str(exc) or type(exc).__name__
    return ""


def test_a_file_planted_at_the_temporary_name_is_not_written_through(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    victim = tmp_path / "victim.txt"
    victim.write_text("kept", encoding="utf-8")
    monkeypatch.setattr("secrets.token_hex", lambda _size: "guessed")
    os.link(victim, tmp_path / ".out.json.guessed.tmp")  # a second name of the victim: truncating one empties both

    refusal = _refusal(tmp_path / "out.json")

    assert victim.read_text(encoding="utf-8") == "kept"
    assert "guessed" in refusal


@pytest.mark.skipif(sys.platform != "win32", reason="junctions exist on Windows only")
def test_a_junction_as_output_directory_is_refused(tmp_path: Path) -> None:
    import _winapi

    outside = tmp_path / "outside"
    outside.mkdir()
    _winapi.CreateJunction(str(outside), str(tmp_path / "out"))

    refusal = _refusal(tmp_path / "out" / "out.json")

    assert list(outside.iterdir()) == []
    assert "link" in refusal


def test_an_ordinary_or_missing_output_directory_is_written_to(tmp_path: Path) -> None:
    assert _refusal(tmp_path / "out.json") == ""
    assert _refusal(tmp_path / "missing" / "out.json") == ""
    assert (tmp_path / "missing" / "out.json").read_text(encoding="utf-8") == "new"
