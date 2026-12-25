from __future__ import annotations

import base64
from typing import TYPE_CHECKING, cast

import pytest

from qg_github.commands import handle_command
from qg_github.compiler import compile_graph
from qg_github.github import GitHubError
from qg_github.publication import publish_workflow_run
from qg_github.reconciliation import reconcile_open_pulls
from quality_graph_core.graph import Graph
from quality_graph_core.result import FailureKind, JsonValue, Provenance, Result, ResultStatus
from tests.integration.test_artifacts_http import archive, metadata
from tests.test_commands import direct_event
from tests.test_publication import JOBS_PATH, RUNS_PATH, event
from tests.test_reconciliation import HEAD, RUN, set_response, setup

if TYPE_CHECKING:
    from qg_github.github import MemoryGitHubPort

SOURCE = """
version: 0
runtime: {action: 'owner/runtime@1111111111111111111111111111111111111111'}
profiles: {default: {}}
operations:
  quick: {run: make quick, policy: {approvals: {node: true}}}
  deep: {run: make deep}
  short: {run: make short}
  both: {run: make both}
  merge: {run: make merge}
  finish: {run: make finish}
flows:
  review:
    trigger: pull-request
    presentation: github-pr
    nodes:
      finish: {needs: [merge]}
      merge: {needs: [quick, deep, short], join: active}
      both: {needs: [quick, deep]}
      quick: {needs: [route.false]}
      deep: {needs: [nested.true]}
      short: {needs: [nested.false]}
      nested: {type: decision, condition: {branch: dev}, needs: [route.true]}
      route: {type: decision, condition: {changed: ['src/**']}}
"""
ARTIFACTS = "/actions/runs/10/artifacts?per_page=100&page=1"


def _steps(outcome: str) -> list[JsonValue]:
    return [
        {"name": "Evaluate decision", "conclusion": "success"},
        {"name": "Decision: true", "conclusion": "success" if outcome == "true" else "skipped"},
        {"name": "Decision: false", "conclusion": "success" if outcome == "false" else "skipped"},
    ]


def _jobs(branch: str = "quick") -> dict[str, dict[str, JsonValue]]:
    active = {branch, "route", "merge", "finish"}
    if branch != "quick":
        active.add("nested")
    jobs: dict[str, dict[str, JsonValue]] = {
        node.id: {
            "run_id": 10,
            "run_attempt": 1,
            "name": node.title,
            "status": "completed",
            "conclusion": "success" if node.id in active else "skipped",
        }
        for node in Graph.from_yaml(SOURCE).for_flow("review").nodes
    }
    jobs["route"]["steps"] = _steps("false" if branch == "quick" else "true")
    if branch != "quick":
        jobs["nested"]["steps"] = _steps("true" if branch == "deep" else "false")
    return jobs


def _port(
    jobs: dict[str, dict[str, JsonValue]],
    artifacts: tuple[str, ...] = ("quick", "merge", "finish"),
    *,
    quick_status: ResultStatus = ResultStatus.PASSED,
    finish_attempt: int = 1,
    source: str = SOURCE,
) -> MemoryGitHubPort:
    port = setup(source=SOURCE)
    set_response(port, JOBS_PATH, {"jobs": list(jobs.values())})
    digest = compile_graph(Graph.from_yaml(source)).graph_digest
    descriptors: list[JsonValue] = []
    for index, key in enumerate(artifacts, 1):
        status = quick_status if key == "quick" else ResultStatus.PASSED
        attempt = finish_attempt if key == "finish" else 1
        result = Result(
            key,
            key.title(),
            status,
            Provenance(port.repository, HEAD, 10, attempt, digest, 42, "review", key),
            FailureKind.COMMAND if status == ResultStatus.FAILED else None,
        )
        content = archive(result)
        descriptors.append(metadata(index, f"quality-result-{key}-{attempt}", content))
        port.downloads[f"/actions/artifacts/{index}/zip"] = content
    port.enqueue("GET", ARTIFACTS, {"artifacts": descriptors})
    return port


def _body(port: MemoryGitHubPort) -> str:
    return next(
        cast("str", payload["body"])
        for method, path, payload in port.requests
        if method == "POST" and path == "/issues/42/comments" and isinstance(payload, dict)
    )


@pytest.mark.parametrize(
    ("branch", "decisions", "inactive"),
    [
        ("quick", "route=false", "both, deep, nested, short"),
        ("short", "route=true, nested=false", "both, deep, quick"),
        ("deep", "route=true, nested=true", "both, quick, short"),
    ],
)
def test_only_verified_inactive_paths_are_neutral(
    branch: str, decisions: str, inactive: str
) -> None:
    port = _port(_jobs(branch), (branch, "merge", "finish"))
    assert publish_workflow_run(port, event("completed")).status == ResultStatus.PASSED
    body = _body(port)
    assert f"Decisions: {decisions}. Inactive nodes: {inactive}." in body
    assert "| Route | ✅ passed | Decision: " in body
    assert "| Both | ⏭️ skipped | Inactive branch |" in body
    assert "| Merge | ✅ passed |" in body
    assert "| Finish | ✅ passed |" in body
    assert "Authorized execution skip" not in body
    assert "Result ignored" not in body
    check = cast("dict[str, JsonValue]", port.requests[-1][2])
    assert check["conclusion"] == "success"
    assert f"Inactive nodes: {inactive}." in str(check["output"])


@pytest.mark.parametrize(
    "change",
    [
        {"conclusion": "failure"},
        {"conclusion": "cancelled"},
        {"conclusion": "skipped"},
        {"steps": None},
        {"steps": _steps("missing")},
        {"steps": _steps("true") + _steps("false")},
        {"steps": _steps("false") * 2},
        {"steps": [{"name": "Decision: false", "conclusion": "failure"}]},
        {"run_id": 11},
        {"run_attempt": True},
        {"run_attempt": 2},
        {"status": None},
    ],
)
def test_bad_decision_evidence_fails_closed(change: dict[str, JsonValue]) -> None:
    jobs = _jobs()
    jobs["route"].update(change)
    port = _port(jobs)
    assert publish_workflow_run(port, event("completed")).status == ResultStatus.FAILED
    assert "final dashboard could not be assembled" in _body(port)


@pytest.mark.parametrize("key", ["quick", "route", "nested", "deep", "merge"])
def test_missing_or_ambiguous_jobs_are_not_inactive(key: str) -> None:
    jobs = _jobs()
    removed = jobs.pop(key)
    for evidence in (jobs, {**jobs, key: removed, "duplicate": removed}):
        port = _port(evidence)
        assert publish_workflow_run(port, event("completed")).status == ResultStatus.FAILED


@pytest.mark.parametrize(
    ("key", "conclusion"),
    [("deep", "failure"), ("nested", "success"), ("quick", "skipped"), ("merge", "failure")],
)
def test_job_contradictions_cannot_be_masked_by_artifacts(key: str, conclusion: str) -> None:
    jobs = _jobs()
    jobs[key]["conclusion"] = conclusion
    port = _port(jobs)
    assert publish_workflow_run(port, event("completed")).status == ResultStatus.FAILED


@pytest.mark.parametrize("extra", ["deep", "route"])
def test_inactive_and_decision_nodes_cannot_supply_results(extra: str) -> None:
    port = _port(_jobs(), ("quick", "merge", "finish", extra))
    assert publish_workflow_run(port, event("completed")).status == ResultStatus.FAILED


@pytest.mark.parametrize(
    "status", [ResultStatus.FAILED, ResultStatus.SKIPPED, ResultStatus.WAITING]
)
def test_active_checks_still_must_pass_the_gate(status: ResultStatus) -> None:
    jobs = _jobs()
    if status is ResultStatus.FAILED:
        jobs["quick"]["conclusion"] = "failure"
    port = _port(jobs, quick_status=status)
    assert publish_workflow_run(port, event("completed")).status == ResultStatus.FAILED


def test_missing_active_artifact_is_not_excused_by_skipped_ancestors() -> None:
    port = _port(_jobs(), ("quick", "finish"))
    assert publish_workflow_run(port, event("completed")).status == ResultStatus.FAILED
    assert "Missing result artifacts for nodes: merge." in _body(port)


def test_reconciliation_and_status_use_the_same_verified_routing() -> None:
    port = _port(_jobs())
    reconcile_open_pulls(port, "main")
    assert "Inactive nodes: both, deep, nested, short." in _body(port)
    assert cast("dict[str, JsonValue]", port.requests[-1][2])["conclusion"] == "success"
    port.requests.clear()
    set_response(port, RUNS_PATH, {"workflow_runs": [RUN]})
    port.enqueue("POST", "/issues/comments/10/reactions", None)
    handle_command(port, direct_event("/qg status"))
    assert "admission complete (8/8 nodes)" in _body(port)


@pytest.mark.parametrize("replaced", [True, False])
def test_partial_rerun_uses_the_retained_decision_unless_reexecuted(*, replaced: bool) -> None:
    jobs = _jobs()
    port = _port(jobs, finish_attempt=2)
    current = [jobs.pop("finish") | {"run_attempt": 2}]
    if replaced:
        current.append(jobs["route"] | {"run_attempt": 2, "steps": _steps("true")})
    for attempt, records in ((2, current), (1, list(jobs.values()))):
        path = f"/actions/runs/10/attempts/{attempt}/jobs?per_page=100&page=1"
        port.enqueue("GET", path, {"jobs": records})
    retry = {"action": "completed", "workflow_run": RUN | {"run_attempt": 2}}
    outcome = publish_workflow_run(port, retry)
    assert outcome.status == (ResultStatus.FAILED if replaced else ResultStatus.PASSED)


def test_skipped_active_job_is_not_a_branch_skip() -> None:
    jobs = _jobs()
    jobs["merge"]["conclusion"] = "skipped"
    port = _port(jobs, ("quick", "finish"))
    reconcile_open_pulls(port, "main")
    assert cast("dict[str, JsonValue]", port.requests[-1][2])["conclusion"] == "failure"
    assert "unexpected skipped job for active node merge" in _body(port)


@pytest.mark.parametrize("change", ["addition", "rewire", "port", "condition", "join"])
def test_head_declaration_cannot_redirect_existing_required_checks(change: str) -> None:
    source = SOURCE + "      extra: {type: decision, condition: {branch: dev}}\n"
    if change == "rewire":
        source = source.replace("[merge]", "[merge, extra.true]")
    elif change == "port":
        source = source.replace("[route.false]", "[route.true]")
    elif change == "condition":
        source = source.replace("src/**", "docs/**")
    elif change == "join":
        source = source.replace(", join: active", "")
    jobs = _jobs()
    jobs["extra"] = jobs["route"] | {"name": "Extra"}
    port = _port(jobs, source=source)
    port.enqueue(
        "GET",
        f"/contents/qg.yaml?ref={HEAD}",
        {"content": base64.b64encode(source.encode()).decode()},
    )
    outcome = publish_workflow_run(port, event("completed"))
    if change == "addition":
        assert outcome.status == ResultStatus.PASSED
        assert "extra=false" in _body(port)
    else:
        assert outcome.status == ResultStatus.FAILED
        assert "changes existing required checks" in _body(port)


@pytest.mark.parametrize("reason", ["rate limited", "integration permission denied"])
def test_job_metadata_is_required_for_routing(reason: str, monkeypatch: pytest.MonkeyPatch) -> None:
    port = _port(_jobs())
    original = port.request

    def request(method: str, path: str, payload: JsonValue = None) -> JsonValue:
        if path == JOBS_PATH:
            raise GitHubError(method, path, 403, reason)
        return original(method, path, payload)

    monkeypatch.setattr(port, "request", request)
    if reason == "rate limited":
        with pytest.raises(GitHubError, match=reason):
            publish_workflow_run(port, event("completed"))
        assert all(method == "GET" for method, _, _ in port.requests)
    else:
        assert publish_workflow_run(port, event("completed")).status == ResultStatus.FAILED
        assert "workflow job evidence for routing is unavailable" in _body(port)


def test_malformed_job_list_fails_rather_than_assuming_no_inactive_branches() -> None:
    port = _port(_jobs())
    set_response(port, JOBS_PATH, {"jobs": None})
    assert publish_workflow_run(port, event("completed")).status == ResultStatus.FAILED
    assert "invalid workflow jobs response for attempt 1" in _body(port)
