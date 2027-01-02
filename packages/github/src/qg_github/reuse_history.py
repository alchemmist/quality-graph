"""Verify original release check executions from GitHub metadata in the hosted planner."""

import json
import os
import re
import time
from collections.abc import Callable, Mapping
from datetime import datetime
from http import HTTPStatus
from http.client import HTTPSConnection
from typing import NamedTuple, NotRequired, TypedDict

_RUN_LIMIT = 31
_SNAPSHOT_LIMIT = 11
_JOB_PAGE_LIMIT = 20
_JOB_LIMIT = 100
_PAGE_BYTES = 4 * 1024 * 1024
_TRAIN = ".github/workflows/quality-graph-train.yml"


class _Policy(TypedDict):
    max_age: int


class _Repository(TypedDict):
    id: int
    full_name: str
    fork: bool


class _Run(TypedDict):
    id: int
    run_number: int
    run_attempt: int
    workflow_id: int
    path: str
    repository: _Repository
    head_repository: _Repository
    head_branch: str
    head_sha: str
    event: str


class _Step(TypedDict):
    name: str
    status: str
    conclusion: str
    started_at: str
    completed_at: str


class _Job(_Step):
    id: int
    run_id: int
    run_attempt: int
    head_sha: str
    steps: list[_Step]


class _Metadata(TypedDict):
    total_count: int
    workflow_runs: NotRequired[list[_Run]]
    jobs: NotRequired[list[_Job]]


class _Observation(NamedTuple):
    start: int
    end: int
    decision: dict[str, int | str]


def _require_metadata(*, valid: bool) -> None:
    if not valid:
        message = "Incomplete or ambiguous release history"
        raise ValueError(message)


def _unique[T](matches: list[T]) -> T:
    _require_metadata(valid=len(matches) == 1)
    return matches[0]


def _metadata(path: str) -> _Metadata:
    repo = os.environ["GITHUB_REPOSITORY"]
    _require_metadata(valid=os.environ["GITHUB_API_URL"] == "https://api.github.com")
    connection = HTTPSConnection("api.github.com", timeout=6)
    try:
        connection.request(
            "GET",
            f"/repos/{repo}/actions/{path}",
            headers={
                "User-Agent": "quality-graph",
                "Authorization": "Bearer " + os.environ["GH_TOKEN"],
                "X-GitHub-Api-Version": "2022-11-28",
            },
        )
        response = connection.getresponse()
        _require_metadata(valid=response.status == HTTPStatus.OK)
        content = response.read(_PAGE_BYTES + 1)
        _require_metadata(valid=len(content) <= _PAGE_BYTES)
        page: _Metadata = json.loads(content)
        return page
    finally:
        connection.close()


def _positive(number: int) -> bool:
    return type(number) is int and number > 0


def _trusted_run(run: _Run, current: _Run) -> bool:
    env = os.environ
    return (
        _positive(run["id"])
        and _positive(run["workflow_id"])
        and _positive(run["run_number"])
        and run["workflow_id"] == current["workflow_id"]
        and run["path"] == _TRAIN
        and run["event"] in ("workflow_dispatch", "schedule")
        and run["head_branch"] == env["GITHUB_REF_NAME"]
        and _positive(run["run_attempt"])
        and run["run_attempt"] == 1
        and re.fullmatch("[0-9a-f]{40}", run["head_sha"]) is not None
        and all(
            repo["full_name"] == env["GITHUB_REPOSITORY"]
            and _positive(repo["id"])
            and repo["id"] == int(env["GITHUB_REPOSITORY_ID"])
            and repo["fork"] is False
            for repo in (run["repository"], run["head_repository"])
        )
    )


def _recent_runs() -> list[_Run]:
    env = os.environ
    page = _metadata(f"workflows/quality-graph-train.yml/runs?per_page={_RUN_LIMIT}")
    runs = page["workflow_runs"]
    _require_metadata(
        valid=_positive(page["total_count"])
        and len(runs) == min(page["total_count"], _RUN_LIMIT)
        and len({run["id"] for run in runs}) == len(runs)
    )
    current = _unique([run for run in runs if run["id"] == int(env["GITHUB_RUN_ID"])])
    _require_metadata(
        valid=_trusted_run(current, current)
        and current["run_number"] == int(env["GITHUB_RUN_NUMBER"])
        and current["head_sha"] == env["GITHUB_SHA"] == env["GITHUB_WORKFLOW_SHA"]
        and env["GITHUB_WORKFLOW_REF"]
        == f"{env['GITHUB_REPOSITORY']}/{_TRAIN}@refs/heads/{env['GITHUB_REF_NAME']}"
        and env["GITHUB_RUN_ATTEMPT"] == "1"
    )
    sources = []
    for index, run in enumerate(runs):
        _require_metadata(valid=run["run_number"] == runs[0]["run_number"] - index)
        if run["id"] != current["id"] and run["head_branch"] == current["head_branch"]:
            _require_metadata(valid=_trusted_run(run, current))
            sources.append(run)
    return sources


def _passed(record: _Step) -> bool:
    return record["status"] == "completed" and record["conclusion"] == "success"


def _admitted_jobs(run: _Run) -> tuple[str, list[_Job]]:
    page = _metadata(f"runs/{run['id']}/attempts/1/jobs?per_page={_JOB_LIMIT}")
    jobs = page["jobs"]
    _require_metadata(
        valid=_positive(page["total_count"])
        and len(jobs) == page["total_count"] <= _JOB_LIMIT
        and len({job["id"] for job in jobs}) == len(jobs)
        and all(
            _positive(job["id"])
            and _positive(job["run_id"])
            and job["run_id"] == run["id"]
            and _positive(job["run_attempt"])
            and job["run_attempt"] == 1
            and job["head_sha"] == run["head_sha"]
            for job in jobs
        )
    )
    admission = _unique([job for job in jobs if job["name"] == "qg-admit"])
    if len(jobs) > 1 and all(job["conclusion"] == "skipped" for job in jobs if job != admission):
        return "", []
    planner = _unique([job for job in jobs if job["name"].startswith("QG reuse / ")])
    base = planner["name"].removeprefix("QG reuse / ")
    _require_metadata(
        valid=_passed(admission)
        and _passed(planner)
        and re.fullmatch("[0-9a-f]{40}", base) is not None
        and base != run["head_sha"]
    )
    return base, jobs


def _epoch(timestamp: str) -> int:
    _require_metadata(valid=timestamp.endswith("Z"))
    return int(datetime.fromisoformat(timestamp).timestamp())


def _execution(job: _Job) -> int | None:
    required = ["QG image", "QG reused", "QG execute", "QG enforce"]
    steps = job["steps"]
    selected = [step for step in steps if step["name"] in required]
    if [step["name"] for step in selected] != required or any(
        step["status"] != "completed" for step in steps
    ):
        return 0
    image, reused, command, enforce = selected
    if (
        _passed(image)
        and _passed(reused)
        and command["conclusion"] == enforce["conclusion"] == "skipped"
    ):
        return None
    if reused["conclusion"] != "skipped" or any(
        not _passed(step) for step in steps if step is not reused
    ):
        return 0
    return _epoch(command["completed_at"])


def _observe(job: _Job, base: str, image: str, key: str, age: int) -> _Observation | None:
    executed = _execution(job) if _passed(job) else 0
    if executed is None:
        return None
    start, end = _epoch(job["started_at"]), _epoch(job["completed_at"])
    _require_metadata(valid=0 < start <= end <= time.time())
    if not executed:
        return _Observation(start, end, {"reason": "not-passed"})
    _require_metadata(valid=start <= executed <= end)
    return _Observation(
        start,
        end,
        {
            "reason": "hit",
            "run": job["run_id"],
            "job": job["id"],
            "head": job["head_sha"],
            "base": base,
            "executed": executed,
            "expires": executed + age,
            "image": image,
            "key": key,
        }
        if executed + age > time.time()
        else {"reason": "expired"},
    )


def _resolve(records: list[_Observation]) -> dict[str, int | str]:
    if not records:
        return {"reason": "no-match"}
    latest = max(records, key=lambda record: record.end)
    if any(record.end >= latest.start for record in records if record is not latest):
        return {"reason": "conflict"}
    return latest.decision


def history(
    policies: Mapping[str, _Policy],
    snapshot: Callable[[str], tuple[str, dict[str, str]]],
    image: str,
) -> dict[str, dict[str, int | str]]:
    """Resolve each check independently, raising on any gap for planner-wide fallback."""
    current = os.environ["GITHUB_SHA"]
    workflow, keys = snapshot(current)
    snapshots = {current: (workflow, keys)}
    records: dict[str, list[_Observation]] = {node: [] for node in policies}
    pages = 0
    for run in _recent_runs():
        if pages >= _JOB_PAGE_LIMIT:
            break
        head = run["head_sha"]
        if head not in snapshots:
            if len(snapshots) >= _SNAPSHOT_LIMIT:
                break
            snapshots[head] = snapshot(head)
        source, candidates = snapshots[head]
        matched = [node for node in keys if keys[node] == candidates.get(node)]
        if workflow != source or not matched:
            continue
        pages += 1
        base, jobs = _admitted_jobs(run)
        if not jobs:
            continue
        for node in matched:
            prefix = f"QG release / {node} / "
            job = _unique([job for job in jobs if job["name"].startswith(prefix)])
            if job["name"] == prefix + image:
                record = _observe(job, base, image, keys[node], policies[node]["max_age"])
                if record:
                    records[node].append(record)
    return {node: _resolve(items) for node, items in records.items()}
