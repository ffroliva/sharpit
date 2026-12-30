"""Writing one output file of a test session: whole or not at all, and never through a planted temporary file."""

from __future__ import annotations

import os
import secrets
from pathlib import Path


def write_text(path: Path, text: str) -> None:
    """UTF-8 with LF, never through a link as ``path`` or as its directory (BootUI ``CiSarif.write``)."""
    if path.is_symlink():
        raise OSError(f"refusing to write through a symbolic link: {path}")
    if path.parent.is_symlink() or os.path.isjunction(path.parent):
        raise OSError(f"refusing to write into a directory that is a symbolic link or a junction: {path.parent}")
    replace_text(path, text, newline="\n")


def replace_text(path: Path, text: str, *, newline: str | None = None) -> None:
    """UTF-8, written to a new file beside ``path`` and renamed over it.

    The temporary name is random and opened exclusively, so nothing planted beside the output is written through.
    """
    path.parent.mkdir(parents=True, exist_ok=True)
    temporary = path.with_name(f".{path.name}.{secrets.token_hex(8)}.tmp")
    try:
        with temporary.open("x", encoding="utf-8", newline=newline) as out:
            out.write(text)
        os.replace(temporary, path)
    finally:
        temporary.unlink(missing_ok=True)
