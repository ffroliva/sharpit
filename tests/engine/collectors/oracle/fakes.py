"""A SQLAlchemy-shaped Oracle connection for the collectors, without I/O. Rows are given per statement."""

from __future__ import annotations

from collections.abc import Iterator, Mapping, Sequence
from types import SimpleNamespace
from typing import Any

from sharpit.engine.collectors.oracle.common import State
from sharpit.engine.collectors.oracle.limits import RowLimits
from sharpit.engine.dbread import ReadBudget
from sharpit.engine.masking import Exposure, Masker


def oracle_error(full_code: str) -> Exception:
    """The error SQLAlchemy raises: python-oracledb's stands in ``orig``, and its ``code`` is 0 for ``DPY-`` errors."""
    number = int(full_code[4:]) if full_code.startswith("ORA-") else 0
    error = Exception(f"{full_code}: driver text with scott/tiger@db in it [SQL: SELECT secret]")
    error.orig = Exception(SimpleNamespace(full_code=full_code, code=number))  # type: ignore[attr-defined]
    return error


def undecodable(raw: str) -> UnicodeDecodeError:
    """What Python raises for a text that ends inside a character; the error holds the whole text."""
    data = raw.encode() + "é".encode()[:1]
    return UnicodeDecodeError("utf-8", data, len(data) - 1, len(data), "unexpected end of data")


class FakeResult:
    """A row that is an error is raised when it is fetched."""

    def __init__(self, columns: Sequence[str], rows: Sequence[Sequence[Any] | Exception]) -> None:
        self.columns, self.rows, self.closed = columns, rows, False

    def __enter__(self) -> FakeResult:
        return self

    def __exit__(self, *_exc: object) -> None:
        self.closed = True

    def keys(self) -> Sequence[str]:
        return self.columns

    def __iter__(self) -> Iterator[Sequence[Any]]:
        for row in self.rows:
            if isinstance(row, Exception):
                raise row
            yield row


class FakeOracleConnection:
    """``answers`` maps a statement to its error, or to its columns and rows; no answer is an empty result."""

    def __init__(
        self, answers: Mapping[str, Exception | tuple[Sequence[str], Sequence[Sequence[Any] | Exception]]]
    ) -> None:
        self.answers = answers
        self.sent: list[tuple[str, dict[str, Any]]] = []
        self.results: list[FakeResult] = []
        self.invalidated = False

    def exec_driver_sql(self, sql: str, parameters: dict[str, Any]) -> FakeResult:
        self.sent.append((sql, parameters))
        answer = self.answers.get(sql, ((), ()))
        if isinstance(answer, Exception):
            raise answer
        self.results.append(FakeResult(*answer))
        return self.results[-1]


class Ticks:
    """A clock that stands still for ``free`` looks and is past every deadline after them."""

    def __init__(self, free: int) -> None:
        self.free = free

    def __call__(self) -> float:
        self.free -= 1
        return 0.0 if self.free >= 0 else 100.0


def budget(free_looks: int = 1_000_000) -> ReadBudget:
    return ReadBudget(15.0, Ticks(free_looks))


def state(conn: Any = None, **options: Any) -> State:
    defaults: dict[str, Any] = {
        "budget": budget(),
        "limits": RowLimits(),
        "masker": Masker(Exposure.MASKED, True),
        "exposure": Exposure.MASKED,
        "name": "orders",
        "context": {
            "current_schema": "APP",
            "session_user": "APP",
            "con_id": "3",
            "con_name": "FREEPDB1",
            "service_name": "freepdb1",
            "sid": 42,
        },
    }
    return State(conn or FakeOracleConnection({}), **(defaults | options))
