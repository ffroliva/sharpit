"""What the tests of the security checks share: a module with a chosen file, and one built sensor lane."""

from __future__ import annotations

import os
import sys
from types import ModuleType
from typing import Any

from sharpit.engine.capture.journal import RuntimeJournal
from sharpit.engine.sensors.allocator import TOOL_IDS
from sharpit.engine.sensors.lane import SensorLane
from sharpit.engine.sensors.sinks import checks

STDLIB = os.path.dirname(os.__file__)
PACKAGES = os.path.join(STDLIB, "site-packages")


def module_at(name: str, filename: str, source: str) -> ModuleType:
    module = ModuleType(name)
    exec(compile(source, filename, "exec"), module.__dict__)
    return module


class Lane:
    def __init__(self, lane: SensorLane, journal: RuntimeJournal, hooks: list[Any]) -> None:
        self.lane = lane
        self.journal = journal
        self.hooks = hooks

    def rows(self) -> list[dict[str, Any]]:
        return self.lane.rows.drain("security-sinks")

    def status(self, group: str = "weak-digests") -> checks.GroupStatus:
        return self.lane.check_groups()[group]


def tool_owners() -> list[str | None]:
    return [sys.monitoring.get_tool(i) for i in TOOL_IDS]


# the signatures of cryptography 51.0.1, pycryptodome 4.8.0 and pycryptodomex 3.24.2, which the tests do not install
_CIPHER_OBJECT = """
class Cipher:
    def __init__(self, algorithm, mode, backend=None):
        self.algorithm = algorithm
"""
_BLOCK_CIPHER = """
MODE_ECB, MODE_CBC, MODE_GCM = 1, 2, 11

def new(key, mode, *args, **kwargs):
    if mode == MODE_GCM:
        return inner(new, key)
    return references(key) if callable(references) else key

references = None
"""
_STREAM_CIPHER = """
def new(key, *args, **kwargs):
    return references(key) if callable(references) else key

references = None
"""
_INNER = """
def begin(new, key):
    return new(key, 1)  # as Crypto.Cipher._mode_gcm asks for AES in ECB mode
"""


def cipher_libraries() -> dict[str, ModuleType]:
    """Stand-ins for ``cryptography`` and both names of PyCryptodome, by module name."""

    def library(name: str, source: str) -> ModuleType:
        return module_at(name, os.path.join(PACKAGES, *name.split(".")) + ".py", source)

    base = "cryptography.hazmat.primitives.ciphers.base"
    made = {base: library(base, _CIPHER_OBJECT)}
    for package in ("Crypto", "Cryptodome"):
        inner = library(f"{package}.Cipher._mode_gcm", _INNER)
        for cipher in ("DES", "DES3", "AES", "Blowfish", "ARC2", "ARC4"):
            name = f"{package}.Cipher.{cipher}"
            made[name] = library(name, _STREAM_CIPHER if cipher == "ARC4" else _BLOCK_CIPHER)
            made[name].__dict__["inner"] = inner.begin
    return made
