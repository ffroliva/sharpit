"""The digest check: a row when ``hashlib.new`` is asked for MD5, MD2 or SHA-1, unless the call says otherwise."""

from __future__ import annotations

import functools
import hashlib
import hmac
import importlib.util
import io
import os
import sys
import weakref
from collections.abc import Callable
from types import ModuleType
from typing import Any

import pytest
from tests.engine.sensors.check_lane import PACKAGES, Lane, module_at

import sharpit
from sharpit.engine.sensors.sinks import checks
from sharpit.engine.sensors.sinks.libraries import weak_digest

GROUP = "weak-digests"
SHOP = """
import functools, hashlib
from hashlib import new

def hash(name, *data, **options):
    return hashlib.new(name, *data, **options)

def early(name):
    return new(name)

def keyword(name):
    return hashlib.new(name=name)

def partial(name):
    return functools.partial(hashlib.new, name)()

def mapped(name):
    return list(map(hashlib.new, [name]))

def through(library, name):
    return library.hash(name)

def etag(library, name):
    return library.hash(name)
"""


@pytest.fixture
def shop() -> ModuleType:
    return module_at("shop", os.path.join(os.getcwd(), "shop.py"), SHOP)


@pytest.fixture
def lane(build: Callable[..., Lane]) -> Lane:
    return build(*checks.CHECK_GROUPS)


def _targets(lane: Lane) -> list[str]:
    return [row["target"] for row in lane.rows()]


# ported: SecuritySinksTests.weakDigestsAreToldApartFromStrongOnesCaseInsensitively
@pytest.mark.parametrize(
    "name", ["MD5", "md5", "MD2", "SHA-1", "sha1", "SHA", "OID.1.3.14.3.2.26", "1.2.840.113549.2.5"]
)
def test_a_weak_digest_is_named_as_the_call_named_it(name: str) -> None:
    assert weak_digest(name, None) == name


# ported: SecuritySinksTests.weakDigestsAreToldApartFromStrongOnesCaseInsensitively
@pytest.mark.parametrize("name", ["SHA-256", "SHA-512", "SHA3-256", "SHA-224", "MD5x", "", "SHA-", "OID.", "MD5\n"])
def test_a_strong_or_unknown_digest_is_nothing_to_report(name: str) -> None:
    assert weak_digest(name, None) is None


def test_a_letter_that_only_folds_to_an_ascii_one_names_no_digest() -> None:
    assert weak_digest("sha1", None) == "sha1"
    assert weak_digest("\u017fha1", None) is None  # a long s, upper case S; OpenSSL knows no digest of that name


# ported: SecuritySinksTests.aWeakDigestTheApplicationAsksForIsRecordedWithItsCallSiteAndAStrongOneIsNot
def test_a_weak_digest_the_application_asks_for_is_a_row_and_a_strong_one_is_not(lane: Lane, shop: ModuleType) -> None:
    shop.hash("sha256")
    strong = lane.rows()
    shop.hash("MD5")
    [row] = lane.rows() or [{}]
    assert strong == []
    assert {key: row.get(key) for key in ("kind", "target", "origin", "callSite", "location")} == {
        "kind": "weak digest",
        "target": "MD5",
        "origin": "application",
        "callSite": "shop:hash",
        "location": None,
    }


# ported: SecuritySinksTests.aRememberedLibraryCallerStillNamesTheApplicationFrameThatCalledIt
def test_a_library_that_asks_is_listed_apart_with_each_application_frame(lane: Lane, shop: ModuleType) -> None:
    acme = module_at("acme.digests", os.path.join(PACKAGES, "acme", "digests.py"), SHOP)
    shop.through(acme, "md5")
    shop.etag(acme, "md5")
    found = [(row["origin"], row["location"], row["callSite"]) for row in lane.rows()]
    assert found == [("library", "acme.digests:hash", "shop:through"), ("library", "acme.digests:hash", "shop:etag")]


@pytest.mark.parametrize("way", ["early", "keyword", "partial", "mapped"])
def test_every_way_to_call_new_is_seen(lane: Lane, shop: ModuleType, way: str) -> None:
    getattr(shop, way)("sha256")
    strong = lane.rows()
    getattr(shop, way)("sha1")
    assert strong == []
    assert _targets(lane) == ["sha1"]


class Falsy:
    """Neither its truth value nor its text may be asked for by the check; OpenSSL asks for the first."""

    asked = 0

    def __bool__(self) -> bool:
        Falsy.asked += 1
        return False


@pytest.mark.parametrize(
    ("value", "targets"),
    [(False, []), (True, ["md5"]), (0, ["md5"]), (None, ["md5"]), ("", ["md5"]), (Falsy(), ["md5"])],
    ids=["false", "true", "zero", "none", "text", "object"],
)
def test_only_the_literal_false_says_a_digest_is_not_for_security(
    lane: Lane, shop: ModuleType, value: object, targets: list[str]
) -> None:
    shop.hash("md5", usedforsecurity=value)
    found = _targets(lane)
    shop.hash("md5")
    assert found == targets
    assert lane.status(GROUP).unread == 0
    assert _targets(lane) == ["md5"]


def test_the_value_of_usedforsecurity_is_not_asked_for_its_truth(
    lane: Lane, shop: ModuleType, monkeypatch: pytest.MonkeyPatch
) -> None:
    lane.lane.switch("security-sinks", False)
    monkeypatch.setattr(Falsy, "asked", 0)
    shop.hash("md5", usedforsecurity=Falsy())
    without = Falsy.asked
    lane.lane.switch("security-sinks", True)
    monkeypatch.setattr(Falsy, "asked", 0)
    shop.hash("md5", usedforsecurity=Falsy())
    assert _targets(lane) == ["md5"]
    assert Falsy.asked == without


def test_a_name_of_another_type_is_counted_and_not_read(lane: Lane, shop: ModuleType) -> None:
    class Name(str):
        def __eq__(self, other: object) -> bool:
            raise AssertionError("the host's name was compared")

        __hash__ = str.__hash__

    shop.hash(Name("md5"))
    found, status = lane.rows(), lane.status(GROUP)
    shop.hash("md5")
    assert found == []
    assert (status.unread, status.errors) == (1, 0)
    assert _targets(lane) == ["md5"]


def test_the_standard_librarys_own_use_is_counted_and_not_listed(lane: Lane, shop: ModuleType) -> None:
    hashlib.file_digest(io.BytesIO(b"tea"), "md5")
    listed = lane.rows()
    shop.hash("md5")
    assert listed == []
    assert lane.status(GROUP).runtime_calls == 1
    assert _targets(lane) == ["md5"]


def test_sharpits_own_hashing_gives_no_row(lane: Lane, shop: ModuleType) -> None:
    own = os.path.join(os.path.dirname(sharpit.__file__), "engine", "paging.py")
    module_at("sharpit.engine.paging", own, SHOP).hash("md5")
    listed = lane.rows()
    shop.hash("md5")
    assert listed == []
    assert lane.status(GROUP).runtime_calls == 1
    assert _targets(lane) == ["md5"]


def test_a_digest_asked_for_without_new_gives_no_row(lane: Lane, shop: ModuleType) -> None:
    hashlib.md5(b"tea")
    hashlib.sha1(b"tea")
    hmac.new(b"key", b"tea", "md5")
    direct, counted = lane.rows(), lane.status(GROUP).runtime_calls
    shop.hash("md5")
    assert direct == []
    assert counted == 0
    assert _targets(lane) == ["md5"]


class Data(bytearray):
    """Hashed by its buffer; a look at it by Python code fails the test."""

    def __repr__(self) -> str:
        raise AssertionError("the digested data was turned into text")

    __str__ = __repr__

    def __len__(self) -> int:
        raise AssertionError("the digested data was measured")

    def __getitem__(self, _key: Any) -> Any:
        raise AssertionError("the digested data was read")


@pytest.mark.parametrize("keyword", [False, True], ids=["positional", "keyword"])
def test_the_digested_data_is_neither_read_nor_kept(lane: Lane, shop: ModuleType, keyword: bool) -> None:
    text = b"card-" + os.urandom(8).hex().encode()
    data = Data(text)
    dead = weakref.ref(data)
    digest = shop.hash("md5", **({"data": data} if keyword else {})) if keyword else shop.hash("md5", data)
    del data
    rows = lane.rows()
    assert digest.digest() == hashlib.md5(text).digest()
    assert [row["target"] for row in rows] == ["md5"]
    assert text.decode() not in repr(rows)
    assert lane.status(GROUP).errors == 0
    assert dead() is None


def test_a_python_built_without_openssl_is_watched_too(
    build: Callable[..., Lane], monkeypatch: pytest.MonkeyPatch
) -> None:
    spec = importlib.util.find_spec("hashlib")
    assert spec is not None
    assert spec.loader is not None
    monkeypatch.setitem(sys.modules, "_hashlib", None)
    plain = importlib.util.module_from_spec(spec)
    spec.loader.exec_module(plain)
    monkeypatch.setitem(sys.modules, "hashlib", plain)
    lane = build(*checks.CHECK_GROUPS)
    shop = module_at("shop", os.path.join(os.getcwd(), "shop.py"), SHOP)
    shop.hash("sha256")
    strong = lane.rows()
    shop.hash("md5")
    assert plain.new.__code__ is not functools.partial(hashlib.new).func.__code__
    assert strong == []
    assert _targets(lane) == ["md5"]
