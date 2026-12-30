"""One compiled copy of the package that planted builds take turns on: a copy per build cost more than its run."""

from __future__ import annotations

import compileall
import json
import os
import re
import shutil
import subprocess
import sys
import threading
from collections.abc import Iterator
from contextlib import contextmanager
from pathlib import Path

ROOT = Path(__file__).resolve().parents[2]
NODE_SECONDS = 120
_workers: dict[Path, subprocess.Popen[str]] = {}  # the running ``node_worker`` of each copy


def compiled(copy: Path) -> Path:
    """``copy`` with its bytecode written, so that a run on it compiles only the module it plants."""
    compileall.compile_dir(copy, quiet=2)
    return copy


def copied(package: Path, copy: Path) -> Path:
    """``package`` without the built UI. Its bytecode comes along, still valid as the copy keeps the file times: a run
    compiles only a module that a plant has written. Another worker may be writing a ``.pyc.<number>`` right now."""
    shutil.copytree(package, copy, ignore=shutil.ignore_patterns("*.pyc.*", "static"))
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
    copied(package, copy)
    try:
        yield copy
    finally:
        _stop_worker(copy)
    left, own = sources(copy), sources(package)
    changed = sorted(str(path) for path in left.keys() | own.keys() if left.get(path) != own.get(path))
    assert not changed, f"a planted build left its change in the shared copy: {changed}"


@contextmanager
def restored(target: Path) -> Iterator[None]:
    """The module ``target`` is read from its source for one run, then gets its own bytes back.

    Its bytecode goes before the run and after it, so neither the pristine nor the planted one is ever read instead.
    """
    pristine = target.read_bytes()
    forget_bytecode(target)
    try:
        yield
    finally:
        target.write_bytes(pristine)
        forget_bytecode(target)


def forget_bytecode(target: Path) -> None:
    """No run may read the bytecode of a module as it was before its source changed."""
    for cached in (target.parent / "__pycache__").glob(f"{target.stem}.*.pyc"):
        cached.unlink()


def worker_of(copy: Path) -> subprocess.Popen[str]:
    if copy not in _workers:
        env = os.environ.copy()
        env["PYTHONPATH"] = os.pathsep.join(
            (str(copy.parent), str(ROOT), str(ROOT / "tests"), env.get("PYTHONPATH", ""))
        )
        env["PYTHONIOENCODING"] = "utf-8"
        env["PYTHONDONTWRITEBYTECODE"] = "1"
        env["PYTEST_DISABLE_PLUGIN_AUTOLOAD"] = "1"
        env["SHARPIT_STATE_DIR"] = str(copy.parent.parent / "state")  # no conftest there keeps it out of the checkout
        _workers[copy] = subprocess.Popen(
            [sys.executable, "-m", "tests.masking.node_worker", str(copy)],
            cwd=ROOT,
            env=env,
            stdin=subprocess.PIPE,
            stdout=subprocess.PIPE,
            text=True,
            encoding="utf-8",
        )
    return _workers[copy]


def _stop_worker(copy: Path) -> None:
    if worker := _workers.pop(copy, None):
        worker.communicate()  # closes its input, which ends it


def run_node(copy: Path, node: str) -> tuple[int, str]:
    """Run the test ``node`` against the package in ``copy`` as its files are now: pytest's exit code and output."""
    worker = worker_of(copy)
    assert worker.stdin is not None
    assert worker.stdout is not None
    limit = threading.Timer(NODE_SECONDS, worker.kill)
    limit.start()
    try:
        worker.stdin.write(f"{node}\n")
        worker.stdin.flush()
        reply = worker.stdout.readline()
    finally:
        limit.cancel()
    if not reply:
        _stop_worker(copy)
    assert reply, f"the run of {node} ended its process"
    code, output, package = json.loads(reply)
    assert package is not None, output[-2000:]
    assert Path(package).resolve().parent == copy.resolve(), f"{node} ran {package}, not the copy"
    return code, output


_ASSERTION_FAILURE = re.compile(r":\d+: AssertionError\b")


def _failed_node(output: str, node: str) -> bool:
    marker = f"FAILED {node}"
    return any(line == marker or line.startswith(f"{marker} ") for line in output.splitlines())


def plant_fails(copy: Path, node: str, module: str, anchor: str, replacement: str) -> None:
    """``node`` fails on its own assertion once ``anchor`` in ``module`` is replaced; the module is put back."""
    target = copy / module
    source = target.read_text(encoding="utf-8")
    assert source.count(anchor) == 1
    with restored(target):
        target.write_text(source.replace(anchor, replacement, 1), encoding="utf-8")
        code, output = run_node(copy, node)
    assert code == 1, output[-2000:]
    assert _failed_node(output, node), output[-2000:]
    assert _ASSERTION_FAILURE.search(output), output[-2000:]
    assert "1 failed" in output, output[-2000:]
