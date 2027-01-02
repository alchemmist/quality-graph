from __future__ import annotations

from typing import TYPE_CHECKING, cast

import pytest

from qg_github.approvals import ApprovalRecord, record_marker
from qg_github.artifacts import ArtifactError
from qg_github.commands import handle_command
from qg_github.compiler import compile_graph
from qg_github.publication import publish_workflow_run
from qg_github.routing import verify_routing
from quality_graph_core.graph import Graph
from quality_graph_core.policy import ApprovalTarget
from quality_graph_core.result import (
    ControlKind,
    FailureKind,
    Finding,
    JsonValue,
    Provenance,
    Result,
    ResultStatus,
    Severity,
)
from tests.integration.test_artifacts_http import archive, metadata
from tests.test_commands import direct_event
from tests.test_decision_publication import set_head
from tests.test_publication import JOBS_PATH, RUNS_PATH, event, last_write
from tests.test_reconciliation import HEAD, RUN, set_response, setup

if TYPE_CHECKING:
    from qg_github.github import MemoryGitHubPort

SOURCE = """
version: 0
runtime: {native-checks: false, action: 'owner/runtime@1111111111111111111111111111111111111111'}
profiles: {default: {}}
operations:
  lint: {run: make lint, policy: {approvals: {node: true}}}
  deep: {run: make deep}
  quick: {run: make quick}
  merge: {run: make merge}
  finish: {run: make finish}
flows:
  review:
    trigger: pull-request
    presentation: github-pr
    nodes:
      finish: {needs: [merge]}
      merge: {needs: [deep, quick], join: active}
      deep: {needs: [route.true]}
      quick: {needs: [route.false]}
      route: {type: decision, condition: {branch: dev}, needs: [lint]}
      lint: {}
"""
BLOCKED = "Blocked by upstream failure: deep, finish, merge, quick, route."


def _jobs(graph: Graph) -> dict[str, dict[str, JsonValue]]:
    return {
        node.id: {
            "run_id": 10,
            "run_attempt": 1,
            "name": node.title,
            "status": "completed",
            "conclusion": "failure" if node.id == "lint" else "skipped",
        }
        for node in graph.nodes
    }


def _failure(key: str = "lint") -> Result:
    digest = compile_graph(Graph.from_yaml(SOURCE)).graph_digest
    return Result(
        key,
        key.title(),
        ResultStatus.FAILED,
        Provenance("owner/repository", HEAD, 10, 1, digest, 42, "review", key),
        failure_kind=FailureKind.QUALITY,
        findings=(Finding("lint-error", Severity.ERROR, "Lint failed"),),
        notes=("See the lint report.",),
    )


def _port() -> MemoryGitHubPort:
    port = setup(source=SOURCE)
    set_head(port, SOURCE)
    jobs = _jobs(Graph.from_yaml(SOURCE).for_flow("review"))
    set_response(port, JOBS_PATH, {"jobs": list(jobs.values())})
    set_response(port, RUNS_PATH, {"workflow_runs": [RUN]})
    content = archive(_failure())
    port.downloads["/actions/artifacts/1/zip"] = content
    port.enqueue(
        "GET",
        "/actions/runs/10/artifacts?per_page=100&page=1",
        {"artifacts": [metadata(1, "quality-result-lint-1", content)]},
    )
    return port


def _body(port: MemoryGitHubPort) -> str:
    return next(
        cast("str", payload["body"])
        for method, path, payload in port.requests
        if method == "POST" and path == "/issues/42/comments" and isinstance(payload, dict)
    )


@pytest.mark.parametrize("approved", [False, True])
def test_blocked_decision_keeps_diagnostics_and_gate_fails_even_after_approval(
    *, approved: bool
) -> None:
    port = _port()
    if approved:
        target = ApprovalTarget(ControlKind.FINDING, "lint-error")
        record = ApprovalRecord(add=True, targets=(target,), actor="admin", source_comment_id=10)
        comment = {
            "id": 11,
            "user": {"login": "github-actions[bot]"},
            "created_at": "today",
            "updated_at": "today",
            "body": record_marker(record),
        }
        set_response(port, "/issues/42/comments?per_page=100&page=1", [comment])
    assert publish_workflow_run(port, event("completed")).status == ResultStatus.FAILED
    body = _body(port)
    assert "Checks blocked by upstream failure." in body
    assert "| Quick |" not in body
    assert "| Deep |" not in body
    assert "Inactive branch" not in body
    assert "Missing result artifacts" not in body
    assert "See the lint report." in body
    assert ("[x]" if approved else "[ ]") + " finding: `lint-error`" in body
    check = cast("dict[str, JsonValue]", last_write(port)[2])
    assert check["conclusion"] == "failure"
    assert BLOCKED in str(check["output"])


@pytest.mark.parametrize("target", ["lint", "lint-error"])
def test_can_ignore_active_failure_and_rerun_descendants(target: str) -> None:
    port = _port()
    port.enqueue("GET", "/collaborators/admin/permission", {"permission": "admin"})
    port.enqueue("POST", "/issues/comments/10/reactions", None)
    port.enqueue("POST", "/actions/runs/10/rerun-failed-jobs", None)
    assert handle_command(port, direct_event(f"/qg ignore {target}")).changed
    assert "quality-graph:approval" in _body(port)
    assert ("POST", "/actions/runs/10/rerun-failed-jobs", None) in port.requests


def test_status_distinguishes_blocked_nodes_from_invalid_evidence() -> None:
    port = _port()
    port.enqueue("POST", "/issues/comments/10/reactions", None)
    handle_command(port, direct_event("/qg status"))
    assert f"Result admission incomplete (1/6 nodes). {BLOCKED}" in _body(port)


@pytest.mark.parametrize("key", ["route", "quick", "merge", "finish"])
def test_blocked_jobs_must_be_skipped_without_artifacts(key: str) -> None:
    graph = Graph.from_yaml(SOURCE).for_flow("review")
    jobs = _jobs(graph)
    with pytest.raises(ArtifactError, match=f"upstream failure for node {key}"):
        verify_routing(graph, jobs, {key: _failure(key)})
    jobs[key]["conclusion"] = "success"
    with pytest.raises(ArtifactError, match=f"upstream failure for node {key}"):
        verify_routing(graph, jobs, {})


def test_artifact_failure_cannot_justify_skipping_a_decision() -> None:
    graph = Graph.from_yaml(SOURCE).for_flow("review")
    jobs = _jobs(graph)
    jobs["lint"]["conclusion"] = "success"
    with pytest.raises(ArtifactError, match="decision evidence for node route"):
        verify_routing(graph, jobs, {"lint": _failure()})


@pytest.mark.parametrize("conclusion", ["failure", "cancelled", "timed_out"])
@pytest.mark.parametrize("deep", [True, False])
def test_failed_ancestor_blocks_join_even_across_an_inactive_path(
    conclusion: str, *, deep: bool
) -> None:
    source = SOURCE.replace(", needs: [lint]", "").replace("[route.true]", "[route.true, lint]")
    graph = Graph.from_yaml(source).for_flow("review")
    jobs = _jobs(graph)
    jobs["lint"]["conclusion"] = conclusion
    marker = {"name": f"Decision: {str(deep).lower()}", "conclusion": "success"}
    jobs["route"].update(conclusion="success", steps=[marker])
    if not deep:
        jobs["quick"]["conclusion"] = "success"
    routing = verify_routing(graph, jobs, {})
    assert routing.decisions == {"route": deep}
    assert routing.inactive == ({"quick"} if deep else {"deep"})
    assert routing.blocked == ({"deep", "merge", "finish"} if deep else {"merge", "finish"})
