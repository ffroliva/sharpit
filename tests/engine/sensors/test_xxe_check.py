"""The XML check: a row when external entity resolution is turned on, for an ``xml.sax`` parser or a filter over one.

BootUI reports a parser factory whose external entities were left on. Python's parsers leave them off, so the call that
turns them on is reported instead.
"""

from __future__ import annotations

import os
import xml.dom.minidom
import xml.dom.pulldom
import xml.etree.ElementTree
import xml.sax
import xml.sax.expatreader
import xml.sax.saxutils
from collections.abc import Callable
from types import ModuleType
from typing import Any
from xml.sax import handler

import pytest
from tests.engine.sensors.check_lane import PACKAGES, STDLIB, Lane, module_at

from sharpit.engine.sensors.sinks import checks

GROUP = "xml-parsers"
EXPAT = "xml.sax.expatreader.ExpatParser"
FILTER = "xml.sax.saxutils.XMLFilterBase"
DOCUMENT = "<shop><item>tea</item></shop>"
CALLER = """
def enable(parser, state=True):
    parser.setFeature("http://xml.org/sax/features/external-general-entities", state)

def through(library, parser):
    library.enable(parser)
"""


@pytest.fixture
def shop() -> ModuleType:
    return module_at("shop", os.path.join(os.getcwd(), "shop.py"), CALLER)


@pytest.fixture
def lane(build: Callable[..., Lane]) -> Lane:
    return build(*checks.CHECK_GROUPS)


def _parser() -> Any:
    return xml.sax.make_parser()


class Explosive:
    def __bool__(self) -> bool:
        raise AssertionError("the host's object was asked for its truth value")


# ported: SecuritySinksTests.xmlFactoriesRecordXxeOnlyWhenExternalEntitiesRemainEnabled
def test_a_parser_is_a_row_only_when_the_application_enables_external_entities(lane: Lane, shop: ModuleType) -> None:
    shop.enable(_parser(), False)
    disabled = lane.rows()
    shop.enable(_parser())
    [row] = lane.rows() or [{}]
    assert disabled == []
    assert {key: row.get(key) for key in ("kind", "target", "origin", "callSite", "location")} == {
        "kind": "XML parser with external entities",
        "target": EXPAT,
        "origin": "application",
        "callSite": "shop:enable",
        "location": None,
    }


@pytest.mark.parametrize(
    ("state", "targets", "unread"),
    [(True, [EXPAT], 0), (1, [EXPAT], 0), (False, [], 0), (0, [], 0), ("yes", [], 1), (Explosive(), [], 1)],
    ids=["true", "one", "false", "zero", "text", "object"],
)
def test_set_feature_reads_only_exact_bool_or_int(
    lane: Lane, shop: ModuleType, state: object, targets: list[str], unread: int
) -> None:
    shop.enable(_parser(), state)
    found = [row["target"] for row in lane.rows()]
    shop.enable(_parser())
    assert found == targets
    assert lane.status(GROUP).unread == unread
    assert [row["target"] for row in lane.rows()] == [EXPAT]


PARSES: dict[str, Callable[[], object]] = {
    "ElementTree": lambda: xml.etree.ElementTree.fromstring(DOCUMENT),
    "minidom": lambda: xml.dom.minidom.parseString(DOCUMENT),
    "sax": lambda: xml.sax.parseString(DOCUMENT, handler.ContentHandler()),
    "pulldom": lambda: list(xml.dom.pulldom.parseString(DOCUMENT)),
}


@pytest.mark.parametrize("parse", PARSES)
def test_parser_defaults_give_no_row(lane: Lane, shop: ModuleType, parse: str) -> None:
    PARSES[parse]()
    defaults, status = lane.rows(), lane.status(GROUP)
    shop.enable(_parser())
    assert defaults == []
    assert (status.runtime_calls, status.unread, status.errors) == (0, 0, 0)
    assert len(lane.rows()) == 1


def test_another_feature_gives_no_row(lane: Lane, shop: ModuleType) -> None:
    parser = _parser()
    parser.setFeature(handler.feature_namespaces, True)
    with pytest.raises(xml.sax.SAXNotSupportedException):  # expat has no external parameter entities to turn on
        parser.setFeature(handler.feature_external_pes, True)
    others = lane.rows()
    shop.enable(parser)
    assert others == []
    assert len(lane.rows()) == 1


def test_a_filter_the_application_enables_them_on_is_one_row(lane: Lane, shop: ModuleType) -> None:
    shop.enable(xml.sax.saxutils.XMLFilterBase(_parser()))
    assert [(row["target"], row["callSite"]) for row in lane.rows()] == [(FILTER, "shop:enable")]
    assert lane.status(GROUP).runtime_calls == 1  # the filter hands the call on to its parser


# ported: SecuritySinksTests.anImmediateCallerInTheJdkIsTheJdksOwnUseAndIsNotAttributed
def test_a_standard_library_caller_is_counted_and_not_listed(lane: Lane, shop: ModuleType) -> None:
    shop.through(module_at("pretend_feed", os.path.join(STDLIB, "pretend_feed.py"), CALLER), _parser())
    listed = lane.rows()
    shop.enable(_parser())
    assert listed == []
    assert lane.status(GROUP).runtime_calls == 1
    assert len(lane.rows()) == 1


# ported: SecuritySinksTests.aLibrarysRequestIsReportedApartWithTheApplicationFrameAboveIt
def test_a_library_that_enables_them_is_listed_apart(lane: Lane, shop: ModuleType) -> None:
    shop.through(module_at("acme.feed", os.path.join(PACKAGES, "acme", "feed.py"), CALLER), _parser())
    found = [(row["origin"], row["location"], row["callSite"]) for row in lane.rows()]
    assert found == [("library", "acme.feed:enable", "shop:through")]
