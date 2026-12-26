"""One compiled copy of the package that planted builds take turns on: a copy per build cost more than its run."""

from __future__ import annotations

import compileall
import shutil
from collections.abc import Iterator
from contextlib import contextmanager
from pathlib import Path


def compiled(copy: Path) -> Path:
    """``copy`` with its bytecode written, so that a run on it compiles only the module it plants."""
    compileall.compile_dir(copy, quiet=2)
    return copy


def sources(package: Path) -> dict[Path, bytes]:
    """Every file of ``package`` a copy holds: neither bytecode nor the built UI."""
    return {
        path.relative_to(package): path.read_bytes()
        for path in package.rglob("*")
        if path.is_file() and "__pycache__" not in path.parts and "static" not in path.parts
    }


@contextmanager
def shared_copy(package: Path, copy: Path) -> Iterator[Path]:
    """``copy``, made from ``package`` for several plants; the last one fails when any of them stayed in it."""
    shutil.copytree(package, copy, ignore=shutil.ignore_patterns("__pycache__", "static"))
    yield copy
    left, own = sources(copy), sources(package)
    changed = sorted(str(path) for path in left.keys() | own.keys() if left.get(path) != own.get(path))
    assert not changed, f"a planted build left its change in the shared copy: {changed}"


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
