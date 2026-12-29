"""The end of the host's process prints nothing of sharpit."""

from __future__ import annotations

import subprocess
import sys

import pytest

# Python clears the modules one by one, the last imported first, and prints what a weak reference callback raises. The
# host's module is older than sharpit's and outlives them, so what it holds is freed when their globals are None.
ENDING = """
import gc, os, sys, types, weakref

host = sys.modules["host"] = sys.kept = types.ModuleType("host")

from sqlalchemy import create_engine
from sqlalchemy.pool import QueuePool
import sharpit
from sharpit.engine.sensors.gaps import Gaps
from sharpit.engine.sensors.sinks import drivers, watch
from sharpit.engine.sqla import leases

class Collect:
    def __del__(self, collect=gc.collect):
        collect()

def freed(name, module):
    def tell(_, write=os.write, names=vars(module)):
        write(1, f"{name} {names['__name__']}\\n".encode())
    return tell

host.sharpit = sharpit
host.first, host.second = (drivers.DriverGroup(drivers.DRIVERS[0], name, None, Gaps()) for name in "ab")
watch.hub.enable(host.first)
watch.hub.enable(host.second)
host.pool = create_engine("sqlite://", poolclass=QueuePool).pool
sys.marks = leases.marks_of(host.pool)  # as the ``info`` of a pooled connection holds them
sys.told = weakref.ref(host.first, freed("watcher", watch)), weakref.ref(host.pool, freed("pool", leases))
host.collect = Collect()  # the pool is part of a cycle
"""


def test_a_watcher_and_a_pool_freed_after_sharpits_modules_print_nothing() -> None:
    pytest.importorskip("sqlalchemy")
    done = subprocess.run([sys.executable, "-c", ENDING], capture_output=True, text=True, timeout=60, check=False)
    assert done.stdout.split() == ["watcher", "None", "pool", "None"]  # both were freed that late
    assert done.stderr == ""
