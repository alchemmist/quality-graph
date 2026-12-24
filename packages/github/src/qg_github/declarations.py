"""Accept declaration migrations that preserve every trusted required check."""

from __future__ import annotations

import base64
from dataclasses import replace
from typing import TYPE_CHECKING
from urllib.parse import quote

from qg_github.artifacts import ArtifactError, DeclarationMismatchError, download_results
from qg_github.compiler import compile_graph, pr_contract
from qg_github.fork_runs import UTC_SECOND
from qg_github.github import GITHUB_PAGE_SIZE, GitHubError
from qg_github.presentation import pr_presentation_graph
from quality_graph_core.graph import Graph

if TYPE_CHECKING:
    from qg_github.artifacts import ArtifactExpectation
    from qg_github.github import GitHubPort
    from quality_graph_core.result import JsonValue, Result

MAX_DECLARATION_BYTES = 1_048_576


def read_pr_results(
    port: GitHubPort, graph: Graph, expectation: ArtifactExpectation
) -> tuple[Graph, dict[str, Result]]:
    """Verify run provenance while preserving the trusted checks and governance."""
    expectation = _execution_expectation(port, graph, expectation)
    try:
        return graph, download_results(port, expectation)
    except DeclarationMismatchError as mismatch:
        try:
            head = _head_declaration(port, expectation.head_sha)
            compiled = compile_graph(head)
            projected = pr_presentation_graph(head)
        except (GitHubError, ValueError, TypeError) as error:
            if isinstance(error, GitHubError) and error.throttled:
                raise
            raise mismatch from error
        if projected is None or compiled.graph_digest == expectation.graph_digest:
            raise
        if not _preserves_required_checks(graph, projected):
            message = (
                "PR declaration changes existing required checks or governance; "
                "update the trusted base declaration before accepting these results. "
                f"Artifact diagnostic: {mismatch}"
            )
            raise DeclarationMismatchError(message) from mismatch
        current = replace(
            expectation,
            graph_digest=compiled.graph_digest,
            node_ids=frozenset(node.id for node in projected.nodes),
            flow_id=projected.flow_id,
            operation_ids={
                node.id: node.operation_id
                for node in projected.nodes
                if node.operation_id is not None
            },
        )
        current = _execution_expectation(port, projected, current)
        return projected, download_results(port, current)


def _preserves_required_checks(base: Graph, head: Graph) -> bool:
    """Allow additional nodes only when existing contracts remain identical."""
    required = {node.id for node in base.nodes}
    existing = tuple(node for node in head.nodes if node.id in required)
    return pr_contract(replace(head, nodes=existing)) == pr_contract(base)


def _head_declaration(port: GitHubPort, sha: str) -> Graph:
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


def _execution_expectation(
    port: GitHubPort, graph: Graph, expectation: ArtifactExpectation
) -> ArtifactExpectation:
    if expectation.run_attempt < 1:
        message = "workflow attempt must be positive"
        raise ArtifactError(message)
    if expectation.run_attempt == 1:
        return expectation
    by_title = {node.title: node.id for node in graph.nodes}
    attempts: dict[str, int] = {}
    conclusions: dict[str, str] = {}
    copies: dict[str, dict[str, JsonValue]] = {}
    for attempt in range(expectation.run_attempt, 0, -1):
        jobs = _attempt_jobs(port, expectation.workflow_run_id, attempt)
        for node_id, job in _matched_jobs(
            jobs, by_title, attempts, expectation.workflow_run_id, attempt
        ).items():
            previous = copies.get(node_id)
            if previous is not None and not _same_execution(previous, job):
                message = f"inconsistent copied job evidence for node {node_id} attempt {attempt}"
                raise ArtifactError(message)
            if _copied_job(job):
                copies[node_id] = job
                continue
            attempts[node_id] = attempt
            conclusions[node_id] = str(job["conclusion"])
        if expectation.node_ids <= attempts.keys():
            return replace(expectation, node_attempts=attempts, node_conclusions=conclusions)
    message = "missing workflow job evidence for result artifacts"
    raise ArtifactError(message)


def _attempt_jobs(port: GitHubPort, run_id: int, attempt: int) -> list[dict[str, JsonValue]]:
    jobs: list[dict[str, JsonValue]] = []
    page = 1
    while True:
        response = port.request(
            "GET",
            f"/actions/runs/{run_id}/attempts/{attempt}/jobs?per_page={GITHUB_PAGE_SIZE}&page={page}",
        )
        values = response.get("jobs") if isinstance(response, dict) else None
        if not isinstance(values, list) or any(not isinstance(job, dict) for job in values):
            message = f"invalid workflow jobs response for attempt {attempt}"
            raise ArtifactError(message)
        jobs.extend(job for job in values if isinstance(job, dict))
        if len(values) < GITHUB_PAGE_SIZE:
            return jobs
        page += 1


def _matched_jobs(
    jobs: list[dict[str, JsonValue]],
    by_title: dict[str, str],
    attempts: dict[str, int],
    run_id: int,
    attempt: int,
) -> dict[str, dict[str, JsonValue]]:
    matched: dict[str, dict[str, JsonValue]] = {}
    for job in jobs:
        name = job.get("name")
        node_id = by_title.get(name) if isinstance(name, str) else None
        if node_id is None or node_id in attempts:
            continue
        if node_id in matched:
            message = f"ambiguous workflow jobs for node {node_id} attempt {attempt}"
            raise ArtifactError(message)
        matched[node_id] = job
        conclusion = job.get("conclusion")
        if (
            job.get("run_id") != run_id
            or job.get("run_attempt") != attempt
            or job.get("status") != "completed"
            or not isinstance(conclusion, str)
        ):
            message = f"invalid workflow job evidence for node {node_id} attempt {attempt}"
            raise ArtifactError(message)
    return matched


def _copied_job(job: dict[str, JsonValue]) -> bool:
    """GitHub can create a new job record after the retained execution finished."""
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
