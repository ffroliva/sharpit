"""What leaves the console: ``masking.more`` on every text of a finished answer, after every rule and every decision.

Each function here is the last step of an output. Its result is written or sent, and no rule reads it.
"""

from __future__ import annotations

import json
from collections.abc import Mapping
from collections.abc import Set as AbstractSet
from typing import Any, cast

from sharpit.engine.masking import KEY_SIGNS, Masker, more

NOTHING: frozenset[str] = frozenset()
# The fields of an answer that a caller sends back to an action or a lookup, which finds nothing by a hidden name. They
# leave as the rules show them. Named by the tool of the listing, or by its route where there is none; a copy in
# another answer is hidden. SECURITY.md names them.
HANDLES: dict[str, AbstractSet[str]] = {
    "get_loggers": frozenset({"name"}),
    "get_log_tail": frozenset({"logger"}),
    "get_config": frozenset({"name", "source", "sources"}),
    "get_mappings": frozenset({"pattern"}),
    "get_http_exchanges": frozenset({"path"}),
    "get_http_routes": frozenset({"id", "route"}),
    "get_metrics": frozenset({"name", "key", "values"}),
    "get_data_repositories": frozenset({"beanName", "repositoryInterface"}),
    "get_database_connection_pools": frozenset({"beanName", "poolName"}),
    "get_alembic_migrations": frozenset({"name"}),
    "get_security_logs": frozenset({"principal", "type"}),
    "get_vulnerabilities_report": frozenset({"packageName"}),
    "vulnerabilities_scan": frozenset({"packageName"}),
    "get_database_advisor_report": frozenset({"identity"}),
    "database_advisor_scan": frozenset({"identity"}),
    "dismissed_findings": frozenset({"identity"}),
    "dismissed_rules": frozenset({"dismissed"}),
    "cache_clear": frozenset({"caches"}),
}
_HINTS = tuple(sign.encode() for sign in KEY_SIGNS)  # a body is searched for them faster than it is parsed


def _hidden(value: Any, keep: AbstractSet[str]) -> Any:
    if isinstance(value, str):
        return more(value)
    if isinstance(value, Mapping):
        shown: dict[Any, Any] = {}
        for key, item in cast("Mapping[Any, Any]", value).items():
            name = _hidden(key, keep)
            while name in shown:  # two names that look alike now: both rows stay
                name += " "
            shown[name] = item if key in keep else _hidden(item, keep)
        return shown
    if isinstance(value, list | tuple):
        return [_hidden(item, keep) for item in cast("list[Any]", value)]
    return value


def outgoing(value: Any, masker: Masker, keep: AbstractSet[str] = NOTHING) -> Any:
    """A copy of ``value`` with ``more`` on every text in it, except in the fields named in ``keep``."""
    return _hidden(value, keep) if masker.hides_secrets else value


def outgoing_json(body: bytes, masker: Masker, keep: AbstractSet[str] = NOTHING) -> bytes:
    """``outgoing`` for a rendered JSON body, which is parsed only when it holds a hint."""
    if not masker.hides_secrets or not any(hint in body for hint in _HINTS):
        return body
    shown = _hidden(json.loads(body), keep)
    return json.dumps(shown, ensure_ascii=False, allow_nan=False, separators=(",", ":")).encode()
