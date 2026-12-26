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

    Its bytecode goes before the run and after it, so neither the pristine nor the planted one is ever read instead.
    """
    pristine = target.read_bytes()
    _forget_bytecode(target)
    try:
        yield
    finally:
        target.write_bytes(pristine)
        _forget_bytecode(target)


def _forget_bytecode(target: Path) -> None:
    for cached in (target.parent / "__pycache__").glob(f"{target.stem}.*.pyc"):
        cached.unlink()
