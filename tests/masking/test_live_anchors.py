"""Every planted build of the live oracle still finds its line, offline: a vanished anchor fails here, with no server.

The live suite runs only on a box with servers, so a refactor that rewrites a planted line (Task 29 rewrote the
PostgreSQL backslash cut) would otherwise surface only there, as a control that "survives" for the wrong reason.
"""

# derived: Task 29 live gate, test_oracle_control[scs_off_no_cut]; no BootUI source

from __future__ import annotations

import json
import subprocess
from pathlib import Path
from types import SimpleNamespace

import pytest

pytest.importorskip("sqlalchemy")

from tests.live import oracle
from tests.live import test_server_oracle as live
from tests.live.conftest import LiveServer
from tests.masking.test_gates_bite import LEXER_MODULE, Mutant

PACKAGE = Path(__file__).resolve().parents[2] / "src" / "sharpit"
LEXER = Path(*LEXER_MODULE.split(".")[1:]).with_suffix(".py")
PLANTS: dict[str, Mutant] = {
    **{name: value for name, value in vars(live).items() if isinstance(value, Mutant)},
    **{f"CONTROLS[{name}]": mutant for name, (_, _, mutant) in live.CONTROLS.items()},
}


def test_the_live_suite_has_plants() -> None:
    assert len(PLANTS) >= 8


@pytest.mark.parametrize("name", PLANTS)
def test_every_live_plant_finds_its_line_once(name: str) -> None:
    mutant = PLANTS[name]
    target = PACKAGE / (Path(mutant.module) if mutant.module else LEXER)
    assert target.read_text(encoding="utf-8").count(mutant.anchor) == 1, f"{name}: {mutant.anchor!r} in {target}"


# the statement runs on SQLite under an engine that names MySQL: what reaches the recorder is the wiring's reading
_PROBE = """
import sqlalchemy as sa
from fastapi import FastAPI
from sharpit import install

engine = sa.create_engine("sqlite://")
engine.dialect.name = "mysql"
handle = install(FastAPI(), enabled="ON", show_banner=False, sql_trace_sqlite3_enabled=False, engines=[engine])
with engine.connect() as conn:
    conn.exec_driver_sql("SELECT 1")
print(handle.context.capture.sql_trace.rows()[-1]["shape"].dialect.name)
handle.uninstall_capture()
"""


def test_the_wrong_wired_plant_reaches_the_recorder(tmp_path: Path) -> None:
    """``test_a_wrong_wired_dialect_fails_the_oracle`` proves something only if its plant changes the reading the
    recorder uses. Task 29 made a conflict hide whole, so a plant that only makes the event disagree with its engine
    leaks nothing and the live control cannot bite."""
    import os
    import sys

    from tests.masking.test_gates_bite import _mutate, _scratch_copy  # pyright: ignore[reportPrivateUsage]

    _mutate(_scratch_copy(tmp_path), live.WRONG_WIRED)
    env = {
        **os.environ,
        "PYTHONPATH": str(tmp_path / "src"),
        "PYTHONDONTWRITEBYTECODE": "1",
        "SHARPIT_STATE_DIR": str(tmp_path / "state"),
    }
    done = subprocess.run(
        [sys.executable, "-c", _PROBE], env=env, capture_output=True, text=True, check=False, timeout=120
    )
    assert done.returncode == 0, done.stderr[-2000:]
    assert done.stdout.strip().splitlines()[-1] == "POSTGRESQL"


def test_the_real_build_drives_only_the_rows_the_plant_leaked(tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> None:
    """The cost pin of a control: a leg is over a thousand rows, and a row the plant keeps hidden decides nothing."""
    server = LiveServer("sqlite://", "sqlite", "", "sqlite")
    gained, red_already = (row.text for row in oracle.rows_for("sqlite", "")[:2])
    driven: list[str] = []

    def drive(_server: LiveServer, _session: str, text: str) -> SimpleNamespace:
        driven.append(text)
        return SimpleNamespace(leaks=lambda _marker: text == red_already)

    planted = subprocess.CompletedProcess([], 0, json.dumps([gained, red_already]), "")
    monkeypatch.setattr(subprocess, "run", lambda *_args, **_kwargs: planted)
    monkeypatch.setattr(oracle, "drive", drive)
    assert live._gained(server, "", live.NEVER_ESCAPES, tmp_path) == {gained}  # pyright: ignore[reportPrivateUsage]
    assert sorted(driven) == sorted([gained, red_already])
