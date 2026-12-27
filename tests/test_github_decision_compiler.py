from __future__ import annotations

import json
import os
import sys
from functools import partial
from typing import TYPE_CHECKING

import anyio
import pytest
import yaml
from scripts.format_staged import git_output

from qg_github.compiler import compile_graph, pr_contract
from quality_graph_core.graph import Graph

if TYPE_CHECKING:
    from pathlib import Path


SOURCE = """
version: 0
runtime: {action: 'owner/runtime@1111111111111111111111111111111111111111'}
profiles:
  default:
    runner: self-hosted
    setup: [{run: user-setup}]
    container: custom
    env: {CUSTOM: value}
operations:
  lint: {run: make lint}
  test: {run: make test}
  report: {run: make report}
  finish: {run: make finish}
dags:
  checks:
    route: {type: decision, condition: {branch: main}}
    nested: {type: decision, condition: {event: pull_request}, needs: [route.true]}
    lint: {needs: [nested.false]}
    test: {needs: [nested.true, route.true]}
    report: {needs: [lint, test, route.false], join: active}
    finish: {needs: [report]}
flows:
  review: {trigger: pull-request, presentation: github-pr, dag: checks}
  main: {trigger: {push: {branches: [main]}}, dag: checks}
"""


def test_isolated_decision_jobs_route_by_output_and_publish_one_outcome() -> None:
    graph = Graph.from_yaml(SOURCE)
    files = {item.path.name: item.content for item in compile_graph(graph).files}
    for name in ("quality-graph.yml", "quality-graph-push.yml"):
        jobs = yaml.safe_load(files[name])["jobs"]
        for key in ("route", "nested"):
            job = jobs[key]
            assert job["name"] == key.title()
            assert job["runs-on"] == "ubuntu-latest"
            assert job["permissions"] == {}
            assert job["outputs"] == {"decision": "${{ steps.evaluate.outputs.decision }}"}
            assert "env" not in job
            assert "container" not in job
            evaluate, validate, selected, rejected = job["steps"]
            assert evaluate["id"] == "evaluate"
            assert "user-setup" not in evaluate["run"]
            assert validate["run"] == "exit 1"
            assert validate["if"] == (
                "steps.evaluate.outputs.decision != 'true' && "
                "steps.evaluate.outputs.decision != 'false'"
            )
            for marker, port in ((selected, "true"), (rejected, "false")):
                assert marker == {
                    "name": f"Decision: {port}",
                    "if": f"steps.evaluate.outputs.decision == '{port}'",
                    "run": ":",
                }
        assert "needs" not in jobs["route"]
        assert "if" not in jobs["route"]
        assert jobs["nested"]["needs"] == ["route"]
        assert " ".join(jobs["nested"]["if"].split()) == (
            "${{ !cancelled() && !failure() && (needs.route.result == 'success' && "
            "needs.route.outputs.decision == 'true') }}"
        )
        assert jobs["lint"]["runs-on"] == "self-hosted"
        assert jobs["lint"]["steps"][0] == {"run": "user-setup"}
        assert "needs.nested.outputs.decision == 'false'" in jobs["lint"]["if"]
        assert jobs["test"]["needs"] == ["nested", "route"]
        assert " ".join(jobs["test"]["if"].split()) == (
            "${{ !cancelled() && !failure() && (needs.nested.result == 'success' && "
            "needs.nested.outputs.decision == 'true' && needs.route.result == 'success' && "
            "needs.route.outputs.decision == 'true') }}"
        )


def test_active_join_requires_valid_outputs_and_a_live_edge_and_unblocks_descendants() -> None:
    workflow = compile_graph(Graph.from_yaml(SOURCE)).files[0].content
    jobs = yaml.safe_load(workflow)["jobs"]
    assert jobs["report"]["needs"] == ["lint", "test", "route"]
    assert " ".join(jobs["report"]["if"].split()) == (
        "${{ !cancelled() && !failure() && "
        "(needs.lint.result == 'skipped' || needs.lint.result == 'success') && "
        "(needs.test.result == 'skipped' || needs.test.result == 'success') && "
        "(needs.route.result == 'skipped' || needs.route.result == 'success' && "
        "(needs.route.outputs.decision == 'true' || needs.route.outputs.decision == 'false')) && "
        "(needs.lint.result == 'success' || needs.test.result == 'success' || "
        "needs.route.result == 'success' && needs.route.outputs.decision == 'false') }}"
    )
    assert " ".join(jobs["finish"]["if"].split()) == (
        "${{ !cancelled() && !failure() && (needs.report.result == 'success') }}"
    )


@pytest.mark.parametrize(
    ("before", "after"),
    [("branch: main", "branch: dev"), ("nested.false", "nested.true"), (", join: active", "")],
)
def test_routing_is_bound_to_the_manifest_and_pr_contract(before: str, after: str) -> None:
    graph = Graph.from_yaml(SOURCE)
    update = Graph.from_yaml(SOURCE.replace(before, after))
    compiled = compile_graph(graph)
    assert compiled.graph_digest != compile_graph(update).graph_digest
    assert pr_contract(graph.for_flow("review")) != pr_contract(update.for_flow("review"))
    manifest = json.loads(compiled.files[-1].content)
    nodes = {item["id"]: item for item in manifest["flows"]["review"]["nodes"]}
    assert nodes["route"]["type"] == "decision"
    assert "operation" not in nodes["route"]
    assert nodes["route"]["condition"] == {"branch": "main"}
    assert nodes["nested"]["ports"] == {"route": True}
    assert nodes["report"]["ports"] == {"route": False}
    assert nodes["report"]["joinActive"] is True
    assert "route" not in manifest["operations"]
    assert nodes["finish"] == {
        "id": "finish",
        "operation": "finish",
        "needs": ["report"],
        "checkpoint": {},
    }


def _evaluate(tmp_path: Path, condition: str, event: str, **environment: str) -> str:
    graph = Graph.from_yaml(SOURCE.replace("branch: main", condition))
    workflow = compile_graph(graph).files[0 if event == "pull_request" else 1].content
    job = yaml.safe_load(workflow)["jobs"]["route"]
    step = job["steps"][0]
    assert step["shell"] == "python3 -I {0}"
    work = tmp_path / "work"
    work.mkdir()
    output = tmp_path / "output"
    env = {
        **os.environ,
        **step["env"],
        **environment,
        "GITHUB_EVENT_NAME": event,
        "GITHUB_OUTPUT": str(output),
    }
    execute = partial(anyio.run_process, cwd=work, env=env, check=False)
    result = anyio.run(execute, [sys.executable, "-I", "-c", step["run"]])
    if result.returncode:
        assert not output.exists()
        return "error"
    return output.read_text()


@pytest.mark.parametrize(
    ("condition", "event", "head", "expected"),
    [
        ("event: pull_request", "pull_request", "", "decision=true\n"),
        ("event: pull_request", "push", "", "decision=false\n"),
        ("branch: main", "pull_request", "Main", "decision=false\n"),
        ("branch: main", "pull_request", "main", "decision=true\n"),
        ("branch: main", "push", "main", "decision=false\n"),
        ("branch: main", "pull_request", "", "error"),
    ],
)
def test_branch_and_event_conditions(
    tmp_path: Path, condition: str, event: str, head: str, expected: str
) -> None:
    assert (
        _evaluate(tmp_path, condition, event, GITHUB_HEAD_REF=head, GITHUB_REF_NAME="other")
        == expected
    )


@pytest.fixture(scope="module")
def commits(tmp_path_factory: pytest.TempPathFactory) -> tuple[str, str, str]:
    server = tmp_path_factory.mktemp("server")
    repo = server / "repo.git"
    repo.mkdir()
    git = partial(git_output, cwd=repo)
    git("init", "-b", "main")
    git("config", "user.name", "Test")
    git("config", "user.email", "test@example.com")
    git("config", "commit.gpgsign", "false")
    git("config", "uploadpack.allowFilter", "true")
    (repo / "deleted").touch()
    (repo / "old.py").write_text("renamed")
    git("add", ".")
    git("commit", "-m", "root")
    (repo / "base-only").touch()
    git("add", ".")
    git("commit", "-m", "base")
    base = git("rev-parse", "HEAD").decode().strip()
    git("checkout", "-b", "topic", "HEAD^")
    (repo / "deleted").unlink()
    (repo / "old.py").rename(repo / "new.py")
    (repo / "src/sub").mkdir(parents=True)
    (repo / "src/sub/code.py").touch()
    git("add", ".")
    git("commit", "-m", "head")
    head = git("rev-parse", "HEAD").decode().strip()
    git("update-ref", "refs/pull/42/head", head)
    git("update-ref", "refs/pull/43/head", base)
    return server.as_uri(), base, head


@pytest.mark.parametrize(
    ("case", "pattern", "expected"),
    [
        ("pull_request", "src/**", "decision=true\n"),
        ("pull_request", "src/*.py", "decision=false\n"),
        ("moved-ref", "src/**", "decision=true\n"),
        ("missing-number", "src/**", "error"),
        ("pull_request", "base-only", "decision=false\n"),
        ("push", "base-only", "decision=true\n"),
        ("push", "docs/**", "decision=false\n"),
        ("new-branch", "src/**", "decision=true\n"),
        ("missing-commit", "src/**", "error"),
    ],
)
def test_changed_uses_merge_base_for_pr_but_exact_range_for_push(
    tmp_path: Path, commits: tuple[str, str, str], case: str, pattern: str, expected: str
) -> None:
    server, base, head = commits
    event = "pull_request" if case in {"pull_request", "moved-ref", "missing-number"} else "push"
    if case == "new-branch":
        base = "0" * 40
    if case == "missing-commit":
        base = "1" * 40
    payload = tmp_path / "event.json"
    payload.write_text(
        json.dumps(
            {
                **(
                    {}
                    if case == "missing-number"
                    else {"number": 43 if case == "moved-ref" else 42}
                ),
                "pull_request": {"base": {"sha": base}, "head": {"sha": head}},
            }
            if event == "pull_request"
            else {"before": base, "after": head}
        )
    )
    assert (
        _evaluate(
            tmp_path,
            f"changed: ['missing', '{pattern}']",
            event,
            GITHUB_SERVER_URL=server,
            GITHUB_REPOSITORY="repo",
            GITHUB_EVENT_PATH=str(payload),
        )
        == expected
    )


def test_oversized_active_join_is_rejected_before_workflow_generation() -> None:
    source = yaml.safe_load(SOURCE)
    nodes = source["dags"]["checks"]
    parents = ["route-" + str(index).zfill(54) for index in range(60)]
    for key in parents:
        nodes[key] = {"type": "decision", "condition": {"branch": "main"}}
    nodes["report"]["needs"] = [f"{key}.true" for key in parents]
    with pytest.raises(ValueError, match="expression too long for report"):
        compile_graph(Graph.from_yaml(yaml.safe_dump(source)))


def test_batch_matches_individual_git_pathspecs(
    tmp_path: Path, commits: tuple[str, str, str]
) -> None:
    server, base, head = commits
    payload = tmp_path / "event.json"
    payload.write_text(
        json.dumps({"number": 42, "pull_request": {"base": {"sha": base}, "head": {"sha": head}}})
    )
    environment = {
        "GITHUB_SERVER_URL": server,
        "GITHUB_REPOSITORY": "repo",
        "GITHUB_EVENT_PATH": str(payload),
    }
    source = yaml.safe_load(SOURCE)
    nodes = source["dags"]["checks"]
    patterns = ["deleted", "old.py", "new.py", "src/*.py", "src/**/code.py", "base-only"]
    expected = {}
    for index, pattern in enumerate(patterns):
        key = f"match-{index}"
        nodes[key] = {"type": "decision", "condition": {"changed": [pattern]}}
        work = tmp_path / key
        work.mkdir()
        individual = _evaluate(work, f"changed: ['{pattern}']", "pull_request", **environment)
        expected[key] = individual.strip().removeprefix("decision=")
    assert list(expected.values()) == ["true", "true", "true", "false", "true", "false"]
    # The fixture changes both src/sub/code.py and new.py. Exercise all four
    # combinations of matches against the retained and additional selectors.
    for key, retained, added, outcome in (
        ("old-only", "src/**", "fixtures/**", "true"),
        ("new-only", "tests/**", "src/**", "true"),
        ("mixed", "src/**", "new.py", "true"),
        ("unrelated", "tests/**", "fixtures/**", "false"),
    ):
        nodes[key] = {"type": "decision", "condition": {"changed": [retained, added]}}
        expected[key] = outcome
    jobs = yaml.safe_load(
        compile_graph(Graph.from_yaml(yaml.safe_dump(source, sort_keys=False))).files[0].content
    )["jobs"]
    planner = jobs["qg_paths"]
    assert planner["permissions"] == {"contents": "read"}
    assert planner["runs-on"] == "ubuntu-latest"
    assert planner["outputs"].keys() == expected.keys()
    step = planner["steps"][0]
    output = tmp_path / "results"
    trace = tmp_path / "trace"
    env = {
        **os.environ,
        **environment,
        **step["env"],
        "GITHUB_OUTPUT": str(output),
        "GITHUB_EVENT_NAME": "pull_request",
        "GIT_TRACE": str(trace),
    }
    command = [sys.executable, "-I", "-c", step["run"]]
    work = tmp_path / "batch"
    work.mkdir()
    anyio.run(partial(anyio.run_process, env=env, cwd=work), command)
    assert dict(line.split("=") for line in output.read_text().splitlines()) == expected
    assert trace.read_text().count("built-in: git fetch ") == 1
    assert trace.read_text().count("built-in: git merge-base ") == 1
    output.unlink()
    env["GITHUB_REPOSITORY"] = "missing"
    result = anyio.run(partial(anyio.run_process, env=env, cwd=work, check=False), command)
    assert result.returncode
    assert not output.exists()


@pytest.mark.parametrize(
    "outputs", [{}, {"route": "true", "nested": "0"}, {"route": "false", "nested": "true"}]
)
def test_planner_validates_every_output(outputs: dict[str, str]) -> None:
    source = SOURCE.replace("branch: main", "changed: ['src/**']").replace(
        "event: pull_request", "changed: ['tests/**']"
    )
    jobs = yaml.safe_load(compile_graph(Graph.from_yaml(source)).files[0].content)["jobs"]
    step = jobs["qg_paths"]["steps"][1]
    env = {**os.environ, **step["env"], "OUTPUTS": json.dumps(outputs)}
    result = anyio.run(
        partial(anyio.run_process, env=env, check=False), [sys.executable, "-I", "-c", step["run"]]
    )
    assert (result.returncode == 0) == (outputs.get("nested") == "true")
