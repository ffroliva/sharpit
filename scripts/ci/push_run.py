"""One full run per release commit: wait for the ``push`` run of a pull request's head commit and take its result.

A push to ``release/**`` starts the full matrix, and an open pull request from that branch starts most of it again on
the same commit. The ``changes`` job of the pull request asks here instead. The answer is ``run=<id>`` on stdout (for
``GITHUB_OUTPUT``) only when the push run is over, green, and really ran the suite. A failed push run exits 1, so every
required check of the pull request fails with it. No answer means: run everything here.

    python scripts/ci/push_run.py <owner/repo> <head sha> <head branch>   # GH_TOKEN, permission actions: read
"""

import json
import os
import sys
import time
import urllib.request
from collections.abc import Callable
from typing import Any

APPEARS_SECONDS = 180  # both events of one git push arrive within seconds; an older head commit has its run already
POLL_SECONDS = 20
SUITE_JOB = "test shard ("  # a docs-only push is green without one: it proved nothing about the commits before it
COVERAGE_DATA = "coverage-data-0"  # the first shard's: the pull request's own Sonar analysis reads them all

Get = Callable[[str], Any]


def _newest(get: Get, sha: str, branch: str) -> dict[str, Any] | None:
    runs = get(f"actions/workflows/ci.yml/runs?event=push&head_sha={sha}&per_page=100")["workflow_runs"]
    mine = [run for run in runs if run["head_branch"] == branch and run["head_sha"] == sha and run["event"] == "push"]
    return max(mine, key=lambda run: run["id"], default=None)


def finished_run(get: Get, sha: str, branch: str, sleep: Callable[[float], object]) -> dict[str, Any] | None:
    """The push run of ``sha`` once it is over, or ``None`` when no such run appears."""
    waited = 0
    while True:
        run = _newest(get, sha, branch)
        if run is not None and run["status"] == "completed":
            return run
        if run is None and waited >= APPEARS_SECONDS:
            return None
        sleep(POLL_SECONDS)
        waited += POLL_SECONDS


def ran_the_suite(get: Get, run_id: int) -> bool:
    """Every suite shard passed (none skipped), and the coverage data is still there to analyse."""
    jobs = get(f"actions/runs/{run_id}/jobs?per_page=100")["jobs"]
    shards = [job["conclusion"] for job in jobs if job["name"].startswith(SUITE_JOB)]
    # by name: a run has more than one page of artifacts
    data = get(f"actions/runs/{run_id}/artifacts?name={COVERAGE_DATA}")["artifacts"]
    return bool(shards) and set(shards) == {"success"} and any(not artifact["expired"] for artifact in data)


def main(get: Get, sha: str, branch: str, sleep: Callable[[float], object] = time.sleep) -> int:
    run = finished_run(get, sha, branch, sleep)
    if run is None:
        print(f"no push run of {sha}: the full matrix runs here", file=sys.stderr)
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
    sys.exit(main(_github(sys.argv[1]), *sys.argv[2:4]))
