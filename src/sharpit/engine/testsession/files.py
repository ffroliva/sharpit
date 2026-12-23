"""Writing one output file of a test session: never through a symbolic link, and whole or not at all."""

from __future__ import annotations

import os
import secrets
from pathlib import Path


def write_text(path: Path, text: str) -> None:
    """UTF-8 with LF, written to a new file beside ``path`` and renamed over it (BootUI ``CiSarif.write``).

    The temporary name is random and opened exclusively, so nothing planted beside the output is written through.
    """
    if path.is_symlink():
        raise OSError(f"refusing to write through a symbolic link: {path}")
    if path.parent.is_symlink():
        raise OSError(f"refusing to write into a directory that is a symbolic link: {path.parent}")
    path.parent.mkdir(parents=True, exist_ok=True)
    temporary = path.with_name(f".{path.name}.{secrets.token_hex(8)}.tmp")
    try:
        with temporary.open("x", encoding="utf-8", newline="\n") as out:
            out.write(text)
        os.replace(temporary, path)
    finally:
        temporary.unlink(missing_ok=True)
