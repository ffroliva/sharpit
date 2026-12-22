"""BootUI wording for security-sinks rows."""

import re

from sharpit.engine.sensors.sinks.checks import KINDS, LIBRARY, UNKNOWN, WEAK_DIGEST, XML_PARSER

SEEN_ONCE = " Seen in one request so far."
OTHER = (
    "Request input reached more sinks than this table keeps apart; their parameters and"
    " sinks are counted here. Restart the application to see them again."
)
OTHER_CHECKS = (
    "More security checks were seen than this table keeps apart; they are counted here."
    " Clear the recording to see them again."
)
_ARGUMENT = re.compile(r"^(.*), argument (\d+)$")


def _command(name: str) -> str:
    return "the executable" if name.startswith("(") else f"`{name}`"


def _sql_fact(name: str, location: str | None) -> str:
    if location == "outside a literal":
        return (
            f"Request input reached this SQL text unchanged: the value of {name} appeared outside a "
            "literal, where a column, a keyword, or an operator stands. Check that it is chosen from a "
            "fixed list."
        )
    if location == "inside a literal":
        return (
            f"Request input reached this SQL text unchanged: the value of {name} appeared inside a "
            "literal. Check that it is bound as a parameter or escaped."
        )
    return (
        f"Request input reached this SQL text unchanged: the value of {name} appeared in it. Check "
        "that it is bound as a parameter, escaped, or chosen from a fixed list."
    )


def _command_fact(name: str, target: str | None) -> str:
    argument = _ARGUMENT.fullmatch(target) if target is not None else None
    if argument is not None:
        return (
            f"Request input reached this command unchanged: the value of {name} appeared in argument "
            f"{argument.group(2)} of {_command(argument.group(1))}. Check that it is validated."
        )
    return (
        f"Request input reached this command unchanged: the value of {name} appeared in it. Check that it is validated."
    )


def detail(kind: str, parameter: str | None, target: str | None, confirmed: bool, location: str | None = None) -> str:
    """Describe an observation without asserting that it is a vulnerability."""
    name = f"`{parameter if parameter is not None else 'a parameter'}`"
    if kind == "SQL text":
        fact = _sql_fact(name, location)
    elif kind == "command":
        fact = _command_fact(name, target)
    elif kind == "file path":
        fact = (
            f"Request input reached this file path unchanged: the value of {name} appeared in it. "
            "Check that it is validated and cannot leave its directory."
        )
    elif kind == "outbound URL":
        fact = (
            f"Request input reached this outbound URL unchanged: the value of {name} appeared in it. "
            "Check that it is validated or encoded, and cannot change the host."
        )
    elif kind == "expression":
        fact = (
            f"Request input reached this expression unchanged: the value of {name} appeared in it. "
            "Check that untrusted input is bound as a variable rather than parsed as expression text."
        )
    elif kind == "template":
        fact = (
            f"Request input reached this dynamic template unchanged: the value of {name} appeared in it. "
            "Check that untrusted input is passed into the template's context rather than parsed as template syntax."
        )
    else:
        fact = (
            f"Request input reached this sink unchanged: the value of {name} appeared in it. "
            "Check that it is validated."
        )
    return fact if confirmed else fact + SEEN_ONCE


def is_check(kind: str) -> bool:
    """Whether a security-sinks row's kind is a security check's: it names no request parameter."""
    return kind in KINDS


def check_detail(kind: str, target: str, call_site: str | None, origin: str | None, location: str | None) -> str:
    """Describe a check row: what was asked for and by whom, never that it is a vulnerability."""
    library = origin == LIBRARY
    who = "application code"
    at = "" if call_site is None else f" at `{call_site}`"
    if library:
        who = f"library code {'(frame not kept)' if location is None else f'`{location}`'}"
        at = " (no application frame on the stack)" if call_site is None else f" for application frame `{call_site}`"
    elif origin == UNKNOWN:
        who = f"a caller no longer on the stack{'' if location is None else f', through `{location}`'}"
        at = "," if kind == XML_PARSER else ""
    if kind == XML_PARSER:
        return (
            f"{who[0].upper()}{who[1:]}{at} created an XML parser from {target} without disabling DOCTYPE declarations"
            " or external entity resolution. Disable external entities and DTDs when parsing untrusted XML."
        )
    check = (
        "MD5 and SHA-1 remain fine for checksums and ETags; check that this one protects no password, signature,"
        " or token."
        if kind == WEAK_DIGEST
        else "Check that it protects nothing that matters; AES-GCM is the usual choice."
    )
    return f"Weak algorithm {target} requested by {who}{at}. {check}"


def row_detail(
    kind: str,
    parameter: str | None,
    target: str,
    *,
    other: bool,
    confirmed: bool,
    call_site: str | None,
    origin: str | None,
    location: str | None,
) -> str:
    """The sentence of one security-sinks row, whichever half of the sensor recorded it."""
    if is_check(kind):
        return OTHER_CHECKS if other else check_detail(kind, target, call_site, origin, location)
    return OTHER if other else detail(kind, parameter, target, confirmed, location)
