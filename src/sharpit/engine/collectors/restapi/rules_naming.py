"""REST API naming rule checks."""

from __future__ import annotations

from collections.abc import Sequence

from sharpit.engine.collectors.restapi.rules_common import (
    VERB_STANDALONE,
    VERBS,
    Check,
    Violation,
    each,
    shared_describe,
    shared_is_variable,
    shared_route_target,
    shared_segments,
    shared_static,
)
from sharpit.engine.spi import ApiRouteInfo

_ACTIONS = frozenset(
    {
        "accept",
        "activate",
        "add",
        "approve",
        "assign",
        "attach",
        "authorize",
        "calculate",
        "cancel",
        "capture",
        "clone",
        "compute",
        "confirm",
        "create",
        "deactivate",
        "decline",
        "decrement",
        "delete",
        "detach",
        "disable",
        "disconnect",
        "dismiss",
        "duplicate",
        "edit",
        "enable",
        "execute",
        "expire",
        "fetch",
        "finalize",
        "find",
        "force",
        "generate",
        "get",
        "increment",
        "insert",
        "invalidate",
        "mark",
        "migrate",
        "modify",
        "reactivate",
        "recalculate",
        "reconcile",
        "regenerate",
        "reject",
        "remove",
        "reopen",
        "reprocess",
        "rerun",
        "resend",
        "resubmit",
        "resolve",
        "retry",
        "reverse",
        "revoke",
        "rollback",
        "rotate",
        "save",
        "submit",
        "succeed",
        "suspend",
        "terminate",
        "toggle",
        "trigger",
        "unarchive",
        "unassign",
        "uninstall",
        "unlink",
        "unlock",
        "unpublish",
        "unsubscribe",
        "update",
        "upsert",
        "validate",
        "verify",
        "void",
    }
)
_AMBIGUOUS = frozenset(
    {
        "advance",
        "apply",
        "archive",
        "block",
        "charge",
        "check",
        "close",
        "complete",
        "connect",
        "copy",
        "credit",
        "debit",
        "deliver",
        "deploy",
        "download",
        "export",
        "fail",
        "follow",
        "fork",
        "freeze",
        "fund",
        "import",
        "install",
        "lock",
        "merge",
        "move",
        "open",
        "patch",
        "pause",
        "pay",
        "post",
        "preview",
        "process",
        "publish",
        "put",
        "read",
        "redeem",
        "refresh",
        "refund",
        "register",
        "release",
        "rename",
        "renew",
        "reorder",
        "replace",
        "report",
        "request",
        "reset",
        "restart",
        "restore",
        "resume",
        "return",
        "review",
        "run",
        "schedule",
        "search",
        "send",
        "share",
        "start",
        "stop",
        "subscribe",
        "sync",
        "test",
        "transfer",
        "unblock",
        "unfollow",
        "unfreeze",
        "upload",
    }
)
_NOUN_SEGMENTS = frozenset({"add-ons", "add_ons", "addons", "get-started"})
_NOUN_HEADS = frozenset(
    {
        "config",
        "configuration",
        "count",
        "date",
        "details",
        "history",
        "info",
        "job",
        "limit",
        "link",
        "log",
        "mode",
        "option",
        "policy",
        "preview",
        "reason",
        "record",
        "report",
        "request",
        "result",
        "rule",
        "settings",
        "status",
        "summary",
        "task",
        "template",
        "token",
        "type",
        "url",
        "window",
    }
)
_ACTION_METHODS = frozenset({"POST", "PUT", "PATCH"})


def _words(segment: str) -> list[str]:
    words: list[str] = []
    current: list[str] = []
    for index, char in enumerate(segment):
        if char in "_-.~" or char.isspace():
            if current:
                words.append("".join(current))
                current.clear()
            continue
        if char.isupper() and index:
            previous = segment[index - 1]
            next_lower = index + 1 < len(segment) and segment[index + 1].islower()
            if current and (previous.islower() or previous.isdigit() or (previous.isupper() and next_lower)):
                words.append("".join(current))
                current.clear()
        current.append(char.lower())
    if current:
        words.append("".join(current))
    return words


def _legacy_verb_segment(segment: str) -> bool:
    lower = segment.lower()
    if lower in VERB_STANDALONE:
        return True
    return any(lower.startswith(verb) and len(segment) > len(verb) and segment[len(verb)].isupper() for verb in VERBS)


def _action_shaped(method: str, segments: list[str], index: int) -> bool:
    if index != len(segments) - 1 or index == 0 or method not in _ACTION_METHODS:
        return False
    if shared_is_variable(segments[index - 1]):
        return True
    return method == "POST" and any(shared_is_variable(segment) for segment in segments[: index - 1])


def _noun_headed(words: list[str]) -> bool:
    last = words[-1]
    plural = len(last) > 3 and last.endswith("s") and not last.endswith(("ss", "us"))
    return plural or last in _NOUN_HEADS


def _configured(segment: str, extra_action_words: Sequence[str], ignored_words: Sequence[str]) -> bool | None:
    """The configured judgment for a segment; None when neither list decides."""
    words = _words(segment)
    names = {segment.lower(), words[0] if words else segment.lower()}
    if not names.isdisjoint(ignored_words):
        return False
    return True if not names.isdisjoint(extra_action_words) else None


def _is_action(
    method: str, segments: list[str], index: int, extra_action_words: Sequence[str], ignored_words: Sequence[str]
) -> bool:
    segment = segments[index]
    configured = _configured(segment, extra_action_words, ignored_words)
    if configured is not None:
        return configured
    if _legacy_verb_segment(segment):
        return True
    words = _words(segment)
    if segment.lower() in _NOUN_SEGMENTS or not words:
        return False
    lead = words[0]
    if lead in _ACTIONS:
        return len(words) == 1 or not _noun_headed(words) or _action_shaped(method, segments, index)
    if lead not in _AMBIGUOUS:
        return False
    if _action_shaped(method, segments, index):
        return True
    return method == "POST" and index == len(segments) - 1 and len(words) > 1 and not _noun_headed(words)


def _name001(
    route: ApiRouteInfo, extra_action_words: Sequence[str] = (), ignored_words: Sequence[str] = ()
) -> str | None:
    segments = shared_segments(route.path)
    methods = tuple(method.upper() for method in route.methods) or ("ANY",)
    for index, segment in enumerate(segments):
        if not shared_is_variable(segment) and any(
            _is_action(method, segments, index, extra_action_words, ignored_words) for method in methods
        ):
            return f"verb-like path segment '{segment}'"
    return None


def check_name001(
    routes: Sequence[ApiRouteInfo], extra_action_words: Sequence[str], ignored_words: Sequence[str]
) -> list[Violation]:
    findings: list[Violation] = []
    for route in routes:
        suffix = _name001(route, extra_action_words, ignored_words)
        if suffix is not None:
            findings.append(Violation(shared_route_target(route), shared_describe(route, suffix)))
    return findings


def _name003(route: ApiRouteInfo) -> str | None:
    for segment in shared_static(route.path):
        if segment != segment.lower() or "_" in segment:
            return f"segment '{segment}' is not lowercase kebab-case"
    return None


CHECKS: dict[str, Check] = {"RAPI-NAME-003": each(_name003)}
