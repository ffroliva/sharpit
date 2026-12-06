"""Live Activity query parser (port of BootUI ``McpAgentViews.ActivityFilter``)."""

from __future__ import annotations

from dataclasses import dataclass

# BootUI McpAgentViews.ACTIVITY_TYPES (v2.6.0)
ACTIVITY_TYPES = frozenset(
    {
        "AI",
        "APP_EVENT",
        "ASYNC",
        "BULKHEAD",
        "CACHE",
        "CIRCUIT_BREAKER",
        "EXCEPTION",
        "FALLBACK",
        "FAULT_TOLERANCE",
        "LOG",
        "MAIL",
        "MARKER",
        "MESSAGING",
        "ORM",
        "RATE_LIMITER",
        "REQUEST",
        "REST_CLIENT",
        "RETRY",
        "SCHEDULED",
        "SECURITY",
        "SQL",
        "TIME_LIMITER",
        "TRANSACTION",
        "WEBSOCKET",
    }
)

ACTIVITY_SEVERITIES = frozenset({"OK", "SLOW", "WARN", "ERROR"})
QUALIFIER_NAMES = frozenset({"namespace", "application", "run", "instance", "route"})


def _parse_qualifier(word: str) -> tuple[str, str] | None:
    separator = word.find(":")
    if separator <= 0 or separator == len(word) - 1:
        return None
    key = word[:separator].lower()
    if key not in QUALIFIER_NAMES:
        return None
    return key, word[separator + 1 :]


@dataclass(frozen=True)
class ActivityFilter:
    """Parsed ``get_live_activity`` query: optional type, severity, scope qualifiers, and free text."""

    type: str | None = None
    severity: str | None = None
    text: str | None = None
    namespace: str | None = None
    application: str | None = None
    run: str | None = None
    instance: str | None = None
    route: str | None = None

    @property
    def instance_id(self) -> str | None:
        return self.instance

    @classmethod
    def of(cls, query: str | None) -> ActivityFilter:
        """Read type, severity, scope qualifiers, and free text from one query."""
        if query is None or not query.strip():
            return cls()
        type_name: str | None = None
        severity: str | None = None
        qualifiers: dict[str, str] = {}
        text: list[str] = []
        for word in query.strip().split():
            parsed = _parse_qualifier(word)
            if parsed is not None:
                qualifiers[parsed[0]] = parsed[1]
                continue
            upper = word.upper().replace("-", "_")
            if type_name is None and upper in ACTIVITY_TYPES:
                type_name = upper
            elif severity is None and upper in ACTIVITY_SEVERITIES:
                severity = upper
            else:
                text.append(word)
        return cls(
            type=type_name,
            severity=severity,
            text=" ".join(text) if text else None,
            namespace=qualifiers.get("namespace"),
            application=qualifiers.get("application"),
            run=qualifiers.get("run"),
            instance=qualifiers.get("instance"),
            route=qualifiers.get("route"),
        )
