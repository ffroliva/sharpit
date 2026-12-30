"""# derived: BootUI has no dialect resolver; these rows pin the architecture design's §6 decision rules."""

from __future__ import annotations

from collections.abc import Callable, Iterator
from functools import cache
from pathlib import Path
from typing import Any

import pytest

pytest.importorskip("sqlalchemy")

from tests.masking import resolver_plants
from tests.masking.scratch_tree import plant_fails, run_node, shared_copy, stop_worker, worker_of

from sharpit.engine.masking import MASK, Exposure, Masker
from sharpit.engine.sqltext import Dialect, resolve, statement_text


@pytest.mark.parametrize("row_name", resolver_plants.A12_ROWS, ids=resolver_plants.A12_ROWS)
def test_a12_row(row_name: str) -> None:
    row = resolver_plants.A12_ROWS[row_name]
    for case in row.build():
        assert resolve(*case) is row.wanted


@pytest.fixture(scope="module")
def scratch_sharpit(tmp_path_factory: pytest.TempPathFactory) -> Iterator[Path]:
    package = Path(resolve.__globals__["__file__"]).resolve().parents[2]
    with shared_copy(package, tmp_path_factory.mktemp("sharpit_a12") / "src" / "sharpit") as copy:
        yield copy


@pytest.mark.parametrize("row_name", resolver_plants.A12_ROWS, ids=resolver_plants.A12_ROWS)
def test_each_plant_fails_its_row(row_name: str, scratch_sharpit: Path) -> None:
    node = f"tests/masking/test_a12_resolver.py::test_a12_row[{row_name}]"
    plant_fails(scratch_sharpit, node, *resolver_plants.A12_ROWS[row_name].plant)


def test_the_unseen_database_limit_is_pinned() -> None:
    # Owner's word item 1 remains open: a span without db.system uses the sole application family.
    assert resolver_plants.unseen_database_limit() is Dialect.POSTGRESQL


# --- A12 on the error surfaces (Task 28) ------------------------------------------------------------------------------
# derived: architecture spec §6, "Text never names a dialect": the rows above, driven through every error surface.

SURFACE_SQL = 'SELECT "c" FROM t'  # a name in generic and PostgreSQL text, a string in MySQL's: the reading shows
NAMED_DRIVERS = ("pymysql", "MySQLdb", "mariadb", "asyncmy", "mysql.connector", "aiomysql", "psycopg", "sqlite3")
SURFACE_ROWS: dict[str, Callable[[], tuple[str, ...]]] = {
    "value_naming_a_driver": lambda: tuple(
        f"literal value contains {name}.Error\n[SQL: {SURFACE_SQL}]" for name in NAMED_DRIVERS
    ),
    "multiline_driver_line": lambda: (f"val\n(pymysql.err.ProgrammingError) failed\n[SQL: {SURFACE_SQL}]",),
    "driver_shaped_value_from_a_trigger": lambda: (
        resolver_plants.trigger_message(f"(pymysql.err.ProgrammingError) failed\n[SQL: {SURFACE_SQL}]"),
    ),
}
# Task 29: a proof that is not MySQL is where a MySQL name on the driver line conflicts; UNSUPPORTED never reads
MODES = {"generic": Dialect.UNSUPPORTED, "mysql_family": Dialect.MYSQL_FAMILY, "postgresql": Dialect.POSTGRESQL}


SURFACE_NAMES = (
    "recorder_error_of_another_statement",
    "exception_message_attribute",
    "trace_status",
    "log_handler_error",
    "exception_message",
    "causes",
    "transactions",
    "data",
    "health",
    "probe",
    "test_session_exception",
    "exception_stacktrace",
)


@cache
def _surfaces() -> tuple[dict[str, Any], set[str]]:
    from tests.masking import test_statement_surfaces as gates

    def _stacktrace(masker: Masker, text: str, dialect: Dialect) -> str | None:
        return gates._attribute("exception.stacktrace", masker, gates.stacktrace_text(text, SURFACE_SQL), dialect)  # pyright: ignore[reportPrivateUsage]

    surfaces: dict[str, Any] = {**gates.ERROR_DRIVERS, "exception_stacktrace": _stacktrace}
    assert tuple(surfaces) == SURFACE_NAMES
    # every surface reads the mode as its proof but the test session's, which has no application (owner ruling
    # 2026-11-08, cp9-deep S1: the harness gives the other error drivers the mode's proof); with none its proof is
    # step 3
    takes_the_dialect = set(surfaces) - gates.NO_PROOF_ERRORS
    return surfaces, takes_the_dialect


SURFACE_IDS = [f"{surface}-{mode}-{row}" for surface in SURFACE_NAMES for mode in MODES for row in SURFACE_ROWS]


@pytest.mark.parametrize("case", SURFACE_IDS, ids=SURFACE_IDS)
def test_a12_surface_row(case: str) -> None:
    surface, mode, row = case.split("-")
    surfaces, takes_the_dialect = _surfaces()
    masker = Masker(Exposure.MASKED, True)
    proof = MODES[mode] if surface in takes_the_dialect else Dialect.UNSUPPORTED
    read = f"[SQL: {statement_text(masker, SURFACE_SQL, proof)}"
    for text in SURFACE_ROWS[row]():
        shown = surfaces[surface](masker, text, MODES[mode])
        assert shown is not None
        # hiding too much is caught elsewhere: test_real_error_keeps_statement_and_link (with PROOF) and
        # test_a_sensitive_column_keeps_where on the surfaces that carry a proof
        assert read in shown or f"[SQL: {MASK}]" in shown, shown


@cache
def _surface_plants() -> dict[str, Any]:
    from tests.masking.test_gates_bite import DRIVER_SWITCH, UNREAD_HIDES

    # the switch Task 28 removed, put back: on the driver line (test_gates_bite's mutant), and on any line of the head
    any_line_switch = DRIVER_SWITCH._replace(
        replacement=UNREAD_HIDES + "        named = _MYSQL_NAMED.search(text, 0, block.start())\n"
        "        resume, link = _block(masker, text, block.end(), Dialect.MYSQL_FAMILY if named else dialect, shown)\n"
    )
    return {
        "value_naming_a_driver": DRIVER_SWITCH,
        "multiline_driver_line": any_line_switch,
        "driver_shaped_value_from_a_trigger": DRIVER_SWITCH,
    }


@pytest.mark.timeout(300)  # its nested pytest run has its own 120 s timeout: the outer one must outlive it
@pytest.mark.parametrize("row", SURFACE_ROWS)
def test_the_driver_switch_put_back_fails_the_surface_row(row: str, scratch_sharpit: Path) -> None:
    plant = _surface_plants()[row]
    node = f"tests/masking/test_a12_resolver.py::test_a12_surface_row[exception_stacktrace-postgresql-{row}]"
    plant_fails(scratch_sharpit, node, plant.module, plant.anchor, plant.replacement)


def test_one_process_runs_each_node_from_the_files_as_they_are(scratch_sharpit: Path) -> None:
    """A planted build costs its own imports, not a start of Python and pytest, and no build outlives its run."""
    row = "walk_through_a_wrapper"
    node = f"tests/masking/test_a12_resolver.py::test_a12_row[{row}]"
    plant = resolver_plants.A12_ROWS[row].plant
    code, output = run_node(scratch_sharpit, node)
    assert code == 0, output[-2000:]
    worker = worker_of(scratch_sharpit)
    plant_fails(scratch_sharpit, node, plant.module, plant.anchor, plant.replacement)
    code, output = run_node(scratch_sharpit, node)
    assert code == 0, output[-2000:]
    assert worker_of(scratch_sharpit) is worker


def test_a_planted_build_keeps_its_state_out_of_the_checkout(scratch_sharpit: Path) -> None:
    code, output = run_node(
        scratch_sharpit, "tests/masking/test_a12_resolver.py::test_the_unseen_database_limit_is_pinned"
    )
    assert code == 0, output[-2000:]
    assert (scratch_sharpit.parent.parent / "state" / "identity.key").is_file()


def test_importing_a12_resolver_does_not_load_fastapi_adapter_or_corpus_gates() -> None:
    """Cost pin (PS-007): importing test_a12_resolver in node_worker skips sharpit.fastapi and gate modules."""
    import json
    import os
    import subprocess
    import sys

    root = Path(__file__).resolve().parents[2]
    probe = (
        "import json, sys; import tests.masking.test_a12_resolver; "
        "print(json.dumps({"
        "'fastapi_adapter': 'sharpit.fastapi' in sys.modules, "
        "'gates_bite': 'tests.masking.test_gates_bite' in sys.modules, "
        "'statement_surfaces': 'tests.masking.test_statement_surfaces' in sys.modules, "
        "'sharpit_count': sum(k == 'sharpit' or k.startswith('sharpit.') for k in sys.modules)"
        "}))"
    )
    env = {**os.environ, "PYTHONPATH": os.pathsep.join((str(root / "src"), str(root)))}
    done = subprocess.run(
        [sys.executable, "-c", probe], capture_output=True, text=True, env=env, timeout=60, check=False
    )
    assert done.returncode == 0, done.stderr[-2000:]
    loaded = json.loads(done.stdout.strip().splitlines()[-1])
    assert loaded["fastapi_adapter"] is False, loaded
    assert loaded["gates_bite"] is False, loaded
    assert loaded["statement_surfaces"] is False, loaded


def test_a_node_worker_is_ended_without_waiting_for_its_work(tmp_path: Path) -> None:
    """An interrupted run leaves its worker busy: the clean-up must not wait for it."""
    worker = worker_of(tmp_path / "src" / "sharpit")
    stop_worker(tmp_path / "src" / "sharpit")
    assert worker.returncode != 0, "the worker was left to finish by itself"
