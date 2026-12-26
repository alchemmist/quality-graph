from __future__ import annotations

from dataclasses import replace
from pathlib import Path
from typing import TYPE_CHECKING

import pytest
import yaml

from qg_cli.cli import main
from qg_cli.project import Project
from qg_cli.providers import load_provider
from qg_github.compiler import compile_graph as compile_github
from qg_gitlab.compiler import compile_graph, graph_digest
from qg_gitlab.compiler import starter as unconfigured_starter
from quality_graph_core.graph import Graph

if TYPE_CHECKING:
    from quality_graph_core.result import JsonValue


def starter(branch: str) -> str:
    source = yaml.safe_load(unconfigured_starter(branch))
    source["provider"]["configuration"]["publisher-user-id"] = 42
    return yaml.safe_dump(source)


def test_gitlab_provider_discovery_and_onboarding(tmp_path: Path) -> None:
    assert load_provider("gitlab").name == "gitlab"
    assert main(["init", "--provider", "gitlab", "--root", str(tmp_path)]) == 0
    (tmp_path / "qg.yaml").write_text(starter("main"))
    assert main(["generate", "--root", str(tmp_path)]) == 0
    assert main(["validate", "--root", str(tmp_path)]) == 0
    project = Project.open(tmp_path)
    generated = project.render()
    assert len(generated.files) == 3
    assert project.graph.provider.name == "gitlab"
    assert "actions/checkout" not in (tmp_path / ".gitlab-ci.yml").read_text()


def test_gitlab_compilation_is_deterministic_and_preserves_native_dependencies() -> None:
    source = yaml.safe_load(starter("main"))
    source["nodes"] = {
        "lint": {"run": "make lint"},
        "test": {"run": "make test", "needs": ["lint"]},
    }
    graph = Graph.from_yaml(yaml.safe_dump(source))
    generated = compile_graph(graph)
    assert generated == compile_graph(graph)
    workflow = yaml.safe_load(generated.files[0].content)
    assert workflow["qg:mr:test"]["needs"] == ["qg:mr:lint"]
    assert workflow["qg:push:test"]["needs"] == ["qg:push:lint"]
    assert workflow["qg:mr:test"]["artifacts"]["when"] == "always"
    assert workflow["qg-internal:admission:mr"]["needs"] == []
    assert "make test" not in generated.files[0].content


def test_gitlab_digest_changes_with_command_and_policy() -> None:
    graph = Graph.from_yaml(starter("main"))
    node = graph.nodes[0]
    changed_command = replace(
        graph, nodes=(replace(node, step=replace(node.step, run="make test")),)
    )
    changed_policy = replace(
        graph, nodes=(replace(node, policy=replace(node.policy, blocking=False)),)
    )
    assert (
        len({graph_digest(graph), graph_digest(changed_command), graph_digest(changed_policy)}) == 3
    )


def test_gitlab_digest_ignores_empty_node_extensions() -> None:
    """Declarations without after-script or artifacts keep their pre-existing digest."""
    graph = Graph.from_yaml(starter("main"))
    separately_extended = replace(
        graph,
        nodes=(replace(graph.nodes[0], after_script=(), artifact_paths=()),),
    )
    assert graph_digest(separately_extended) == graph_digest(graph)
    env = replace(graph.nodes[0], environment={"after_script": "", "artifact_paths": ""})
    assert graph_digest(replace(graph, nodes=(env,))) != graph_digest(graph)
    extended = replace(
        graph,
        nodes=(replace(graph.nodes[0], after_script=("make clean",)),),
    )
    assert graph_digest(extended) != graph_digest(graph)
    documented = replace(
        graph,
        nodes=(replace(graph.nodes[0], artifact_paths=("reports/junit.xml",)),),
    )
    assert graph_digest(documented) != graph_digest(graph)


def test_gitlab_execution_jobs_render_cleanup_and_report_artifacts() -> None:
    source = yaml.safe_load(starter("main"))
    source["nodes"]["quality"].update(
        {
            "after-script": ["docker compose -p qg-$CI_JOB_ID down"],
            "artifacts": {"paths": ["playwright-report", "reports/junit.xml"]},
        }
    )

    workflow = yaml.safe_load(
        compile_graph(Graph.from_yaml(yaml.safe_dump(source))).files[0].content
    )

    for flow in ("mr", "push"):
        job = workflow[f"qg:{flow}:quality"]
        assert job["script"] == [f"qg-gitlab execute --flow {flow} --node quality"]
        assert job["after_script"] == ["docker compose -p qg-$CI_JOB_ID down"]
        assert job["artifacts"] == {
            "when": "always",
            "paths": [f".qg/results/{flow}/quality.json", "playwright-report", "reports/junit.xml"],
            "expire_in": "7 days",
        }
    assert "after_script" not in workflow["qg-internal:admission:mr"]


def test_gitlab_digest_binds_cleanup_and_artifact_paths() -> None:
    graph = Graph.from_yaml(starter("main"))
    node = graph.nodes[0]
    changed_cleanup = replace(graph, nodes=(replace(node, after_script=("docker compose down",)),))
    changed_artifacts = replace(
        graph, nodes=(replace(node, artifact_paths=("playwright-report",)),)
    )
    assert (
        len({graph_digest(graph), graph_digest(changed_cleanup), graph_digest(changed_artifacts)})
        == 3
    )


def test_gitlab_example_regeneration_keeps_existing_native_ci_files_unchanged() -> None:
    root = Path(__file__).parents[1] / "examples" / "gitlab"

    generated = Project.open(root).render()

    by_path = {str(item.path): item.content for item in generated.files}
    assert by_path[".gitlab-ci.yml"] == (root / ".gitlab-ci.yml").read_text()
    assert by_path[".qg/gitlab-publisher.yml"] == (root / ".qg/gitlab-publisher.yml").read_text()


def test_gitlab_publisher_is_protected_and_does_not_check_out_consumer_code() -> None:
    generated = compile_graph(Graph.from_yaml(starter("main")))
    publisher = yaml.safe_load(generated.files[2].content)
    assert 'CI_COMMIT_REF_PROTECTED == "true"' in publisher["workflow"]["rules"][0]["if"]
    assert publisher["publish"]["variables"]["GIT_STRATEGY"] == "none"
    assert publisher["publish"]["script"] == ["qg-gitlab publish"]


@pytest.mark.parametrize("field", ["action", "runtime", "unknown"])
def test_gitlab_rejects_unknown_provider_configuration(field: str) -> None:
    source = yaml.safe_load(starter("main"))
    source["provider"]["configuration"][field] = "x"
    with pytest.raises(ValueError, match="unknown GitLab"):
        compile_graph(Graph.from_yaml(yaml.safe_dump(source)))


def test_gitlab_rejects_github_action_steps() -> None:
    source = yaml.safe_load(starter("main"))
    source["nodes"]["quality"] = {"uses": "actions/checkout@v7"}
    with pytest.raises(ValueError, match="not GitHub Actions"):
        compile_graph(Graph.from_yaml(yaml.safe_dump(source)))


def test_gitlab_explicit_flows_keep_operation_placement_and_branch_filters() -> None:
    source = yaml.safe_load(starter("main"))
    source["operations"] = source.pop("nodes")
    source["flows"] = {
        "review": {
            "trigger": "pull-request",
            "presentation": "gitlab-mr",
            "nodes": {"verify": {"operation": "quality"}},
        },
        "main": {
            "trigger": {"push": {"branches": ["main"]}},
            "nodes": {"verify": {"operation": "quality"}},
        },
    }
    compiled = compile_graph(Graph.from_yaml(yaml.safe_dump(source)))
    workflow = yaml.safe_load(compiled.files[0].content)
    assert "qg:review:verify" in workflow
    assert '$CI_COMMIT_BRANCH == "main"' in workflow["qg:main:verify"]["rules"][0]["if"]


@pytest.mark.parametrize(
    ("field", "value"),
    [
        ("default-branch", 'bad"branch'),
        ("runtime-version", "0.0.0"),
        ("runner-tags", []),
        ("runner-tags", [1]),
        ("publisher-tags", "tag"),
        ("ci-path", "outside.yml"),
    ],
)
def test_gitlab_rejects_unsupported_configuration_values(field: str, value: JsonValue) -> None:
    source = yaml.safe_load(starter("main"))
    source["provider"]["configuration"][field] = value
    with pytest.raises(ValueError, match=r"GitLab|runner-tags|publisher-tags"):
        compile_graph(Graph.from_yaml(yaml.safe_dump(source)))


@pytest.mark.parametrize(
    ("field", "value"),
    [
        ("runner", "windows-latest"),
        ("permissions", {"contents": "write"}),
        ("services", {"db": {"image": "postgres:17", "variables": {"POSTGRES_PASSWORD": "x"}}}),
    ],
)
def test_gitlab_rejects_incompatible_execution_profiles(field: str, value: JsonValue) -> None:
    source = yaml.safe_load(starter("main"))
    source["profiles"]["default"][field] = value
    with pytest.raises(ValueError, match=r"GitLab|GitHub"):
        compile_graph(Graph.from_yaml(yaml.safe_dump(source)))


@pytest.mark.parametrize(
    ("field", "value"),
    [("shell", "pwsh"), ("permissions", {"contents": "read"})],
)
def test_gitlab_rejects_non_quality_job_escape_hatches(field: str, value: JsonValue) -> None:
    source = yaml.safe_load(starter("main"))
    source["nodes"]["quality"][field] = value
    with pytest.raises(ValueError, match="GitLab"):
        compile_graph(Graph.from_yaml(yaml.safe_dump(source)))


def test_gitlab_profiles_apply_environment_timeout_and_nonblocking_policy() -> None:
    source = yaml.safe_load(starter("main"))
    source["provider"]["configuration"]["api-url"] = "https://api.example.test/gitlab/v4"
    source["profiles"]["default"].update(
        {"env": {"BASE": "base", "VALUE": "profile"}, "timeout-minutes": 10}
    )
    source["profiles"]["default"].pop("container")
    source["nodes"]["quality"].update({"env": {"VALUE": "node"}, "policy": {"blocking": False}})
    workflow = yaml.safe_load(
        compile_graph(Graph.from_yaml(yaml.safe_dump(source))).files[0].content
    )
    job = workflow["qg:mr:quality"]
    assert job["variables"] == {"BASE": "base", "VALUE": "node"}
    assert job["timeout"] == "10 minutes"
    assert job["allow_failure"] is True


def test_gitlab_rejects_other_providers() -> None:
    graph = Graph.from_yaml(starter("main"))
    with pytest.raises(ValueError, match="cannot compile provider"):
        compile_graph(replace(graph, provider=replace(graph.provider, name="other")))


def flow_source() -> dict[str, JsonValue]:
    source = yaml.safe_load(starter("main"))
    source["operations"] = source.pop("nodes")
    source["flows"] = {
        "main": {"trigger": {"push": {"branches": ["main"]}}, "nodes": {"quality": {}}}
    }
    return source


def test_gitlab_rejects_tag_flows() -> None:
    source = flow_source()
    flows = source["flows"]
    assert isinstance(flows, dict)
    flows["release"] = {
        "trigger": {"push": {"tags": ["v*"]}},
        "concurrency": "release",
        "nodes": {"quality": {}},
    }
    with pytest.raises(ValueError, match="unknown fields"):
        compile_graph(Graph.from_yaml(yaml.safe_dump(source)))


def test_gitlab_rejects_duplicate_events_and_foreign_presentation() -> None:
    source = flow_source()
    source["flows"] = {
        "first": {"trigger": "pull-request", "nodes": {"quality": {}}},
        "second": {"trigger": "pull-request", "nodes": {"quality": {}}},
    }
    with pytest.raises(ValueError, match="at most one"):
        compile_graph(Graph.from_yaml(yaml.safe_dump(source)))
    source["flows"] = {
        "first": {"trigger": "pull-request", "presentation": "github-pr", "nodes": {"quality": {}}}
    }
    with pytest.raises(ValueError, match="presentation"):
        compile_graph(Graph.from_yaml(yaml.safe_dump(source)))


def test_user_admission_node_does_not_replace_the_internal_gate() -> None:
    source = yaml.safe_load(starter("main"))
    source["nodes"] = {"admission": {"run": "true"}}
    workflow = yaml.safe_load(
        compile_graph(Graph.from_yaml(yaml.safe_dump(source))).files[0].content
    )
    assert "qg:mr:admission" in workflow
    assert "qg-internal:admission:mr" in workflow


def test_github_rejects_gitlab_presentation() -> None:
    source = flow_source()
    source["provider"] = {
        "name": "github",
        "configuration": {
            "default-branch": "main",
            "runtime": {"action": "owner/runtime@" + "a" * 40},
        },
    }
    source["flows"] = {
        "review": {"trigger": "pull-request", "presentation": "gitlab-mr", "nodes": {"quality": {}}}
    }
    with pytest.raises(ValueError, match="unsupported presentation adapter: gitlab-mr"):
        compile_github(Graph.from_yaml(yaml.safe_dump(source)))


@pytest.mark.parametrize(
    ("field", "value"), [("concurrency", "custom"), ("execution", "github-actions")]
)
def test_gitlab_rejects_ignored_flow_overrides(field: str, value: str) -> None:
    source = flow_source()
    flows = source["flows"]
    assert isinstance(flows, dict)
    flow = flows["main"]
    assert isinstance(flow, dict)
    flow[field] = value
    with pytest.raises(ValueError, match=r"custom concurrency|unknown fields"):
        compile_graph(Graph.from_yaml(yaml.safe_dump(source)))


def test_gitlab_does_not_generate_an_empty_executable_pipeline() -> None:
    source = yaml.safe_load(starter("main"))
    source["nodes"] = {}
    with pytest.raises(ValueError, match="at least one executable"):
        compile_graph(Graph.from_yaml(yaml.safe_dump(source)))


def test_mr_publication_requires_publisher_identity_during_generation() -> None:
    with pytest.raises(ValueError, match="requires a declared publisher-user-id"):
        compile_graph(Graph.from_yaml(unconfigured_starter("main")))


def test_push_only_generation_does_not_require_publisher_identity() -> None:
    source = flow_source()
    del source["provider"]["configuration"]["publisher-user-id"]
    assert compile_graph(Graph.from_yaml(yaml.safe_dump(source))).files


def test_mr_without_publication_does_not_require_publisher_identity() -> None:
    source = flow_source()
    del source["provider"]["configuration"]["publisher-user-id"]
    source["flows"] = {
        "review": {"trigger": "pull-request", "presentation": "none", "nodes": {"quality": {}}}
    }
    workflow = yaml.safe_load(
        compile_graph(Graph.from_yaml(yaml.safe_dump(source))).files[0].content
    )
    assert "qg:review:quality" in workflow
    assert "qg-internal:admission:review" not in workflow


@pytest.mark.parametrize("event", ["pull-request", "push"])
def test_gitlab_rejects_missing_event_dependencies(event: str) -> None:
    source = yaml.safe_load(starter("main"))
    other = "push" if event == "pull-request" else "pull-request"
    source["nodes"] = {
        "build": {"run": "make build", "events": [other]},
        "test": {"run": "make test", "needs": ["build"]},
    }
    with pytest.raises(ValueError, match="excludes dependencies of test: build"):
        compile_graph(Graph.from_yaml(yaml.safe_dump(source)))
    source["execution"] = {event: {"dependencies": "none"}}
    generated = compile_graph(Graph.from_yaml(yaml.safe_dump(source)))
    workflow = yaml.safe_load(generated.files[0].content)
    flow = "mr" if event == "pull-request" else "push"
    assert workflow[f"qg:{flow}:test"]["needs"] == []


@pytest.mark.parametrize("events", [("push",), ("pull-request",), ("push", "pull-request")])
def test_gitlab_workflow_rules_follow_declared_execution_events(events: tuple[str, ...]) -> None:
    source = yaml.safe_load(starter("main"))
    source["nodes"]["quality"]["events"] = list(events)
    compiled = compile_graph(Graph.from_yaml(yaml.safe_dump(source)))
    workflow = yaml.safe_load(compiled.files[0].content)
    rules = workflow["workflow"]["rules"]
    assert "CI_OPEN_MERGE_REQUESTS" not in str(rules)
    assert any('"push"' in rule.get("if", "") for rule in rules) == ("push" in events)
    assert any('"merge_request_event"' in rule.get("if", "") for rule in rules) == (
        "pull-request" in events
    )
    for rule in rules:
        if '"merge_request_event"' in rule.get("if", ""):
            assert '$CI_MERGE_REQUEST_TARGET_BRANCH_NAME == "main"' in rule["if"]


def test_gitlab_mr_rule_preserves_non_ascii_default_branch() -> None:
    source = yaml.safe_load(starter("d\u00e9veloppement"))
    compiled = compile_graph(Graph.from_yaml(yaml.safe_dump(source)))
    workflow = yaml.safe_load(compiled.files[0].content)
    rules = [
        rule["if"]
        for rule in workflow["workflow"]["rules"]
        if "merge_request_event" in rule.get("if", "")
    ]

    assert rules
    assert all(
        '$CI_MERGE_REQUEST_TARGET_BRANCH_NAME == "d\u00e9veloppement"' in rule for rule in rules
    )
    assert all("\\u00e9" not in rule for rule in rules)


def test_gitlab_rejects_conditional_flows_instead_of_running_both_paths() -> None:
    source = yaml.safe_load(starter("main"))
    source.pop("nodes")
    source.pop("execution", None)
    source["operations"] = {"lint": {"run": "make lint"}, "test": {"run": "make test"}}
    source["flows"] = {
        "review": {
            "trigger": "pull-request",
            "nodes": {
                "route": {"type": "decision", "condition": {"branch": "main"}},
                "lint": {"needs": ["route.true"]},
                "test": {"needs": ["route.false"]},
            },
        }
    }
    graph = Graph.from_yaml(yaml.safe_dump(source))
    with pytest.raises(ValueError, match="GitLab does not support decision nodes"):
        compile_graph(graph)


def test_gitlab_rejects_fifty_tags() -> None:
    value = yaml.safe_load(starter("main"))
    value["provider"]["configuration"]["runner-tags"] = [f"tag{i}" for i in range(50)]
    with pytest.raises(ValueError, match="fewer than 50"):
        compile_graph(Graph.from_yaml(yaml.safe_dump(value)))


def test_gitlab_warns_on_configurable_needs_limit() -> None:
    data = yaml.safe_load(starter("main"))
    nodes = {f"n{i}": {"run": "true"} for i in range(51)}
    data["nodes"]["quality"]["needs"] = list(nodes)
    data["nodes"].update(nodes)
    with pytest.warns(UserWarning, match="default limit of 50 needs"):
        compile_graph(Graph.from_yaml(yaml.safe_dump(data)))
