"""Accept declaration migrations that preserve every trusted required check."""

from __future__ import annotations

import base64
import re
from dataclasses import dataclass, replace
from typing import TYPE_CHECKING
from urllib.parse import quote

import yaml

from qg_github.admission import contract_conflict
from qg_github.artifacts import ArtifactError, DeclarationMismatchError, download_results
from qg_github.compiler import EXECUTION_WORKFLOW, compile_graph, is_native
from qg_github.decisions import path_plan
from qg_github.fork_runs import UTC_SECOND
from qg_github.github import GITHUB_PAGE_SIZE, GitHubError
from qg_github.presentation import pr_presentation_graph
from qg_github.routing import Routing, verify_routing
from quality_graph_core.graph import Graph, InvalidSelectorError
from quality_graph_core.json_values import JSON
from quality_graph_core.result import FailureKind, Provenance, Result, ResultStatus

if TYPE_CHECKING:
    from qg_github.artifacts import ArtifactExpectation
    from qg_github.github import GitHubPort
    from quality_graph_core.provider import GeneratedProject
    from quality_graph_core.result import JsonValue

MAX_DECLARATION_BYTES = 1_048_576


@dataclass(frozen=True)
class Execution:
    """Keep trusted job evidence separate from portable result artifacts."""

    graph: Graph
    results: dict[str, Result]
    routing_jobs: dict[str, dict[str, JsonValue]]
    routing: Routing

    @property
    def native_nodes(self) -> frozenset[str]:
        """Identify commands whose evidence comes directly from the verified workflow."""
        return _native_ids(self.graph)

    @property
    def missing(self) -> set[str]:
        """Require artifacts except for verified decisions and inactive jobs."""
        return (
            {node.id for node in self.graph.nodes}
            - self.results.keys()
            - self.routing.decisions.keys()
            - self.routing.inactive
        )


def read_pr_results(
    port: GitHubPort, graph: Graph, expectation: ArtifactExpectation, *, completed: bool = True
) -> Execution:
    """Verify run provenance while preserving the trusted checks and governance."""
    mismatch: DeclarationMismatchError | None = None
    if not completed or not _requires_jobs(graph):
        try:
            return _execution(port, graph, expectation, routed=False)
        except DeclarationMismatchError as error:
            mismatch = error

    projected, compiled = _verified_head(port, graph, expectation.head_sha, mismatch)
    if mismatch is not None and compiled.graph_digest == expectation.graph_digest:
        raise mismatch
    routed = completed and (_requires_jobs(projected) or _requires_jobs(graph))
    if routed:
        _verify_workflow(port, expectation.head_sha, compiled)
    current = replace(
        expectation,
        graph_digest=compiled.graph_digest,
        node_ids=frozenset(node.id for node in projected.nodes),
        flow_id=projected.flow_id,
        operation_ids={
            node.id: node.operation_id for node in projected.nodes if node.operation_id is not None
        },
    )
    return _execution(port, projected, current, routed=routed)


def _native_ids(graph: Graph) -> frozenset[str]:
    runtime = graph.provider.values.get("runtime")
    if isinstance(runtime, dict) and runtime.get("native-checks") is False:
        return frozenset()
    return frozenset(node.id for node in graph.nodes if is_native(node))


def _requires_jobs(graph: Graph) -> bool:
    return bool(_native_ids(graph)) or any(
        node.condition is not None or node.join_active for node in graph.nodes
    )


def _verified_head(
    port: GitHubPort, base: Graph, sha: str, mismatch: DeclarationMismatchError | None
) -> tuple[Graph, GeneratedProject]:
    """Compile head data against trusted checks even if no artifact carries a digest."""
    try:
        head = _head_declaration(port, sha)
        compiled = compile_graph(head)
        projected = pr_presentation_graph(head)
        reason = contract_conflict(base, projected) if projected is not None else "missing PR graph"
        if projected is not None and reason is None:
            return projected, compiled
    except InvalidSelectorError as error:
        reason = str(error)
    except (RuntimeError, ValueError, TypeError, yaml.YAMLError) as error:
        if isinstance(error, GitHubError) and error.throttled:
            raise
        if mismatch is not None:
            raise mismatch from error
        message = "PR head declaration could not be verified for routing"
        raise ArtifactError(message) from error
    message = (
        "PR declaration changes existing required checks or governance; "
        f"policy rejection: {reason}. Migration: "
        "https://github.com/alchemmist/quality-graph/blob/main/docs/security.md#graph-evolution"
    )
    if mismatch is not None:
        message += f" Artifact diagnostic: {mismatch}"
    raise DeclarationMismatchError(message) from mismatch


def _verify_workflow(port: GitHubPort, sha: str, compiled: GeneratedProject) -> None:
    """Only trust decision step names emitted by the exact generated PR workflow."""
    try:
        workflow = _head_file(port, sha, str(EXECUTION_WORKFLOW))
    except (RuntimeError, ValueError, TypeError) as error:
        if isinstance(error, GitHubError) and error.throttled:
            raise
        message = "PR head workflow could not be verified for routing"
        raise ArtifactError(message) from error
    if not any(
        item.path == EXECUTION_WORKFLOW and item.content == workflow for item in compiled.files
    ):
        message = "PR head workflow does not match the compiled PR declaration"
        raise ArtifactError(message)


def _head_declaration(port: GitHubPort, sha: str) -> Graph:
    if not re.fullmatch(r"[0-9a-f]{40}", sha):
        message = "expected an immutable PR head SHA"
        raise ValueError(message)
    return Graph.from_yaml(
        _head_file(port, sha, "qg.yaml"), lambda path: _head_file(port, sha, path)
    )


def _head_file(port: GitHubPort, sha: str, path: str) -> str:
    value = port.request("GET", f"/contents/{quote(path, safe='')}?ref={quote(sha, safe='')}")
    if not isinstance(value, dict):
        message = "head declaration response must be an object"
        raise TypeError(message)
    content = value.get("content")
    if not isinstance(content, str):
        message = "head declaration must be text"
        raise TypeError(message)
    decoded = base64.b64decode("".join(content.split()), validate=True)
    if len(decoded) > MAX_DECLARATION_BYTES:
        message = "head declaration exceeds the size limit"
        raise ValueError(message)
    return decoded.decode()


def _execution(
    port: GitHubPort, graph: Graph, expectation: ArtifactExpectation, *, routed: bool
) -> Execution:
    jobs: dict[str, dict[str, JsonValue]] = {}
    if routed or expectation.run_attempt != 1:
        try:
            jobs = _execution_jobs(port, graph, expectation)
        except RuntimeError as error:
            if not routed or (isinstance(error, GitHubError) and error.throttled):
                raise
            message = "workflow job evidence for routing is unavailable"
            raise ArtifactError(message) from error
        expectation = replace(
            expectation,
            node_attempts={
                key: JSON.integer(job["run_attempt"], "job attempt") for key, job in jobs.items()
            },
            node_conclusions={key: str(job["conclusion"]) for key, job in jobs.items()},
        )
    native = _native_ids(graph)
    portable = expectation.node_ids - native
    results = (
        download_results(port, replace(expectation, node_ids=portable))
        if any(node.id in portable and node.condition is None for node in graph.nodes)
        else {}
    )
    for node in graph.nodes:
        if routed and node.id in native and jobs[node.id]["conclusion"] != "skipped":
            results[node.id] = _native_result(expectation, node.id, node.title, jobs[node.id])
    routing = verify_routing(graph, jobs, results) if routed else Routing()
    return Execution(graph, results, jobs if routed else {}, routing)


def _native_result(
    expected: ArtifactExpectation, key: str, title: str, job: dict[str, JsonValue]
) -> Result:
    """Project a verified physical execution, retaining its original attempt on reruns."""
    steps = job.get("steps")
    outcomes = [step for step in steps if isinstance(step, dict)] if isinstance(steps, list) else []
    commands = [step.get("conclusion") for step in outcomes if step.get("name") == f"Run {title}"]
    gates = [
        step.get("conclusion")
        for step in outcomes
        if step.get("name") == "Check pending node approval"
    ]
    avoided = commands == ["skipped"] and gates == ["success"]
    if job.get("head_sha") != expected.head_sha or (
        job["conclusion"] == "success" and not avoided and commands != ["success"]
    ):
        message = f"invalid native command evidence for node {key}"
        raise ArtifactError(message)
    status, failure = {
        "success": (ResultStatus.SKIPPED if avoided else ResultStatus.PASSED, None),
        "failure": (
            ResultStatus.FAILED,
            FailureKind.COMMAND if commands == ["failure"] else FailureKind.INFRASTRUCTURE,
        ),
        "cancelled": (ResultStatus.CANCELLED, FailureKind.CANCELLATION),
    }.get(str(job["conclusion"]), (ResultStatus.FAILED, FailureKind.INFRASTRUCTURE))
    provenance = Provenance(
        expected.repository,
        expected.head_sha,
        expected.workflow_run_id,
        expected.node_attempts[key],
        expected.graph_digest,
        expected.pull_request,
        expected.flow_id,
        expected.operation_ids.get(key),
    )
    return Result(key, title, status, provenance, failure)


def _execution_jobs(
    port: GitHubPort, graph: Graph, expectation: ArtifactExpectation
) -> dict[str, dict[str, JsonValue]]:
    if expectation.run_attempt < 1:
        message = "workflow attempt must be positive"
        raise ArtifactError(message)
    by_title = {node.title: node.id for node in graph.nodes}
    plan = path_plan(graph.nodes)
    required = set(expectation.node_ids)
    if plan:
        for node in plan.nodes.values():
            del by_title[node.title]
        by_title[plan.title] = plan.id
        required.difference_update(plan.nodes)
        required.add(plan.id)
    selected = _physical_jobs(port, expectation, by_title, required)
    if plan:
        planner = selected.pop(plan.id)
        for key in plan.nodes:
            selected[key] = {**planner, "planned": True}
    return selected


def _physical_jobs(
    port: GitHubPort, expectation: ArtifactExpectation, by_title: dict[str, str], required: set[str]
) -> dict[str, dict[str, JsonValue]]:
    selected: dict[str, dict[str, JsonValue]] = {}
    copies: dict[str, dict[str, JsonValue]] = {}
    for attempt in range(expectation.run_attempt, 0, -1):
        jobs = _attempt_jobs(
            port, expectation.workflow_run_id, attempt if expectation.run_attempt > 1 else None
        )
        for node_id, job in _matched_jobs(
            jobs, by_title, selected, expectation.workflow_run_id, attempt
        ).items():
            previous = copies.get(node_id)
            if previous is not None and not _same_execution(previous, job):
                message = f"inconsistent copied job evidence for node {node_id} attempt {attempt}"
                raise ArtifactError(message)
            if _copied_job(job):
                copies[node_id] = job
                continue
            selected[node_id] = job
        if required <= selected.keys():
            return selected
    missing = ", ".join(sorted(required - selected.keys()))
    message = f"missing workflow job evidence for nodes: {missing}"
    raise ArtifactError(message)


def _attempt_jobs(port: GitHubPort, run_id: int, attempt: int | None) -> list[dict[str, JsonValue]]:
    jobs: list[dict[str, JsonValue]] = []
    path = f"attempts/{attempt}/jobs?" if attempt is not None else "jobs?filter=all&"
    page = 1
    while True:
        response = port.request(
            "GET",
            f"/actions/runs/{run_id}/{path}per_page={GITHUB_PAGE_SIZE}&page={page}",
        )
        values = response.get("jobs") if isinstance(response, dict) else None
        if not isinstance(values, list) or any(not isinstance(job, dict) for job in values):
            message = f"invalid workflow jobs response for attempt {attempt or 1}"
            raise ArtifactError(message)
        jobs.extend(job for job in values if isinstance(job, dict))
        if len(values) < GITHUB_PAGE_SIZE:
            return jobs
        page += 1


def _matched_jobs(
    jobs: list[dict[str, JsonValue]],
    by_title: dict[str, str],
    selected: dict[str, dict[str, JsonValue]],
    run_id: int,
    attempt: int,
) -> dict[str, dict[str, JsonValue]]:
    matched: dict[str, dict[str, JsonValue]] = {}
    for job in jobs:
        name = job.get("name")
        node_id = by_title.get(name) if isinstance(name, str) else None
        if node_id is None or node_id in selected:
            continue
        if node_id in matched:
            message = f"ambiguous workflow jobs for node {node_id} attempt {attempt}"
            raise ArtifactError(message)
        matched[node_id] = job
        conclusion = job.get("conclusion")
        if (
            type(job.get("run_id")) is not int
            or job.get("run_id") != run_id
            or type(job.get("run_attempt")) is not int
            or job.get("run_attempt") != attempt
            or job.get("status") != "completed"
            or not isinstance(conclusion, str)
        ):
            message = f"invalid workflow job evidence for node {node_id} attempt {attempt}"
            raise ArtifactError(message)
    return matched


def _copied_job(job: dict[str, JsonValue]) -> bool:
    """GitHub can create a new job record after the retained execution finished."""
    if job.get("run_attempt") == 1 and job.get("conclusion") == "skipped":
        return False
    created = job.get("created_at")
    completed = job.get("completed_at")
    return (
        isinstance(created, str)
        and isinstance(completed, str)
        and UTC_SECOND.fullmatch(created) is not None
        and UTC_SECOND.fullmatch(completed) is not None
        and completed < created
    )


def _same_execution(copy: dict[str, JsonValue], job: dict[str, JsonValue]) -> bool:
    started = job.get("started_at")
    created = job.get("created_at")
    return (
        isinstance(started, str)
        and UTC_SECOND.fullmatch(started) is not None
        and isinstance(created, str)
        and UTC_SECOND.fullmatch(created) is not None
        and created < str(copy["created_at"])
        and started <= str(copy["completed_at"])
        and isinstance(job.get("steps"), list)
        and all(
            copy.get(key) == job.get(key)
            for key in ("started_at", "completed_at", "conclusion", "steps")
        )
    )
