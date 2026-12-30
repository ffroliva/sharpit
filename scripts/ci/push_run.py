"""One full run per release commit: wait for the ``push`` run of a pull request's head commit and take its result.

A push to ``release/**`` starts the full matrix, and an open pull request from that branch starts most of it again on
the same commit. The ``changes`` job of the pull request asks here instead. The answer is ``run=<id>`` on stdout (for
``GITHUB_OUTPUT``) only when the push run is over, green, and really ran the suite. A failed push run exits 1, so every
required check of the pull request fails with it. No answer means: run everything here.

With ``--coverage`` the answer comes as soon as the coverage data of that run is complete, for the pull request's own
Sonar analysis. It says nothing about the result of the run: ask again without the option for that.

    python scripts/ci/push_run.py [--coverage] <owner/repo> <head sha> <head branch>   # GH_TOKEN, actions: read
"""

import json
import os
import re
import sys
import time
import urllib.request
from collections.abc import Callable
from typing import Any

APPEARS_SECONDS = 180  # both events of one git push arrive within seconds; an older head commit has its run already
POLL_SECONDS = 20
SUITE_JOB = "test shard ("  # a docs-only push is green without one: it proved nothing about the commits before it
COVERAGE_JOB = re.compile(r"test shard \(ubuntu-latest, 3\.13, (\d+)/(\d+)\)")  # shard i uploads coverage-data-<i - 1>

Get = Callable[[str], Any]


def _newest(get: Get, sha: str, branch: str) -> dict[str, Any] | None:
    runs = get(f"actions/workflows/ci.yml/runs?event=push&head_sha={sha}&per_page=100")["workflow_runs"]
    mine = [run for run in runs if run["head_branch"] == branch and run["head_sha"] == sha and run["event"] == "push"]
    return max(mine, key=lambda run: run["id"], default=None)


def coverage_shards(jobs: list[dict[str, Any]]) -> int:
    """How many shards the coverage leg has, or 0 until every one of them passed."""
    passed = [COVERAGE_JOB.fullmatch(job["name"]) for job in jobs if job["conclusion"] == "success"]
    shards = {int(match[1]): int(match[2]) for match in passed if match}
    total = max(shards.values(), default=0)
    return total if len(shards) == total else 0


def _jobs(get: Get, run_id: int) -> list[dict[str, Any]]:
    return get(f"actions/runs/{run_id}/jobs?per_page=100")["jobs"]  # of the latest attempt


def has_coverage(get: Get, run_id: int) -> bool:
    """Every coverage shard passed and its data is still there. The jobs decide: a re-run keeps older artifacts."""
    shards = coverage_shards(_jobs(get, run_id))
    # by name: a run has more than one page of artifacts
    data = [get(f"actions/runs/{run_id}/artifacts?name=coverage-data-{n}")["artifacts"] for n in range(shards)]
    return bool(data) and all(any(not artifact["expired"] for artifact in named) for named in data)


def awaited_run(
    get: Get, sha: str, branch: str, sleep: Callable[[float], object], *, coverage: bool
) -> dict[str, Any] | None:
    """The push run of ``sha`` once it is over (or has its ``coverage``), or ``None`` when no such run appears."""
    waited = 0
    while True:
        run = _newest(get, sha, branch)
        if run is not None and (run["status"] == "completed" or (coverage and has_coverage(get, run["id"]))):
            return run
        if run is None and waited >= APPEARS_SECONDS:
            return None
        sleep(POLL_SECONDS)
        waited += POLL_SECONDS


def ran_the_suite(get: Get, run_id: int) -> bool:
    """Every suite shard passed (none skipped), and the coverage data is still there to analyse."""
    shards = [job["conclusion"] for job in _jobs(get, run_id) if job["name"].startswith(SUITE_JOB)]
    return bool(shards) and set(shards) == {"success"} and has_coverage(get, run_id)


def main(get: Get, sha: str, branch: str, mode: str = "", sleep: Callable[[float], object] = time.sleep) -> int:
    run = awaited_run(get, sha, branch, sleep, coverage=mode == "--coverage")
    if run is None:
        print(f"no push run of {sha}: the full matrix runs here", file=sys.stderr)
        return 0
    if run["status"] != "completed":
        print(f"the coverage data of {run['html_url']} is complete", file=sys.stderr)
        print(f"run={run['id']}")
        return 0
    if run["conclusion"] != "success":
        print(f"::error::the push run of this commit ended {run['conclusion']}: {run['html_url']}", file=sys.stderr)
        return 1
    if not ran_the_suite(get, run["id"]):
        print(f"{run['html_url']} did not run the suite: the full matrix runs here", file=sys.stderr)
        return 0
    print(f"::notice::this commit passed the full matrix in {run['html_url']}", file=sys.stderr)
    print(f"run={run['id']}")
    return 0


def _github(repository: str) -> Get:
    def get(path: str) -> Any:
        request = urllib.request.Request(
            f"https://api.github.com/repos/{repository}/{path}",
            headers={"Authorization": f"Bearer {os.environ['GH_TOKEN']}", "Accept": "application/vnd.github+json"},
        )
        for attempt in range(5):
            try:
                with urllib.request.urlopen(request, timeout=30) as answer:
                    return json.load(answer)
            except OSError:  # a poll of many minutes meets one; the last is raised, and the job fails
                if attempt == 4:
                    raise
                time.sleep(POLL_SECONDS)
        raise AssertionError("unreachable")

    return get


if __name__ == "__main__":
    *option, repository, head_sha, head_branch = sys.argv[1:]
    sys.exit(main(_github(repository), head_sha, head_branch, "".join(option)))
