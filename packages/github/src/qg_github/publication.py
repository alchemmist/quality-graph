"""Publish trusted live and final pull-request Quality Graph state."""

from __future__ import annotations

import base64
import json
import re
import time
import urllib.parse
from collections import Counter
from dataclasses import dataclass, replace
from typing import TYPE_CHECKING, cast

from qg_github.approvals import approval_ledger
from qg_github.artifacts import ArtifactError, ArtifactExpectation
from qg_github.comments import find_managed_comment, write_managed_comment
from qg_github.compiler import compile_graph
from qg_github.dashboard import (
    DASHBOARD_MARKER,
    DashboardModel,
    DashboardNode,
    DashboardRun,
    final_dashboard,
    live_dashboard,
    pending_dashboard,
    render_dashboard,
)
from qg_github.decisions import path_plan
from qg_github.declarations import read_pr_results
from qg_github.description import ensure_dashboard_link
from qg_github.github import GITHUB_PAGE_SIZE, GitHubError, GitHubPort
from qg_github.labels import label_state_marker, parse_label_state, reconcile_labels
from qg_github.presentation import pr_presentation_graph
from qg_github.routing import decision_outcome
from quality_graph_core.graph import Graph
from quality_graph_core.json_values import JSON
from quality_graph_core.policy import ApprovalTarget, effective_graph
from quality_graph_core.result import ControlKind, FailureKind, JsonValue, Provenance, ResultStatus

if TYPE_CHECKING:
    from collections.abc import Callable, Mapping

    from qg_github.declarations import Execution
    from quality_graph_core.result import Result

PUBLISH_POLL_INTERVAL_SECONDS = 30.0


@dataclass(frozen=True)
class WorkflowRunEvent:
    """Carry trusted workflow-run identity from one GitHub event."""

    action: str
    event: str
    id: int
    attempt: int
    workflow_head_sha: str
    pull_head_sha: str | None
    url: str
    pull_request: int | None
    pull_base_sha: str | None = None

    @classmethod
    def from_value(cls, value: JsonValue) -> WorkflowRunEvent:
        """Narrow an untrusted GitHub event payload."""
        event = JSON.object(value, "workflow event")
        run = JSON.object(event.get("workflow_run"), "workflow run")
        pulls = JSON.array(run.get("pull_requests", []), "workflow pull requests")
        pull_number: int | None = None
        pull_head: str | None = None
        pull_base = None
        if len(pulls) == 1:
            pull = JSON.object(pulls[0], "workflow pull request")
            pull_number = JSON.optional_integer(pull.get("number"), "pull request number")
            base = pull.get("base")
            if isinstance(base, dict):
                pull_base = JSON.optional_string(base.get("sha"), "pull request base SHA")
            head = pull.get("head")
            if isinstance(head, dict):
                pull_head = JSON.optional_string(head.get("sha"), "pull request head SHA")
        return cls(
            JSON.string(event.get("action"), "workflow action"),
            JSON.string(run.get("event"), "workflow trigger event"),
            JSON.integer(run.get("id"), "workflow run id"),
            JSON.integer(run.get("run_attempt", 1), "workflow run attempt"),
            JSON.string(run.get("head_sha"), "workflow head SHA"),
            pull_head,
            JSON.string(run.get("html_url"), "workflow run URL"),
            pull_number,
            pull_base,
        )


@dataclass(frozen=True)
class PullRequestState:
    """Carry current trusted pull-request and base revision state."""

    number: int
    head_sha: str
    base_sha: str

    def matches(self, event: WorkflowRunEvent) -> bool:
        """Reject events tied to an older head or base revision."""
        return (
            event.pull_head_sha or event.workflow_head_sha
        ) == self.head_sha and event.pull_base_sha in (None, self.base_sha)


@dataclass(frozen=True)
class PublicationOutcome:
    """Describe whether and what the publisher updated."""

    published: bool
    status: ResultStatus | None = None
    comment_id: int | None = None


def publish_workflow_run(
    port: GitHubPort,
    event_value: JsonValue,
) -> PublicationOutcome:
    """Publish one trusted workflow-run event if it is current."""
    event = WorkflowRunEvent.from_value(event_value)
    if event.event != "pull_request" or event.action != "completed":
        return PublicationOutcome(published=False)
    number = event.pull_request
    if number is None:
        return PublicationOutcome(published=False)
    pull = _pull_request(port, number)
    if not pull.matches(event):
        return PublicationOutcome(published=False)
    if not _is_latest_run(port, event, number):
        return PublicationOutcome(published=False)
    graph = Graph.from_yaml(
        _repository_file(port, "qg.yaml", pull.base_sha),
        lambda path: _repository_file(port, path, pull.base_sha),
    )
    return _publish_completed_workflow_run(port, event, number, pull, graph)


def _publish_completed_workflow_run(
    port: GitHubPort,
    event: WorkflowRunEvent,
    number: int,
    pull: PullRequestState,
    graph: Graph,
) -> PublicationOutcome:
    compiled = compile_graph(graph)
    projected = pr_presentation_graph(graph)
    if projected is None:
        return PublicationOutcome(published=False)
    graph = projected
    run = DashboardRun(event.id, event.attempt, pull.head_sha, event.url)
    model, effective_results = _completed_dashboard(
        port,
        graph,
        compiled.graph_digest,
        pull,
        run,
    )

    def is_current() -> bool:
        return _is_latest_run(port, event, number) and _pull_request(port, number) == pull

    return _write_publication(
        port, graph, number, (model, effective_results), is_current=is_current
    )


def _newer_dashboard(body: str, run_id: int, attempt: int) -> bool:
    owner = re.search(r"Run `([0-9]{1,20})` attempt `([0-9]{1,20})` · head `[a-f0-9]+`\s*\Z", body)
    return owner is not None and (int(owner[1]), int(owner[2])) > (run_id, attempt)


def _write_publication(
    port: GitHubPort,
    graph: Graph,
    number: int,
    snapshot: tuple[DashboardModel, Mapping[str, Result] | None],
    *,
    is_current: Callable[[], bool],
) -> PublicationOutcome:
    model, effective_results = snapshot
    existing = find_managed_comment(port, number, DASHBOARD_MARKER)
    if existing and _newer_dashboard(existing.body, model.run_id, model.run_attempt):
        return PublicationOutcome(published=False)
    previous_labels = parse_label_state(existing.body) if existing is not None else frozenset()
    if effective_results is None and previous_labels:
        model = replace(model, managed_labels=tuple(sorted(previous_labels)))
    if not is_current():
        return PublicationOutcome(published=False)
    if effective_results is not None:
        reconcile_labels(
            port,
            number,
            graph,
            effective_results,
            previous_owned=previous_labels,
        )
        if not is_current():
            return PublicationOutcome(published=False)
    comment = write_managed_comment(
        port, number, DASHBOARD_MARKER, render_dashboard(model), existing
    )
    _publish_check(port, model)
    ensure_dashboard_link(port, number, comment.id)
    return PublicationOutcome(published=True, status=model.status, comment_id=comment.id)


def watch_workflow_run(
    port: GitHubPort,
    event_value: JsonValue,
    *,
    poll_interval: float = PUBLISH_POLL_INTERVAL_SECONDS,
    sleep: Callable[[float], None] = time.sleep,
) -> PublicationOutcome:
    """Serialize live dashboard updates from authoritative GitHub job state."""
    event = WorkflowRunEvent.from_value(event_value)
    start_action = "in_progress" if event.attempt > 1 else "requested"
    number = event.pull_request
    if event.event != "pull_request" or event.action != start_action or number is None:
        return PublicationOutcome(published=False)
    pull = _pull_request(port, number)
    if not pull.matches(event):
        return PublicationOutcome(published=False)
    if not _is_latest_run(port, event, number):
        return PublicationOutcome(published=False)
    graph = Graph.from_yaml(
        _repository_file(port, "qg.yaml", pull.base_sha),
        lambda path: _repository_file(port, path, pull.base_sha),
    )
    projected = pr_presentation_graph(graph)
    if projected is None:
        return PublicationOutcome(published=False)
    run = DashboardRun(event.id, event.attempt, pull.head_sha, event.url)
    if not _is_latest_run(port, event, number) or not _publish_check(
        port, pending_dashboard(projected, run)
    ):
        return PublicationOutcome(published=False)

    def is_current() -> bool:
        return _is_latest_run(port, event, number) and _pull_request(port, number) == pull

    while not publish_workflow_jobs(port, number, projected, run, is_current=is_current):
        sleep(poll_interval)
    outcome = (
        _publish_completed_workflow_run(port, event, number, pull, graph)
        if is_current()
        else PublicationOutcome(published=False)
    )
    if not outcome.published:
        retire_pending_check(port, run.head_sha, run.id, run.attempt)
        _mark_waiting_for_revision(port, event, pull, run)
    return outcome


def _mark_waiting_for_revision(
    port: GitHubPort, event: WorkflowRunEvent, pull: PullRequestState, run: DashboardRun
) -> None:
    """Replace only this attempt's dashboard when the PR advances without a successor."""
    number = pull.number
    current = _pull_request(port, number)
    if current == pull:
        return
    existing = find_managed_comment(port, number, DASHBOARD_MARKER)
    footer = f"Run `{run.id}` attempt `{run.attempt}` · head `{run.head_sha}`"
    if existing is None or not existing.body.rstrip().endswith(footer):
        return
    if not _is_latest_run(port, event, number) or _pull_request(port, number) != current:
        return
    body = (
        f"{label_state_marker(parse_label_state(existing.body))}\n\n"
        "## ⏳ Quality Graph — Waiting for GitHub Actions\n\n"
        f"Current HEAD: `{current.head_sha}`. No results yet for this commit.\n\n"
        f"Previous run `{run.id}` attempt `{run.attempt}` was superseded."
    )
    write_managed_comment(port, number, DASHBOARD_MARKER, body, existing)


def retire_pending_check(port: GitHubPort, sha: str, run_id: int, attempt: int) -> None:
    """Cancel only the pending aggregate for the exact run attempt."""
    check = _existing_check(port, sha, f"quality-graph:{run_id}:{attempt}")
    if check and check.get("status") == "in_progress":
        identifier = JSON.integer(check.get("id"), "check run id")
        port.request(
            "PATCH",
            f"/check-runs/{identifier}",
            {
                "status": "completed",
                "conclusion": "cancelled",
            },
        )


def publish_workflow_jobs(
    port: GitHubPort,
    number: int,
    nodes: tuple[DashboardNode, ...] | Graph,
    run: DashboardRun,
    *,
    is_current: Callable[[], bool] = lambda: True,
) -> bool:
    """Merge authoritative job lifecycle into the single live dashboard."""
    graph = None
    if isinstance(nodes, Graph):
        graph = nodes
        nodes = tuple(DashboardNode.from_node(node) for node in graph.nodes)
    jobs = _workflow_jobs(port, run.id)
    selected = _presentation_jobs(graph, nodes, jobs, run)
    statuses = {node_id: _workflow_job_status(job) for node_id, job in selected.items()}
    terminal = (
        run.attempt == 1
        and len(statuses) == len(nodes)
        and all(
            status not in {ResultStatus.WAITING, ResultStatus.IN_PROGRESS}
            for status in statuses.values()
        )
    )
    if terminal or not is_current():
        return True
    if (len(statuses) < len(nodes) or run.attempt > 1) and _workflow_run_completed(port, run.id):
        return True
    existing = find_managed_comment(port, number, DASHBOARD_MARKER)
    if existing and _newer_dashboard(existing.body, run.id, run.attempt):
        return True
    previous_labels = parse_label_state(existing.body) if existing is not None else frozenset()
    model = live_dashboard(
        nodes,
        statuses,
        run,
        managed_labels=tuple(sorted(previous_labels)),
        job_urls=_workflow_job_urls(selected, run),
    )
    if graph is not None:
        model = _planned_dashboard(model, graph, selected, run)
    if not is_current():
        return True
    comment = write_managed_comment(
        port, number, DASHBOARD_MARKER, render_dashboard(model), existing
    )
    if existing is None:
        ensure_dashboard_link(port, number, comment.id)
    return False


def _workflow_run_completed(port: GitHubPort, run_id: int) -> bool:
    run = JSON.object(port.request("GET", f"/actions/runs/{run_id}"), "workflow run")
    return JSON.string(run.get("status"), "workflow run status") == "completed"


def _workflow_jobs(port: GitHubPort, run_id: int) -> tuple[JsonValue, ...]:
    jobs: list[JsonValue] = []
    page = 1
    while True:
        response = JSON.object(
            port.request(
                "GET",
                f"/actions/runs/{run_id}/jobs?filter=all&per_page={GITHUB_PAGE_SIZE}&page={page}",
            ),
            "workflow jobs",
        )
        values = JSON.array(response.get("jobs", []), "workflow jobs")
        jobs.extend(values)
        if len(values) < GITHUB_PAGE_SIZE:
            return tuple(jobs)
        page += 1


def _optional_workflow_jobs(port: GitHubPort, run_id: int) -> tuple[JsonValue, ...]:
    try:
        return _workflow_jobs(port, run_id)
    except (RuntimeError, TypeError) as error:
        if isinstance(error, GitHubError) and error.throttled:
            raise
        return ()


def _workflow_job_status(job: Mapping[str, JsonValue]) -> ResultStatus:
    status = JSON.string(job.get("status"), "workflow job status")
    if status == "queued":
        return ResultStatus.WAITING
    if status in {"in_progress", "pending", "requested", "waiting"}:
        return ResultStatus.IN_PROGRESS
    if status != "completed":
        message = f"unsupported workflow job status: {status}"
        raise ValueError(message)
    conclusion = JSON.optional_string(job.get("conclusion"), "workflow job conclusion")
    if conclusion == "success":
        return ResultStatus.PASSED
    if conclusion == "skipped":
        return ResultStatus.SKIPPED
    if conclusion == "cancelled":
        return ResultStatus.CANCELLED
    return ResultStatus.FAILED


def _skipped_command(job: Mapping[str, JsonValue], title: str) -> bool:
    steps = job.get("steps")
    if job.get("conclusion") != "success" or not isinstance(steps, list):
        return False
    outcomes = [step for step in steps if isinstance(step, dict)]
    gates = [
        i for i, step in enumerate(outcomes) if step.get("name") == "Check pending node approval"
    ]
    collectors = [
        i for i, step in enumerate(outcomes) if step.get("name") == f"Collect {title} result"
    ]
    if len(gates) != 1 or len(collectors) != 1:
        return False
    commands = outcomes[gates[0] + 1 : collectors[0]]
    return (
        outcomes[gates[0]].get("conclusion") == "success"
        and bool(commands)
        and all(step.get("conclusion") == "skipped" for step in commands)
    )


def _completed_dashboard(
    port: GitHubPort,
    graph: Graph,
    graph_digest: str,
    pull: PullRequestState,
    run: DashboardRun,
) -> tuple[DashboardModel, Mapping[str, Result] | None]:
    expectation = ArtifactExpectation(
        port.repository,
        pull.number,
        pull.head_sha,
        run.id,
        graph_digest,
        frozenset(node.id for node in graph.nodes),
        graph.flow_id,
        {node.id: node.operation_id for node in graph.nodes if node.operation_id is not None},
        run_attempt=run.attempt,
    )
    permitted = {node.id for node in graph.nodes if node.policy.approvals.node}
    try:
        execution = read_pr_results(port, graph, expectation)
    except ArtifactError as error:
        nodes = tuple(DashboardNode.from_node(node) for node in graph.nodes)
        selected = _presentation_jobs(graph, nodes, _optional_workflow_jobs(port, run.id), run)
        statuses = {node_id: _fallback_status(job) for node_id, job in selected.items()}
        fallback = live_dashboard(nodes, statuses, run, job_urls=_workflow_job_urls(selected, run))
        fallback = _planned_dashboard(fallback, graph, selected, run)
        return (
            replace(
                fallback,
                status=ResultStatus.FAILED,
                message=(
                    f"The final dashboard could not be assembled: {error}. "
                    "Rows below show native job conclusions, not verified result artifacts."
                ),
            ),
            None,
        )
    graph, results = execution.graph, execution.results
    approvals = approval_ledger(port, pull.number)
    nodes = tuple(DashboardNode.from_node(node) for node in graph.nodes)
    selected = execution.routing_jobs or _workflow_node_jobs(
        nodes,
        _optional_workflow_jobs(port, run.id),
        run,
        attempts={
            node_id: result.provenance.run_attempt
            for node_id, result in results.items()
            if isinstance(result.provenance, Provenance)
        },
    )
    native = execution.native_nodes
    for key, result in results.items():
        if result.status is ResultStatus.SKIPPED:
            authorized = (
                key in permitted
                and ApprovalTarget(ControlKind.NODE, key) in approvals
                and (key in native or _skipped_command(selected.get(key, {}), result.title))
            )
            note = (
                "Command not executed: authorized whole-node ignore."
                if authorized
                else "No active authorized skip; a real result is required."
            )
            results[key] = replace(
                result,
                notes=(note,),
                status=ResultStatus.SKIPPED if authorized else ResultStatus.FAILED,
                failure_kind=None if authorized else FailureKind.PROTOCOL,
            )
    effective = effective_graph(graph, results, approvals)
    model = final_dashboard(
        graph, effective.results, run, job_urls=_workflow_job_urls(selected, run)
    )
    model = _planned_dashboard(model, graph, selected, run)
    return _summarize_execution(model, execution, effective.results, selected)


def _fallback_status(job: Mapping[str, JsonValue]) -> ResultStatus:
    try:
        return _workflow_job_status(job)
    except (TypeError, ValueError):
        return ResultStatus.FAILED


def _summarize_execution(
    model: DashboardModel,
    execution: Execution,
    effective: Mapping[str, Result],
    jobs: Mapping[str, Mapping[str, JsonValue]],
) -> tuple[DashboardModel, Mapping[str, Result] | None]:
    results = execution.results
    avoided = [key for key, result in results.items() if result.status is ResultStatus.SKIPPED]
    ran = [
        key
        for key, result in effective.items()
        if result.status is ResultStatus.SKIPPED and key not in avoided
    ]
    diagnostics = []
    routing = execution.routing
    if routing.decisions:
        choices = [f"{key}={str(value).lower()}" for key, value in routing.decisions.items()]
        diagnostics.append("Decisions: " + ", ".join(choices) + ".")
    if routing.inactive:
        diagnostics.append("Inactive nodes: " + ", ".join(sorted(routing.inactive)) + ".")
    if routing.blocked:
        diagnostics.append(
            "Blocked by upstream failure: " + ", ".join(sorted(routing.blocked)) + "."
        )
    messages = []
    if avoided:
        messages.append("Authorized execution skip: " + ", ".join(avoided) + ".")
    if ran:
        messages.append("Result ignored; execution was not avoided: " + ", ".join(ran) + ".")
    if missing := execution.missing - routing.blocked:
        model = replace(
            model,
            rows=tuple(
                replace(
                    row,
                    status=ResultStatus.CANCELLED
                    if jobs.get(row.node_id, {}).get("conclusion") == "cancelled"
                    else row.status,
                    metric="Missing result",
                )
                if row.node_id in missing
                else row
                for row in model.rows
            ),
        )
        messages.append(f"Missing result artifacts for nodes: {', '.join(sorted(missing))}.")
    model = replace(model, check_summary=" ".join(diagnostics + messages))
    if routing.blocked:
        messages.append("Checks blocked by upstream failure.")
    if missing or routing.blocked:
        return replace(model, status=ResultStatus.FAILED, message=" ".join(messages)), None
    if messages:
        model = replace(model, message=" ".join(messages))
    return model, effective


def _presentation_jobs(
    graph: Graph | None,
    nodes: tuple[DashboardNode, ...],
    jobs: tuple[JsonValue, ...],
    run: DashboardRun,
) -> dict[str, dict[str, JsonValue]]:
    plan = path_plan(graph.nodes) if graph else None
    if not plan:
        return _workflow_node_jobs(nodes, jobs, run)
    physical = tuple(node for node in nodes if node.node_id not in plan.nodes)
    selected = _workflow_node_jobs((*physical, DashboardNode(plan.id, plan.title)), jobs, run)
    planner = selected.pop(plan.id, None)
    if planner:
        for key in plan.nodes:
            selected[key] = {**planner, "planned": True}
    return selected


def _planned_dashboard(
    model: DashboardModel,
    graph: Graph,
    jobs: Mapping[str, Mapping[str, JsonValue]],
    run: DashboardRun,
) -> DashboardModel:
    """Project job markers for display only; never use preview data for admission."""
    nodes = {node.id: node for node in graph.nodes}
    active: set[str] = set()
    decisions: dict[str, bool] = {}
    blocked: set[str] = set()
    pending = failed = False
    for key in graph.node_order():
        node = nodes[key]
        incoming = (
            parent in active
            and (parent not in node.ports or decisions.get(parent) == node.ports[parent])
            for parent in node.needs
        )
        if not blocked.isdisjoint(node.needs) or any(
            jobs.get(parent, {}).get("conclusion") in ("failure", "cancelled", "timed_out")
            for parent in node.needs
        ):
            blocked.add(key)
        if not (any(incoming) if node.join_active else all(incoming)):
            continue
        active.add(key)
        if node.condition is not None:
            job = jobs.get(key, {})
            try:
                decisions[key] = decision_outcome(key, job)
            except ArtifactError:
                if job.get("status") == "completed":
                    failed = True
                else:
                    pending = True
    visible = {key for key in active if nodes[key].condition is None}
    rows = tuple(
        replace(row, metric="Blocked by upstream failure") if row.node_id in blocked else row
        for row in model.rows
        if row.node_id in visible
    )
    message = model.message
    if failed:
        message = "Could not determine all checks. See the workflow run."
    elif pending:
        message = "Determining checks…"
    elif not rows:
        message = "No checks selected."
    return replace(
        model,
        rows=rows,
        message=message,
        run_url=run.url,
        control_groups=tuple(group for group in model.control_groups if group.node_id in visible),
    )


def _pull_request(port: GitHubPort, number: int) -> PullRequestState:
    pull = JSON.object(port.request("GET", f"/pulls/{number}"), "pull request")
    head = JSON.object(pull.get("head"), "pull request head")
    base = JSON.object(pull.get("base"), "pull request base")
    return PullRequestState(
        number,
        JSON.string(head.get("sha"), "pull request head SHA"),
        JSON.string(base.get("sha"), "pull request base SHA"),
    )


def _is_latest_run(port: GitHubPort, event: WorkflowRunEvent, number: int) -> bool:
    path = "/actions/workflows/quality-graph.yml/runs?event=pull_request"
    seen: set[int] = set()
    count = None
    for page in range(1, 11):
        response = JSON.object(
            port.request("GET", f"{path}&per_page={GITHUB_PAGE_SIZE}&page={page}"), "workflow runs"
        )
        runs = JSON.array(response.get("workflow_runs", []), "workflow runs")
        total = JSON.optional_integer(response.get("total_count"), "workflow run count")
        if page > 1 and total != count:
            return False
        count = total
        if total is not None and len(runs) != min(GITHUB_PAGE_SIZE, total - len(seen)):
            return False
        matching = []
        for value in runs:
            run = JSON.object(value, "workflow run")
            run_id = JSON.optional_integer(run.get("id"), "workflow run id")
            if run_id is None or run_id in seen:
                return False
            seen.add(run_id)
            if _run_has_pull(run, number):
                matching.append(
                    (run_id, JSON.integer(run.get("run_attempt", 1), "workflow run attempt"))
                )
        if matching:
            return (event.id, event.attempt) == max(matching)
        if len(runs) < GITHUB_PAGE_SIZE or len(seen) == total:
            return False
    return False


def _run_has_pull(run: Mapping[str, JsonValue], number: int) -> bool:
    return any(
        JSON.object(value, "workflow pull request").get("number") == number
        for value in JSON.array(run.get("pull_requests", []), "workflow pull requests")
    )


def _repository_file(port: GitHubPort, path: str, ref: str) -> str:
    encoded_path = urllib.parse.quote(path, safe="")
    encoded_ref = urllib.parse.quote(ref, safe="")
    response = JSON.object(
        port.request("GET", f"/contents/{encoded_path}?ref={encoded_ref}"),
        "repository file",
    )
    content = JSON.string(response.get("content"), "repository file content")
    try:
        return base64.b64decode(content.replace("\n", ""), validate=True).decode()
    except (ValueError, UnicodeDecodeError) as error:
        message = f"repository file is not valid base64 UTF-8: {path}"
        raise ValueError(message) from error


def _publish_check(port: GitHubPort, model: DashboardModel) -> bool:
    """Reject delayed watcher starts that would reopen a completed attempt."""
    completed = model.status not in {ResultStatus.WAITING, ResultStatus.IN_PROGRESS}
    external_id = f"quality-graph:{model.run_id}:{model.run_attempt}"
    payload: dict[str, JsonValue] = {
        "name": "Quality Graph",
        "head_sha": model.head_sha,
        "external_id": external_id,
        "status": "completed" if completed else "in_progress",
        "details_url": next(
            (row.summary_url.split("#", 1)[0] for row in model.rows), model.run_url
        ),
        "output": {
            "title": "Quality Graph",
            "summary": model.check_summary or model.message or model.status.value,
        },
    }
    if completed:
        payload["conclusion"] = "success" if model.status is ResultStatus.PASSED else "failure"
    existing = _existing_check(port, model.head_sha, external_id)
    check_id = JSON.optional_integer(existing.get("id"), "check run id") if existing else None
    if check_id is None:
        port.request("POST", "/check-runs", payload)
        return True
    if not completed and existing and existing.get("status") in {"in_progress", "completed"}:
        return existing.get("status") == "in_progress"
    update = {key: value for key, value in payload.items() if key != "head_sha"}
    port.request("PATCH", f"/check-runs/{check_id}", update)
    return True


def _existing_check(port: GitHubPort, sha: str, external_id: str) -> dict[str, JsonValue] | None:
    path = (
        f"/commits/{sha}/check-runs?check_name=Quality%20Graph&filter=all"
        f"&per_page={GITHUB_PAGE_SIZE}"
    )
    page = 1
    page_ends: set[int] = set()
    while True:
        response = JSON.object(
            port.request("GET", path if page == 1 else f"{path}&page={page}"), "check runs"
        )
        checks = JSON.array(response.get("check_runs"), "check runs")
        for value in checks:
            check = JSON.object(value, "check run")
            app = check.get("app")
            if (
                isinstance(app, dict)
                and app.get("slug") == "github-actions"
                and check.get("external_id") == external_id
            ):
                return check
        if len(checks) < GITHUB_PAGE_SIZE:
            return None
        last = JSON.integer(JSON.object(checks[-1], "last check").get("id"), "last check id")
        if last in page_ends:
            message = "check run listing repeated a full page"
            raise ValueError(message)
        page_ends.add(last)
        page += 1


def reconcile_publication(
    port: GitHubPort,
    event: WorkflowRunEvent,
    pull: PullRequestState,
    *,
    is_current: Callable[[], bool],
) -> str:
    """Commit a single verified snapshot, once per completed attempt, without polling."""
    run = DashboardRun(event.id, event.attempt, pull.head_sha, event.url)
    existing = _existing_check(port, run.head_sha, f"quality-graph:{run.id}:{run.attempt}")
    if existing and existing.get("status") == "completed":
        return "skipped | Attempt already completed | No action"
    graph = Graph.from_yaml(
        _repository_file(port, "qg.yaml", pull.base_sha),
        lambda path: _repository_file(port, path, pull.base_sha),
    )
    projected = pr_presentation_graph(graph)
    if projected is None:
        return "skipped | No PR presentation | Check the base revision configuration"
    results = None
    if event.action == "completed":
        digest = compile_graph(graph).graph_digest
        model, results = _completed_dashboard(port, projected, digest, pull, run)
    else:
        nodes = tuple(DashboardNode.from_node(node) for node in projected.nodes)
        selected = _presentation_jobs(projected, nodes, _workflow_jobs(port, run.id), run)
        statuses = {node_id: _workflow_job_status(job) for node_id, job in selected.items()}
        model = live_dashboard(nodes, statuses, run, job_urls=_workflow_job_urls(selected, run))
        model = _planned_dashboard(model, projected, selected, run)
    if _write_publication(
        port, projected, pull.number, (model, results), is_current=is_current
    ).published:
        return "published | Current snapshot written | No action"
    return "deferred | Snapshot changed before write | Wait for next reconciliation"


def read_event_json(value: str) -> dict[str, JsonValue]:
    """Decode and narrow one GitHub event JSON document."""
    event = cast("JsonValue", json.loads(value))
    return JSON.object(event, "GitHub event")


def _workflow_node_jobs(
    nodes: tuple[DashboardNode, ...],
    jobs: tuple[JsonValue, ...],
    run: DashboardRun,
    *,
    attempts: Mapping[str, int] | None = None,
) -> dict[str, dict[str, JsonValue]]:
    titles = Counter(node.title for node in nodes)
    selected: dict[str, dict[str, JsonValue]] = {}
    for node in nodes:
        if titles[node.title] != 1:
            continue
        candidates = [
            job
            for job in jobs
            if isinstance(job, dict)
            and job.get("name") == node.title
            and job.get("run_id", run.id) == run.id
            and isinstance(attempt := job.get("run_attempt", run.attempt), int)
            and not isinstance(attempt, bool)
            and 0 < attempt <= run.attempt
            and (attempts is None or attempt == attempts.get(node.node_id, run.attempt))
        ]
        newest = max(
            (
                value
                for job in candidates
                if isinstance(value := job.get("run_attempt", run.attempt), int)
            ),
            default=0,
        )
        matches = [job for job in candidates if job.get("run_attempt", run.attempt) == newest]
        if len(matches) == 1:
            selected[node.node_id] = matches[0]
    return selected


def _workflow_job_urls(
    jobs: Mapping[str, Mapping[str, JsonValue]], run: DashboardRun
) -> dict[str, str]:
    urls: dict[str, str] = {}
    for node_id, job in jobs.items():
        url = job.get("html_url")
        identifier = job.get("id")
        attempt = job.get("run_attempt")
        if (
            job.get("run_id") != run.id
            or not isinstance(identifier, int)
            or isinstance(identifier, bool)
            or identifier <= 0
            or not isinstance(attempt, int)
            or isinstance(attempt, bool)
            or not 0 < attempt <= run.attempt
            or not isinstance(url, str)
        ):
            continue
        parsed = urllib.parse.urlsplit(url)
        if (
            parsed.scheme == "https"
            and parsed.netloc
            and not any(char in url for char in "\n\r()|")
        ):
            urls[node_id] = url
    return urls
