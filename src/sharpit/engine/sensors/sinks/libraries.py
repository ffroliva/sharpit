"""The library functions the security checks watch, and what the arguments of one call ask for.

Each reader answers what its row names, or None when there is nothing to report. A reader is given what its watch names
and nothing else: the parsed document is never named here. No library is imported, and one that is not loaded is waited
for.
"""

from __future__ import annotations

from functools import partial

from sharpit.engine.sensors.sinks.watch import Argument, Watch

EXTERNAL_ENTITIES = "http://xml.org/sax/features/external-general-entities"  # xml.sax.handler.feature_external_ges


def external_entities(parser: str, name: str, state: bool) -> str | None:
    """``parser`` when the call turns external entity resolution on. Python's parsers leave it off by default."""
    return parser if state and name == EXTERNAL_ENTITIES else None


def _set_feature(module: str, parser: str) -> Watch:
    read = partial(external_entities, f"{module}.{parser}")
    return Watch(module, f"{parser}.setFeature", read, (Argument("name"), Argument("state", (bool, int))))


# a filter hands the call on from the standard library, where it would only be counted, so it is watched itself
XML_PARSERS = (_set_feature("xml.sax.expatreader", "ExpatParser"), _set_feature("xml.sax.saxutils", "XMLFilterBase"))
