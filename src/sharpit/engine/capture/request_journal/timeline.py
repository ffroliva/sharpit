"""Timeline and authorization item projection for request journal profiles."""

from __future__ import annotations

from collections.abc import Iterable, Mapping
from typing import Any, cast

from sharpit.engine.capture.request_journal.dto import (
    MAX_AUTHORIZATIONS,
    event_epoch_ms,
    int_or,
    int_or_none,
    is_sql_executed,
    text_or_none,
    truncate_summary,
)
from sharpit.engine.masking import Masker


def _authorization_summary(decision: Mapping[str, object]) -> str:
    outcome = "granted" if decision.get("granted") else "denied"
    subject = text_or_none(decision.get("subject"))
    if subject and subject.strip():
        return f"Method authorization {outcome}: {subject}"
    prefix = "Request authorization " if decision.get("target") == "REQUEST" else "Method authorization "
    return prefix + outcome


def _authorization_detail(decision: Mapping[str, object], masker: Masker) -> str:
    auth = text_or_none(decision.get("authentication")) or "UNKNOWN"
    authorities = int_or(decision.get("authorities"), 0)
    parts = [auth]
    if authorities > 0:
        parts[0] += f" ({authorities} {'authority' if authorities == 1 else 'authorities'})"
    raw_rule = text_or_none(decision.get("rule"))
    rule = masker.mask_text(raw_rule) if raw_rule and raw_rule.strip() else None
    if rule:
        parts.append(rule)
    return " · ".join(parts)


def select_authorizations(
    children: list[tuple[int, dict[str, object]]],
    request_start: int,
    masker: Masker,
    notes: list[str],
) -> tuple[list[dict[str, Any]], set[int]]:
    """Select bounded authorization decisions (retaining denials first) and return their DTOs and sequence ids."""
    entries = [(seq, ev) for seq, ev in children if ev.get("source") == "authorization"]
    if not entries:
        return [], set()
    entries.sort(key=lambda pair: (event_epoch_ms(pair[1]) or 0, pair[0]))
    total = len(entries)
    if total <= MAX_AUTHORIZATIONS:
        chosen = entries
    else:
        chosen = [(s, e) for s, e in entries if not e.get("granted")][:MAX_AUTHORIZATIONS]
        for s, e in entries:
            if len(chosen) >= MAX_AUTHORIZATIONS:
                break
            if e.get("granted"):
                chosen.append((s, e))
        chosen.sort(key=lambda pair: (event_epoch_ms(pair[1]) or 0, pair[0]))
        prioritized = any(chosen[i][0] != entries[i][0] for i in range(len(chosen)))
        notes.append(
            f"Showing {MAX_AUTHORIZATIONS} of {total} authorization decisions (denied decisions retained first)."
            if prioritized
            else f"Showing the first {MAX_AUTHORIZATIONS} of {total} authorization decisions."
        )
    decisions = [
        {
            "target": ev.get("target"),
            "subject": ev.get("subject"),
            "rule": masker.mask_text(rule) if isinstance((rule := ev.get("rule")), str) and rule.strip() else None,
            "authentication": ev.get("authentication"),
            "granted": bool(ev.get("granted")),
            "authorities": int_or(ev.get("authorities"), 0),
            "offsetMillis": (event_epoch_ms(ev) or request_start) - request_start,
            "durationMicros": None if (dn := int_or(ev.get("durationNanos"), -1)) <= 0 else dn // 1_000,
        }
        for _, ev in chosen
    ]
    return decisions, {s for s, _ in chosen}


LENGTH_LIMITS = frozenset({"length", "max_tokens"})  # the AI finish reasons of a length-limited call


def sql_severity(event: Mapping[str, object]) -> str:
    """A SQL event's severity: ERROR when it failed, SLOW when its producer flagged it, else OK."""
    return "ERROR" if event.get("failed") else "SLOW" if event.get("failedOrSlow") else "OK"


def ai_severity(event: Mapping[str, object]) -> str:
    """An AI call's severity: ERROR when it failed, WARN when its output was cut at the length limit, else OK."""
    finish = text_or_none(event.get("finishReason"))
    length_limited = bool(event.get("lengthLimited")) or (finish is not None and finish.lower() in LENGTH_LIMITS)
    return "ERROR" if event.get("failed") else "WARN" if length_limited else "OK"


def log_severity(event: Mapping[str, object]) -> str:
    """A log event's severity: ERROR at level ERROR (any case), else WARN."""
    return "ERROR" if str(event.get("level") or "").upper() == "ERROR" else "WARN"


def mail_severity(event: Mapping[str, object]) -> str:
    """A mail event's severity: WARN when a dev trap kept it from being sent (an absent flag means sent), else OK."""
    return "OK" if bool(event.get("sent", True)) else "WARN"


def _sql_item(
    event: Mapping[str, object], offset_ms: int, dur_micros: int | None, thread: str | None, thread_kind: str | None
) -> dict[str, Any]:
    executed = is_sql_executed(event)
    raw_sql = text_or_none(event.get("sql")) or ""
    label = truncate_summary(" ".join(raw_sql.split()))
    if executed:
        detail = text_or_none(event.get("dataSource"))
    elif event.get("provenance") == "PREPARATION":
        detail = "SQL preparation; execution not observed"
    else:
        detail = "SQL capture; execution unverified"
    return {
        "source": "sql",
        "label": label,
        "detail": detail,
        "offsetMillis": offset_ms,
        "durationMicros": dur_micros if executed else None,
        "severity": sql_severity(event),
        "thread": thread,
        "threadKind": thread_kind,
    }


def _ai_item(
    event: Mapping[str, object], offset_ms: int, dur_micros: int | None, thread: str | None, thread_kind: str | None
) -> dict[str, Any]:
    op = text_or_none(event.get("operation")) or "AI call"
    model = text_or_none(event.get("model"))
    provider = text_or_none(event.get("provider"))
    label = (
        op
        + (f" {model}" if model and model.strip() else "")
        + (f" ({provider})" if provider and provider.strip() else "")
    )
    details: list[str] = []
    if (inp := int_or_none(event.get("inputTokens"))) is not None:
        details.append(f"{inp} input tokens")
    if (out := int_or_none(event.get("outputTokens"))) is not None:
        details.append(f"{out} output tokens")
    if (finish := text_or_none(event.get("finishReason"))) and finish.strip():
        details.append(f"finish {finish}")
    return {
        "source": "ai",
        "label": label,
        "detail": " · ".join(details) if details else None,
        "offsetMillis": offset_ms,
        "durationMicros": dur_micros,
        "severity": ai_severity(event),
        "thread": thread,
        "threadKind": thread_kind,
    }


def _tx_detail(event: Mapping[str, object]) -> str:
    begun = event.get("begun", True)
    base = "begin failed" if not begun else "rolled back" if event.get("rolledBack") else "committed"
    parts = [base + (" (rollback-only)" if event.get("rollbackOnly") else "")]
    if event.get("readOnly"):
        parts.append("read-only")
    prop = text_or_none(event.get("propagation"))
    if prop and prop != "REQUIRED":
        parts.append(prop)
    if iso := text_or_none(event.get("isolation")):
        parts.append(iso)
    if fail := text_or_none(event.get("failureClass")):
        parts.append(fail.rsplit(".", maxsplit=1)[-1])
    return " · ".join(parts)


def timeline_item(event: Mapping[str, object], request_start: int, masker: Masker) -> dict[str, Any] | None:
    """Convert a child journal event into a ``RequestTimelineItemDto`` dict, or ``None`` if unrendered."""
    source = event.get("source")
    if not isinstance(source, str):
        return None
    event_ms = event_epoch_ms(event)
    offset_ms = 0 if event_ms is None else event_ms - request_start
    dur_nanos = int_or(event.get("durationNanos"), -1)
    dur_micros = None if dur_nanos < 0 else dur_nanos // 1_000
    thread = text_or_none(event.get("thread"))
    thread_kind = text_or_none(event.get("threadKind"))
    if source == "sql":
        return _sql_item(event, offset_ms, dur_micros, thread, thread_kind)
    if source == "connection":
        ds = text_or_none(event.get("dataSource"))
        stmts = int_or(event.get("statements"), 0)
        wait_us = int_or(event.get("waitNanos"), 0) // 1_000
        return {
            "source": "connection",
            "label": "Connection held" + ("" if ds is None else f" from {ds}"),
            "detail": f"waited {wait_us} µs, {stmts} {'statement' if stmts == 1 else 'statements'}",
            "offsetMillis": offset_ms,
            "durationMicros": dur_micros,
            "severity": "OK",
            "thread": thread,
            "threadKind": thread_kind,
        }
    if source == "authorization":
        return {
            "source": "authorization",
            "label": _authorization_summary(event),
            "detail": _authorization_detail(event, masker),
            "offsetMillis": offset_ms,
            "durationMicros": None if dur_nanos <= 0 else dur_micros,
            "severity": "OK" if event.get("granted") else "WARN",
            "thread": thread,
            "threadKind": thread_kind,
        }
    if source == "ai":
        return _ai_item(event, offset_ms, dur_micros, thread, thread_kind)
    return _other_timeline_item(source, event, offset_ms, dur_micros, thread, thread_kind)


def _other_timeline_item(
    source: str,
    event: Mapping[str, object],
    offset_ms: int,
    dur_micros: int | None,
    thread: str | None,
    thread_kind: str | None,
) -> dict[str, Any] | None:
    if source == "exception":
        return {
            "source": "exception",
            "label": text_or_none(event.get("exceptionClass")) or "Exception",
            "detail": None,
            "offsetMillis": offset_ms,
            "durationMicros": None,
            "severity": "ERROR",
            "thread": thread,
            "threadKind": thread_kind,
        }
    if source == "log":
        logger_name = text_or_none(event.get("logger"))
        exc_cls = text_or_none(event.get("exceptionClass"))
        detail = f"{logger_name} · {exc_cls}" if logger_name and exc_cls else logger_name or exc_cls
        return {
            "source": "log",
            "label": truncate_summary(text_or_none(event.get("template")) or ""),
            "detail": detail,
            "offsetMillis": offset_ms,
            "durationMicros": None,
            "severity": log_severity(event),
            "thread": thread,
            "threadKind": thread_kind,
        }
    if source == "mail":
        rec = int_or(event.get("recipients"), 0)
        att = int_or(event.get("attachments"), 0)
        att_txt = None if att == 0 else f"{att} {'attachment' if att == 1 else 'attachments'}"
        sent = bool(event.get("sent", True))
        detail = att_txt if sent else (f"{att_txt} · dev-trap: not sent" if att_txt else "dev-trap: not sent")
        return {
            "source": "mail",
            "label": f"Email to {rec} {'recipient' if rec == 1 else 'recipients'}",
            "detail": detail,
            "offsetMillis": offset_ms,
            "durationMicros": None,
            "severity": mail_severity(event),
            "thread": thread,
            "threadKind": thread_kind,
        }
    return _extra_timeline_item(source, event, offset_ms, dur_micros, thread, thread_kind)


def _extra_timeline_item(
    source: str,
    event: Mapping[str, object],
    offset_ms: int,
    dur_micros: int | None,
    thread: str | None,
    thread_kind: str | None,
) -> dict[str, Any] | None:
    if source == "transaction":
        begun = bool(event.get("begun", True))
        sev = "ERROR" if not begun else "WARN" if event.get("rolledBack") else "OK"
        return {
            "source": "transaction",
            "label": text_or_none(event.get("method")) or "Transaction",
            "detail": _tx_detail(event),
            "offsetMillis": offset_ms,
            "durationMicros": dur_micros,
            "severity": sev,
            "thread": thread,
            "threadKind": thread_kind,
        }
    if source == "cache":
        op = text_or_none(event.get("operation")) or ""
        name = text_or_none(event.get("cacheName")) or ""
        return {
            "source": "cache",
            "label": f"{op} {name}".strip(),
            "detail": None,
            "offsetMillis": offset_ms,
            "durationMicros": None,
            "severity": "WARN" if op.upper() == "MISS" else "OK",
            "thread": thread,
            "threadKind": thread_kind,
        }
    if source == "rest-client":
        status = int_or_none(event.get("status"))
        failed = bool(event.get("failed"))
        outcome = "failed" if failed or status is None else str(status)
        method = text_or_none(event.get("method")) or ""
        authority = text_or_none(event.get("authority")) or ""
        path = text_or_none(event.get("path")) or ""
        summary = f"{method} {authority}{path} → {outcome}".strip()
        sev = (
            "ERROR"
            if failed or (status is not None and status >= 500)
            else "WARN"
            if status is not None and status >= 400
            else "SLOW"
            if event.get("failedOrSlow")
            else "OK"
        )
        return {
            "source": "rest-client",
            "label": summary,
            "detail": text_or_none(event.get("clientType")),
            "offsetMillis": offset_ms,
            "durationMicros": dur_micros,
            "severity": sev,
            "thread": thread,
            "threadKind": thread_kind,
        }
    if source == "messaging":
        sent = bool(event.get("sent"))
        return {
            "source": "messaging",
            "label": f"{'→ ' if sent else '← '}{text_or_none(event.get('destination')) or ''}".strip(),
            "detail": text_or_none(event.get("broker")),
            "offsetMillis": offset_ms,
            "durationMicros": None if sent else dur_micros,
            "severity": "ERROR" if event.get("failed") else "OK",
            "thread": thread,
            "threadKind": thread_kind,
        }
    if source == "websocket":
        inbound = bool(event.get("inbound"))
        dest = text_or_none(event.get("destination")) or text_or_none(event.get("kind")) or "message"
        ep = text_or_none(event.get("endpoint"))
        return {
            "source": "websocket",
            "label": f"{'← ' if inbound else '→ '}{dest}",
            "detail": "websocket" if ep is None else f"websocket {ep}",
            "offsetMillis": offset_ms,
            "durationMicros": dur_micros,
            "severity": "ERROR" if event.get("failed") else "OK",
            "thread": thread,
            "threadKind": thread_kind,
        }
    return None


def orm_flushes(event: Mapping[str, object], request_start: int) -> list[dict[str, Any]]:
    """Expand ``flushTimeline`` entries on an ORM event into timeline items."""
    raw_flushes = event.get("flushTimeline")
    if not isinstance(raw_flushes, list | tuple):
        return []
    event_ms = event_epoch_ms(event) or request_start
    thread = text_or_none(event.get("thread"))
    thread_kind = text_or_none(event.get("threadKind"))
    items: list[dict[str, Any]] = []
    for raw_flush in cast("Iterable[object]", raw_flushes):
        if not isinstance(raw_flush, Mapping):
            continue
        flush = cast("Mapping[str, object]", raw_flush)
        auto = bool(flush.get("auto"))
        entities = int_or(flush.get("entities"), 0)
        items.append(
            {
                "source": "orm",
                "label": "Auto-flush before a query" if auto else "Flush",
                "detail": f"{entities} {'entity' if entities == 1 else 'entities'} in context",
                "offsetMillis": event_ms + int_or(flush.get("offsetNanos"), 0) // 1_000_000 - request_start,
                "durationMicros": int_or(flush.get("durationNanos"), 0) // 1_000,
                "severity": "WARN" if auto else "OK",
                "thread": thread,
                "threadKind": thread_kind,
            }
        )
    return items


def sql_start_nanos(event: Mapping[str, object]) -> int | None:
    """Monotonic execution start nanos for SQL timeline tie-breaking."""
    if event.get("source") != "sql":
        return None
    completed = int_or_none(event.get("completedNanos"))
    duration = int_or_none(event.get("durationNanos"))
    if completed is None or duration is None or completed < 0 or duration < 0:
        return None
    return completed - duration


def compare_timed(left: tuple[dict[str, Any], int, int | None], right: tuple[dict[str, Any], int, int | None]) -> int:
    """Order timeline items by offset, then SQL monotonic start nanos, then journal sequence."""
    lo, ro = left[0]["offsetMillis"], right[0]["offsetMillis"]
    if lo != ro:
        return -1 if lo < ro else 1
    ls, rs = left[2], right[2]
    if ls is not None and rs is not None and ls != rs:
        return -1 if ls < rs else 1
    return -1 if left[1] < right[1] else (1 if left[1] > right[1] else 0)
