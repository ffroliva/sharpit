"""REST API naming rule checks."""

from __future__ import annotations

from sharpit.engine.collectors.restapi.rules_common import (
    VERB_STANDALONE,
    VERBS,
    Check,
    each,
    shared_static,
    shared_words,
)
from sharpit.engine.spi import ApiRouteInfo


def _name001(route: ApiRouteInfo) -> str | None:
    for segment in shared_static(route.path):
        words = shared_words(segment)
        if segment.lower() in VERB_STANDALONE or (len(words) > 1 and words[0] in VERBS):
            return "verb in path"
    return None


def _name003(route: ApiRouteInfo) -> str | None:
    for segment in shared_static(route.path):
        if segment != segment.lower() or "_" in segment:
            return f"segment '{segment}' is not lowercase kebab-case"
    return None


CHECKS: dict[str, Check] = {
    "RAPI-NAME-001": each(_name001),
    "RAPI-NAME-003": each(_name003),
}
