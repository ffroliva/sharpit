"""The cipher check: a row for DES, Triple DES and RC4, and for a block cipher in ECB mode, never with a key.

The libraries are stand-ins with the signatures of the real ones, put into ``sys.modules``.
"""

from __future__ import annotations

import os
import sys
import warnings
import weakref
from collections.abc import Callable
from dataclasses import replace
from types import ModuleType
from typing import Any

import pytest
from tests.engine.sensors.check_lane import PACKAGES, Lane, cipher_libraries, module_at
from tests.engine.sensors.own_code import as_own

from sharpit.engine.sensors.sinks import checks
from sharpit.engine.sensors.sinks.libraries import weak_cipher
from sharpit.engine.sensors.sinks.watch import find

BASE = "cryptography.hazmat.primitives.ciphers.base"
GROUPS = {"cryptography": "cryptography-ciphers", "Crypto": "crypto-ciphers", "Cryptodome": "cryptodome-ciphers"}
SHOP = """
def encrypt(new, *arguments, **options):
    return new(*arguments, **options)

def through(library, new, *arguments):
    return library.encrypt(new, *arguments)
"""
both_packages = pytest.mark.parametrize("package", ["Crypto", "Cryptodome"])


@pytest.fixture
def libraries(monkeypatch: pytest.MonkeyPatch) -> dict[str, ModuleType]:
    made = cipher_libraries()
    for name, module in made.items():
        monkeypatch.setitem(sys.modules, name, module)
    return made


@pytest.fixture
def lane(libraries: dict[str, ModuleType], build: Callable[..., Lane]) -> Lane:
    return build(*checks.CHECK_GROUPS)


@pytest.fixture
def shop() -> ModuleType:
    return module_at("shop", os.path.join(os.getcwd(), "shop.py"), SHOP)


class Secret:
    """A key, an initialization vector, or an object that holds one: any look at it fails the test."""

    def __getattribute__(self, name: str) -> Any:
        raise AssertionError(f"{name} of a secret was read")

    def _refuse(self, *_: object) -> Any:
        raise AssertionError("a secret was read")

    __repr__ = __str__ = __eq__ = __bool__ = __len__ = __iter__ = __getitem__ = __bytes__ = __hash__ = _refuse


def _named(name: str) -> Any:
    return type(name, (Secret,), {})()


def _targets(lane: Lane) -> list[str]:
    return [row["target"] for row in lane.rows()]


# ported: SecuritySinksTests.weakCiphersAreDesRc4AndBlockCiphersInEcbModeIncludingTheirBareNames
@pytest.mark.parametrize(
    ("algorithm", "mode", "target"),
    [
        ("DES", "CBC", "DES/CBC"),
        ("DES3", "CBC", "DES3/CBC"),
        ("TripleDES", "CBC", "TripleDES/CBC"),
        ("DES", None, "DES"),
        ("ARC4", None, "ARC4"),
        ("AES", "ECB", "AES/ECB"),
        ("AES128", "ECB", "AES128/ECB"),
        ("AES256", "ECB", "AES256/ECB"),
        ("Blowfish", "ECB", "Blowfish/ECB"),
        ("RC2", "ECB", "RC2/ECB"),
        ("ARC2", "ECB", "ARC2/ECB"),
    ],
)
def test_a_weak_cipher_is_named_with_its_mode(algorithm: str, mode: str | None, target: str) -> None:
    assert weak_cipher(algorithm, mode) == target


# ported: SecuritySinksTests.weakCiphersAreDesRc4AndBlockCiphersInEcbModeIncludingTheirBareNames
@pytest.mark.parametrize(
    ("algorithm", "mode"),
    [("AES", "GCM"), ("AES", "CBC"), ("AES128", "GCM"), ("ChaCha20", None), ("AES", None), ("", None), ("AESX", "ECB")],
)
def test_any_other_cipher_is_nothing_to_report(algorithm: str, mode: str | None) -> None:
    assert weak_cipher(algorithm, mode) is None


# ported: SecuritySinksTests.aWeakDigestTheApplicationAsksForIsRecordedWithItsCallSiteAndAStrongOneIsNot
def test_a_cipher_object_is_a_row_only_when_it_is_weak(
    lane: Lane, libraries: dict[str, ModuleType], shop: ModuleType
) -> None:
    cipher = libraries[BASE].Cipher
    shop.encrypt(cipher, _named("AES"), _named("GCM"))
    shop.encrypt(cipher, _named("ChaCha20"), None)
    strong = lane.rows()
    shop.encrypt(cipher, _named("AES"), _named("ECB"))
    shop.encrypt(cipher, algorithm=_named("TripleDES"), mode=_named("CBC"))
    shop.encrypt(cipher, _named("ARC4"), None)
    rows = lane.rows()
    assert strong == []
    assert [row["target"] for row in rows] == ["AES/ECB", "TripleDES/CBC", "ARC4"]
    assert {(row["kind"], row["origin"], row["callSite"], row["location"]) for row in rows} == {
        ("weak cipher", "application", "shop:encrypt", None)
    }


@both_packages
@pytest.mark.parametrize(
    ("cipher", "arguments", "target"),
    [
        ("DES", (2,), "DES/CBC"),
        ("DES3", (2,), "DES3/CBC"),
        ("DES3", (99,), "DES3"),
        ("ARC4", (), "ARC4"),
        ("AES", (1,), "AES/ECB"),
        ("Blowfish", (1,), "Blowfish/ECB"),
        ("ARC2", (1,), "ARC2/ECB"),
    ],
)
def test_new_of_a_cipher_module_is_a_row_when_it_is_weak(
    lane: Lane,
    libraries: dict[str, ModuleType],
    shop: ModuleType,
    package: str,
    cipher: str,
    arguments: tuple[int, ...],
    target: str,
) -> None:
    shop.encrypt(libraries[f"{package}.Cipher.AES"].new, Secret(), 2)
    strong = lane.rows()
    shop.encrypt(libraries[f"{package}.Cipher.{cipher}"].new, Secret(), *arguments)
    assert strong == []
    assert _targets(lane) == [target]


@both_packages
def test_a_librarys_own_use_of_ecb_gives_no_row(
    lane: Lane, libraries: dict[str, ModuleType], shop: ModuleType, package: str
) -> None:
    new = libraries[f"{package}.Cipher.AES"].new
    shop.encrypt(new, Secret(), 11)  # GCM mode, for which the library itself asks for AES in ECB mode
    inside = lane.rows()
    shop.encrypt(new, Secret(), mode=1)
    assert inside == []
    assert _targets(lane) == ["AES/ECB"]


def test_cryptographys_own_use_of_a_weak_cipher_gives_no_row(
    lane: Lane, libraries: dict[str, ModuleType], shop: ModuleType
) -> None:
    own = module_at("cryptography.vault", os.path.join(PACKAGES, "cryptography", "vault.py"), SHOP)
    shop.through(own, libraries[BASE].Cipher, _named("AES"), _named("ECB"))
    inside = lane.rows()
    shop.encrypt(libraries[BASE].Cipher, _named("AES"), _named("ECB"))
    assert inside == []
    assert _targets(lane) == ["AES/ECB"]


@pytest.mark.parametrize("mode", ["ECB", 1.0, True, None], ids=["text", "float", "bool", "none"])
def test_a_mode_that_is_not_a_plain_int_is_counted_and_not_read(
    lane: Lane, libraries: dict[str, ModuleType], shop: ModuleType, mode: object
) -> None:
    new = libraries["Crypto.Cipher.AES"].new
    shop.encrypt(new, Secret(), mode)
    found, unread = lane.rows(), lane.status(GROUPS["Crypto"]).unread
    shop.encrypt(new, Secret(), 1)
    assert found == []
    assert unread == 1
    assert _targets(lane) == ["AES/ECB"]


# ported: SecuritySinksTests.aLibrarysRequestIsReportedApartWithTheApplicationFrameAboveIt
def test_a_library_that_asks_for_a_weak_cipher_is_listed_apart(
    lane: Lane, libraries: dict[str, ModuleType], shop: ModuleType
) -> None:
    acme = module_at("acme.vault", os.path.join(PACKAGES, "acme", "vault.py"), SHOP)
    shop.through(acme, libraries["Crypto.Cipher.DES"].new, Secret(), 2)
    found = [(row["origin"], row["location"], row["callSite"]) for row in lane.rows()]
    assert found == [("library", "acme.vault:encrypt", "shop:through")]


@as_own
def _fails(*_values: object) -> str:
    raise ValueError("the reader failed")


@pytest.mark.parametrize("failing", [False, True], ids=["reads", "fails"])
@pytest.mark.parametrize("cipher", ["DES", "AES", "ARC4"])
def test_cipher_reader_never_exposes_the_key(
    build: Callable[..., Lane], libraries: dict[str, ModuleType], shop: ModuleType, cipher: str, failing: bool
) -> None:
    library = libraries[f"Crypto.Cipher.{cipher}"]
    library.references = sys.getrefcount  # called inside ``new``, after the watch has seen the call
    arguments = () if cipher == "ARC4" else (1,)
    without = shop.encrypt(library.new, Secret(), *arguments)
    groups = checks.CHECK_GROUPS
    if failing:
        groups = tuple(
            replace(spec, watches=tuple(replace(watch, read=_fails) for watch in spec.watches)) for spec in groups
        )
    lane = build(*groups)
    key = Secret()
    dead = weakref.ref(key)
    references = shop.encrypt(library.new, key, *arguments)
    del key
    rows, status = lane.rows(), lane.status(GROUPS["Crypto"])
    assert references == without + 1  # this test's own name for it
    assert dead() is None
    assert len(rows) == (0 if failing else 1)
    assert status.errors == (1 if failing else 0)
    assert "Secret" not in repr(rows)


def test_a_cipher_objects_algorithm_and_mode_are_named_by_their_class_only(
    lane: Lane, libraries: dict[str, ModuleType], shop: ModuleType
) -> None:
    algorithm = _named("AES")
    dead = weakref.ref(algorithm)
    made = shop.encrypt(libraries[BASE].Cipher, algorithm, _named("ECB"))
    del algorithm, made
    assert _targets(lane) == ["AES/ECB"]
    assert lane.status(GROUPS["cryptography"]).errors == 0
    assert dead() is None


def test_watch_resolution_emits_no_deprecation_warning(
    libraries: dict[str, ModuleType], monkeypatch: pytest.MonkeyPatch
) -> None:
    class Deprecating(ModuleType):  # as cryptography wraps a module that holds deprecated names
        def __getattr__(self, name: str) -> object:
            warnings.warn(f"{name} moved", DeprecationWarning, stacklevel=2)
            raise AttributeError(name)

    [watch] = [watch for spec in checks.CHECK_GROUPS for watch in spec.watches if watch.module == BASE]
    module = Deprecating(BASE)
    module.__dict__.update(libraries[BASE].__dict__)
    monkeypatch.setitem(sys.modules, BASE, module)
    empty = Deprecating(BASE)
    with warnings.catch_warnings():
        warnings.simplefilter("error")
        found = find(watch)
        monkeypatch.setitem(sys.modules, BASE, empty)
        missing = find(watch)
    assert found is libraries[BASE].Cipher.__init__.__code__
    assert missing == f"{BASE}.Cipher.__init__ was not found"


def test_no_cipher_library_is_imported(build: Callable[..., Lane], monkeypatch: pytest.MonkeyPatch) -> None:
    for name in [name for name in sys.modules if name.partition(".")[0] in GROUPS]:
        monkeypatch.delitem(sys.modules, name)
    lane = build(*checks.CHECK_GROUPS)
    waiting = {package: lane.status(group).waiting for package, group in GROUPS.items()}
    assert {package: len(modules) for package, modules in waiting.items()} == {
        "cryptography": 1,
        "Crypto": 6,
        "Cryptodome": 6,
    }
    assert [name for name in sys.modules if name.partition(".")[0] in GROUPS] == []
