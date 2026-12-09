"""BootUI wording for security-sinks rows."""

import re

SEEN_ONCE = " Seen in one request so far."
OTHER = (
    "Request input reached more sinks than this table keeps apart; their parameters and"
    " sinks are counted here. Restart the application to see them again."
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
    else:
        fact = (
            f"Request input reached this sink unchanged: the value of {name} appeared in it. "
            "Check that it is validated."
        )
    return fact if confirmed else fact + SEEN_ONCE
