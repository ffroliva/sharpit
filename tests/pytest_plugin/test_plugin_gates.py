from __future__ import annotations

import json
from importlib import util
from pathlib import Path

import pytest
from tests.pytest_plugin.inprocess import without_driver_modules


def _f5_app_source(player_count: int) -> str:
    return f"""
from sqlalchemy import ForeignKey, create_engine
from sqlalchemy.orm import DeclarativeBase, Mapped, mapped_column, relationship, Session

class Base(DeclarativeBase): pass
class Player(Base):
    __tablename__ = 'players'
    id: Mapped[int] = mapped_column(primary_key=True)
    performances: Mapped[list['Performance']] = relationship()
class Performance(Base):
    __tablename__ = 'performances'
    id: Mapped[int] = mapped_column(primary_key=True)
    player_id: Mapped[int] = mapped_column(ForeignKey('players.id'))

engine = create_engine('sqlite:///n-plus-one.db')
Base.metadata.create_all(engine)
with Session(engine) as session:
    session.add_all(Player(performances=[Performance()]) for _ in range({player_count}))
    session.commit()
"""


def test_n_plus_one_fails_the_test(pytester: pytest.Pytester) -> None:
    pytester.makepyfile(
        """
        import sqlite3

        def test_repeated_selects():
            connection = sqlite3.connect(':memory:')
            for _ in range(5):
                connection.execute('SELECT 1').fetchone()
        """
    )

    result = pytester.runpytest_inprocess(
        "--sharpit", "--sharpit-no-advisors", "--sharpit-allow-unknown", "--sharpit-report=report.json", "-q"
    )

    assert result.ret == 1
    assert "sharpit: sharpit.n-plus-one" in result.stdout.str()
    data = json.loads((pytester.path / "report.json").read_text())
    assert data["status"] == "fail"
    assert data["tests"][0]["findings"]


def test_spike_f5_message_names_relationship(pytester: pytest.Pytester) -> None:
    # spike: F5 T1
    pytester.makepyfile(
        appmod="""
from sqlalchemy import ForeignKey, create_engine
from sqlalchemy.orm import DeclarativeBase, Mapped, mapped_column, relationship, Session

class Base(DeclarativeBase): pass
class Player(Base):
    __tablename__ = 'players'
    id: Mapped[int] = mapped_column(primary_key=True)
    performances: Mapped[list['Performance']] = relationship()
class Performance(Base):
    __tablename__ = 'performances'
    id: Mapped[int] = mapped_column(primary_key=True)
    player_id: Mapped[int] = mapped_column(ForeignKey('players.id'))

engine = create_engine('sqlite:///n-plus-one.db')
Base.metadata.create_all(engine)
with Session(engine) as session:
    session.add_all(Player(performances=[Performance()]) for _ in range(6))
    session.commit()
"""
    )
    pytester.makepyfile(
        """
from sqlalchemy.orm import Session
from appmod import Player, engine

def test_lazy_performances():
    with Session(engine) as session:
        players = session.query(Player).all()
        for player in players:
            list(player.performances)
"""
    )

    result = pytester.runpytest_subprocess(
        "--sharpit", "--sharpit-no-advisors", "--sharpit-allow-unknown", "--sharpit-report=report.json", "-q"
    )

    assert result.ret == 1
    data = json.loads((pytester.path / "report.json").read_text())
    finding = next(item for item in data["findings"] if item["ruleId"] == "sharpit.n-plus-one")
    assert "Player.performances lazy-loaded 6 times" in finding["message"]
    assert "selectinload(Player.performances)" in finding["message"]


@pytest.mark.parametrize("kind", ["lazy", "declaration", "statement"])
def test_sql_finding_locations_are_root_relative(pytester: pytest.Pytester, kind: str) -> None:
    model = pytester.makepyfile(test_model=_f5_app_source(6))
    site = pytester.makepyfile(
        test_loads=f"""
from sqlalchemy import select
from sqlalchemy.orm import Session
from sharpit.engine.sqla import orm
from test_model import Player, engine

def test_loads(monkeypatch):
    with Session(engine) as session:
        if {kind!r} == 'statement':
            for _ in range(6):
                session.scalars(select(Player)).all()
        else:
            if {kind!r} == 'declaration':
                monkeypatch.setattr(orm, '_first_application_location', lambda: None)
            for player in session.scalars(select(Player)):
                list(player.performances)
""",
    )
    if kind == "statement":
        nested = pytester.mkdir("..cache")
        site = site.replace(nested / site.name)
    pytester.makeconftest(
        """
        import json
        from pathlib import Path

        def pytest_testnodedown(node, error):
            Path('worker-facts.json').write_text(json.dumps(node.workeroutput['sharpit']), encoding='utf-8')
        """
    )

    result = pytester.runpytest_inprocess(
        "--sharpit",
        "--sharpit-no-advisors",
        "--sharpit-allow-unknown",
        "--sharpit-report=report.json",
        "-q",
        "-n",
        "1",
        f"--rootdir={pytester.path}",
        str(site),
    )
    assert result.ret == 1
    data = json.loads((pytester.path / "report.json").read_text(encoding="utf-8"))
    finding = next(item for item in data["findings"] if item["ruleId"] == "sharpit.n-plus-one")
    facts = json.loads((pytester.path / "worker-facts.json").read_text(encoding="utf-8"))
    call = facts["tests"][0]["phases"]["call"]
    if kind == "statement":
        location = _line_at(pytester.path, site, "session.scalars(select(Player)).all()")
        assert f"first at {location};" in finding["message"]
        assert [where for where, _ in call["statementSites"].values()] == [location]
    else:
        if kind == "declaration":
            location = _line_at(pytester.path, model, "performances: Mapped")
            expected = f"outside application code (Player.performances declared at {location})"
            where = expected
        else:
            expected = _line_at(pytester.path, site, "list(player.performances)")
            where = f"at {expected}"
        assert f"first lazy load {where};" in finding["message"]
        assert call["relationshipSites"] == {"Player.performances": expected}


def _line_at(root: Path, path: Path, snippet: str) -> str:
    line = next(i for i, text in enumerate(path.read_text(encoding="utf-8").splitlines(), 1) if snippet in text)
    return f"{path.relative_to(root).as_posix()}:{line}"


@pytest.mark.parametrize("case", ["subdirectory", "absolute", "outside", "xdist"])
def test_teardown_secret_leak_does_not_relativize_n_plus_one_location_twice(
    pytester: pytest.Pytester, monkeypatch: pytest.MonkeyPatch, case: str
) -> None:
    """Running from a subdirectory with a teardown secret leak keeps the call-phase SQL location intact."""
    secret = "made-up-token-0123456789"
    pytester.makeini(f"[pytest]\nsharpit_canaries =\n    api-token={secret}\n")
    src = pytester.path / "src"
    app = src / "app"
    app.mkdir(parents=True)
    outside = pytester.path.parent / f"{pytester.path.name}-outside"
    outside.mkdir(exist_ok=True)
    helper_dir = outside if case == "outside" else app
    helper = helper_dir / "x.py"
    helper.write_text(
        "import sqlalchemy as sa\n"
        "def run(engine):\n"
        "    with engine.connect() as conn:\n"
        "        for i in range(6):\n"
        "            conn.execute(sa.text('select :i'), {'i': i}).fetchall()\n",
        encoding="utf-8",
    )
    test_file = src / "test_n1.py"
    test_file.write_text(
        "import importlib.util, pytest, sqlalchemy as sa\n"
        f"spec = importlib.util.spec_from_file_location('helper_{case}', {str(helper)!r})\n"
        "mod = importlib.util.module_from_spec(spec)\n"
        "spec.loader.exec_module(mod)\n"
        "@pytest.fixture\n"
        "def leak():\n"
        "    yield\n"
        f"    print({secret!r})\n"
        "def test_n1(leak):\n"
        "    eng = sa.create_engine('sqlite://')\n"
        "    mod.run(eng)\n"
        "    eng.dispose()\n",
        encoding="utf-8",
    )
    monkeypatch.chdir(src)
    args = [
        "--sharpit",
        "--sharpit-no-advisors",
        "--sharpit-allow-unknown",
        "--sharpit-report=report.json",
        "-q",
        "-p",
        "no:cacheprovider",
    ]
    if case == "xdist":
        args += ["-n", "1"]
    if case == "absolute":
        args.append(str(test_file))
    result = pytester.runpytest_inprocess(*args)
    assert result.ret == 1
    data = json.loads((src / "report.json").read_text(encoding="utf-8"))
    finding = next(item for item in data["findings"] if item["ruleId"] == "sharpit.n-plus-one")
    expected = f"{helper.as_posix()}:5" if case == "outside" else "src/app/x.py:5"
    assert f"first at {expected};" in finding["message"]


def test_spike_f5_full_count_1018(pytester: pytest.Pytester) -> None:
    # spike: F5 T1 full load count
    pytester.makepyfile(appmod=_f5_app_source(1018))
    pytester.makepyfile(
        """
from sqlalchemy.orm import Session
from appmod import Player, engine

def test_lazy_performances():
    with Session(engine) as session:
        for player in session.query(Player).all():
            list(player.performances)
"""
    )

    result = pytester.runpytest_subprocess(
        "--sharpit", "--sharpit-no-advisors", "--sharpit-allow-unknown", "--sharpit-report=report.json", "-q"
    )

    assert result.ret == 1
    data = json.loads((pytester.path / "report.json").read_text())
    finding = next(item for item in data["findings"] if item["ruleId"] == "sharpit.n-plus-one")
    assert "Player.performances lazy-loaded 1018 times" in finding["message"]
    assert "selectinload(Player.performances)" in finding["message"]


def test_async_lazy_load_is_attributed(pytester: pytest.Pytester) -> None:
    pytester.makepyfile(
        appmod="""
import asyncio
from sqlalchemy import ForeignKey, select
from sqlalchemy.ext.asyncio import AsyncSession, create_async_engine
from sqlalchemy.orm import DeclarativeBase, Mapped, mapped_column, relationship

class Base(DeclarativeBase): pass
class Player(Base):
    __tablename__ = 'async_players'
    id: Mapped[int] = mapped_column(primary_key=True)
    performances: Mapped[list['Performance']] = relationship()
class Performance(Base):
    __tablename__ = 'async_performances'
    id: Mapped[int] = mapped_column(primary_key=True)
    player_id: Mapped[int] = mapped_column(ForeignKey('async_players.id'))

engine = create_async_engine('sqlite+aiosqlite:///async-n-plus-one.db')
async def seed():
    async with engine.begin() as conn:
        await conn.run_sync(Base.metadata.create_all)
    async with AsyncSession(engine) as session:
        session.add_all(Player(performances=[Performance()]) for _ in range(6))
        await session.commit()
asyncio.run(seed())
"""
    )
    pytester.makepyfile(
        """
import pytest
from sqlalchemy import select
from sqlalchemy.ext.asyncio import AsyncSession
from appmod import Player, engine

@pytest.mark.asyncio
async def test_async_performances():
    async with AsyncSession(engine) as session:
        players = (await session.scalars(select(Player))).all()
        for player in players:
            await session.run_sync(lambda sync_session: list(player.performances))
"""
    )

    result = pytester.runpytest_subprocess(
        "--sharpit", "--sharpit-no-advisors", "--sharpit-allow-unknown", "--sharpit-report=report.json", "-q"
    )

    assert result.ret == 1
    data = json.loads((pytester.path / "report.json").read_text())
    finding = next(item for item in data["findings"] if item["ruleId"] == "sharpit.n-plus-one")
    assert "Player.performances lazy-loaded 6 times" in finding["message"]


def test_eager_selectinload_batches_are_not_n_plus_one(pytester: pytest.Pytester) -> None:
    pytester.makepyfile(
        appmod="""
from sqlalchemy import ForeignKey, create_engine, select
from sqlalchemy.orm import DeclarativeBase, Mapped, Session, mapped_column, relationship, selectinload

class Base(DeclarativeBase): pass
class Player(Base):
    __tablename__ = 'players'
    id: Mapped[int] = mapped_column(primary_key=True)
    performances: Mapped[list['Performance']] = relationship()
class Performance(Base):
    __tablename__ = 'performances'
    id: Mapped[int] = mapped_column(primary_key=True)
    player_id: Mapped[int] = mapped_column(ForeignKey('players.id'))

engine = create_engine('sqlite:///selectin-batches.db')
Base.metadata.create_all(engine)
with Session(engine) as session:
    session.add_all(Player(performances=[Performance()]) for _ in range(1200))
    session.commit()
"""
    )
    pytester.makepyfile(
        """
from sqlalchemy import select
from sqlalchemy.orm import Session, selectinload
from appmod import Player, engine

def test_batched_eager_loads():
    statement = select(Player).options(selectinload(Player.performances)).execution_options(yield_per=100)
    with Session(engine) as session:
        for player in session.scalars(statement):
            list(player.performances)
"""
    )

    result = pytester.runpytest_subprocess(
        "--sharpit", "--sharpit-no-advisors", "--sharpit-allow-unknown", "--sharpit-report=report.json", "-q"
    )

    data = json.loads((pytester.path / "report.json").read_text())
    assert not any(item["ruleId"] == "sharpit.n-plus-one" for item in data["findings"])
    assert result.ret == 0


def test_eager_selectinload_batches_are_not_n_plus_one_compatible(pytester: pytest.Pytester) -> None:
    pytester.makepyfile(
        appmod="""
from sqlalchemy import ForeignKey, create_engine
from sqlalchemy.orm import DeclarativeBase, Mapped, Session, mapped_column, relationship

class Base(DeclarativeBase): pass
class Player(Base):
    __tablename__ = 'players'
    id: Mapped[int] = mapped_column(primary_key=True)
    performances: Mapped[list['Performance']] = relationship()
class Performance(Base):
    __tablename__ = 'performances'
    id: Mapped[int] = mapped_column(primary_key=True)
    player_id: Mapped[int] = mapped_column(ForeignKey('players.id'))

engine = create_engine('sqlite:///selectin-batches.db')
Base.metadata.create_all(engine)
with Session(engine) as session:
    session.add_all(Player(performances=[Performance()]) for _ in range(1200))
    session.commit()
"""
    )
    pytester.makepyfile(
        """
from sqlalchemy import select
from sqlalchemy.orm import Session, selectinload
from appmod import Player, engine

def test_batched_eager_loads():
    statement = select(Player).options(selectinload(Player.performances))
    with Session(engine) as session:
        for player in session.scalars(statement):
            list(player.performances)
"""
    )

    result = pytester.runpytest_subprocess(
        "--sharpit", "--sharpit-no-advisors", "--sharpit-allow-unknown", "--sharpit-report=report.json", "-q"
    )

    data = json.loads((pytester.path / "report.json").read_text())
    assert not any(item["ruleId"] == "sharpit.n-plus-one" for item in data["findings"])
    assert result.ret == 0


def test_fail_on_medium_gates_medium_findings(pytester: pytest.Pytester) -> None:
    pytester.makepyfile(
        appmod="from fastapi import FastAPI\napp=FastAPI()\n"
        "def handler(): return 1\napp.add_api_route('/items', handler, methods=['GET','POST'])"
    )
    pytester.makepyfile("def test_empty(): pass")

    result = pytester.runpytest_inprocess(
        "--sharpit",
        "--sharpit-app=appmod:app",
        "--sharpit-fail-on=MEDIUM",
        "--sharpit-allow-unknown",
        "--sharpit-report=report.json",
        "-q",
    )

    assert result.ret == 1
    data = json.loads((pytester.path / "report.json").read_text())
    assert data["status"] == "fail"
    assert any(finding["severity"] == "MEDIUM" for finding in data["findings"])


def test_committed_dismissals_are_honoured(pytester: pytest.Pytester) -> None:
    pytester.makepyfile(
        appmod="from fastapi import FastAPI\napp=FastAPI()\n"
        "def handler(): return 1\napp.add_api_route('/items', handler, methods=['GET','POST'])"
    )
    pytester.makepyfile(
        "import sqlite3\ndef test_repeated_selects():\n"
        " c=sqlite3.connect(':memory:')\n"
        " for _ in range(5): c.execute('SELECT 1').fetchone()"
    )
    args = [
        "--sharpit",
        "--sharpit-app=appmod:app",
        "--sharpit-fail-on=MEDIUM",
        "--sharpit-allow-unknown",
        "--sharpit-report=report.json",
        "-q",
    ]
    first = pytester.runpytest_subprocess(*args)
    assert first.ret == 1
    before = json.loads((pytester.path / "report.json").read_text())
    n_plus_one = next(f["fingerprint"] for f in before["findings"] if f["advisor"] == "test-runtime")
    rest_rule = next(f["ruleId"] for f in before["findings"] if f["advisor"] == "rest-api")
    state_dir = pytester.path / ".sharpit"
    state_dir.mkdir(exist_ok=True)
    (state_dir / "sharpit.yml").write_text(f"dismissedRules:\n  - {n_plus_one}\n  - {rest_rule}\n")
    second = pytester.runpytest_subprocess(*args)
    assert second.ret == 0, second.stdout.str() + second.stderr.str()
    after = json.loads((pytester.path / "report.json").read_text())
    assert next(f["dismissed"] for f in after["findings"] if f["fingerprint"] == n_plus_one)
    assert next(f["dismissed"] for f in after["findings"] if f["ruleId"] == rest_rule)
    assert after["status"] == "pass"


def test_marker_budget(pytester: pytest.Pytester) -> None:
    pytester.makepyfile(
        """
        import sqlite3
        import pytest

        @pytest.mark.sharpit(max_queries=1)
        def test_one_over_budget():
            connection = sqlite3.connect(':memory:')
            connection.execute('SELECT 1')
            connection.execute('SELECT 2')
        """
    )

    result = pytester.runpytest("--sharpit", "--sharpit-no-advisors", "--sharpit-allow-unknown", "-q")

    assert result.ret == 1
    assert "sharpit.max-queries" in result.stdout.str()


def test_marker_unknown_argument(pytester: pytest.Pytester) -> None:
    pytester.makepyfile(
        """
        import pytest
        @pytest.mark.sharpit(typo=1)
        def test_marked(): pass
        """
    )

    result = pytester.runpytest("--sharpit", "-q")

    assert result.ret == 4
    assert "sharpit marker: unknown argument 'typo'" in result.stderr.str()


def test_failed_test_keeps_failure_and_sharpit_lines(pytester: pytest.Pytester) -> None:
    pytester.makepyfile(
        """
        import sqlite3
        def test_both_failures():
            connection = sqlite3.connect(':memory:')
            for _ in range(5): connection.execute('SELECT 1')
            assert False, 'original failure'
        """
    )

    result = pytester.runpytest("--sharpit", "--sharpit-no-advisors", "--sharpit-allow-unknown", "-q")

    assert result.ret == 1
    assert "original failure" in result.stdout.str()
    assert "sharpit.n-plus-one" in result.stdout.str()


def test_swallowed_logged_exception_fails(pytester: pytest.Pytester) -> None:
    pytester.makepyfile(
        """
        import logging
        def test_logged_exception():
            try: raise ValueError('sk_' 'live_12345678901234567890')
            except ValueError: logging.getLogger('application').exception('handled')
        """
    )

    result = pytester.runpytest_inprocess(
        "--sharpit", "--sharpit-no-advisors", "--sharpit-allow-unknown", "--sharpit-report=report.json", "-q"
    )

    assert result.ret == 1
    assert "sharpit.exception" in result.stdout.str()
    assert "sk_live_" + "12345678901234567890" not in (pytester.path / "report.json").read_text()


def test_setup_failure_is_reported_as_error(pytester: pytest.Pytester) -> None:
    pytester.makeconftest("import pytest\n@pytest.fixture\ndef broken(): raise RuntimeError('setup')")
    pytester.makepyfile("def test_setup(broken): pass")

    pytester.runpytest(
        "--sharpit", "--sharpit-no-advisors", "--sharpit-allow-unknown", "--sharpit-report=report.json", "-q"
    )

    import json

    data = json.loads((pytester.path / "report.json").read_text())
    assert data["tests"][0]["outcome"] == "error"


def test_rerun_last_attempt_decides(pytester: pytest.Pytester) -> None:
    pytester.makepyfile(
        """
        import sqlite3
        import pytest
        attempts = 0
        @pytest.mark.flaky(reruns=1)
        def test_eventually_passes():
            global attempts
            if attempts == 0:
                attempts += 1
                connection = sqlite3.connect(':memory:')
                for _ in range(5): connection.execute('SELECT 1')
                assert False
        """
    )

    result = pytester.runpytest_subprocess(
        "--sharpit", "--sharpit-no-advisors", "--sharpit-allow-unknown", "--sharpit-report=report.json", "-q"
    )

    assert result.ret == 0
    import json

    data = json.loads((pytester.path / "report.json").read_text())
    assert data["status"] == "pass"
    assert len(data["tests"]) == 2
    assert data["findings"] == []


def test_terminal_summary_block_rendered(pytester: pytest.Pytester) -> None:
    pytester.makepyfile("def test_empty(): pass")

    result = pytester.runpytest_subprocess(
        "--sharpit", "--sharpit-no-advisors", "--sharpit-allow-unknown", "--sharpit-report=custom.json", "-q"
    )

    assert "sharpit: pass" in result.stdout.str()
    assert "gate counts:" in result.stdout.str()
    assert "worst tests:" in result.stdout.str()
    assert "report: custom.json" in result.stdout.str()


def test_finalizer_logged_exception_is_unattributed(pytester: pytest.Pytester) -> None:
    pytester.makepyfile(
        """
        import gc
        import logging
        leaked = None
        class Leaker:
            def __del__(self):
                try: raise ValueError('sk_' 'live_12345678901234567890')
                except ValueError: logging.getLogger('app').exception('finalizer')
        def test_a_leak():
            global leaked
            leaked = Leaker()
        def test_b_collect():
            global leaked
            leaked = None
            gc.collect()
        """
    )

    result = pytester.runpytest_inprocess(
        "--sharpit", "--sharpit-no-advisors", "--sharpit-allow-unknown", "--sharpit-report=report.json", "-q"
    )

    assert result.ret == 0
    data = json.loads((pytester.path / "report.json").read_text())
    assert data["tests"][1]["findings"] == []
    assert data["totals"]["exceptions"] == 1


@pytest.mark.usefixtures("restore_logging")
def test_logging_reconfigured_mid_test_makes_status_unknown(pytester: pytest.Pytester) -> None:
    pytester.makepyfile(
        """
        import logging.config
        def test_reconfigure():
            logging.config.dictConfig(
                {'version': 1, 'disable_existing_loggers': False, 'root': {'handlers': [], 'level': 'WARNING'}}
            )
        """
    )

    result = pytester.runpytest(
        "--sharpit", "--sharpit-no-advisors", "--sharpit-allow-unknown", "--sharpit-report=report.json", "-q"
    )

    assert result.ret == 0
    data = json.loads((pytester.path / "report.json").read_text())
    assert data["status"] == "unknown"
    assert any("exception capture was lost" in reason for reason in data["statusReasons"])


@pytest.mark.usefixtures("restore_logging")
def test_logging_lost_in_setup_stays_lost(pytester: pytest.Pytester) -> None:
    pytester.makepyfile(
        """
        import logging.config
        def test_reconfigure():
            logging.config.dictConfig(
                {'version': 1, 'disable_existing_loggers': False, 'root': {'handlers': [], 'level': 'WARNING'}}
            )
        def test_after_reconfigure(): pass
        """
    )
    result = pytester.runpytest(
        "--sharpit", "--sharpit-no-advisors", "--sharpit-allow-unknown", "--sharpit-report=report.json", "-q"
    )
    assert result.ret == 0
    data = json.loads((pytester.path / "report.json").read_text())
    assert any("exception capture was lost" in reason for reason in data["statusReasons"])
    source = next(s for s in data["sources"] if s["name"] == "exceptions")
    assert source["attached"] is False
    assert source["reason"] == "application reconfigured logging during a test phase"
    assert data["status"] == "unknown"


def test_early_connection_limitation_in_report(pytester: pytest.Pytester, monkeypatch: pytest.MonkeyPatch) -> None:
    from sqlite3 import connect

    pytester.makepyfile("def test_empty(): pass")
    monkeypatch.setitem(globals(), "_EARLY_CONNECT", connect)
    assert callable(globals()["_EARLY_CONNECT"])

    pytester.runpytest("--sharpit", "--sharpit-allow-unknown", "--sharpit-report=report.json", "-q")

    data = json.loads((pytester.path / "report.json").read_text())
    assert data["status"] == "unknown"
    assert any("_EARLY_CONNECT" in reason for reason in data["statusReasons"])


def test_a_connect_that_an_early_module_keeps_in_an_object_leaves_the_run_unknown(
    pytester: pytest.Pytester, monkeypatch: pytest.MonkeyPatch
) -> None:
    """A module that ``-p`` names is imported before the plugin attaches; its statement is not seen."""
    pytester.makepyfile(
        early="import functools, sqlite3\nopened = functools.partial(sqlite3.connect, ':memory:')",
        test_it="import early\ndef test_query(): early.opened().execute('select 1')",
    )

    pytester.syspathinsert()
    without_driver_modules(monkeypatch)
    pytester.runpytest_inprocess(
        "-p", "early", "--sharpit", "--sharpit-no-advisors", "--sharpit-report=report.json", "-q"
    )

    data = json.loads((pytester.path / "report.json").read_text())
    assert data["status"] == "unknown"
    assert data["statusReasons"] == [
        "SQL may have run outside capture: early connect alias in an object that keeps sqlite3.connect"
    ]


def test_factory_pass_through_limitation_reaches_report(pytester: pytest.Pytester) -> None:
    pytester.makepyfile(
        """
        import sqlite3
        def test_factory():
            try:
                sqlite3.connect(':memory:', factory=lambda: None)
            except TypeError:
                pass
        """
    )
    result = pytester.runpytest(
        "--sharpit", "--sharpit-no-advisors", "--sharpit-allow-unknown", "--sharpit-report=report.json", "-q"
    )
    assert result.ret == 0
    data = json.loads((pytester.path / "report.json").read_text())
    source = next(item for item in data["sources"] if item["name"] == "sqlite3")
    assert any("factory or cursor class" in limitation for limitation in source["limitations"])


def test_pytest_failure_code_never_lowered(pytester: pytest.Pytester) -> None:
    pytester.makepyfile("def test_fails(): assert False")

    result = pytester.runpytest(
        "--sharpit", "--sharpit-no-advisors", "--sharpit-allow-unknown", "--sharpit-report=report.json", "-q"
    )

    assert result.ret == 1


@pytest.mark.parametrize(
    ("patch", "xdist", "advisors"),
    [
        ("begin_test", False, False),
        ("phase", False, False),
        ("makereport", False, False),
        ("sessionstart", False, False),
        ("testnodedown", True, False),
        ("terminal_summary", False, False),
        ("worker_advisors", True, True),
    ],
)
def test_plugin_hook_raises_session_continues(
    pytester: pytest.Pytester, patch: str, xdist: bool, advisors: bool
) -> None:
    pytester.makeconftest(
        f"""
        import sharpit.pytest_plugin as plugin
        from sharpit.engine.testsession.sink import TestSessionSink
        from sharpit.engine.testsession import gates
        from sharpit.engine import sqla

        def broken(*args, **kwargs): raise RuntimeError('injected')
        if {patch!r} == 'begin_test':
            TestSessionSink.begin_test = broken
        elif {patch!r} == 'phase':
            plugin._phase = broken
        elif {patch!r} == 'makereport':
            gates.evaluate_test = broken
        elif {patch!r} == 'sessionstart':
            if plugin._active_state is not None:
                plugin._active_state.sqlalchemy_attached = False
            sqla.attach_session = broken
        elif {patch!r} == 'testnodedown':
            plugin._collect_worker_data = broken
        elif {patch!r} == 'terminal_summary':
            plugin.Counter = broken
        elif {patch!r} == 'worker_advisors':
            plugin.assess = broken
        """
    )
    app_arg = ""
    if advisors:
        pytester.makepyfile(appmod="from fastapi import FastAPI\napp=FastAPI()\n@app.get('/x')\ndef x(): return 1")
        app_arg = "--sharpit-app=appmod:app"
    pytester.makepyfile("def test_continues(): assert True")
    args = ["-n", "2"] if xdist else []
    if not advisors:
        args.append("--sharpit-no-advisors")
    result = pytester.runpytest_subprocess(
        *args,
        "--sharpit",
        "--sharpit-allow-unknown",
        "--sharpit-report=report.json",
        *([app_arg] if app_arg else []),
        "-q",
    )

    assert result.ret == 0
    output = result.stdout.str() + result.stderr.str()
    assert "INTERNALERROR" not in output
    data = json.loads((pytester.path / "report.json").read_text())
    assert data["status"] == "unknown"
    assert sum("session hook failed (RuntimeError)" in warning for warning in data["warnings"]) == 1
    assert any(source["name"] == "pytest-plugin" and not source["attached"] for source in data["sources"])


def test_snapshot_failure_does_not_error_the_test(pytester: pytest.Pytester) -> None:
    pytester.makeconftest(
        "import pytest\n"
        "from sharpit.engine.testsession.sink import TestSessionSink\n"
        "_snapshot_apps = TestSessionSink.snapshot_apps\n"
        "def broken(*args, **kwargs): raise RuntimeError('snapshot')\n"
        "TestSessionSink.snapshot_apps = broken\n"
        "@pytest.hookimpl(hookwrapper=True, tryfirst=True)\n"
        "def pytest_unconfigure(config):\n"
        "    yield\n"
        "    TestSessionSink.snapshot_apps = _snapshot_apps\n"
    )
    pytester.makepyfile("def test_passes(): assert True")

    result = pytester.runpytest_inprocess(
        "--sharpit", "--sharpit-no-advisors", "--sharpit-allow-unknown", "--sharpit-report=report.json", "-q"
    )

    assert result.ret == 0
    assert "1 passed" in result.stdout.str()
    data = json.loads((pytester.path / "report.json").read_text())
    assert data["status"] == "unknown"
    assert sum("session hook failed (RuntimeError)" in warning for warning in data["warnings"]) == 1
    assert any(source["name"] == "pytest-plugin" and not source["attached"] for source in data["sources"])


def test_a_terminal_summary_failure_writes_the_masked_reason(pytester: pytest.Pytester) -> None:
    """The report rewritten after the summary failed carries the sink's masked text, not the raw class name."""
    secret = "ghp_" + "abcdefghijklmnopqrstuvwxyz0123456789"
    pytester.makeconftest(
        f"""
        import pytest
        from sharpit.pytest_plugin import terminal
        _write_summary = terminal._write_summary
        def broken(*args, **kwargs): raise type({secret!r}, (RuntimeError,), {{}})()
        terminal._write_summary = broken
        @pytest.hookimpl(hookwrapper=True, tryfirst=True)
        def pytest_unconfigure(config):
            yield
            terminal._write_summary = _write_summary
        """
    )
    pytester.makepyfile("def test_passes(): assert True")

    pytester.runpytest_inprocess("--sharpit", "--sharpit-no-advisors", "--sharpit-report=report.json", "-q")

    assert secret not in (pytester.path / "report.json").read_text()


def test_early_attach_failure_does_not_interrupt_session(pytester: pytest.Pytester) -> None:
    pytester.makepyfile(
        sitecustomize="""
        from sharpit.engine.sources import sqlite
        def broken(*args, **kwargs): raise RuntimeError('early attach')
        sqlite.attach = broken
        """
    )
    pytester.makepyfile("def test_passes(): assert True")

    result = pytester.runpytest_subprocess("--sharpit", "--sharpit-allow-unknown", "--sharpit-report=report.json", "-q")

    assert result.ret == 0
    assert "1 passed" in result.stdout.str()
    data = json.loads((pytester.path / "report.json").read_text())
    assert data["status"] == "unknown"
    assert sum("session hook failed (RuntimeError)" in warning for warning in data["warnings"]) == 1
    assert any(source["name"] == "pytest-plugin" and not source["attached"] for source in data["sources"])


_N_PLUS_ONE = """
import sqlite3

def test_n_plus_one():
    conn = sqlite3.connect(":memory:")
    conn.execute("CREATE TABLE pets (id INTEGER)")
    for _ in range(10):
        conn.execute("SELECT id FROM pets WHERE id = 1").fetchall()
"""
_REPORT_ARGS = ("--sharpit", "--sharpit-no-advisors", "--sharpit-report=report.json", "-q")


def test_a_failed_sink_hook_makes_the_run_unknown(pytester: pytest.Pytester, monkeypatch: pytest.MonkeyPatch) -> None:
    """The sink's own SQL hook fails on every statement: the N+1 is not counted, so the run is `unknown`."""
    without_driver_modules(monkeypatch)
    pytester.makeconftest(
        """
        import pytest
        from sharpit.engine.testsession import sink
        _filtered_rule = sink.filtered_rule
        def broken(*args, **kwargs): raise RuntimeError('injected')
        sink.filtered_rule = broken
        @pytest.hookimpl(hookwrapper=True, tryfirst=True)
        def pytest_unconfigure(config):
            yield
            sink.filtered_rule = _filtered_rule
        """
    )
    pytester.makepyfile(_N_PLUS_ONE)

    result = pytester.runpytest_inprocess(*_REPORT_ARGS)

    data = json.loads((pytester.path / "report.json").read_text())
    assert data["unknownReasons"] == ["source 'pytest-plugin' not attached in worker master"]
    assert result.ret == 1


def test_a_statement_sqlite3_refused_counts_once_with_empty_text(
    pytester: pytest.Pytester, monkeypatch: pytest.MonkeyPatch
) -> None:
    """A statement the stdlib driver refuses is one statement with empty text: no hook failure, the run stays known."""
    without_driver_modules(monkeypatch)
    pytester.makepyfile(
        """
        import sqlite3
        import pytest

        def test_refused():
            conn = sqlite3.connect(":memory:")
            with pytest.raises(TypeError):
                conn.execute(123)
            conn.execute("SELECT 1")
        """
    )

    result = pytester.runpytest_inprocess(*_REPORT_ARGS)

    data = json.loads((pytester.path / "report.json").read_text())
    assert [warning for warning in data["warnings"] if "hook failed" in warning] == []
    assert data["totals"]["queries"] == 2  # the refused statement and the SELECT
    assert data["totals"]["filtered"] == 0
    assert data["status"] == "pass"
    assert result.ret == 0


def test_a_nested_in_process_pytest_run_keeps_the_outer_capture(pytester: pytest.Pytester) -> None:
    """An inner ``pytest.main`` leaves the outer session's capture attached: the N+1 after it still fails (#342)."""
    (pytester.path / "inner_check.py").write_text("def test_inner():\n    pass\n")
    nested = (
        "import pathlib\nimport pytest\n\n"
        "def test_a_nested_run():\n"
        '    pytest.main([str(pathlib.Path(__file__).with_name("inner_check.py")), "-q", "-p", "no:cacheprovider"])\n'
    )
    pytester.makepyfile(test_outer=nested + _N_PLUS_ONE.replace("def test_n_plus_one", "def test_b_n_plus_one"))

    result = pytester.runpytest_inprocess(*_REPORT_ARGS)

    data = json.loads((pytester.path / "report.json").read_text())
    assert "source 'pytest-plugin' not attached in worker master" not in data["unknownReasons"]
    assert any(item["ruleId"] == "sharpit.n-plus-one" for item in data["findings"])
    assert data["status"] == "fail"
    assert result.ret == 1


@pytest.mark.usefixtures("restore_logging")
def test_dictconfig_in_conftest_keeps_basicconfig_working(pytester: pytest.Pytester) -> None:
    pytester.makeconftest(
        """
        import logging
        import logging.config
        logging.config.dictConfig(
            {'version': 1, 'disable_existing_loggers': False, 'root': {'handlers': [], 'level': 'WARNING'}}
        )
        logging.basicConfig(level=logging.INFO)
        assert logging.root.level == logging.INFO
        """
    )
    pytester.makepyfile("def test_empty(): pass")

    result = pytester.runpytest("--sharpit", "--sharpit-no-advisors", "--sharpit-allow-unknown", "-q")

    assert result.ret == 0


@pytest.mark.usefixtures("restore_logging")
def test_pytest_raises_escaped_not_counted(pytester: pytest.Pytester, monkeypatch: pytest.MonkeyPatch) -> None:
    pytester.makepyfile(
        """
        import pytest
        from fastapi import FastAPI
        from fastapi.testclient import TestClient
        from sharpit.fastapi.adapter import install
        app = FastAPI()
        @app.get('/error')
        def error(): raise ValueError('sk_' 'live_12345678901234567890')
        install(app, show_banner=False)
        def test_raises():
            with pytest.raises(ValueError): TestClient(app).get('/error')
        """
    )
    monkeypatch.setenv("SHARPIT_ENABLED", "ON")

    result = pytester.runpytest(
        "--sharpit", "--sharpit-no-advisors", "--sharpit-allow-unknown", "--sharpit-report=report.json", "-q"
    )

    assert result.ret == 0
    data = json.loads((pytester.path / "report.json").read_text())
    assert data["tests"][0]["findings"] == []


_SQLALCHEMY_REQUIRED_TESTS = (
    "test_async_lazy_load_is_attributed",
    "test_eager_selectinload_batches_are_not_n_plus_one",
    "test_eager_selectinload_batches_are_not_n_plus_one_compatible",
    "test_spike_f5_full_count_1018",
    "test_spike_f5_message_names_relationship",
    "test_sql_finding_locations_are_root_relative",
    "test_teardown_secret_leak_does_not_relativize_n_plus_one_location_twice",
)
for _test_name in _SQLALCHEMY_REQUIRED_TESTS:
    _test_function = pytest.mark.needs_sqlalchemy(globals()[_test_name])
    if util.find_spec("sqlalchemy") is None:
        _test_function = pytest.mark.skip(reason="requires SQLAlchemy")(_test_function)
    globals()[_test_name] = _test_function
