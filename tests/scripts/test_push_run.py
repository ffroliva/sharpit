"""One full run per release commit: what a release pull request concludes from the push run of its head commit."""

# derived: sharpit's own CI (the push and the pull request of a release branch); no BootUI source

from __future__ import annotations

from typing import Any
from urllib.parse import parse_qs, urlsplit

import pytest
from tests.scripts._load import load_script

push_run = load_script("scripts/ci/push_run.py")
RUN = {"id": 7, "event": "push", "head_sha": "abc", "head_branch": "release/1", "status": "completed",
       "conclusion": "success", "html_url": "https://ci/7"}  # fmt: skip
PENDING = {**RUN, "status": "in_progress", "conclusion": None}
COVERAGE_SHARDS = [{"name": f"test shard (ubuntu-latest, 3.13, {n}/5)", "conclusion": "success"} for n in range(1, 6)]
SHARDS = [{"name": "test shard (windows-latest, 3.14, 1/6)", "conclusion": "success"}, *COVERAGE_SHARDS]
COVERAGE = [{"name": f"coverage-data-{n}", "expired": False} for n in range(5)]


def _run(
    answers: list[list[dict[str, Any]]], jobs: Any = SHARDS, artifacts: Any = COVERAGE, *mode: str
) -> tuple[int, int]:
    """The exit code and the number of waits; ``answers`` are the run lists of successive polls, the last one kept."""
    polls = iter(answers)
    seen: list[dict[str, Any]] = []
    waits: list[float] = []

    def get(path: str) -> Any:
        nonlocal seen
        if "workflows/ci.yml/runs" in path:
            seen = next(polls, seen)
            return {"workflow_runs": seen}
        if "/jobs?" in path:
            return {"jobs": jobs}
        query = parse_qs(urlsplit(path).query)
        named = [a for a in artifacts if a["name"] in query.get("name", [a["name"]])]
        return {"artifacts": named[: int(query.get("per_page", ["30"])[0])]}

    return push_run.main(get, "abc", "release/1", *mode, sleep=waits.append), len(waits)


def test_a_green_push_run_that_ran_the_suite_is_the_result(capsys: pytest.CaptureFixture[str]) -> None:
    assert _run([[RUN]]) == (0, 0)
    assert capsys.readouterr().out == "run=7\n"


def test_the_coverage_data_is_found_behind_a_full_page_of_other_artifacts(capsys: pytest.CaptureFixture[str]) -> None:
    """Run 51934058425 kept 103 artifacts, and the API answers with 100 at most."""
    others = [{"name": f"speed-{n}", "expired": False} for n in range(102)]
    assert _run([[RUN]], artifacts=others + COVERAGE) == (0, 0)
    assert capsys.readouterr().out == "run=7\n"


def test_an_unfinished_push_run_is_waited_for(capsys: pytest.CaptureFixture[str]) -> None:
    assert _run([[], [PENDING], [PENDING], [RUN]]) == (0, 3)
    assert capsys.readouterr().out == "run=7\n"


@pytest.mark.parametrize("conclusion", ["failure", "cancelled", "timed_out", "skipped", None])
def test_a_push_run_that_is_not_green_fails_the_pull_request(conclusion: str | None, capsys) -> None:
    assert _run([[{**RUN, "conclusion": conclusion}]]) == (1, 0)
    assert capsys.readouterr().out == ""


@pytest.mark.parametrize(
    ("jobs", "artifacts"),
    [
        ([], COVERAGE),
        ([{**SHARDS[0], "conclusion": "skipped"}], COVERAGE),
        ([*SHARDS, {**SHARDS[0], "conclusion": "skipped"}], COVERAGE),
        (SHARDS, []),
        (SHARDS, [{**COVERAGE[0], "expired": True}, *COVERAGE[1:]]),
        (SHARDS, COVERAGE[:-1]),
    ],
    ids=[
        "no-shard",
        "docs-only-push",
        "one-shard-skipped",
        "no-coverage-data",
        "expired-coverage-data",
        "one-shard-without-data",
    ],
)
@pytest.mark.parametrize("mode", [(), ("--coverage",)], ids=["result", "coverage"])
def test_a_green_push_run_that_proves_nothing_runs_the_matrix_here(
    mode: tuple[str, ...], jobs: Any, artifacts: Any, capsys: pytest.CaptureFixture[str]
) -> None:
    assert _run([[RUN]], jobs, artifacts, *mode) == (0, 0)
    assert capsys.readouterr().out == ""


@pytest.mark.parametrize("other", [{"head_branch": "release/2"}, {"head_sha": "def"}, {"event": "pull_request"}])
def test_no_push_run_of_this_commit_and_branch_runs_the_matrix_here(other: dict[str, str], capsys) -> None:
    assert _run([[{**RUN, **other}]]) == (0, push_run.APPEARS_SECONDS // push_run.POLL_SECONDS)
    assert capsys.readouterr().out == ""


def test_the_newest_push_run_decides() -> None:
    assert _run([[RUN, {**RUN, "id": 9, "conclusion": "failure"}]]) == (1, 0)


def test_the_coverage_of_an_unfinished_push_run_is_ready_with_its_last_shard(
    capsys: pytest.CaptureFixture[str],
) -> None:
    unfinished = [*COVERAGE_SHARDS, {"name": "sonar", "conclusion": None}]
    assert _run([[], [PENDING], [RUN]], unfinished, COVERAGE, "--coverage") == (0, 1)
    assert capsys.readouterr().out == "run=7\n"


@pytest.mark.parametrize(
    ("jobs", "artifacts"),
    [
        ([], COVERAGE),
        (COVERAGE_SHARDS[:-1], COVERAGE),
        ([*COVERAGE_SHARDS[:-1], {**COVERAGE_SHARDS[-1], "conclusion": None}], COVERAGE),
        ([*COVERAGE_SHARDS[:-1], {**COVERAGE_SHARDS[-1], "conclusion": "failure"}], COVERAGE),
        (COVERAGE_SHARDS, COVERAGE[:-1]),
    ],
    ids=["no-job-yet", "a-shard-not-listed", "attempt-2-runs-beside-the-data-of-attempt-1", "red-shard", "no-data"],
)
def test_incomplete_coverage_of_an_unfinished_push_run_is_waited_for(
    jobs: Any, artifacts: Any, capsys: pytest.CaptureFixture[str]
) -> None:
    """A re-run keeps the artifacts of the attempt before it, so the jobs of the latest attempt decide."""
    red = {**RUN, "conclusion": "failure"}
    assert _run([[PENDING], [PENDING], [red]], jobs, artifacts, "--coverage") == (1, 2)
    assert capsys.readouterr().out == ""


def test_the_result_of_an_unfinished_push_run_is_never_taken_from_its_coverage(
    capsys: pytest.CaptureFixture[str],
) -> None:
    assert _run([[PENDING], [{**RUN, "conclusion": "failure"}]]) == (1, 1)
    assert capsys.readouterr().out == ""


def test_the_coverage_of_a_missing_push_run_is_not_waited_for_longer_than_the_run(
    capsys: pytest.CaptureFixture[str],
) -> None:
    assert _run([[]], SHARDS, COVERAGE, "--coverage") == (0, push_run.APPEARS_SECONDS // push_run.POLL_SECONDS)
    assert capsys.readouterr().out == ""
