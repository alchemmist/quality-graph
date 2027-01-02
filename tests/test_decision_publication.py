from __future__ import annotations

import base64
from typing import TYPE_CHECKING, cast

import pytest

from qg_github.artifacts import ArtifactError, ArtifactExpectation
from qg_github.commands import handle_command
from qg_github.compiler import EXECUTION_WORKFLOW, compile_graph
from qg_github.dashboard import DashboardRun
from qg_github.declarations import read_pr_results
from qg_github.github import GitHubError
from qg_github.publication import publish_workflow_jobs, publish_workflow_run
from qg_github.reconciliation import reconcile_open_pulls
from quality_graph_core.graph import Graph
from quality_graph_core.result import FailureKind, JsonValue, Provenance, Result, ResultStatus
from tests.integration.test_artifacts_http import archive, metadata
from tests.test_commands import direct_event
from tests.test_publication import JOBS_PATH, RUNS_PATH, event, last_write
from tests.test_reconciliation import BASE, HEAD, RUN, RUNS, set_response, setup

if TYPE_CHECKING:
    from qg_github.github import MemoryGitHubPort

FLOW = """
version: 0
runtime: {native-checks: false, action: 'owner/runtime@1111111111111111111111111111111111111111'}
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
"""
SOURCE = (
    FLOW
    + """
      finish: {needs: [merge]}
      merge: {needs: [quick, deep, short], join: active}
      both: {needs: [quick, deep]}
      quick: {needs: [route.false]}
      deep: {needs: [nested.true]}
      short: {needs: [nested.false]}
      nested: {type: decision, condition: {branch: dev}, needs: [route.true]}
      route: {type: decision, condition: {changed: ['src/**']}}
"""
)
ONE_SIDED = (
    FLOW
    + """
      quick: {needs: [route.true]}
      route: {type: decision, condition: {changed: ['src/**']}}
"""
)
HEAD_DECLARATION = f"/contents/qg.yaml?ref={HEAD}"
HEAD_WORKFLOW = f"/contents/.github%2Fworkflows%2Fquality-graph.yml?ref={HEAD}"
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


def _file(source: str) -> dict[str, JsonValue]:
    return {"content": base64.b64encode(source.encode()).decode()}


def set_head(port: MemoryGitHubPort, source: str) -> str:
    compiled = compile_graph(Graph.from_yaml(source))
    workflow = next(item.content for item in compiled.files if item.path == EXECUTION_WORKFLOW)
    set_response(port, HEAD_DECLARATION, _file(source))
    set_response(port, HEAD_WORKFLOW, _file(workflow))
    return compiled.graph_digest


def _inactive_port(source: str = ONE_SIDED) -> MemoryGitHubPort:
    port = setup(source=ONE_SIDED)
    set_head(port, source)
    jobs = _jobs()
    jobs["quick"]["conclusion"] = "skipped"
    set_response(port, JOBS_PATH, {"jobs": [jobs["route"], jobs["quick"]]})
    set_response(port, ARTIFACTS, {"artifacts": []})
    return port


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
    digest = set_head(port, source)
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
@pytest.mark.parametrize("batch", [False, True])
def test_only_verified_inactive_paths_are_neutral(
    branch: str, decisions: str, inactive: str, *, batch: bool
) -> None:
    source = SOURCE
    jobs = _jobs(branch)
    if batch:
        source = SOURCE.replace("branch: dev", "changed: ['tests/**']")
        del jobs["nested"]
        jobs["route"]["name"] = "Quality Graph: changed paths"
        jobs["route"]["steps"] = [
            {"name": f"Decision route: {str(branch != 'quick').lower()}", "conclusion": "success"},
            {"name": f"Decision nested: {str(branch != 'short').lower()}", "conclusion": "success"},
        ]
    port = _port(jobs, (branch, "merge", "finish"), source=source)
    set_response(port, f"/contents/qg.yaml?ref={BASE}", _file(source))
    assert publish_workflow_run(port, event("completed")).status == ResultStatus.PASSED
    body = _body(port)
    assert "Decisions:" not in body
    assert "Inactive nodes:" not in body
    assert "| [Routing](" not in body
    assert [line.split("](")[0] for line in body.splitlines() if line.startswith("| ")][2:] == [
        "| [Finish",
        "| [Merge",
        f"| [{branch.title()}",
    ]
    assert "Authorized execution skip" not in body
    assert "Result ignored" not in body
    check = cast("dict[str, JsonValue]", last_write(port)[2])
    assert check["conclusion"] == "success"
    assert f"Decisions: {decisions}." in str(check["output"])
    assert f"Inactive nodes: {inactive}." in str(check["output"])


def test_first_attempt_inactive_skip_can_complete_before_creation() -> None:
    jobs = _jobs()
    jobs["both"]["created_at"] = "2026-12-26T12:49:55Z"
    jobs["both"]["completed_at"] = "2026-12-26T12:49:54Z"
    port = _port(jobs, ("quick", "merge", "finish"))
    assert publish_workflow_run(port, event("completed")).status == ResultStatus.PASSED
    assert "| [Both](" not in _body(port)


def test_verified_inactive_path_needs_no_artifacts() -> None:
    port = _inactive_port()
    assert publish_workflow_run(port, event("completed")).status == ResultStatus.PASSED
    assert "No checks selected." in _body(port)
    assert port.downloaded == []


def test_forged_decision_markers_cannot_skip_every_check() -> None:
    port = _inactive_port()
    workflow = compile_graph(Graph.from_yaml(ONE_SIDED)).files[0].content
    forged = workflow.replace("decision = bool(", "decision = False and bool(")
    set_response(port, HEAD_WORKFLOW, _file(forged))
    assert publish_workflow_run(port, event("completed")).status == ResultStatus.FAILED
    assert "workflow does not match the compiled PR declaration" in _body(port)
    assert cast("dict[str, JsonValue]", last_write(port)[2])["conclusion"] == "failure"


def test_regenerated_changed_condition_cannot_skip_every_check() -> None:
    port = _inactive_port(ONE_SIDED.replace("src/**", "docs/**"))
    assert publish_workflow_run(port, event("completed")).status == ResultStatus.FAILED
    assert "changes existing required checks" in _body(port)


def test_matching_base_artifacts_cannot_hide_a_changed_condition() -> None:
    port = _port(_jobs())
    set_head(port, SOURCE.replace("src/**", "docs/**"))
    assert publish_workflow_run(port, event("completed")).status == ResultStatus.FAILED
    assert "changes existing required checks" in _body(port)


def test_migration_adding_a_decision_also_requires_the_compiled_workflow() -> None:
    base = FLOW + "      quick: {}\n"
    head = base + "      route: {type: decision, condition: {branch: dev}}\n"
    port = _port(_jobs(), ("quick",), source=head)
    set_response(port, f"/contents/qg.yaml?ref={BASE}", _file(base))
    set_response(port, HEAD_WORKFLOW, _file("jobs: {}"))
    assert publish_workflow_run(port, event("completed")).status == ResultStatus.FAILED
    assert "workflow does not match the compiled PR declaration" in _body(port)


def test_mutable_head_cannot_authorize_routing() -> None:
    port = _inactive_port()
    graph = Graph.from_yaml(ONE_SIDED)
    expectation = ArtifactExpectation(
        port.repository,
        42,
        "main",
        10,
        compile_graph(graph).graph_digest,
        frozenset({"route", "quick"}),
    )
    with pytest.raises(ArtifactError, match="declaration could not be verified"):
        read_pr_results(port, graph.for_flow("review"), expectation)
    assert port.requests == []


def test_workflow_must_match_exactly_even_with_valid_artifacts() -> None:
    port = _port(_jobs())
    workflow = compile_graph(Graph.from_yaml(SOURCE)).files[0].content
    set_response(port, HEAD_WORKFLOW, _file(workflow + "\n"))
    assert publish_workflow_run(port, event("completed")).status == ResultStatus.FAILED
    assert "workflow does not match the compiled PR declaration" in _body(port)
    assert port.downloaded == []


@pytest.mark.parametrize(
    ("path", "response"),
    [
        (HEAD_DECLARATION, None),
        (HEAD_DECLARATION, _file("flows: [")),
        (HEAD_WORKFLOW, None),
        (HEAD_WORKFLOW, {"content": "!"}),
        (HEAD_WORKFLOW, {"content": 10}),
    ],
)
def test_unverifiable_head_cannot_authorize_inactive_jobs(path: str, response: JsonValue) -> None:
    port = _inactive_port()
    set_response(port, path, response)
    assert publish_workflow_run(port, event("completed")).status == ResultStatus.FAILED
    assert "could not be verified for routing" in _body(port)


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
    assert "| [Quick](" in _body(port)
    assert cast("dict[str, JsonValue]", last_write(port)[2])["conclusion"] == "success"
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
    set_response(port, RUNS_PATH, {"workflow_runs": [retry["workflow_run"]]})
    outcome = publish_workflow_run(port, retry)
    assert outcome.status == (ResultStatus.FAILED if replaced else ResultStatus.PASSED)


def test_skipped_active_job_is_not_a_branch_skip() -> None:
    jobs = _jobs()
    jobs["merge"]["conclusion"] = "skipped"
    port = _port(jobs, ("quick", "finish"))
    reconcile_open_pulls(port, "main")
    assert cast("dict[str, JsonValue]", last_write(port)[2])["conclusion"] == "failure"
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
    outcome = publish_workflow_run(port, event("completed"))
    if change == "addition":
        assert outcome.status == ResultStatus.PASSED
        assert "extra=false" not in _body(port)
    else:
        assert outcome.status == ResultStatus.FAILED
        assert "changes existing required checks" in _body(port)


@pytest.mark.parametrize("reason", ["rate limited", "integration permission denied"])
@pytest.mark.parametrize("endpoint", [HEAD_DECLARATION, HEAD_WORKFLOW, JOBS_PATH])
def test_metadata_is_required_for_routing(
    reason: str, endpoint: str, monkeypatch: pytest.MonkeyPatch
) -> None:
    port = _port(_jobs())
    original = port.request

    def request(method: str, path: str, payload: JsonValue = None) -> JsonValue:
        if path == endpoint:
            raise GitHubError(method, path, 403, reason)
        return original(method, path, payload)

    monkeypatch.setattr(port, "request", request)
    if reason == "rate limited":
        with pytest.raises(GitHubError, match=reason):
            publish_workflow_run(port, event("completed"))
        assert all(method == "GET" for method, _, _ in port.requests)
    else:
        assert publish_workflow_run(port, event("completed")).status == ResultStatus.FAILED
        if endpoint == JOBS_PATH:
            assert "workflow job evidence for routing is unavailable" in _body(port)
        else:
            assert "could not be verified for routing" in _body(port)


def test_malformed_job_list_fails_rather_than_assuming_no_inactive_branches() -> None:
    port = _port(_jobs())
    set_response(port, JOBS_PATH, {"jobs": None})
    assert publish_workflow_run(port, event("completed")).status == ResultStatus.FAILED
    assert "invalid workflow jobs response for attempt 1" in _body(port)


BATCH = SOURCE.replace("branch: dev", "changed: ['tests/**']")


def _planner(route: str, attempt: int) -> dict[str, JsonValue]:
    return {
        "name": "Quality Graph: changed paths",
        "run_attempt": attempt,
        "status": "completed",
        "conclusion": "success",
        "steps": [
            {"name": f"Decision route: {route}", "conclusion": "success"},
            {"name": "Decision nested: true", "conclusion": "success"},
        ],
    }


def test_watcher_replaces_pending_plan_on_each_revision_in_one_comment() -> None:
    port = setup(source=BATCH)
    graph = Graph.from_yaml(BATCH).for_flow("review")
    previous = ""
    for index, route in enumerate((None, "false", "true", "false")):
        run = DashboardRun(10 + index, 1, str(index) * 40, f"https://example.test/{index}")
        path = JOBS_PATH.replace("/10/", f"/{run.id}/")
        set_response(port, path, {"jobs": [_planner(route, 1)] if route else []})
        set_response(port, f"/actions/runs/{run.id}", {"status": "in_progress"})
        if previous:
            comment = {"id": 5, "user": {"login": "github-actions[bot]"}, "body": previous}
            set_response(port, "/issues/42/comments?per_page=100&page=1", [comment])
            port.enqueue("PATCH", "/issues/comments/5", comment)
        assert not publish_workflow_jobs(port, 42, graph, run)
        method, target, payload = last_write(port)
        if previous:
            assert (method, target) == ("PATCH", "/issues/comments/5")
        assert isinstance(payload, dict)
        previous = cast("str", payload["body"])
        assert ("Determining checks…" in previous) == (route is None)
        assert (f"| [Quick]({run.url}) | ⏳ waiting" in previous) == (route == "false")
        assert (f"| [Deep]({run.url}) | ⏳ waiting" in previous) == (route == "true")
        assert (f"| [Merge]({run.url}) | ⏳ waiting" in previous) == bool(route)
        assert "| [Route](" not in previous
        assert run.head_sha in previous


def test_schedule_uses_latest_planner_attempt_before_checks_start() -> None:
    port = setup(source=BATCH)
    run = RUN | {"status": "in_progress", "run_attempt": 2}
    set_response(port, RUNS, {"total_count": 1, "workflow_runs": [run]})
    set_response(port, "/actions/runs/10", run)
    set_response(port, JOBS_PATH, {"jobs": [_planner("true", 2), _planner("false", 1)]})
    reconcile_open_pulls(port, "main")
    body = _body(port)
    assert "| [Deep](https://github.com/owner/repository/actions/runs/10) | ⏳ waiting" in body
    assert "| [Quick](" not in body
    assert "| [Short](" not in body
    assert "| [Finish](https://github.com/owner/repository/actions/runs/10) | ⏳ waiting" in body
    assert "| [Both](" not in body
    assert "| [Nested](" not in body


def test_cancelled_check_and_selected_blocked_descendants_remain_visible() -> None:
    jobs = _jobs()
    jobs["quick"]["conclusion"] = "cancelled"
    jobs["merge"]["conclusion"] = jobs["finish"]["conclusion"] = "skipped"
    port = _port(jobs, ())
    assert publish_workflow_run(port, event("completed")).status == ResultStatus.FAILED
    body = _body(port)
    assert "| [Quick](https://example.test/run/10) | 🚫 cancelled | Missing result |" in body
    assert (
        "| [Merge](https://example.test/run/10) | ⏭️ skipped | Blocked by upstream failure |" in body
    )
    assert (
        "| [Finish](https://example.test/run/10) | ⏭️ skipped | Blocked by upstream failure |"
        in body
    )
    assert "| [Deep](" not in body


def test_previous_base_cannot_publish_a_plan_for_the_same_head() -> None:
    port = setup(source=BATCH)
    old = {"number": 42, "head": {"sha": HEAD}, "base": {"sha": "b" * 40}}
    payload = {"action": "completed", "workflow_run": RUN | {"pull_requests": [old]}}
    assert not publish_workflow_run(port, payload).published
    assert all(method == "GET" for method, _, _ in port.requests)


CHAIN = (
    FLOW
    + """
      quick: {needs: [nested.true]}
      nested: {type: decision, condition: {changed: ['src/**']}, needs: [route.true], join: active}
      route: {type: decision, condition: {changed: ['src/**']}}
"""
)


def _expanded(source: str) -> str:
    return source.replace("'src/**'", "'src/**', 'fixtures/**'")


@pytest.mark.parametrize("base", [ONE_SIDED, CHAIN], ids=["single", "chain"])
@pytest.mark.parametrize("evidence", ["verified", "missing", "stale", "forged"])
def test_expansion_requires_verified_head_results(base: str, evidence: str) -> None:
    jobs = _jobs()
    jobs["route"]["steps"] = _steps("true")
    if base == CHAIN:
        jobs["route"] = _planner("true", 1) | {"run_id": 10}
    selected = {key: jobs[key] for key in ("quick", "route")}
    head = _expanded(base)
    port = _port(
        selected,
        () if evidence == "missing" else ("quick",),
        source=base if evidence == "stale" else head,
    )
    set_response(port, f"/contents/qg.yaml?ref={BASE}", _file(base))
    if evidence == "stale":
        set_head(port, head)
    if evidence == "forged":
        set_response(port, HEAD_WORKFLOW, _file("modified"))
    expected = ResultStatus.PASSED if evidence == "verified" else ResultStatus.FAILED
    assert publish_workflow_run(port, event("completed")).status == expected, _body(port)


@pytest.mark.parametrize(
    ("old", "new", "reason"),
    [
        ("src/**", "src/unit/**", "removed src/**"),
        ("fixtures/**", "fixtures/***", "unsupported glob"),
        ("make quick", "make nothing", "quick step"),
        ("default: {}", "default: {runner: ubuntu-22.04}", "profiles.default.runner"),
        ("node: true", "node: false", "quick policy.approvals.node"),
        ("route.true", "route.false", "quick ports.route"),
    ],
)
def test_expansion_cannot_mask_other_edits(old: str, new: str, reason: str) -> None:
    port = _inactive_port(_expanded(ONE_SIDED).replace(old, new))
    assert publish_workflow_run(port, event("completed")).status == ResultStatus.FAILED
    assert reason in _body(port)
    assert "security.md#graph-evolution" in _body(port)


def test_expansion_cannot_suppress_false_input_to_join() -> None:
    port = _port(_jobs(), source=_expanded(SOURCE))
    assert publish_workflow_run(port, event("completed")).status == ResultStatus.FAILED
    assert "route condition.changed +fixtures/**: false-branch consumer quick" in _body(port)


def test_exclusion_is_a_declaration_rejection_not_a_missing_result() -> None:
    port = _inactive_port()
    source = _expanded(ONE_SIDED).replace("fixtures/**", "!fixtures/**")
    set_response(port, HEAD_DECLARATION, _file(source))
    assert publish_workflow_run(port, event("completed")).status == ResultStatus.FAILED
    assert "policy rejection: decision route condition.changed selector 2" in _body(port)


@pytest.mark.parametrize(
    ("before", "after", "reason"),
    [
        (
            ONE_SIDED,
            ONE_SIDED.replace("changed: ['src/**']", "branch: dev"),
            "only changed-path additions",
        ),
        (
            _expanded(ONE_SIDED),
            ONE_SIDED.replace("'src/**'", "'fixtures/**', 'src/**'"),
            "reordered",
        ),
        (
            ONE_SIDED,
            ONE_SIDED.replace("      quick: {needs: [route.true]}\n", ""),
            "node quick removed",
        ),
        (
            ONE_SIDED,
            "administration: {roles: [admin, maintain, write]}\n" + ONE_SIDED,
            "administration changed",
        ),
    ],
    ids=["predicate", "reorder", "removed", "governance"],
)
def test_contract_conflict_identifies_non_additive_edit(
    before: str, after: str, reason: str
) -> None:
    port = _inactive_port(after)
    set_response(port, f"/contents/qg.yaml?ref={BASE}", _file(before))
    assert publish_workflow_run(port, event("completed")).status == ResultStatus.FAILED
    assert reason in _body(port)


def test_reordering_existing_nodes_reports_order_not_a_field_change() -> None:
    reordered = (
        FLOW
        + """
      route: {type: decision, condition: {changed: ['src/**']}}
      quick: {needs: [route.true]}
"""
    )
    port = _inactive_port(reordered)
    assert publish_workflow_run(port, event("completed")).status == ResultStatus.FAILED
    assert "node order changed: expected quick, found route" in _body(port)
