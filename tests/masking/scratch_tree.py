"""One compiled copy of the package that planted builds take turns on: a copy per build cost more than its run."""

from __future__ import annotations

import compileall
from collections.abc import Iterator
from contextlib import contextmanager
from pathlib import Path


def compiled(copy: Path) -> Path:
    """``copy`` with its bytecode written, so that a run on it compiles only the module it plants."""
    compileall.compile_dir(copy, quiet=2)
    return copy


@contextmanager
def restored(target: Path) -> Iterator[None]:
    """The module ``target`` is read from its source for one run, then gets its own bytes back.

    A run on the tree sets ``PYTHONDONTWRITEBYTECODE``: bytecode of a planted module must not outlive the plant.
    """
    pristine = target.read_bytes()
    for cached in (target.parent / "__pycache__").glob(f"{target.stem}.*.pyc"):
        cached.unlink()
    try:
        yield
    finally:
        target.write_bytes(pristine)
