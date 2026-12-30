"""What every security check keeps to, held for each function the checks watch.

A watched call of ``CALLS`` is one its check reports. Each test runs once for each of them.
"""

from __future__ import annotations

import gc
import hashlib
import sys
import weakref
import xml.sax
import xml.sax.expatreader
import xml.sax.saxutils
from collections.abc import Callable
from dataclasses import replace
from types import FunctionType
from typing import Any

import pytest
from tests.engine.sensors.check_lane import Lane, cipher_libraries, tool_owners
from tests.engine.sensors.own_code import as_own

from sharpit.engine.sensors.audit import BUSY
from sharpit.engine.sensors.sinks import checks
from sharpit.engine.sensors.sinks.checks import GroupSpec
from sharpit.engine.sensors.sinks.watch import Watch

EXTERNAL_ENTITIES = "http://xml.org/sax/features/external-general-entities"
OBJECTS = "cryptography.hazmat.primitives.ciphers.base"


def _enable(parser: Any) -> None:
    parser.setFeature(EXTERNAL_ENTITIES, True)


def _encrypt() -> None:
    sys.modules[OBJECTS].__dict__["Cipher"](type("TripleDES", (), {})(), None)


def _new(module: str) -> Callable[[], object]:
    # DES and RC4 are weak in any mode, the other ciphers in ECB mode, which is 1
    return lambda: sys.modules[module].__dict__["new"](b"", *(() if module.endswith("ARC4") else (1,)))


CALLS: dict[str, Callable[[], object]] = {
    f"{OBJECTS}.Cipher.__init__": _encrypt,
    **{
        f"{package}.Cipher.{cipher}.new": _new(f"{package}.Cipher.{cipher}")
        for package in ("Crypto", "Cryptodome")
        for cipher in ("DES", "DES3", "AES", "Blowfish", "ARC2", "ARC4")
    },
    "hashlib.new": lambda: hashlib.new("md5"),
    "xml.sax.expatreader.ExpatParser.setFeature": lambda: _enable(xml.sax.make_parser()),
    "xml.sax.saxutils.XMLFilterBase.setFeature": lambda: _enable(xml.sax.saxutils.XMLFilterBase(_NoParser())),
}


class _NoParser:
    def setFeature(self, name: str, state: object) -> None: ...


@pytest.fixture(autouse=True)
def _cipher_libraries(monkeypatch: pytest.MonkeyPatch) -> None:
    for name, module in cipher_libraries().items():
        monkeypatch.setitem(sys.modules, name, module)


every_watch = pytest.mark.parametrize("name", CALLS)


def _spec(name: str) -> tuple[GroupSpec, Watch]:
    return next((spec, watch) for spec in checks.CHECK_GROUPS for watch in spec.watches if watch.name == name)


def _owner(watch: Watch) -> tuple[Any, str]:
    owner: Any = sys.modules[watch.module]
    *path, last = watch.qualname.split(".")
    for part in path:
        owner = getattr(owner, part)
    return owner, last


def _function(watch: Watch) -> FunctionType:
    owner, last = _owner(watch)
    return owner.__dict__[last]


def _copy(function: FunctionType, **changes: Any) -> FunctionType:
    code = function.__code__.replace(**changes)
    copy = FunctionType(code, function.__globals__, function.__name__, function.__defaults__, function.__closure__)
    copy.__kwdefaults__ = function.__kwdefaults__
    return copy


def test_every_watched_function_is_held_to_these_conditions() -> None:
    assert sorted(watch.name for spec in checks.CHECK_GROUPS for watch in spec.watches) == sorted(CALLS)


@every_watch
def test_a_failing_reader_never_reaches_the_host_and_stops_no_later_call(build: Callable[..., Lane], name: str) -> None:
    @as_own
    def fails(*_values: object) -> str:
        raise ValueError("the reader failed")

    spec, watch = _spec(name)
    lane = build(replace(spec, watches=(replace(watch, read=fails),)))
    for _ in range(2):
        CALLS[name]()
    assert lane.status(spec.id).errors == 2
    assert lane.rows() == []


@every_watch
def test_no_local_event_is_left_for_the_next_owner_of_the_id(build: Callable[..., Lane], name: str) -> None:
    spec, watch = _spec(name)
    lane, seen, monitoring = build(spec), [], sys.monitoring
    during = monitoring.get_local_events(3, _function(watch).__code__)
    lane.lane.switch("security-sinks", False)
    monitoring.use_tool_id(3, "another tool")
    try:
        monitoring.register_callback(3, monitoring.events.PY_START, lambda *event: seen.append(event))
        CALLS[name]()
        left = monitoring.get_local_events(3, _function(watch).__code__)
    finally:
        monitoring.register_callback(3, monitoring.events.PY_START, None)
        monitoring.free_tool_id(3)
    assert during == monitoring.events.PY_START
    assert left == 0
    assert seen == []


@every_watch
def test_two_consoles_share_one_tool_id_and_both_see_the_call(build: Callable[..., Lane], name: str) -> None:
    spec, _ = _spec(name)
    first, second = build(spec), build(spec)
    CALLS[name]()
    assert tool_owners() == ["sharpit", None]
    assert len(first.rows()) == 1
    assert len(second.rows()) == 1


@every_watch
def test_a_renamed_function_switches_off_its_own_group_only(
    build: Callable[..., Lane], monkeypatch: pytest.MonkeyPatch, name: str
) -> None:
    spec, watch = _spec(name)
    monkeypatch.setattr(*_owner(watch), None)  # not deleted: a base class may have one of the same name
    lane = build(*checks.CHECK_GROUPS)
    reasons = {group: status.reason for group, status in lane.lane.check_groups().items()}
    assert reasons.pop(spec.id) == f"{name} was not found"
    assert set(reasons.values()) <= {None}


@every_watch
def test_a_renamed_argument_switches_the_group_off(
    build: Callable[..., Lane], monkeypatch: pytest.MonkeyPatch, name: str
) -> None:
    spec, watch = _spec(name)
    required = [argument.name for argument in watch.arguments if not argument.optional]
    if not required:
        assert watch.arguments == ()  # nothing of the call is read
        return
    owner, last = _owner(watch)
    names = tuple("renamed" if local == required[0] else local for local in _function(watch).__code__.co_varnames)
    monkeypatch.setattr(owner, last, _copy(_function(watch), co_varnames=names))
    lane = build(spec)
    assert lane.status(spec.id).reason == f"{name} has no parameter named {required[0]}"


@every_watch
def test_a_call_made_inside_sharpits_own_callback_is_not_seen(
    build: Callable[..., Lane], monkeypatch: pytest.MonkeyPatch, name: str
) -> None:
    lane = build(_spec(name)[0])
    with monkeypatch.context() as inside:
        inside.setattr(BUSY, "active", True)
        CALLS[name]()
    during = lane.rows()
    CALLS[name]()
    assert during == []
    assert len(lane.rows()) == 1


@every_watch
def test_a_function_that_is_not_python_code_is_said_to_be_unwatched(
    build: Callable[..., Lane], monkeypatch: pytest.MonkeyPatch, name: str
) -> None:
    spec, watch = _spec(name)
    monkeypatch.setattr(*_owner(watch), len)
    lane = build(spec)
    assert lane.status(spec.id).reason == f"{name} is not a Python function, so its calls cannot be watched"


@pytest.mark.uncovered  # coverage keeps every code object it has seen
@every_watch
def test_a_replaced_function_is_freed(build: Callable[..., Lane], monkeypatch: pytest.MonkeyPatch, name: str) -> None:
    spec, watch = _spec(name)
    owner, last = _owner(watch)
    original = _function(watch)
    monkeypatch.setattr(owner, last, _copy(original))
    lane = build(spec)
    CALLS[name]()
    earlier = weakref.ref(_function(watch).__code__)
    setattr(owner, last, original)
    gc.collect()
    assert len(lane.rows()) == 1
    assert earlier() is None
