"""CI layout costs, pinned by count, never by wall clock: where lint runs, how a leg is sharded, the tracer."""

import json
import os
import re
import shutil
import subprocess
import sys
import textwrap
from collections import defaultdict
from pathlib import Path

import pytest

CI_PATH = Path(__file__).parent.parent / ".github" / "workflows" / "ci.yml"
CI = CI_PATH.read_text(encoding="utf-8")
SECURITY_AUDIT = (CI_PATH.parent / "security-audit.yml").read_text(encoding="utf-8")


def _jobs() -> dict[str, str]:
    jobs: dict[str, list[str]] = {}
    current = ""
    for line in CI.split("\njobs:\n", 1)[1].splitlines():
        if match := re.fullmatch(r"  ([a-z-]+):", line):
            current = match.group(1)
            jobs[current] = []
        elif current:
            jobs[current].append(line)
    return {name: "\n".join(lines) for name, lines in jobs.items()}


JOBS = _jobs()
SHARD = re.compile(r"shard: \[?(\d+)/(\d+)")


def _artifact_job(job: str) -> str:
    """The locked job keeps test-shard's artifact names: scripts/ci/shard_weights.py reads Ubuntu weights from them."""
    return "test-shard" if job == "test-shard-locked" else job


def _legs(job: str) -> dict[str, list[tuple[int, int]]]:
    """Shard entries of a matrix job, grouped by (os, python) leg."""
    legs: dict[str, list[tuple[int, int]]] = defaultdict(list)
    for line in JOBS.get(job, "").splitlines():  # a missing job has no legs: its own test says so
        if "shard:" not in line:
            continue
        leg = "".join(re.findall(r"(?:os|python): \"?([\w.-]+)", line))
        legs[leg].extend((int(i), int(n)) for i, n in re.findall(r"(\d+)/(\d+)", line))
    return legs


def test_lint_runs_once_in_its_own_job_not_inside_a_test_shard() -> None:
    owners = [name for name, body in JOBS.items() if " ruff check" in body]
    assert owners == ["lint"], "lint inside a shard lengthens that shard's critical path"


def test_dependency_audit_covers_the_python_and_npm_locks() -> None:
    trigger = SECURITY_AUDIT.split("permissions:", 1)[0]
    assert "  pull_request:" in trigger
    assert "uv.lock" in trigger
    assert "ui/package-lock.json" in trigger
    assert "website/requirements.txt" in trigger
    assert re.search(r"^  dependencies:\n", SECURITY_AUDIT, re.MULTILINE)
    dependencies = SECURITY_AUDIT.split("  dependencies:\n", 1)[1]
    assert "schedule" in trigger.split("on:", 1)[1]
    assert "uv export --frozen --all-extras --all-groups --no-emit-project" in dependencies
    assert "-o /tmp/sharpit-requirements.txt" in dependencies
    assert dependencies.count("pip-audit") >= 3
    assert "pip-audit==2.10.1" in dependencies
    assert dependencies.count("--no-deps") == 2
    assert "pip-audit -r /tmp/sharpit-requirements.txt --no-deps" in dependencies
    assert "pip-audit -r website/requirements.txt --no-deps" in dependencies
    assert "npm audit --audit-level=high" in dependencies
    assert re.search(r"working-directory: ui", dependencies)


def test_zizmor_audit_does_not_run_on_pull_requests() -> None:
    zizmor = SECURITY_AUDIT.split("  zizmor:\n", 1)[1]
    assert "    if: github.event_name != 'pull_request'" in zizmor


def test_pyright_and_format_run_in_the_lint_job_only() -> None:
    for command in (" pyright", " ruff format --check"):
        assert [name for name, body in JOBS.items() if command in body] == ["lint"]


@pytest.mark.parametrize(
    "job", ["test-shard", "test-shard-locked", "coverage-shard", "lowest-shard", "no-sqlalchemy-shard"]
)
def test_each_leg_of_a_sharded_job_lists_every_shard_exactly_once(job: str) -> None:
    for leg, entries in _legs(job).items():
        totals = {n for _, n in entries}
        assert len(totals) == 1, f"{job} {leg}: mixed shard totals {totals}"
        assert sorted(i for i, _ in entries) == list(range(1, totals.pop() + 1)), f"{job} {leg}: {entries}"


def test_no_sqlalchemy_is_sharded_behind_the_required_check_name() -> None:
    assert "needs: [no-sqlalchemy-shard, changes]" in JOBS["no-sqlalchemy"]
    assert "SHARPIT_SHARD: ${{ matrix.shard }}" in JOBS["no-sqlalchemy-shard"]


def test_the_coverage_shards_use_the_sys_monitoring_tracer() -> None:
    assert "COVERAGE_CORE: sysmon" in JOBS["coverage-shard"]


# Weighted test-seconds per shard. Run 43178363371: a shard's pytest step takes ~0.27 s of wall per weighted second on
# Ubuntu (586 s in 158 s) and ~0.31 s on Windows (841 s in 262 s), so these keep each step under ~1.7 minutes. Weights
# from run 43199441634 (after the sqlite heap-walk fix): max loads 313 (Ubuntu, 4 shards) and 294 (Windows, 6). Windows
# is back at its old 305; Ubuntu's old 170 was set against stale weights that summed to half the measured time.
LOAD_CEILING = {"ubuntu-latest": 330.0, "windows-latest": 305.0}


def _test_legs() -> dict[str, list[tuple[int, int]]]:
    """The plain-install legs of the suite: the pull-request job and the push-only locked job together."""
    return {**_legs("test-shard"), **_legs("test-shard-locked")}


@pytest.mark.parametrize("leg", [leg for leg in _test_legs() if leg])
def test_no_test_shard_carries_more_weighted_test_time_than_the_ceiling(leg: str) -> None:
    """The costliest shard sets the leg's wall; the ceiling is what a shard count must keep it under."""
    from _shard import shard_loads

    platform = "win32" if leg.startswith("windows") else "linux"
    n = _test_legs()[leg][0][1]
    loads = shard_loads(n, platform)  # the planner's own prediction: a split file's tests spread over shards 1..n-1
    ceiling = LOAD_CEILING["windows-latest" if platform == "win32" else "ubuntu-latest"]
    assert max(loads) <= ceiling, f"{leg}: {n} shards, loads {loads}"


def test_the_required_test_check_still_fails_when_lint_fails() -> None:
    """Lint left the shards, so the required `test` checks must wait for it or a lint failure would merge."""
    assert "needs: [test-shard, test-shard-locked, coverage-shard, lint, changes]" in JOBS["test"]
    assert 'needs.lint.result }}" = success' in JOBS["test"]


DOCS_ONLY_EXIT = 'if [ "$CODE_CHANGED" = false ]; then exit 0; fi'
DOCS_ONLY_SONAR = "Docs-only change, or scanned in the changes job; no scan here."


def test_the_313_leg_runs_only_under_coverage() -> None:
    """The 3.13 suite ran twice on the same install: plain in test-shard and again under coverage."""
    assert "ubuntu-latest3.13" not in _test_legs()


def test_the_coverage_leg_is_the_313_leg_in_five_shards() -> None:
    assert _legs("coverage-shard") == {"ubuntu-latest3.13": [(i, 5) for i in range(1, 6)]}
    assert "--cov=sharpit --cov-report=" in JOBS["coverage-shard"]


def test_the_required_test_checks_need_the_coverage_leg() -> None:
    """The 3.13 leg runs only under coverage now, so `test` fails when it fails, docs-only changes still exit 0."""
    body = JOBS["test"]
    assert "coverage-shard" in body.split("needs:", 1)[1].splitlines()[0]
    assert DOCS_ONLY_EXIT in body
    assert 'test "${{ needs.coverage-shard.result }}" = success' in body.split(DOCS_ONLY_EXIT, 1)[1]


BUDGET_JOBS = ("test-shard", "test-shard-locked", "coverage-shard", "lowest-shard", "no-sqlalchemy-shard")
BUDGETS_ARGS = "@${{ runner.temp }}/budgets.args"  # the timing files (tests/_shard.py timing_files), one per line
NO_BUDGETS_ARGS = "@${{ runner.temp }}/no-budgets.args"  # --ignore=<timing file>, one per line


@pytest.mark.parametrize("job", BUDGET_JOBS)
def test_the_budget_files_run_alone_after_the_parallel_step(job: str) -> None:
    """Budget tests time capture on vs off: beside xdist workers still draining they fail on CI only, so every leg
    runs them in their own `-n 0` step on its last shard, after the parallel step, which ignores them (each test once).
    The coverage leg keeps them in its parallel step (their ordinary tests are coverage input; tests/overhead.py::paired
    skips the budget assertions under the tracer) and reruns them unmeasured in the budget step."""
    steps = _split_steps(JOBS[job])
    runs = [step for step in steps if re.search(r"run:.*\bpytest\b", step)]
    parallel = [step for step in runs if "-n auto" in step]
    budgets = [step for step in runs if BUDGETS_ARGS in step]
    assert len(parallel) == 1, parallel
    if job == "coverage-shard":
        assert NO_BUDGETS_ARGS not in parallel[0], "the timing files' ordinary tests left the coverage input"
    else:
        assert NO_BUDGETS_ARGS in parallel[0]
    assert len(budgets) == 1, f"{job}: no step runs the timing files alone"
    assert len(runs) == 2, f"{job}: the timing files run only in the parallel step (ignored) and the budget step"
    assert " -n 0 " in budgets[0]
    assert steps.index(budgets[0]) > steps.index(parallel[0])
    assert "SHARPIT_SHARD" not in budgets[0]
    assert "--cov" not in budgets[0]
    assert "COVERAGE_" not in budgets[0]
    for marker in re.findall(r' -m "[^"]+"', parallel[0]):
        assert marker in budgets[0], marker
    lasts = {n for entries in _legs(job).values() for _, n in entries}
    for n in sorted(lasts):
        assert f"matrix.shard == '{n}/{n}'" in budgets[0], n
    writer = 'scripts/ci/timing_files.py "${{ runner.temp }}"'
    assert writer in JOBS[job]
    assert JOBS[job].index(writer) < JOBS[job].index(parallel[0])
    for kind in ("junit", "overhead", "speed"):
        assert re.search(rf"name: {kind}-{_artifact_job(job)}-\S*budgets$", JOBS[job], re.MULTILINE), kind


def test_every_pytest_step_uploads_its_junit_and_overhead_records() -> None:
    from scripts.ci.shard_weights import parse_artifact

    pytest_jobs = [
        name
        for name, body in JOBS.items()
        if any(re.search(r"^\s*(?:- )?run:.*pytest\b", line) for line in body.splitlines())
    ]
    assert pytest_jobs
    missing_junit = [
        name
        for name in pytest_jobs
        if any(
            re.search(r"^\s*(?:- )?run:.*pytest\b", line) and "--junitxml=" not in line
            for line in JOBS[name].splitlines()
        )
    ]
    assert not missing_junit, f"pytest steps without JUnit XML: {missing_junit}"
    missing_overhead = [name for name in pytest_jobs if "name: overhead-" not in JOBS[name]]
    assert not missing_overhead, f"pytest jobs without overhead uploads: {missing_overhead}"
    for job in pytest_jobs:
        assert f"name: junit-{_artifact_job(job)}-" in JOBS[job], job
        assert f"name: overhead-{_artifact_job(job)}-" in JOBS[job], job
        assert "SHARPIT_OVERHEAD_LOG: ${{ runner.temp }}/overhead.jsonl" in JOBS[job], job
        assert JOBS[job].count("if: always()") >= 2, job
    assert parse_artifact("junit-test-shard-ubuntu-latest-3.12-0") == ("test-shard", "ubuntu-latest-3.12-0")


SPEED_DIR = "${{ runner.temp }}/speed"


PYTEST_JOBS = [name for name, body in JOBS.items() if re.search(r"^\s*(?:- )?run:.*\bpytest\b", body, re.MULTILINE)]


@pytest.mark.parametrize("job", PYTEST_JOBS)
def test_every_pytest_job_records_fixture_times_and_rebuilds_and_uploads_them(job: str) -> None:
    """pytest-speed step 1 ranks CI's own runs: each pytest run writes fixture times and rebuild counts."""
    runs = [line for line in JOBS[job].splitlines() if re.search(r"^\s*(?:- )?run:.*\bpytest\b", line)]
    assert runs
    for line in runs:
        assert "-p scripts.pytest_speed.fixture_timer --fixture-times=" in line, line
        assert "-p scripts.pytest_speed.rebuild_log --rebuild-log=" in line, line
        assert re.search(r"--fixture-times=\\?\"?(?:\$\{\{ runner\.temp \}\}|\$RUNNER_TEMP)/speed/", line), line
        assert re.search(r"--rebuild-log=\\?\"?(?:\$\{\{ runner\.temp \}\}|\$RUNNER_TEMP)/speed/", line), line
    body = JOBS[job]
    assert body.index(f'os.makedirs(sys.argv[1], exist_ok=True)" "{SPEED_DIR}"') < body.index(runs[0])
    assert f'--values-file "${{{{ runner.temp }}}}/sharpit-canary.txt" "{SPEED_DIR}"' in body
    upload = body.split(f"name: speed-{_artifact_job(job)}", 1)
    assert len(upload) == 2, f"{job} uploads no speed-{job}-* artifact"
    tail = upload[1].split("\n      - ", 1)[0]
    assert f"path: {SPEED_DIR}" in tail
    assert "retention-days: 7" in tail
    assert "steps.scan-speed.outcome == 'success'" in upload[0].rsplit("\n      - ", 1)[1]


@pytest.mark.parametrize("job", PYTEST_JOBS)
def test_every_pytest_step_that_loads_a_scripts_plugin_can_import_scripts(job: str) -> None:
    """`-p scripts.…` is imported before pytest applies `pythonpath`: only `python -m pytest` puts the repo root on
    sys.path first (PR #135: `No module named 'scripts'` at startup on most shards)."""
    runs = [line for line in JOBS[job].splitlines() if "-p scripts." in line]
    assert runs
    bare = [line.strip() for line in runs if not re.search(r"\bpython -m pytest\b", line)]
    assert not bare, bare


def test_full_extras_installs_every_optional_gatekeeper_distribution() -> None:
    from tests.engine.test_import_boundary import GATEKEEPERS

    distributions = {
        "sqlalchemy": "sqlalchemy",
        "alembic": "alembic",
        "pydantic_settings": "pydantic-settings",
        "opentelemetry": "opentelemetry-sdk",
        "pytest": "pytest",
        "_pytest": "pytest",
        "asyncpg": "asyncpg",
        "aiomysql": "aiomysql",
    }
    groups = {"test": set(), "full-extras": set()}
    section = ""
    for line in Path(__file__).parents[1].joinpath("pyproject.toml").read_text(encoding="utf-8").splitlines():
        if line.startswith("["):
            section = line
        elif section == "[project.optional-dependencies]" and line.startswith("test = ["):
            section = "test"
        elif section == "[dependency-groups]" and line.startswith("full-extras = ["):
            section = "full-extras"
        elif section in groups and '"' in line:
            groups[section].add(line.split('"')[1].split(">=")[0].split("[")[0])
    missing = {
        distribution
        for key, distribution in distributions.items()
        if key in GATEKEEPERS or key in {"asyncpg", "aiomysql"}
        if not any(distribution in group for group in groups.values())
    }
    assert not missing, f"optional gatekeeper distributions absent from test/full-extras: {sorted(missing)}"


def test_the_full_extras_leg_uploads_a_parsed_junit() -> None:
    from scripts.ci.shard_weights import parse_artifact

    shard_body = JOBS["test-shard"]
    sync_lines = [line for line in shard_body.splitlines() if "uv sync" in line]
    assert sync_lines
    assert "matrix.os == 'ubuntu-latest' && matrix.python == '3.14'" in sync_lines[0]
    assert "--group full-extras" in sync_lines[0]
    assert "name: junit-test-shard-${{ matrix.os }}-${{ matrix.python }}-${{ strategy.job-index }}" in shard_body
    assert parse_artifact("junit-test-shard-ubuntu-latest-3.14-0") == (
        "test-shard",
        "ubuntu-latest-3.14-0",
    )
    masking = JOBS["masking-gates"]
    masking_sync = next(line for line in masking.splitlines() if "uv sync" in line)
    assert "matrix.os == 'ubuntu-latest'" in masking_sync
    assert "--group full-extras" in masking_sync
    assert "name: junit-masking-gates-${{ matrix.os }}-${{ matrix.part }}" in masking
    assert parse_artifact("junit-masking-gates-ubuntu-latest-scales") == ("masking-gates", "ubuntu-latest-scales")


def test_junit_never_carries_captured_output() -> None:
    assert re.search(r"(?m)^\s*junit_logging\s*=\s*['\"]no['\"]\s*$", Path("pyproject.toml").read_text())
    assert not re.search(r"-o\s+junit_logging=", CI)


def test_live_runs_one_job_per_server() -> None:
    live = JOBS["live"]
    for server in ("mysql84", "mysql80", "mariadb", "postgresql"):
        assert f"server: {server}," in live
    assert "sqlite-default=2817" in live, "the SQLite rows run in the mysql84 job, whose server the example app needs"
    assert "services:" in live
    for key in ("MYSQL84", "MYSQL80", "MARIADB", "POSTGRESQL"):
        assert f"SHARPIT_LIVE_{key}_URL:" in live
    pytest_steps = [line for line in live.splitlines() if re.search(r"^\s*- run:.*pytest\b", line)]
    assert pytest_steps
    assert all(not re.search(r"(?:^|\s)-n\s+0(?:\s|$)", line) for line in pytest_steps)
    assert "--health-cmd" in live
    assert "--health-interval" in live
    assert "--health-retries" in live
    assert "matrix.server == 'mariadb' && 'healthcheck.sh --connect --innodb_initialized'" in live
    assert 'pytest tests/live --live -n auto -k "$LIVE_FILTER"' in live


@pytest.mark.parametrize("job", ["ui", "vitest"])
def test_ui_working_directory_steps_are_guarded_for_absent_ui(job: str) -> None:
    lines = JOBS[job].splitlines()
    ui_steps = [index for index, line in enumerate(lines) if "working-directory: ui" in line]
    assert ui_steps
    for index in ui_steps:
        step = lines[index - 2 : index + 1]
        assert any("hashFiles('ui/package.json')" in guard for guard in step), step


def test_live_leg_pins_keep_the_old_case_totals() -> None:
    rows = [line for line in JOBS["live"].splitlines() if "server:" in line and "required:" in line]
    required = [re.search(r'required: "([^"]+)"', line)[1].split() for line in rows]
    assert sum("test_example_app_records_its_server_family=1" in pins for pins in required) == 2
    assert sum("test_oracle_control=3" in pins for pins in required) == 2
    assert sum("test_a_server_answers=1" in pins for pins in required) == 4
    refused = "test_a_refused_statement_keeps_its_value_hidden="
    assert sum(int(pin.removeprefix(refused)) for pins in required for pin in pins if pin.startswith(refused)) == 5


def _live_leg_filters() -> dict[str, str]:
    result = {}
    for line in JOBS["live"].splitlines():
        if "server:" not in line or "filter:" not in line:
            continue
        server = re.search(r"server: ([\w-]+)", line)[1]
        filter_match = re.search(r'filter: "([^"]+)"|filter: ([^,}]+)', line)
        result[server] = (filter_match[1] or filter_match[2]).strip()
    return result


def _oracledb_job() -> str:
    """The nightly's Oracle job: its live tests have no leg in ci.yml, where they would slow every pull request."""
    return NIGHTLY_LIVE.split("\n  oracledb:\n", 1)[1]


# One collection of tests/live, then each leg's CI ``-k`` filter applied to those items by pytest's own
# ``deselect_by_keyword`` (what ``-k`` runs), instead of one nested collection per leg.
_LIVE_LEG_COLLECTOR = """
import json, sys
from pathlib import Path
import pytest
from _pytest.mark import deselect_by_keyword  # private: pytest has no public API that applies -k to collected items

expressions, out = json.loads(sys.argv[1]), sys.argv[2]


class Collector:
    @pytest.hookimpl(trylast=True)
    def pytest_collection_modifyitems(self, config, items):
        selected = {}
        for leg, expression in expressions.items():
            remaining = list(items)
            config.option.keyword = expression
            deselect_by_keyword(remaining, config)
            selected[leg] = [item.nodeid for item in remaining]
        config.option.keyword = ""
        Path(out).write_text(json.dumps({"all": [item.nodeid for item in items], "legs": selected}), encoding="utf-8")


sys.exit(pytest.main(sys.argv[3:], plugins=[Collector()]))
"""


@pytest.mark.needs_sqlalchemy  # it collects tests/live, which imports the SQLAlchemy stack
@pytest.mark.timeout(300)  # a nested collection of 22k tests; see NESTED_RUN_TESTS
def test_the_live_legs_partition_the_live_tests(tmp_path: Path) -> None:
    root = Path(__file__).parent.parent
    collection_environment = os.environ.copy()
    collection_environment.pop("SHARPIT_SHARD", None)
    result_file = tmp_path / "live-legs.json"
    collected = subprocess.run(
        [
            sys.executable,
            "-c",
            _LIVE_LEG_COLLECTOR,
            json.dumps({**_live_leg_filters(), "oracledb": re.search(r"-n 0\s+-k (\w+)", _oracledb_job())[1]}),
            str(result_file),
            "--collect-only",
            "-q",
            "-W",
            "ignore::pytest.PytestDeprecationWarning",
            "-n",
            "0",
            "tests/live",
            "--live",
        ],
        cwd=root,
        env=collection_environment,
        capture_output=True,
        text=True,
        check=False,
        timeout=900,
    )
    assert collected.returncode == 0, (collected.stdout + collected.stderr)[-2000:]
    report = json.loads(result_file.read_text(encoding="utf-8"))
    nodeids = [nodeid for nodeid in report["all"] if nodeid.startswith("tests/live/") and "::" in nodeid]
    # 21,888 live tests on 2026-11-13; the floor is ~91 % of that, so one removed test does not red this but a
    # collection that silently lost a file or a parametrization (thousands of ids) does
    assert len(nodeids) >= 20_000, f"live collection unexpectedly small: {len(nodeids)} tests"
    assert nodeids
    selected = {leg: set(ids) for leg, ids in report["legs"].items()}
    assert all(selected.values()), f"a live leg selects nothing: {[leg for leg, ids in selected.items() if not ids]}"
    assigned = set().union(*selected.values())
    assert assigned == set(nodeids), f"unassigned live tests: {set(nodeids) - assigned}"
    overlaps = {
        (left, right): len(selected[left] & selected[right])
        for index, left in enumerate(selected)
        for right in list(selected)[index + 1 :]
        if selected[left] & selected[right]
    }
    assert not overlaps, f"live leg overlaps: {overlaps}"


def test_a_docs_only_push_skips_expensive_ci_and_keeps_required_checks() -> None:
    assert "changes" in JOBS
    assert "paths-ignore: [ '**.md', 'website/**']" not in CI.split("permissions:", 1)[0]
    for job in ("test", "coverage", "sonar", "lowest", "no-sqlalchemy", "ui", "vitest"):
        assert "needs.changes.outputs.code" in JOBS[job], job
    for job in (
        "lint",
        "test-shard",
        "test-shard-locked",
        "coverage-shard",
        "lowest-shard",
        "no-sqlalchemy-shard",
        "masking-gates",
        "live",
    ):
        assert re.search(r"^    if: .*needs\.changes\.outputs\.code == 'true'", JOBS[job], re.MULTILINE), job


def _run_change_detector(
    output: Path, base: str, changed: str = "", *, ref: str = "main", repo: Path = CI_PATH.parents[2]
) -> subprocess.CompletedProcess[str]:
    lines = CI.splitlines()
    start = lines.index("        run: |", lines.index("      - id: filter")) + 1
    end = next(index for index in range(start, len(lines)) if re.match(r"  [a-z-]+:$|      [#-] ", lines[index]))
    run = textwrap.dedent("\n".join(lines[start:end]))
    if changed:
        run = 'git() { printf "%s\\n" "$CHANGED"; }\n' + run
    return subprocess.run(
        [shutil.which("bash") or "bash", "-e", "-c", run],
        cwd=repo,
        env={
            **os.environ,
            "GITHUB_REF_NAME": ref,
            "BASE": base,
            "CHANGED": changed,
            "HEAD": "HEAD",
            "GITHUB_EVENT_NAME": "push",
            "GITHUB_OUTPUT": output.as_posix(),
        },
        capture_output=True,
        text=True,
        check=False,
    )


def test_change_detector_fails_closed_when_git_diff_cannot_resolve_base(tmp_path: Path) -> None:
    output = tmp_path / "change-output"
    result = _run_change_detector(output, "not-a-commit")
    assert not (CI_PATH.parents[2] / output.name).exists()
    assert result.returncode == 0, result.stderr
    assert set(output.read_text(encoding="utf-8").splitlines()) == {"code=true", "wheel=true"}


@pytest.mark.parametrize(
    ("changed", "code", "wheel"),
    [
        ("website/docs/cli.md", "false", "true"),
        ("docs/decisions/README.md", "false", "true"),
        ("hatch_build.py", "true", "true"),
        ("website/docs/llms.txt", "false", "true"),
        ("llms.txt", "false", "true"),
        ("docs/README.md\nwebsite/mkdocs.yml", "false", "false"),
        ("website/docs/cli.md\nsrc/sharpit/__init__.py", "true", "true"),
    ],
)
def test_change_detector_runs_only_the_wheel_for_bundled_doc_changes(tmp_path, changed, code, wheel) -> None:
    output = tmp_path / "change-output"
    result = _run_change_detector(output, "HEAD", changed)
    assert result.returncode == 0, result.stderr
    assert set(output.read_text(encoding="utf-8").splitlines()) == {f"code={code}", f"wheel={wheel}"}


@pytest.mark.parametrize(
    ("ref", "release_files", "main_known", "code"),
    [
        ("release/1", ["src/code.py", "docs/note.md"], True, "true"),
        ("release/1", ["docs/other.md", "docs/note.md"], True, "false"),
        ("release/1", ["docs/other.md", "docs/note.md"], False, "true"),
        ("main", ["src/code.py", "docs/note.md"], True, "false"),
        ("mvp", ["src/code.py", "docs/note.md"], True, "false"),
    ],
    ids=["release-with-code", "release-docs-only", "release-without-merge-base", "main", "mvp"],
)
def test_a_docs_only_push_to_a_release_branch_that_holds_code_runs_the_suite(
    tmp_path: Path, ref: str, release_files: list[str], main_known: bool, code: str
) -> None:
    """The last push only adds documentation; the one before it may have been red."""
    repo = tmp_path / "repo"
    repo.mkdir()

    def git(*args: str) -> None:
        identity = ["-c", "user.name=t", "-c", "user.email=t@example.com", "-c", "commit.gpgsign=false"]
        subprocess.run(["git", *identity, *args], cwd=repo, check=True, capture_output=True)

    git("init", "-q")
    git("commit", "-q", "--allow-empty", "-m", "main")
    if main_known:
        git("update-ref", "refs/remotes/origin/main", "HEAD")
    for name in release_files:
        (repo / name).parent.mkdir(exist_ok=True)
        (repo / name).write_text("x", encoding="utf-8")
        git("add", name)
        git("commit", "-q", "-m", name)
    output = tmp_path / "change-output"
    result = _run_change_detector(output, "HEAD~1", ref=ref, repo=repo)
    assert result.returncode == 0, result.stderr
    assert f"code={code}" in output.read_text(encoding="utf-8").splitlines()


def _changes_step(step_id: str) -> str:
    """One step of ``changes``, empty when it is missing: the test that needs it says so."""
    return next((step for step in _split_steps(JOBS["changes"]) if step.startswith(f"      - id: {step_id}\n")), "")


def test_a_release_commit_has_one_full_run_and_its_pull_request_takes_the_result() -> None:
    """Run 51931957004 took 11 minutes beside the push run of the same commit: 96 jobs for one pool of 20 runners."""
    assert 'branches: [main, mvp, "release/**"]' in CI
    assert "code: ${{ steps.push-run.outputs.run && 'false' || steps.filter.outputs.code }}" in JOBS["changes"]
    assert "push_run.py" in _changes_step("push-run")
    assert "continue-on-error" not in JOBS["changes"], "a red push run must fail changes, and every required check"


@pytest.mark.parametrize(
    "guard",
    [
        "steps.filter.outputs.code == 'true'",
        "github.event_name == 'pull_request'",
        "github.event.pull_request.head.repo.full_name == github.repository",
        "startsWith(github.event.pull_request.head.ref, 'release/')",
    ],
)
def test_only_a_release_pull_request_of_this_repository_skips_its_own_run(guard: str) -> None:
    condition = _changes_step("push-coverage").split("env:", 1)[0]
    assert guard in condition
    assert "||" not in condition


@pytest.mark.parametrize(
    ("step", "differs", "push_run_exit", "expected"),
    [
        ("push-coverage", 1, 0, (0, "")),
        ("push-coverage", 128, 0, (0, "")),
        ("push-coverage", 0, 0, (0, "run=7\n")),
        ("push-coverage", 0, 1, (1, "")),
        ("push-run", 0, 0, (0, "run=7\n")),
        ("push-run", 0, 1, (1, "")),
    ],
    ids=["merge-differs", "diff-fails", "coverage-ready", "coverage-red", "push-run-green", "push-run-red"],
)
def test_the_push_run_steps_never_hide_a_red_run_or_an_untested_merge(
    tmp_path: Path, step: str, differs: int, push_run_exit: int, expected: tuple[int, str]
) -> None:
    lines = _changes_step(step).partition("        run: |\n")[2].splitlines()
    script = textwrap.dedent("\n".join(line for line in lines if line.startswith("          ")))
    answer = "echo run=7" if push_run_exit == 0 else f"return {push_run_exit}"
    stubs = f"git() {{ return {differs}; }}\npython3() {{ {answer}; }}\n"
    output = tmp_path / "out"
    output.touch()
    done = subprocess.run(
        [shutil.which("bash") or "bash", "-e", "-c", stubs + script],
        env={**os.environ, "GITHUB_OUTPUT": output.as_posix(), "GITHUB_REPOSITORY": "o/r", "GITHUB_SHA": "m",
             "HEAD_SHA": "h", "HEAD_REF": "release/1"},
        capture_output=True, text=True, check=False,
    )  # fmt: skip
    result = (done.returncode, output.read_text(encoding="utf-8"))
    assert result == expected, done.stderr


COVERAGE_READY = "steps.push-coverage.outputs.run != ''"
ANALYSIS = ("Read project version", "Check SonarCloud availability", "Cache the Sonar scanner (JRE and analyzers)",
            "SonarCloud scan")  # fmt: skip


def _named_steps(job: str) -> dict[str, str]:
    return {name[1]: step for step in _split_steps(JOBS[job]) if (name := re.match(r"\s*- name: (.+)", step))}


def _without_condition(step: str) -> str:
    """The step without its ``if``, folded lines included, and without the comments that follow it."""
    step = re.sub(r"\n        if: (?:>-(?:\n          .*)+|.*)", "", step)
    lines = (line for line in step.splitlines() if not line.lstrip().startswith("#") and line != "        id: scan")
    return "\n".join(lines).rstrip()


def test_a_release_pull_request_is_analysed_while_it_waits_for_its_push_run() -> None:
    """Run 52655513037 began its scan at 449 s; the coverage it reads was complete at 211 s."""
    changes = JOBS["changes"]
    order = [
        "- id: push-coverage\n",
        "push_run.py --coverage ",
        "pattern: coverage-data-*",
        "coverage combine coverage-*.data",
        *(f"- name: {name}\n" for name in ANALYSIS),
        "- id: push-run\n",
    ]
    missing = [marker for marker in order if marker not in changes]
    assert not missing, missing
    positions = [changes.index(marker) for marker in order]
    assert positions == sorted(positions), dict(zip(order, positions, strict=True))


def test_every_step_after_the_coverage_wait_runs_only_with_that_coverage() -> None:
    """``push-run`` turns the other jobs into no-ops, so it must be set only when the analysis ran before it."""
    steps = _split_steps(JOBS["changes"])
    waits = [index for index, step in enumerate(steps) if "id: push-coverage" in step]
    assert waits, "changes does not wait for the coverage"
    after = steps[waits[0] + 1 :]
    assert "id: push-run" in after[-1]
    for step in after:
        condition = re.search(r"^        if: (?:>-\n\s+)?(.+)$|^      - if: (.+)$", step, re.MULTILINE)
        assert condition, step
        assert (condition[1] or condition[2]).startswith(COVERAGE_READY), step
        assert "||" not in step.split("env:", 1)[0].split("run:", 1)[0], step


def test_the_two_copies_of_the_sonar_analysis_never_drift_apart() -> None:
    ours, theirs = _named_steps("changes"), _named_steps("sonar")
    for name in ANALYSIS:
        assert _without_condition(ours.get(name, "")) == _without_condition(theirs[name]), name


def test_the_analysis_in_changes_refuses_incomplete_coverage(tmp_path: Path) -> None:
    """The download passes when it finds fewer files than there are shards, and so does ``coverage combine``."""
    step = next((step for step in _split_steps(JOBS["changes"]) if "coverage combine" in step), "")
    count = re.search(r'data=\(coverage-\*\.data\); test "\$\{#data\[@\]\}" -eq (\d+)$', step, re.MULTILINE)
    assert count, "nothing counts the coverage files"
    assert int(count[1]) == len(_legs("coverage-shard")["ubuntu-latest3.13"])
    for files, code in ((int(count[1]) - 1, 1), (int(count[1]), 0)):
        for n in range(files):
            (tmp_path / f"coverage-{n}.data").touch()
        done = subprocess.run([shutil.which("bash") or "bash", "-e", "-c", count[0]], cwd=tmp_path, check=False)
        assert done.returncode == code, files


def test_the_push_run_script_reads_the_coverage_jobs_of_this_layout() -> None:
    """A renamed or resharded coverage leg would leave the pull request waiting for the whole push run again."""
    from scripts.ci import push_run

    rows = re.findall(r'- \{ os: ([\w-]+), python: "([\d.]+)", shard: (\d+/\d+) \}', JOBS["coverage-shard"])
    names = [f"test shard ({', '.join(row)})" for row in rows]
    assert (
        "    name: test shard (${{ matrix.os }}, ${{ matrix.python }}, ${{ matrix.shard }})" in JOBS["coverage-shard"]
    )
    assert push_run.coverage_shards([{"name": name, "conclusion": "success"} for name in names]) == len(names) == 5


def test_the_ratchet_stays_in_the_sonar_job_and_follows_a_scan_of_this_commit() -> None:
    """scripts/ci/ship_scan.py refuses a release without this step's success in ``sonar``. After an outage of SonarCloud
    during the scan the ratchet would read the analysis of an older commit, so it runs only when that scan passed."""
    ship_scan = (CI_PATH.parents[2] / "scripts/ci/ship_scan.py").read_text(encoding="utf-8")
    name = re.search(r'name = "(Sonar ratchet [^"]+)"', ship_scan)
    assert name
    assert "sonar_ratchet.py" not in JOBS["changes"]
    condition = _named_steps("sonar")[name[1]].split("env:", 1)[0]
    assert (
        "(needs.changes.outputs.code != 'false' && steps.health.outputs.up == 'true' ||\n"
        "          needs.changes.outputs.scanned == 'true') &&\n"
    ) in condition
    assert "scanned: ${{ steps.scan.outcome == 'success' }}" in JOBS["changes"]
    assert "id: scan\n" in _named_steps("changes")["SonarCloud scan"]
    checkout = next(step for step in _split_steps(JOBS["sonar"]) if "actions/checkout@" in step)
    assert "if: needs.changes.outputs.code != 'false' || needs.changes.outputs.scanned == 'true'\n" in checkout


@pytest.mark.parametrize("job", ["lowest-shard", "no-sqlalchemy-shard", "live"])
def test_no_test_job_starts_after_a_failed_changes_job(job: str) -> None:
    """Run 52652104919: `!cancelled()` started these eleven jobs after a red push run had failed every check."""
    condition = next(line for line in JOBS[job].splitlines() if line.startswith("    if: "))
    assert condition.endswith("&& needs.changes.outputs.code == 'true' && needs.changes.result == 'success' }}")


def test_a_run_without_the_result_of_a_push_run_is_analysed_in_the_sonar_job() -> None:
    """``code`` is false only for documentation or with a push run, and a push run is set after the scan."""
    for step in (step for step in _split_steps(JOBS["sonar"]) if "uses:" in step or "coverage combine" in step):
        assert "needs.changes.outputs.code != 'false'" in step, step
    for name in ANALYSIS:
        assert "needs.changes.outputs.code != 'false'" in _named_steps("sonar")[name], name


def test_the_job_permissions_and_the_jobs_with_a_secret_stay_as_narrow_as_they_are() -> None:
    assert "\npermissions:\n  contents: read\n\n" in CI
    scopes = {
        name: set(
            re.findall(
                r"^      ([\w-]+: \w+)", body.split("    permissions:\n", 1)[1].split("    steps:")[0], re.MULTILINE
            )
        )
        for name, body in JOBS.items()
        if "    permissions:\n" in body
    }
    assert scopes == {
        "changes": {"actions: read", "contents: read"},
        "sonar": {"contents: read", "pull-requests: read"},
    }
    assert {name for name, body in JOBS.items() if "secrets." in body} == {"changes", "sonar"}
    for step in _split_steps(JOBS["changes"]):
        assert "secrets." not in step or COVERAGE_READY in step, "a fork never reaches the coverage of a push run"


def test_wheel_uses_its_own_change_output() -> None:
    assert "wheel: ${{ steps.filter.outputs.wheel }}" in JOBS["changes"]
    assert "needs.changes.outputs.code" not in JOBS["wheel"]
    assert "needs.changes.outputs.wheel != 'false'" in JOBS["wheel"]
    assert all("needs.changes.outputs.wheel" not in job for name, job in JOBS.items() if name != "wheel")


@pytest.mark.parametrize("job", ["test", "lowest", "no-sqlalchemy", "masking-gates-check"])
def test_required_checks_fail_when_change_detection_did_not_succeed(job: str) -> None:
    assert 'test "${{ needs.changes.result }}" = success' in JOBS[job], job
    assert 'if [ "$CODE_CHANGED" = false ]; then exit 0; fi' in JOBS[job], job


@pytest.mark.parametrize("job", ["coverage", "sonar", "ui", "vitest", "wheel"])
def test_required_jobs_fail_when_change_detection_did_not_succeed(job: str) -> None:
    assert 'test "${{ needs.changes.result }}" = success' in JOBS[job], job
    assert "needs.changes.outputs.code == 'true'" not in JOBS[job], job


def _assert_gate_aggregator(job: str, matrix_job: str) -> None:
    assert "if: always()" in job
    assert f"needs: [{matrix_job}, changes]" in job
    assert 'test "${{ needs.changes.result }}" = success' in job
    assert 'if [ "$CODE_CHANGED" = false ]; then exit 0; fi' in job
    assert f'test "${{{{ needs.{matrix_job}.result }}}}" = success' in job


def test_live_check_fails_when_a_live_leg_did_not_succeed() -> None:
    assert "live-check" in JOBS, "live-check aggregator is missing"
    assert 'test "${{ needs.live.result }}" = success' in JOBS["live-check"]


def test_every_gate_aggregator_runs_always_and_requires_success() -> None:
    assert "live-check" in JOBS, "live-check aggregator is missing"
    for name, matrix_job in (("masking-gates-check", "masking-gates"), ("live-check", "live")):
        body = JOBS[name]
        _assert_gate_aggregator(body, matrix_job)
        expected = f'test "${{{{ needs.{matrix_job}.result }}}}" = success'
        refused_result_check = body.replace(expected, expected.replace("= success", "= failure || true"))
        with pytest.raises(AssertionError):
            _assert_gate_aggregator(refused_result_check, matrix_job)
        refused_always_condition = body.replace("if: always()", "if: true")
        with pytest.raises(AssertionError):
            _assert_gate_aggregator(refused_always_condition, matrix_job)


def test_ci_can_be_dispatched_and_dispatch_runs_every_job() -> None:
    assert re.search(r"^  workflow_dispatch:", CI, re.MULTILINE), "CI cannot be dispatched for noise runs"
    assert '"$GITHUB_EVENT_NAME" != pull_request && "$GITHUB_EVENT_NAME" != push' in JOBS["changes"]


OWN_JOB_FILES = (  # each alone outweighs a shard ceiling (487, 386, 418 s): one job runs them whole, every row
    "tests/masking/test_masking_scales_linearly.py",
    "tests/masking/test_statement_surfaces.py",
    "tests/scripts/test_lane_gate.py",
    "tests/masking/test_gates_bite.py",
)


# One child for all four collections: four of them cost four starts of pytest.
_COLLECT_PER_SHARD = """
import os, sys
import pytest

for spec in sys.argv[1:]:
    os.environ["SHARPIT_SHARD"] = spec.removeprefix("none")
    print("shard", spec, flush=True)
    pytest.main(["-p", "_shard", "--collect-only", "-q", "-p", "no:cacheprovider"])
"""


def test_the_heavy_masking_gates_have_one_job_and_no_shard_collects_them(
    pytester: pytest.Pytester, monkeypatch: pytest.MonkeyPatch
) -> None:
    # Nested subprocesses start outside tests/, where the _shard plugin lives.
    monkeypatch.setenv("PYTHONPATH", os.pathsep.join((str(Path(__file__).parent), os.environ.get("PYTHONPATH", ""))))
    for gate in OWN_JOB_FILES:
        assert [name for name, body in JOBS.items() if gate in body] == ["masking-gates"], gate
    for gate in OWN_JOB_FILES:
        path = pytester.path / gate
        path.parent.mkdir(parents=True, exist_ok=True)
        path.write_text("def test_row(): pass" + chr(10), encoding="utf-8")
    pytester.makepyfile(test_other="def test_a(): pass")
    specs = ("1/3", "2/3", "3/3", "none")  # "none" leaves the variable empty, which is unset to _shard
    result = pytester.run(sys.executable, "-c", _COLLECT_PER_SHARD, *specs)
    starts = [result.outlines.index(f"shard {spec}") for spec in specs]
    *sharded, whole = [result.outlines[start:end] for start, end in zip(starts, [*starts[1:], None], strict=True)]
    for spec, lines in zip(specs[:-1], sharded, strict=True):
        for gate in OWN_JOB_FILES:
            assert not [line for line in lines if gate in line], f"shard {spec} collects {gate}"
    assert sum(lines.count("test_other.py::test_a") for lines in sharded) == 1, "the shards collected nothing"
    for gate in OWN_JOB_FILES:
        assert f"{gate}::test_row" in whole


def test_sonar_needs_the_coverage_leg_not_the_coverage_job() -> None:
    """A separate combine job put its setup and a handoff on the required wall between the coverage leg and Sonar."""
    assert JOBS["sonar"].split("needs:", 1)[1].splitlines()[0].strip() == "[coverage-shard, changes]"


def test_sonar_combines_then_scans_then_ratchets_in_one_job() -> None:
    body = JOBS["sonar"]
    order = [
        DOCS_ONLY_SONAR,
        'test "${{ needs.coverage-shard.result }}" = success',
        "pattern: coverage-data-*",
        "coverage combine coverage-*.data",
        "coverage xml",
        "uses: actions/cache@",
        "uses: SonarSource/sonarqube-scan-action@",
        "scripts/ci/sonar_ratchet.py --pull-request",
    ]
    missing = [marker for marker in order if marker not in body]
    assert not missing, missing
    positions = [body.index(marker) for marker in order]
    assert positions == sorted(positions), dict(zip(order, positions, strict=True))


def test_the_sonar_scanner_cache_is_keyed_and_pinned() -> None:
    body = JOBS["sonar"]
    scan_version = re.search(r"sonarqube-scan-action@[0-9a-f]{40} # (v[\d.]+)", body)
    assert scan_version, "the scan action is not pinned to a SHA"
    cache = next((step for step in _split_steps(body) if "actions/cache@" in step), "")
    assert re.search(r"uses: actions/cache@[0-9a-f]{40} # v[\d.]+", cache), cache
    assert "path: ~/.sonar/cache" in cache
    assert f"key: sonar-${{{{ runner.os }}}}-{scan_version[1]}" in cache


def test_coverage_still_checks_the_coverage_leg_after_the_docs_only_exit() -> None:
    body = JOBS["coverage"]
    assert "Docs-only change, or passed in the push run of this commit; coverage check is a no-op." in body
    assert 'test "${{ needs.coverage-shard.result }}" = success' in body.split("Docs-only change", 1)[1]


def test_superseded_pull_request_runs_are_cancelled_and_main_never_is() -> None:
    """A superseded PR run kept its runners busy for the run that replaced it; a push to main runs to completion."""
    header = CI.split("\njobs:\n", 1)[0]
    assert re.search(r"^concurrency:$", header, re.MULTILINE), "no workflow-level concurrency"
    group = re.search(r"^  group: (.+)$", header, re.MULTILINE)
    assert group, "no concurrency group"
    # GitHub cancels a run WAITING in a group even without cancel-in-progress: a push must never share one
    assert group[1] == "${{ github.workflow }}-${{ github.event.pull_request.number || github.run_id }}"
    assert "  cancel-in-progress: ${{ github.event_name == 'pull_request' }}" in header
    assert "cancel-in-progress: true" not in CI


def test_workflow_lint_and_the_sharpit_gate_run_inside_lint() -> None:
    """Each took a runner and its setup for 11-16 s of work; their steps moved into lint, none removed."""
    assert "workflow-lint" not in JOBS
    assert "sharpit-gate" not in JOBS
    lint = JOBS["lint"]
    for step in (
        "uvx --from actionlint-py==1.7.12.25 actionlint",
        "uvx zizmor@1.32.0 --offline --min-severity low .github/workflows",
        "pytest examples/fastapi_sqla/tests_gate -k fixed --sharpit --sharpit-junit=sharpit-junit.xml",
        '"! uv run --no-sync python -m pytest examples/fastapi_sqla/tests_gate -k n_plus_one --sharpit',
    ):
        assert step in lint, step


def test_zizmor_runs_online_on_a_schedule_and_uploads_sarif() -> None:
    workflow_path = Path(__file__).parents[1] / ".github" / "workflows" / "security-audit.yml"
    assert workflow_path.exists()
    workflow = workflow_path.read_text(encoding="utf-8")
    header, jobs = workflow.split("\njobs:\n", 1)
    assert re.search(r"^  schedule:$", header, re.MULTILINE)
    assert re.search(r"^  workflow_dispatch:$", header, re.MULTILINE)
    assert re.search(r"^permissions:\s*\{\s*\}$", header, re.MULTILINE)
    match = re.search(r"^  zizmor:\n(.*?)(?=^  [a-z-]+:|\Z)", jobs, re.MULTILINE | re.DOTALL)
    assert match
    job = match[1]
    assert re.search(r"^    permissions:\n      contents: read\n      security-events: write$", job, re.MULTILINE)
    assert all(
        re.fullmatch(r".*uses: [^@\s]+@[0-9a-f]{40} # v[^\s]+", line.strip())
        for line in workflow.splitlines()
        if "uses:" in line
    )
    job_version = re.search(r"zizmor@([0-9.]+)", job)
    assert job_version
    ci_version = re.search(r"zizmor@([0-9.]+)", CI)
    assert ci_version
    assert job_version[1] == ci_version[1]


def _matrix_jobs(body: str) -> int:
    """Jobs a matrix expands to: the product of its list keys plus its include rows (each a new combination here)."""
    lines = body.splitlines()
    if "      matrix:" not in lines:
        return 1
    block = []
    for line in lines[lines.index("      matrix:") + 1 :]:
        if len(line) - len(line.lstrip()) <= 6:
            break
        block.append(line)
    lists = [len(m[1].split(",")) for line in block if (m := re.fullmatch(r" {8}\w+: \[(.*)\]", line))]
    product = 1 if lists else 0
    for size in lists:
        product *= size
    return product + sum(1 for line in block if line.startswith("          - "))


def test_the_job_count_never_rises() -> None:
    """Every job pays setup and a slot in a 20-runner pool: lower these pins when a job goes, never raise them."""
    assert len(JOBS) == 19
    assert sum(_matrix_jobs(body) for body in JOBS.values()) == 51


SECOND_WAVE = {"test-shard-locked", "lowest-shard", "no-sqlalchemy-shard", "live"}


def test_the_jobs_that_set_the_wall_are_queued_before_the_other_legs() -> None:
    """GitHub serves an older batch of jobs first: the second wave waits for `ui`, whatever its result."""
    heavy = {name for name, body in JOBS.items() if _matrix_jobs(body) > 1} - {"test"} | {"lint", "vitest", "wheel"}
    assert heavy >= SECOND_WAVE
    for name in heavy:
        needs, condition = (
            next(line for line in JOBS[name].splitlines() if line.startswith(f"    {key}: ")).split(": ", 1)[1]
            for key in ("needs", "if")
        )
        if name == "test-shard-locked":  # after the coverage shards: sonar is queued no later than these eight jobs
            assert needs.startswith("[changes, ui, coverage-shard]"), name
            assert condition.startswith("${{ !cancelled() && needs.changes.outputs.code == 'true'"), name
        elif name in SECOND_WAVE:
            assert needs.startswith("[changes, ui]"), name
            assert condition.startswith("${{ !cancelled() && needs.changes.outputs.code == 'true'"), name
        else:
            assert needs.split(" #")[0] == "changes", name


def test_the_required_critical_path_is_listed_before_live() -> None:
    """The shards (Windows first) and the coverage leg set the required wall; the not-required live legs go last."""
    names = list(JOBS)
    assert names[:4] == ["changes", "test-shard", "coverage-shard", "lint"]
    rows = [line for line in JOBS["test-shard"].splitlines() if "shard:" in line]
    assert all("windows-latest" in row for row in rows[:6]), "the Windows shards are the long pole: first"
    assert names[-2:] == ["live", "live-check"]


# CI test-seconds per gate file (spec §1, the report's run). A file cannot be split across rows (an env partition would
# leak into the gates' own nested pytest runs), so the heaviest file on an OS is the ceiling for any row on that OS.
GATE_SECONDS = {
    "windows-latest": {
        "tests/masking/test_gates_bite.py": 745,
        "tests/masking/test_masking_scales_linearly.py": 556,
        "tests/masking/test_statement_surfaces.py": 330,
        "tests/scripts/test_lane_gate.py": 101,
    },
    "ubuntu-latest": {
        "tests/masking/test_gates_bite.py": 294,
        "tests/masking/test_masking_scales_linearly.py": 438,
        "tests/masking/test_statement_surfaces.py": 160,
        "tests/scripts/test_lane_gate.py": 6,
    },
}
GATE_ROW_OSES = ("windows-latest", "ubuntu-latest")  # one gate file group per job on both (owner decision)


def _gate_rows(os_name: str) -> list[list[str]]:
    """The gate files each masking-gates job on ``os_name`` runs: its matrix row's files put into the pytest line."""
    body = JOBS["masking-gates"]
    run = next(line for line in body.splitlines() if re.search(r"run:.*\bpytest\b", line))
    rows = re.findall(r"\{ os: ([\w-]+), part: [\w+-]+, files: \"([^\"]+)\" \}", body)
    if not rows and (oses := re.search(r"^\s+os: \[([^\]]+)\]", body, re.MULTILINE)):
        rows = [(name, "") for name in oses[1].split(", ")]
    return [
        re.findall(r"tests/\S+\.py", run.replace("${{ matrix.files }}", files))
        for name, files in rows
        if name == os_name
    ]


@pytest.mark.parametrize("os_name", GATE_ROW_OSES)
def test_each_os_runs_every_gate_file_in_exactly_one_row(os_name: str) -> None:
    files = [file for row in _gate_rows(os_name) for file in row]
    assert sorted(files) == sorted(OWN_JOB_FILES), os_name


@pytest.mark.parametrize("os_name", GATE_ROW_OSES)
def test_no_gate_row_outweighs_the_heaviest_gate_file(os_name: str) -> None:
    """Rows run in parallel, so the heaviest row sets the wall: no row may carry more than the heaviest file."""
    seconds = GATE_SECONDS[os_name]
    loads = [sum(seconds[file] for file in row) for row in _gate_rows(os_name)]
    assert loads, os_name
    assert max(loads) <= max(seconds.values()), f"{os_name}: row loads {loads}"


def test_masking_gate_artifacts_are_unique_per_row() -> None:
    from scripts.ci.shard_weights import parse_artifact

    body = JOBS["masking-gates"]
    for kind in ("junit", "overhead", "speed"):
        assert f"name: {kind}-masking-gates-${{{{ matrix.os }}}}-${{{{ matrix.part }}}}" in body, kind
    assert parse_artifact("overhead-masking-gates-windows-latest-gates-bite") == (
        "masking-gates",
        "windows-latest-gates-bite",
    )


# Windows has no SIGALRM: pytest-timeout's thread method calls os._exit at the deadline, and xdist reports the dead
# worker as "crashed" with no traceback. Tests that run nested git or pytest suites outlive the 60 s default under load.
NESTED_RUN_TESTS = (
    ("tests/scripts/test_lane_gate.py", "test_f5b_leased_log_needs_both_leased_tests"),
    ("tests/masking/test_a12_resolver.py", "test_the_driver_switch_put_back_fails_the_surface_row"),
    ("tests/test_ci_layout.py", "test_the_live_legs_partition_the_live_tests"),
)


@pytest.mark.parametrize(("path", "name"), NESTED_RUN_TESTS, ids=[name for _, name in NESTED_RUN_TESTS])
def test_a_nested_run_test_outlives_the_default_timeout(path: str, name: str) -> None:
    source = (Path(__file__).parent.parent / path).read_text(encoding="utf-8")
    head = source[: source.index(f"def {name}(")].rstrip().splitlines()[-3:]
    marks = [int(found) for line in head for found in re.findall(r"pytest\.mark\.timeout\((\d+)\)", line)]
    assert marks, f"{name} has no timeout mark"
    assert marks[0] >= 300, f"{name} timeout {marks[0]} s"


def _split_steps(job_body: str) -> list[str]:
    steps: list[str] = []
    current: list[str] = []
    for line in job_body.splitlines():
        if re.match(r"^\s*-\s+", line):
            if current:
                steps.append("\n".join(current))
            current = [line]
        elif current:
            current.append(line)
    if current:
        steps.append("\n".join(current))
    return steps


def _parse_step_fields(step_text: str) -> dict[str, str]:
    step: dict[str, str] = {"raw": step_text}
    for field in ("id", "if", "uses", "run", "name", "path"):
        m = re.search(rf"^\s*(?:-\s+)?{field}:\s*(.+)$", step_text, re.MULTILINE)
        if m:
            step[field] = m.group(1).strip()
    return step


def _parse_job_steps(job_body: str) -> list[dict[str, str]]:
    return [_parse_step_fields(text) for text in _split_steps(job_body)]


def _assert_job_upload_steps_scanned(job_name: str, job_body: str) -> None:
    steps = _parse_job_steps(job_body)
    upload_steps_found = 0
    for idx, step in enumerate(steps):
        if "actions/upload-artifact" not in step.get("uses", ""):
            continue
        artifact_name = step.get("name", "")
        if not (artifact_name.startswith(("junit-", "overhead-")) or artifact_name == "sharpit-gate-reports"):
            continue
        upload_steps_found += 1

        step_if = step.get("if", "")
        m = re.fullmatch(r"always\(\) && steps\.([a-zA-Z0-9_-]+)\.outcome == 'success'", step_if)
        assert m, (
            f"{job_name}: upload {artifact_name} if: is {step_if!r}, "
            f"expected \"always() && steps.<id>.outcome == 'success'\""
        )
        scan_id = m.group(1)

        preceding_steps = steps[:idx]
        matching_scan = [s for s in preceding_steps if s.get("id") == scan_id]
        assert matching_scan, f"{job_name}: scan step with id {scan_id} not found before upload {artifact_name}"
        scan_step = matching_scan[-1]
        assert scan_step.get("if") == "always()", f"{job_name}: scan step {scan_id} must run if: always()"
        run_cmd = scan_step.get("run", "")
        assert "scripts/ci/artifact_scan.py" in run_cmd, f"{job_name}: scan step {scan_id} must invoke artifact_scan.py"
        assert "--values-file" in run_cmd, f"{job_name}: scan step {scan_id} must pass --values-file"

        upload_path = step.get("path", "")
        if upload_path and upload_path not in ("|", ">"):
            assert upload_path in run_cmd, f"{job_name}: scan step {scan_id} missing path {upload_path}"
        else:
            for path_line in step["raw"].split("path:", 1)[1].splitlines():
                p = path_line.strip()
                if (
                    p
                    and p not in ("|", ">")
                    and not p.startswith("retention-days")
                    and not p.startswith("if-no-files-found")
                ):
                    assert p in run_cmd, f"{job_name}: scan step {scan_id} missing path {p}"
    assert upload_steps_found > 0, f"{job_name}: expected upload steps"


def test_every_upload_is_preceded_by_the_artifact_scan() -> None:
    target_jobs = [
        name
        for name, body in JOBS.items()
        if any(
            "actions/upload-artifact" in line and any(f"name: {p}" in body for p in ("junit-", "overhead-"))
            for line in body.splitlines()
        )
    ]
    assert target_jobs, "no jobs found with junit or overhead uploads"
    for job_name in target_jobs:
        body = JOBS[job_name]
        _assert_job_upload_steps_scanned(job_name, body)

        planted_body = re.sub(
            r"if:\s*always\(\) && steps\.[a-zA-Z0-9_-]+\.outcome == 'success'",
            "if: always()",
            body,
            count=1,
        )
        with pytest.raises(AssertionError):
            _assert_job_upload_steps_scanned(job_name, planted_body)


def test_a_wall_clock_budget_runs_with_the_timing_files(monkeypatch: pytest.MonkeyPatch) -> None:
    # found on #144 CI: the insights read budget (an absolute 2000 ms, no check_budget call) ran inside a parallel
    # Windows shard and failed at 2088 ms beside busy xdist workers
    monkeypatch.syspath_prepend(str(Path(__file__).parent.parent))
    from tests._shard import timing_files

    assert "tests/engine/insights/test_insights_service.py" in timing_files()


def _on_header() -> str:
    return CI.split("\npermissions:", 1)[0]


def test_pr_runs_every_python_and_both_oses() -> None:
    """The legs a pull request runs (the locked job is skipped there) still cover Python 3.12-3.14 and both OSes."""
    legs = {**_legs("test-shard"), **_legs("coverage-shard")}
    pythons = {re.sub(r"^\D+", "", leg) for leg in legs}
    oses = {leg.removesuffix(re.sub(r"^\D+", "", leg)) for leg in legs}
    assert "--python 3.12" in JOBS["lowest-shard"], "lowest is the pull request's 3.12 leg"
    assert pythons | {"3.12"} == {"3.12", "3.13", "3.14"}, pythons
    assert oses == {"windows-latest", "ubuntu-latest"}, oses


def test_locked_ubuntu_312_and_314_run_on_push_only() -> None:
    locked = JOBS.get("test-shard-locked", "")
    assert _legs("test-shard-locked") == {
        "ubuntu-latest3.12": [(i, 4) for i in range(1, 5)],
        "ubuntu-latest3.14": [(i, 4) for i in range(1, 5)],
    }
    assert "needs.changes.outputs.code == 'true' && github.event_name != 'pull_request' }}" in locked
    assert set(_legs("test-shard")) == {"windows-latest3.14"}, "the pull-request job is the Windows leg alone"
    assert "github.event_name" not in JOBS["test-shard"]
    assert re.search(r"^  workflow_dispatch:", _on_header(), re.MULTILINE), "dispatch must run the locked legs too"


def test_the_locked_job_runs_the_same_steps_as_the_pull_request_job() -> None:
    """Two jobs because a job-level `if` cannot read the matrix; the copies must never drift apart."""
    empty = "    steps:\n"  # a missing job fails the comparison below, not with a KeyError
    steps = [job.split("    steps:\n", 1)[1] for job in (JOBS["test-shard"], JOBS.get("test-shard-locked", empty))]
    assert steps[0] == steps[1]
    names = [re.search(r"^    name: (.+)$", JOBS[job], re.MULTILINE) for job in ("test-shard", "test-shard-locked")]
    assert names[0]
    assert names[1]
    assert names[0][1] == names[1][1]


def test_release_branches_run_on_push() -> None:
    push = re.search(r"^  push:\n    branches: \[(.*)\]$", _on_header(), re.MULTILINE)
    assert push, "no push branches"
    branches = {item.strip().strip('"') for item in push[1].split(",")}
    assert {"main", "mvp", "release/**"} <= branches
    # every push, release branches included, is its own concurrency group: none cancels another
    assert "${{ github.event.pull_request.number || github.run_id }}" in CI
    assert "cancel-in-progress: ${{ github.event_name == 'pull_request' }}" in CI


def _run_test_aggregator(
    event: str, results: dict[str, str], code_changed: str = "true"
) -> subprocess.CompletedProcess[str]:
    lines = JOBS["test"].splitlines()
    start = lines.index("        run: |") + 1
    script = textwrap.dedent("\n".join(lines[start:]))
    for job, result in results.items():
        script = script.replace("${{ needs." + job + ".result }}", result)
    return subprocess.run(
        [shutil.which("bash") or "bash", "-e", "-c", script],
        env={**os.environ, "CODE_CHANGED": code_changed, "GITHUB_EVENT_NAME": event},
        capture_output=True,
        text=True,
        check=False,
    )


GREEN = {"changes": "success", "test-shard": "success", "coverage-shard": "success", "lint": "success"}


def test_push_only_aggregators_pass_on_pr_and_require_shards_on_push() -> None:
    skipped = {**GREEN, "test-shard-locked": "skipped"}
    on_pr = _run_test_aggregator("pull_request", skipped)
    assert on_pr.returncode == 0, on_pr.stderr
    assert "run on push" in on_pr.stdout
    assert _run_test_aggregator("pull_request", {**skipped, "test-shard": "failure"}).returncode != 0
    assert _run_test_aggregator("push", {**GREEN, "test-shard-locked": "success"}).returncode == 0
    for bad in ("failure", "cancelled", "skipped"):
        assert _run_test_aggregator("push", {**GREEN, "test-shard-locked": bad}).returncode != 0, bad
    assert _run_test_aggregator("workflow_dispatch", {**GREEN, "test-shard-locked": "failure"}).returncode != 0
    docs_only = _run_test_aggregator("push", {**skipped, "test-shard": "skipped"}, code_changed="false")
    assert docs_only.returncode == 0


def test_the_wheel_job_runs_the_docs_tests_against_the_built_wheel() -> None:
    body = JOBS["wheel"]
    assert "SHARPIT_TEST_WHEEL" in body
    assert "tests/docs/test_bundled_docs.py" in body
    assert "tests/cli/test_docs.py" in body


NIGHTLY_LIVE = (CI_PATH.parent / "nightly-live.yml").read_text(encoding="utf-8")
NIGHTLY_IMAGES = [
    ("mysql80", "mysql:8.0"),
    ("mysql84", "mysql:8.4"),
    ("mariadb", "mariadb:10.11"),
    ("mariadb", "mariadb:11.4"),
    ("mariadb", "mariadb:11.8"),
    *[("postgresql", f"postgres:{major}") for major in range(14, 19)],
]


def _live_rows(text: str) -> list[tuple[str, str, str]]:
    """Each matrix row's server key, image and pinned oracle leg counts."""
    return re.findall(r'- \{ (?:key|server): (\w+), image: "?([^",]+)"?,.*?\blegs: "([^"]+)"', text)


def _nightly_check() -> str:
    """The nightly's check command on one line."""
    command = NIGHTLY_LIVE.split("scripts/ci/check_live_tests.py ", 1)[1].split("- name:", 1)[0]
    return " ".join(command.replace("\\\n", " ").split())


def test_the_nightly_requires_only_live_tests_that_exist() -> None:
    required = set(re.findall(r"\btest_\w+", _nightly_check()))
    defined = {
        name
        for path in (Path(__file__).parent / "live").glob("test_*.py")
        for name in re.findall(r"^def (test_\w+)", path.read_text(encoding="utf-8"), re.MULTILINE)
    }
    assert required - defined == set()


ORACLE_LAYERS = [
    "src/sharpit/engine/collectors/oracle",
    "src/sharpit/engine/dbread.py",
    "src/sharpit/engine/sqla/readonly.py",
    "src/sharpit/engine/tools04/_dbread.py",
    "src/sharpit/engine/tools04/oracle.py",
    "src/sharpit/fastapi/routes/oracle.py",
]


@pytest.mark.parametrize("layer", ORACLE_LAYERS)
def test_a_push_to_a_layer_of_the_oracle_panel_runs_its_live_tests(layer: str) -> None:
    assert (Path(__file__).parents[1] / layer).exists()
    pushed = re.findall(r'^      - "([^"]+)"$', NIGHTLY_LIVE.split("  schedule:", 1)[0], re.MULTILINE)
    assert layer in [path.removesuffix("/**") for path in pushed]


def test_the_nightly_checks_every_leg_and_required_test() -> None:
    assert _nightly_check() == (
        'live.xml --legs "${legs[@]}" --require test_a_server_answers=1 test_oracle_row '
        "test_a_refused_statement_keeps_its_value_hidden=1"
    )


def test_the_nightly_passes_its_matrix_legs_to_the_check() -> None:
    step = NIGHTLY_LIVE.split("- name: Require executed oracle tests", 1)[1].split("- name:", 1)[0]
    assert "LEGS: ${{ matrix.legs }}" in step
    assert 'read -r -a legs <<< "$LEGS"' in step


def test_the_nightly_pins_the_oracle_legs_ci_pins() -> None:
    # The SQLite leg needs no server, so only CI runs it (in its mysql84 job).
    ci = {key: legs.replace(" sqlite-default=2817", "") for key, _, legs in _live_rows(CI)}
    assert _live_rows(NIGHTLY_LIVE) == [(key, image, ci[key]) for key, image in NIGHTLY_IMAGES]


def _panel_source() -> str:
    return (Path(__file__).parent / "live" / "test_oracledb_panel.py").read_text(encoding="utf-8")


def test_the_oracledb_job_requires_every_test_of_the_panel() -> None:
    required = _oracledb_job().split("scripts/ci/check_live_tests.py oracledb.xml --require", 1)[1].split()
    defined = re.findall(r"^def (test_\w+)", _panel_source(), re.MULTILINE)
    assert [spec.partition("=")[0] for spec in required] == ["test_a_server_answers", *defined]
    assert [spec for spec in required if not re.fullmatch(r"\w+=[1-9]\d*", spec)] == []


def test_the_oracledb_job_starts_the_image_of_the_live_fixture() -> None:
    fixture = (Path(__file__).parent / "live" / "conftest.py").read_text(encoding="utf-8")
    image = "".join(re.search(r'"(gvenzl/oracle-free:[\w.-]+)"\s+"(@sha256:[0-9a-f]{64})"', fixture).groups())
    assert f"IMAGE: {image}\n" in _oracledb_job()


def test_the_oracledb_job_makes_and_masks_its_password() -> None:
    made, masked, used = (
        _oracledb_job().find(text) for text in ("$(openssl rand", '"::add-mask::$password"', "docker run")
    )
    assert 0 < made < masked < used


def test_a_push_runs_only_the_oracledb_job_of_the_nightly() -> None:
    push = NIGHTLY_LIVE.split("  push:\n", 1)[1].split("  schedule:\n", 1)[0]
    server = NIGHTLY_LIVE.split("\n  server:\n", 1)[1].split("\n  oracledb:\n", 1)[0]
    assert 'branches: [main, mvp, "release/**"]' in push
    for path in ("src/sharpit/engine/collectors/oracle/**", "src/sharpit/engine/masking.py", "uv.lock"):
        assert f'- "{path}"' in push
    assert "if: ${{ github.event_name != 'push' && !inputs.oracledb_only }}" in server
    assert "    if:" not in _oracledb_job().split("    steps:", 1)[0]


RELEASE = (Path(__file__).parent.parent / ".github" / "workflows" / "release.yml").read_text(encoding="utf-8")


def test_release_publishes_an_sbom_and_keeps_attestations_on() -> None:
    publish = RELEASE.split("  publish:\n", 1)[1]
    workflow_permissions = RELEASE.split("permissions:\n", 1)[1].split("jobs:\n", 1)[0]
    job_permissions = publish.split("    permissions:\n", 1)[1].split("    environment:\n", 1)[0]
    assert "id-token: write" not in workflow_permissions
    assert "id-token: write" in job_permissions
    assert "actions/download-artifact" in publish
    assert "files:" in publish
    release_files = publish.split("files:", 1)[1].split("generate_release_notes:", 1)[0]
    assert ".cdx.json" in release_files
    assert "attestations: false" not in publish


def test_release_smoke_test_installs_with_a_valid_uv_command() -> None:
    publish = RELEASE.split("  publish:\n", 1)[1]
    assert 'uv pip install --python "$RUNNER_TEMP/smoke/bin/python"' in publish


def test_release_sbom_is_built_outside_the_publishing_job() -> None:
    sbom_match = re.search(r"(?ms)^  sbom:\n(.*?)(?=^  [\w-]+:\n|\Z)", RELEASE)
    sbom = sbom_match.group(1) if sbom_match else ""
    publish = RELEASE.split("  publish:\n", 1)[-1]
    assert sbom_match is not None
    permissions_match = re.search(r"(?ms)^    permissions:\n(.*?)(?=^    steps:)", sbom)
    assert permissions_match is not None
    assert permissions_match.group(1) == "      contents: read\n"
    assert "cyclonedx-py requirements" in sbom
    assert "actions/upload-artifact@cf430e030ddbb5b0abf93d22962f4752f3646cd9" in sbom
    assert "needs: sbom" in publish
    assert "actions/download-artifact@9000827ccba6bdab643e8b6fd33ac0654aef8333" in publish
    assert "uvx" not in publish
    assert "cyclonedx" not in publish
    release_files = publish.split("files:", 1)[1].split("generate_release_notes:", 1)[0]
    assert ".cdx.json" in release_files


def test_the_tests_skipped_under_coverage_run_in_the_coverage_job_without_it() -> None:
    from scripts.ci.timing_files import uncovered_tests

    budgets = [step for step in _split_steps(JOBS["coverage-shard"]) if BUDGETS_ARGS in step]
    assert "@${{ runner.temp }}/uncovered.args" in budgets[0]
    marked = sum(
        len(re.findall(r"^@pytest\.mark\.uncovered\b", path.read_text(encoding="utf-8"), re.MULTILINE))
        for path in Path(__file__).parent.rglob("test_*.py")
    )
    assert marked > 0
    assert len(uncovered_tests()) == marked
