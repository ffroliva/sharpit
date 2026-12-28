import gc
import logging
import os
import socket
import tempfile
from pathlib import Path

import pytest

from _shard import timing_files
from conftest import FIXTURES, SideEffectGuard, golden
from sharpit.engine.sqltext.identity import KEY_NAME, load_key
from sharpit.settings import SharpitSettings


def test_golden_shapes_load() -> None:
    names = [p.stem for p in FIXTURES.glob("*.json") if p.stem != "meta"]
    assert {"overview", "config", "loggers", "beans", "mappings", "health", "panels", "vulnerabilities"} <= set(names)
    assert golden("overview")["activation"]["enabled"] is True
    for name in names:
        page = golden(name).get("page")
        if page is None:
            continue
        items = next(v for k, v in golden(name).items() if isinstance(v, list) and len(v) == page["returned"])
        assert page["returned"] == len(items), name
        assert page["hasMore"] == (page["offset"] + page["returned"] < page["matched"]), name


def test_no_side_effects_blocks_socket(no_side_effects: SideEffectGuard) -> None:
    with socket.socket() as sock, pytest.raises(AssertionError, match="socket.connect"):
        sock.connect(("127.0.0.1", 9))
    with pytest.raises(AssertionError, match="create_connection"):
        socket.create_connection(("127.0.0.1", 9))
    no_side_effects.rebaseline()


def test_no_side_effects_detects_dns(no_side_effects: SideEffectGuard) -> None:
    with pytest.raises(AssertionError, match="getaddrinfo"):
        socket.getaddrinfo("example.invalid", 80)
    with pytest.raises(AssertionError, match="gethostbyname"):
        socket.gethostbyname("example.invalid")
    no_side_effects.rebaseline()


@pytest.fixture
def own_cwd(tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> None:
    # requested before the guard so it snapshots tmp_path: under xdist the shared repo root would trip other workers
    monkeypatch.chdir(tmp_path)


def test_no_side_effects_detects_tempfile_write(own_cwd: None, no_side_effects: SideEffectGuard) -> None:
    with tempfile.NamedTemporaryFile(dir=Path.cwd()), pytest.raises(AssertionError, match="cwd changed"):
        no_side_effects.verify()
    no_side_effects.rebaseline()
    no_side_effects.verify()


def test_no_side_effects_detects_state_dir_write(no_side_effects: SideEffectGuard, tmp_state_dir: Path) -> None:
    (tmp_state_dir / "x").write_text("x")
    with pytest.raises(AssertionError, match="state dir changed"):
        no_side_effects.verify()
    no_side_effects.rebaseline()


def test_no_side_effects_detects_level_change(
    no_side_effects: SideEffectGuard, monkeypatch: pytest.MonkeyPatch
) -> None:
    logger = logging.getLogger("sharpit.test.level")
    logger.setLevel(logging.DEBUG)
    with pytest.raises(AssertionError, match="logger level"):
        no_side_effects.verify()
    logger.setLevel(logging.NOTSET)
    monkeypatch.setitem(os.environ, "SHARPIT_X", "1")
    with pytest.raises(AssertionError, match="os.environ"):
        no_side_effects.verify()


@pytest.fixture(scope="module")
def _basetemp(tmp_path_factory: pytest.TempPathFactory) -> Path:
    return tmp_path_factory.getbasetemp()


def _own_folders(basetemp: Path, request: pytest.FixtureRequest) -> list[Path]:
    return list(basetemp.glob(f"{request.node.name[:30]}[0-9]*"))


def test_only_a_test_that_builds_settings_gets_a_folder(_basetemp: Path, request: pytest.FixtureRequest) -> None:
    """``tmp_path`` for each of the 24,000 tests took more time than most of them."""
    assert _own_folders(_basetemp, request) == []
    settings = SharpitSettings()
    assert _own_folders(_basetemp, request) == [Path(settings.state_dir).parent]


def test_a_new_level_baseline_keeps_the_files_of_the_first(
    no_side_effects: SideEffectGuard, monkeypatch: pytest.MonkeyPatch
) -> None:
    walked: list[Path] = []
    names = SideEffectGuard.rebaseline.__globals__  # several modules are named conftest: this one is the guard's
    real = names["_snapshot"]
    monkeypatch.setitem(names, "_snapshot", lambda root: walked.append(root) or real(root))
    (no_side_effects.state_dir / "written").write_text("x", encoding="utf-8")
    no_side_effects.rebaseline(files=False)
    assert walked == []
    with pytest.raises(AssertionError, match="state dir changed: .*written"):
        no_side_effects.verify()
    no_side_effects.rebaseline()


def test_a_heap_walk_leaves_the_collected_tests_out_unless_a_timing_file_runs(request: pytest.FixtureRequest) -> None:
    timing = {Path(__file__).parents[1] / name for name in timing_files()}
    whole_heap = any(item.path in timing for item in request.session.items)  # a full local run holds them, a shard not
    made_here = [request]
    found = {id(value) for value in gc.get_objects()}
    assert id(made_here) in found
    assert (id(request.node) in found) is whole_heap


def test_a_state_folder_is_the_one_an_install_makes_with_a_key_of_its_own(
    tmp_state_dir: Path, tmp_path: Path, _state_files: dict[str, bytes]
) -> None:
    before = {path.name: path.read_bytes() for path in tmp_state_dir.iterdir()}
    key = load_key(tmp_path, create=True)

    assert before.keys() == {path.name for path in tmp_path.iterdir()}
    assert load_key(tmp_state_dir, create=True) == before[KEY_NAME]
    assert before[KEY_NAME] not in (key, _state_files[KEY_NAME])
    assert {path.name: path.read_bytes() for path in tmp_state_dir.iterdir()} == before
