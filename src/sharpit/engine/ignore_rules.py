"""Append missing patterns to a directory's ``.gitignore`` without hiding later negations."""

from __future__ import annotations

import errno
from collections.abc import Sequence
from pathlib import Path

_REFUSING_A_SYMLINK = "refusing a symlink"


def missing_patterns(directory: Path, patterns: Sequence[str]) -> list[str]:
    """Return patterns not currently effective, treating CRLF as LF and later negations as overrides."""
    ignore = _ignore_file(directory)
    content = ignore.read_bytes() if ignore.exists() else b""
    return _missing_patterns(content, patterns)


def _missing_patterns(content: bytes, patterns: Sequence[str]) -> list[str]:
    lines = [line.removesuffix(b"\r") for line in content.split(b"\n")]
    return [
        pattern
        for pattern in patterns
        if not any(
            line == pattern.encode() and not any(later.startswith(b"!") for later in lines[index + 1 :])
            for index, line in enumerate(lines)
        )
    ]


def ensure_ignored(directory: Path, patterns: Sequence[str]) -> None:
    """Append missing ignore patterns, preserving existing lines and refusing a symlinked ignore file."""
    ignore = _ignore_file(directory)
    content = ignore.read_bytes() if ignore.exists() else b""
    missing = _missing_patterns(content, patterns)
    if missing:
        prefix = b"" if not content or content.endswith(b"\n") else b"\n"
        with ignore.open("ab") as stream:
            stream.write(prefix + b"".join(pattern.encode() + b"\n" for pattern in missing))


def _ignore_file(directory: Path) -> Path:
    ignore = directory / ".gitignore"
    if ignore.is_symlink():
        raise OSError(errno.ELOOP, _REFUSING_A_SYMLINK, str(ignore))
    return ignore
