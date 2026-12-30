"""The ``sql`` journal event's ``rowCount`` against a real driver: exact when it buffers, unknown when it streams."""

from __future__ import annotations

from collections.abc import Callable
from typing import Any

import pytest
from sqlalchemy import create_engine, text
from tests.live.conftest import LiveServer

from fastapi import FastAPI
from sharpit import install

pytestmark = [pytest.mark.live, pytest.mark.needs_sqlalchemy]

# seven rows on every server, with no table to create
SEVEN = "select 1 as n" + " union all select 1" * 6


@pytest.mark.parametrize("key", ["postgresql", "mysql84"])
def test_row_count_is_exact_when_buffered_and_unknown_when_streamed(
    key: str, live_servers: Callable[[str], LiveServer]
) -> None:
    engine = create_engine(live_servers(key).url)
    handle = install(
        FastAPI(), enabled="ON", show_banner=False, config_scan=False, engines=[engine],
        runtime_journal_sources=("sql",),
    )  # fmt: skip
    try:
        with engine.connect() as connection:
            buffered = connection.execute(text(SEVEN)).first()  # the host reads one row of the seven
            streamed = connection.execution_options(stream_results=True).execute(text(SEVEN)).all()
        journal: Any = handle.context.capture.journal
        counts = [r["rowCount"] for r in journal.records("sql") if "union all" in str(r["sql"])]
        affected = [r["affectedRows"] for r in handle.context.capture.sql_trace.rows() if "union all" in r["sql"]]
    finally:
        handle.uninstall_capture()
        engine.dispose()
    assert buffered is not None
    assert len(streamed) == 7
    assert counts == [7, None]
    assert affected == [7, None]
