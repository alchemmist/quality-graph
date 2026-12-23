"""Discover publishable attempts using only repository-scoped GitHub metadata."""

from __future__ import annotations

import logging
import re
import time
from dataclasses import dataclass
from typing import TYPE_CHECKING
from urllib.parse import quote

import yaml

from qg_github.fork_runs import fork_pull, stable_base
from qg_github.github import GITHUB_PAGE_SIZE, GitHubError, GitHubPort, paged
from qg_github.publication import (
    PUBLISH_POLL_INTERVAL_SECONDS,
    PullRequestState,
    WorkflowRunEvent,
    reconcile_publication,
    retire_pending_check,
)
from quality_graph_core.json_values import JSON

if TYPE_CHECKING:
    from collections.abc import Callable, Mapping
    from pathlib import Path

    from quality_graph_core.result import JsonValue

SHA = re.compile(r"[0-9a-f]{40}")
WORKFLOW_PATH = ".github/workflows/quality-graph.yml"
RUN_STATUSES = ("queued", "in_progress", "completed", "waiting", "requested", "pending")
SEARCH_RUN_LIMIT = 1_000
UNVERIFIED_BASE = "skipped | Unverified fork base history | Synchronize the PR and start a new run"


def default_branch_for_event(
    environment: Mapping[str, str], event: Mapping[str, JsonValue], *expected_events: str
) -> str:
    """Require the expected default-branch event in the runner's own repository."""
    repo = JSON.object(event.get("repository"), "event repository")
    branch = JSON.string(repo.get("default_branch"), "default branch")
    if (
        environment.get("GITHUB_EVENT_NAME") not in expected_events
        or repo.get("full_name") != environment["GITHUB_REPOSITORY"]
        or environment.get("GITHUB_REF") != f"refs/heads/{branch}"
    ):
        message = "expected a trusted default-branch event"
        raise ValueError(message)
    return branch


@dataclass(frozen=True)
class _Candidate:
    pull: PullRequestState
    event: WorkflowRunEvent


@dataclass
class _Sample:
    head: str = "—"


SUMMARY_LIMIT = 100


def reconcile_open_pulls(port: GitHubPort, branch: str, summary: Path | None = None) -> None:
    """Sample each open default-branch PR once and revalidate immediately before writing."""
    failures: list[str] = []
    rows: list[str] = []
    total = 0
    try:
        for item in paged(port, f"/pulls?state=open&base={quote(branch, safe='')}"):
            number = JSON.integer(item.get("number"), "pull request number")
            total += 1
            sample = _Sample()
            row = "deferred | Reconciliation error | Inspect job logs before retrying"
            try:
                row = _reconcile_pull(port, branch, number, sample)
            except GitHubError as error:
                if error.throttled:
                    raise
                failures.append(
                    f"#{number}: {error.method} HTTP {error.status_code} {error.reason}".rstrip()
                )
            except (TypeError, ValueError, RuntimeError, yaml.YAMLError) as error:
                failures.append(f"#{number}: {type(error).__name__}")
            finally:
                if len(rows) < SUMMARY_LIMIT:
                    rows.append(f"| #{number} | {sample.head} | {row} |")
    finally:
        if summary is not None:
            try:
                with summary.open("a") as output:
                    output.write("\n## Reconciliation: open default-branch PRs\n\n")
                    output.write(
                        "| PR | Head | Outcome | Reason | Next action |\n|---|---|---|---|---|\n"
                    )
                    output.write("\n".join(rows))
                    output.write(f"\n\nConsidered: {total}; omitted rows: {total - len(rows)}.\n")
            except OSError:
                logging.getLogger(__name__).exception("Unable to append reconciliation summary")
    if failures:
        message = "Reconciliation failed for " + ", ".join(failures)
        raise RuntimeError(message)


def _reconcile_pull(port: GitHubPort, branch: str, number: int, sample: _Sample) -> str:
    candidate = _candidate(port, branch, number, sample)
    if isinstance(candidate, str):
        return candidate
    return _publish_candidate(port, branch, number, candidate)


def _publish_candidate(port: GitHubPort, branch: str, number: int, candidate: _Candidate) -> str:
    return reconcile_publication(
        port,
        candidate.event,
        candidate.pull,
        is_current=lambda: candidate == _candidate(port, branch, number),
    )


def verified_command_run(
    port: GitHubPort, number: int, branch: str, head_sha: str, base_sha: str
) -> dict[str, JsonValue] | None:
    """Use publication admission for fork commands and reject a changed PR snapshot."""
    candidate = _candidate(port, branch, number)
    if isinstance(candidate, str) or candidate.pull != PullRequestState(number, head_sha, base_sha):
        return None
    event = candidate.event
    return {"id": event.id, "run_attempt": event.attempt, "status": event.action}


def _candidate(
    port: GitHubPort, branch: str, number: int, sample: _Sample | None = None
) -> _Candidate | str:
    pull = port.request("GET", f"/pulls/{number}")
    if not isinstance(pull, dict) or pull.get("state") != "open" or pull.get("number") != number:
        return "skipped | Not the expected open PR | Verify PR state"
    head = JSON.object(pull.get("head"), "PR head")
    head_sha = JSON.string(head.get("sha"), "PR head SHA")
    valid_head = SHA.fullmatch(head_sha)
    if sample is not None and valid_head:
        sample.head = head_sha
    base = JSON.object(pull.get("base"), "PR base")
    base_sha = JSON.string(base.get("sha"), "PR base SHA")
    if not valid_head or base.get("ref") != branch or not SHA.fullmatch(base_sha):
        reason = "Invalid head revision" if not valid_head else "Invalid base revision or branch"
        return f"skipped | {reason} | Verify PR revisions"
    state = PullRequestState(number, head_sha, base_sha)
    latest = _latest_head_run(port, head_sha)
    if latest is None:
        return "deferred | No verifiable latest run | Check workflow runs and retry"
    run = port.request("GET", f"/actions/runs/{latest[0]}")
    if not isinstance(run, dict) or (run.get("id"), run.get("run_attempt")) != latest:
        return "deferred | Run attempt changed or unavailable | Retry reconciliation"
    return _verify_run(port, branch, state, pull, run)


def _verify_run(
    port: GitHubPort,
    branch: str,
    state: PullRequestState,
    pull: dict[str, JsonValue],
    run: dict[str, JsonValue],
) -> _Candidate | str:
    fork = run.get("pull_requests") == []
    if fork:
        associated = fork_pull(port, run)
        if (
            associated is not None
            and associated.get("number") == state.number
            and associated.get("node_id") == pull.get("node_id")
        ):
            run = run | {"pull_requests": [pull]}
    if not _matches_run(run, port.repository, state, branch):
        reason = (
            "Empty pull_requests metadata"
            if run.get("pull_requests") == []
            else "Run identity mismatch"
        )
        return f"skipped | {reason} | Inspect workflow and PR metadata"
    if fork and not stable_base(port, pull, run, branch, state.base_sha):
        return UNVERIFIED_BASE
    event = WorkflowRunEvent.from_value({"action": run["status"], "workflow_run": run})
    return _Candidate(state, event)


def _latest_head_run(port: GitHubPort, sha: str) -> tuple[int, int] | None:
    path = f"/actions/workflows/quality-graph.yml/runs?event=pull_request&head_sha={sha}"
    path = f"{path}&per_page={GITHUB_PAGE_SIZE}"
    first = JSON.object(port.request("GET", path), "workflow runs")
    count = JSON.integer(first.get("total_count"), "workflow run count")
    if not 0 < count <= SEARCH_RUN_LIMIT:
        return None
    runs: dict[int, int] = {}
    for offset in range(0, count, GITHUB_PAGE_SIZE):
        response = (
            first
            if offset == 0
            else JSON.object(
                port.request("GET", f"{path}&page={offset // GITHUB_PAGE_SIZE + 1}"),
                "workflow runs",
            )
        )
        values = JSON.array(response.get("workflow_runs"), "workflow runs")
        if response.get("total_count") != count or len(values) != min(
            GITHUB_PAGE_SIZE, count - offset
        ):
            return None
        for value in values:
            run = JSON.object(value, "workflow run")
            runs[JSON.integer(run.get("id"), "run id")] = JSON.integer(
                run.get("run_attempt"), "attempt"
            )
    return max(runs.items()) if len(runs) == count else None


def _matches_run(
    run: dict[str, JsonValue], repository: str, state: PullRequestState, branch: str
) -> bool:
    associations = JSON.array(run.get("pull_requests"), "associated pull requests")
    if len(associations) != 1:
        return False
    pull = JSON.object(associations[0], "associated PR")
    base = JSON.object(pull.get("base"), "associated PR base")
    head = JSON.object(pull.get("head"), "associated PR head")
    repo = JSON.object(run.get("repository"), "workflow repository")
    return (
        repo.get("full_name") == repository
        and run.get("status") in RUN_STATUSES
        and run.get("path") == WORKFLOW_PATH
        and run.get("event") == "pull_request"
        and run.get("head_sha") == state.head_sha
        and pull.get("number") == state.number
        and head.get("sha") == state.head_sha
        and base.get("sha") == state.base_sha
        and base.get("ref") == branch
        and JSON.integer(run.get("id"), "run id") > 0
        and JSON.integer(run.get("run_attempt"), "attempt") > 0
    )


def reconcile_fork_event(
    port: GitHubPort, event: dict[str, JsonValue], *, sleep: Callable[[float], None] = time.sleep
) -> bool:
    """Route empty-association workflow events through the revalidating candidate publisher."""
    run = event.get("workflow_run")
    if not isinstance(run, dict) or run.get("pull_requests") != []:
        return False
    repository = event.get("repository")
    start_action = "requested" if run.get("run_attempt", 1) == 1 else "in_progress"
    if (
        not isinstance(repository, dict)
        or repository.get("full_name") != port.repository
        or run.get("event") != "pull_request"
        or event.get("action") not in {start_action, "completed"}
    ):
        return True
    branch = JSON.string(repository.get("default_branch"), "default branch")
    pull = fork_pull(port, run)
    if pull is not None:
        number = JSON.integer(pull.get("number"), "PR number")
        while isinstance(candidate := _candidate(port, branch, number), _Candidate):
            if (candidate.event.id, candidate.event.attempt) != (
                run.get("id"),
                run.get("run_attempt"),
            ):
                break
            _publish_candidate(port, branch, number, candidate)
            if event.get("action") != "in_progress" or candidate.event.action == "completed":
                break
            sleep(PUBLISH_POLL_INTERVAL_SECONDS)
        if candidate == UNVERIFIED_BASE and event.get("action") == "completed":
            logging.getLogger(__name__).warning("PR #%s: %s", number, UNVERIFIED_BASE)
            retire_pending_check(
                port,
                JSON.string(run.get("head_sha"), "head SHA"),
                JSON.integer(run.get("id"), "run id"),
                JSON.integer(run.get("run_attempt"), "attempt"),
            )
    return True
