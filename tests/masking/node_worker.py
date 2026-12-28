"""Runs test nodes one after another against the ``sharpit`` in the folder it is given, for ``scratch_tree.run_node``.

A process per planted build paid each time for the start of Python, pytest and every third-party package. This one stays
up. Before each node it forgets every module of the repository and of the copy, so a node reads them from their files:
the plant of this run, and nothing of the one before.

Input: one node id per line. Output: one JSON line for each, ``[exit code, pytest's output, the sharpit it ran]``.
"""

from __future__ import annotations

import gc
import importlib
import io
import json
import sys
from contextlib import redirect_stderr, redirect_stdout
from pathlib import Path
from types import ModuleType

import pytest

TESTS = Path(__file__).resolve().parents[1]
UNUSED = ("cov", "xdist", "rerunfailures", "timeout", "anyio", "hypothesispytest", "cacheprovider")


def held(module: ModuleType, folders: tuple[Path, ...]) -> bool:
    """A folder without ``__init__.py`` has only a ``__path__``, and hands out the modules it has loaded."""
    places = [getattr(module, "__file__", None), *getattr(module, "__path__", ())]
    return any(Path(place).is_relative_to(folder) for place in places if place for folder in folders)


def forget(folders: tuple[Path, ...]) -> None:
    """Drop every module that comes from ``folders``: the next import reads it again."""
    for name in [name for name, module in list(sys.modules.items()) if name != "__main__" and held(module, folders)]:
        del sys.modules[name]
    importlib.invalidate_caches()
    gc.collect()  # the dropped modules are cycles: they go now, not inside the next run


def run(node: str) -> list[object]:
    shown = io.StringIO()
    with redirect_stdout(shown), redirect_stderr(shown):
        options = [part for name in UNUSED for part in ("-p", f"no:{name}")]
        code = int(pytest.main(["-q", "--noconftest", *options, node]))
    return [code, shown.getvalue(), getattr(sys.modules.get("sharpit"), "__file__", None)]


def main(copy: Path) -> None:
    replies = sys.stdout
    for line in sys.stdin:
        forget((copy, TESTS))
        print(json.dumps(run(line.strip())), file=replies, flush=True)


if __name__ == "__main__":
    main(Path(sys.argv[1]).resolve())
