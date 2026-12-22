"""An ``IN`` list is folded only after the keyword ``IN``, never after an identifier that ends in ``in``."""

from __future__ import annotations

import pytest

from sharpit.engine.capture.sqlscan import normalize_sql
from sharpit.engine.sqltext import Dialect


# ported: SqlStatementNormalizerTests.collapsesInListsButNotOtherCommaSeparatedPlaceholders
@pytest.mark.parametrize("function", ["check_in", "check$in", "chéin"])
def test_an_identifier_ending_in_in_keeps_its_arguments(function: str) -> None:
    sql = f"select {function}(1, 2) from visits where id in (3, 4)"

    shape = normalize_sql(sql, Dialect.POSTGRESQL)

    assert shape == f"select {function}(?, ?) from visits where id in (?)"
