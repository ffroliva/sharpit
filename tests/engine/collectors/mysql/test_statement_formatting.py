"""Every MySQL statement must survive the driver's %-formatting, which the fake connection does not apply."""

import pytest

from sharpit.engine.collectors.mysql import queries

STATEMENTS = sorted(name for name, value in vars(queries).items() if name.endswith("_SQL") and isinstance(value, str))


def _formats(sql: str) -> bool:
    values = ("x",) * sql.replace("%%", "").count("%s")
    try:
        sql % values
    except (TypeError, ValueError):
        return False
    return True


@pytest.mark.parametrize("name", STATEMENTS)
def test_statement_survives_percent_formatting(name: str) -> None:
    assert _formats(getattr(queries, name)), f"{name} has an unescaped '%'"
