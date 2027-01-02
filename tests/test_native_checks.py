"""Exercise native commands through the same admission path as the PR publisher."""

from __future__ import annotations

from typing import TYPE_CHECKING, cast

import pytest
import yaml

from qg_github.approvals import ApprovalRecord, record_marker
from qg_github.artifacts import ArtifactError, ArtifactExpectation
from qg_github.compiler import EXECUTION_WORKFLOW, compile_graph, project_graph
from qg_github.declarations import read_pr_results
from qg_github.publication import publish_workflow_run
from quality_graph_core.graph import Graph
from quality_graph_core.policy import ApprovalTarget
from quality_graph_core.result import ControlKind, FailureKind, ResultStatus
from tests.test_decision_publication import HEAD_WORKFLOW, set_head
from tests.test_flow_compiler import SOURCE
from tests.test_graph import GRAPH
from tests.test_publication import JOBS_PATH, artifact, event, result_archive
from tests.test_reconciliation import HEAD, set_response, setup

if TYPE_CHECKING:
    from qg_github.github import MemoryGitHubPort
    from quality_graph_core.result import JsonValue

NATIVE = SOURCE.replace("native-checks: false, ", "")
MIXED = GRAPH.replace("      native-checks: false\n", "")
URL = "https://github.com/owner/repository/actions/runs/10/job/123"


def job(title: str, conclusion: str = "success", attempt: int = 1) -> dict[str, JsonValue]:
    return {
        "name": title,
        "id": 123 if title == "Lint" else 124,
        "run_id": 10,
        "run_attempt": attempt,
        "head_sha": HEAD,
        "html_url": URL if title == "Lint" else URL[:-1] + "4",
        "status": "completed",
        "conclusion": conclusion,
        "steps": [{"name": f"Run {title}", "conclusion": conclusion}],
    }


def native_port(*jobs: dict[str, JsonValue], source: str = NATIVE) -> MemoryGitHubPort:
    port = setup(source=source)
    set_head(port, source)
    set_response(port, JOBS_PATH, {"jobs": list(jobs)})
    return port


def test_plain_check_preserves_setup_and_fails_at_the_user_command() -> None:
    source = MIXED.replace(
        "- uses: actions/checkout", "- name: Run Formatting\n        uses: actions/checkout"
    )
    compiled = compile_graph(Graph.from_yaml(source))
    workflow = next(item.content for item in compiled.files if item.path == EXECUTION_WORKFLOW)
    jobs = yaml.safe_load(workflow)["jobs"]
    steps = jobs["format"]["steps"]
    assert len(steps) == 3
    assert steps[0]["name"] == "Setup: Formatting"
    assert steps[-1] == {"run": "make fmt-check", "id": "quality-command", "name": "Run Formatting"}
    assert jobs["lint"]["steps"][-1]["name"] == "Enforce Lint result"
    with pytest.raises(TypeError, match="native-checks"):
        compile_graph(Graph.from_yaml(SOURCE.replace("native-checks: false", "native-checks: 1")))


@pytest.mark.parametrize("conclusion", ["success", "failure", "cancelled", "timed_out"])
def test_native_dashboard_reads_jobs_once_without_artifacts(conclusion: str) -> None:
    port = native_port(job("Lint"), job("Test", conclusion))
    outcome = publish_workflow_run(port, event("completed"))
    assert outcome.status is (
        ResultStatus.PASSED if conclusion == "success" else ResultStatus.FAILED
    )
    paths = [path for _, path, _ in port.requests]
    assert paths.count(JOBS_PATH) == 1
    assert not any("artifacts" in path for path in paths)
    assert not port.downloaded
    body = next(
        payload
        for method, path, payload in port.requests
        if method == "POST" and path.endswith("/comments")
    )
    assert isinstance(body, dict)
    assert f"[Lint]({URL})" in str(body["body"])
    assert "Summary" not in str(body["body"])


@pytest.mark.parametrize("bad", ["workflow", "duplicate", "head", "skip", "empty", "post"])
def test_green_shortcuts_are_rejected(bad: str) -> None:
    check = job("Test")
    if bad == "head":
        check["head_sha"] = "b" * 40
    elif bad == "post":
        check["conclusion"] = "failure"
    elif bad == "skip":
        check["steps"] = [{"name": "Run Test", "conclusion": "skipped"}]
    elif bad == "empty":
        check["steps"] = []
    jobs = [job("Lint"), check]
    if bad == "duplicate":
        jobs.append(check)
    port = native_port(*jobs)
    if bad == "workflow":
        set_response(port, HEAD_WORKFLOW, {"content": "e30="})
    assert publish_workflow_run(port, event("completed")).status is ResultStatus.FAILED


def test_mixed_execution_fetches_only_the_declared_report() -> None:
    port = native_port(job("Formatting"), job("Lint"), source=MIXED)
    archive = result_archive("lint", "Lint", source=MIXED)
    descriptor = cast("JsonValue", artifact(1, "lint", archive))
    set_response(
        port, "/actions/runs/10/artifacts?per_page=100&page=1", {"artifacts": [descriptor]}
    )
    port.downloads["/actions/artifacts/1/zip"] = archive
    assert publish_workflow_run(port, event("completed")).status is ResultStatus.PASSED
    assert port.downloaded == ["/actions/artifacts/1/zip"]


def test_native_rerun_retains_original_job_and_blocks_failed_descendants() -> None:
    graph = Graph.from_yaml(NATIVE)
    digest = compile_graph(graph).graph_digest
    projected = project_graph(graph, "pull-request")
    expected = ArtifactExpectation(
        "owner/repository", 42, HEAD, 10, digest, frozenset({"lint", "test"}), run_attempt=2
    )
    port = native_port()
    second = "/actions/runs/10/attempts/2/jobs?per_page=100&page=1"
    first = second.replace("/2/", "/1/")
    set_response(port, first, {"jobs": [job("Lint")]})
    set_response(port, second, {"jobs": [job("Test", "failure", 2)]})
    execution = read_pr_results(port, projected, expected)
    assert execution.results["lint"].provenance.run_attempt == 1
    assert execution.results["test"].failure_kind == FailureKind.COMMAND
    assert execution.results["test"].provenance.run_attempt == 2
    set_response(port, second, {"jobs": [job("Lint", "failure", 2), job("Test", "skipped", 2)]})
    assert read_pr_results(port, projected, expected).routing.blocked == {"test"}
    set_response(port, second, {"jobs": [job("Test", "skipped", 2)]})
    with pytest.raises(ArtifactError, match="unexpected skipped"):
        read_pr_results(port, projected, expected)


@pytest.mark.parametrize("approved", [True, False])
@pytest.mark.parametrize("command", ["skipped", "failure"])
def test_native_approvals_require_current_ledger_and_never_waive_failure(
    *, approved: bool, command: str
) -> None:
    source = NATIVE.replace("run: make test", "run: make test, policy: {approvals: {node: true}}")
    compiled = compile_graph(Graph.from_yaml(source))
    workflow = next(item.content for item in compiled.files if item.path == EXECUTION_WORKFLOW)
    check = yaml.safe_load(workflow)["jobs"]["test"]
    gate, execute = check["steps"]
    assert gate["id"] == "quality-gate"
    assert execute["if"] == "steps.quality-gate.outputs.avoid != 'true'"
    assert "continue-on-error" not in execute
    assert check["permissions"]["pull-requests"] == "read"
    test = job("Test", "success" if command == "skipped" else "failure")
    test["steps"] = [
        {"name": gate["name"], "conclusion": "success"},
        {"name": execute["name"], "conclusion": command},
    ]
    port = native_port(job("Lint"), test, source=source)
    if approved:
        target = ApprovalTarget(ControlKind.NODE, "test")
        record = ApprovalRecord(add=True, targets=(target,), actor="admin", source_comment_id=10)
        comment: JsonValue = {
            "id": 11,
            "user": {"login": "github-actions[bot]"},
            "created_at": "today",
            "updated_at": "today",
            "body": record_marker(record),
        }
        set_response(port, "/issues/42/comments?per_page=100&page=1", [comment])
    outcome = publish_workflow_run(port, event("completed"))
    assert (outcome.status is ResultStatus.PASSED) == (approved and command == "skipped")


def test_native_inactive_branch_has_neither_artifact_nor_success() -> None:
    source = NATIVE.replace(
        "nodes: {lint: {}, test: {needs: [lint]}}",
        "nodes: {route: {type: decision, condition: {branch: dev}}, "
        "lint: {needs: [route.true]}, test: {needs: [route.false]}}",
        1,
    )
    decision = job("Route")
    decision["id"] = 125
    decision["steps"] = [{"name": "Decision: false", "conclusion": "success"}]
    port = native_port(decision, job("Lint", "skipped"), job("Test"), source=source)
    assert publish_workflow_run(port, event("completed")).status is ResultStatus.PASSED
    assert not port.downloaded
    body = next(
        payload
        for method, path, payload in port.requests
        if method == "POST" and path.endswith("/comments")
    )
    assert isinstance(body, dict)
    assert "[Test](" in str(body["body"])
    assert "[Lint](" not in str(body["body"])
