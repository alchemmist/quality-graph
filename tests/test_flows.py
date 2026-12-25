from __future__ import annotations

from dataclasses import replace
from typing import cast

import pytest
import yaml

from qg_github.compiler import CAPABILITIES, compile_graph
from quality_graph_core.graph import FlowNode, Graph, Step
from quality_graph_core.result import JsonValue, Provenance
from tests.test_flow_compiler import SOURCE


def test_operation_reuse_keeps_flow_membership_and_dependencies_separate() -> None:
    graph = Graph.from_yaml(
        "version: 0\n"
        "profiles: {default: {}}\n"
        "operations:\n"
        "  lint: {run: make lint}\n"
        "  format: {run: make fmt-check, diff-only: true}\n"
        "flows:\n"
        "  review:\n"
        "    trigger: pull-request\n"
        "    presentation: github-pr\n"
        "    nodes: {format: {}, check: {operation: lint, needs: [format]}}\n"
        "  main:\n"
        "    trigger: {push: {branches: [main]}}\n"
        "    nodes: {lint: {}}\n"
    )

    assert len(graph.operations) == 2
    review = graph.for_flow("review")
    main = graph.for_flow("main")
    assert review.nodes[1].needs == ("format",)
    assert review.nodes[1].step == main.nodes[0].step
    assert main.nodes[0].needs == ()


def test_operation_cleanup_and_artifacts_follow_every_placement() -> None:
    graph = Graph.from_yaml(
        "version: 0\n"
        "profiles: {default: {}}\n"
        "operations:\n"
        "  lint:\n"
        "    run: make lint\n"
        "    after-script: [docker compose -p qg-$CI_JOB_ID down]\n"
        "    artifacts: {paths: [playwright-report, reports/junit.xml]}\n"
        "flows:\n"
        "  review:\n"
        "    trigger: pull-request\n"
        "    nodes: {check: {operation: lint}}\n"
        "  main:\n"
        "    trigger: {push: {branches: [main]}}\n"
        "    nodes: {check: {operation: lint}}\n"
    )

    assert graph.operations[0].after_script == ("docker compose -p qg-$CI_JOB_ID down",)
    assert graph.operations[0].artifact_paths == ("playwright-report", "reports/junit.xml")
    for flow in ("review", "main"):
        node = graph.for_flow(flow).nodes[0]
        assert node.after_script == ("docker compose -p qg-$CI_JOB_ID down",)
        assert node.artifact_paths == ("playwright-report", "reports/junit.xml")


@pytest.mark.parametrize(
    ("path", "value", "message"),
    [
        (("operations", "lint", "events"), ["push"], "cannot own"),
        (("operations", "lint", "needs"), ["test"], "cannot own"),
        (("operations", "lint", "profile"), "missing", "unknown profile"),
        (("operations", "lint", "diff-only"), True, "PR-only"),
        (("flows", "main", "nodes"), {}, "at least one"),
        (("flows", "main", "nodes", "lint", "operation"), "missing", "unknown operation"),
        (("flows", "main", "nodes", "lint", "needs"), ["missing"], "unknown dependencies"),
        (("flows", "main", "nodes", "lint", "needs"), ["test"], "cycle"),
        (("flows", "main", "nodes", "lint", "needs"), ["lint"], "exclude itself"),
        (("flows", "main", "presentation"), "github-pr", "incompatible"),
        (("flows", "review", "presentation"), "release", "unsupported presentation"),
        (("flows", "main", "presentation"), "other", "unsupported presentation"),
        (("flows", "main", "dependencies"), "parallel", "DependencyPolicy"),
        (("flows", "main", "trigger"), "push", "trigger must"),
        (("flows", "main", "trigger"), {}, "exactly one"),
        (("flows", "main", "trigger"), {"push": {"branches": []}}, "nonempty"),
        (("flows", "main", "trigger"), {"push": {"branches": ["main", "main"]}}, "nonempty"),
        (("flows", "main", "trigger"), {"push": {"branches": [""]}}, "nonempty"),
        (
            ("flows", "main", "nodes", "lint", "checkpoint"),
            {"environment": "production"},
            "unknown fields",
        ),
        (("flows", "main", "concurrency"), "Production", "concurrency lane"),
        (("flows", "main", "trigger"), {"push": {"tags": ["v*"]}}, "unknown fields"),
        (("flows", "main", "trigger"), "workflow-dispatch", "unsupported flow trigger"),
        (("operations", "lint", "environment"), "prod", "unknown fields"),
        (("operations", "lint", "permissions"), {"contents": "write"}, "none or read"),
        (("flows", "main", "nodes", "lint", "run"), "make other", "unknown fields"),
    ],
)
def test_flow_validation_rejects_ambiguous_or_unsafe_declarations(
    path: tuple[str, ...],
    value: JsonValue,
    message: str,
) -> None:
    declaration = cast("dict[str, JsonValue]", yaml.safe_load(SOURCE))
    target = declaration
    for key in path[:-1]:
        target = cast("dict[str, JsonValue]", target[key])
    target[path[-1]] = value
    with pytest.raises((ValueError, TypeError), match=message):
        compile_graph(Graph.from_yaml(yaml.safe_dump(declaration)))


def test_programmatic_flows_validate_membership_and_unique_identities() -> None:
    graph = Graph.from_yaml(SOURCE)
    assert (
        Graph(
            provider=graph.provider,
            profiles=graph.profiles,
            operations=graph.operations,
            flows=graph.flows,
        )
        == graph
    )
    with pytest.raises(ValueError, match="unique"):
        replace(graph, operations=(*graph.operations, graph.operations[0]))
    with pytest.raises(ValueError, match="unique"):
        replace(graph, flows=(*graph.flows, graph.flows[0]))
    with pytest.raises(ValueError, match="unique"):
        replace(
            graph,
            flows=(
                replace(graph.flows[0], nodes=(FlowNode("lint", "lint"), FlowNode("lint", "lint"))),
            ),
        )
    with pytest.raises(ValueError, match="require operations and flows"):
        replace(graph, operations=())
    with pytest.raises(ValueError, match="unknown flow"):
        graph.for_flow("missing")
    with pytest.raises(ValueError, match="unsupported flow trigger"):
        CAPABILITIES.validate(replace(graph, flows=(replace(graph.flows[0], trigger="other"),)))


@pytest.mark.parametrize("suffix", ["nodes: {}\n", "execution: {}\n"])
def test_explicit_declarations_reject_mixing_legacy_membership(suffix: str) -> None:
    with pytest.raises(ValueError, match="cannot be combined"):
        Graph.from_yaml(SOURCE + suffix)


@pytest.mark.parametrize(
    "source",
    [
        "version: 0\nprofiles: {default: {}}\noperations: {}\nflows: {}\n",
        "version: 0\nprofiles: {default: {}}\noperations: {lint: {run: make lint}}\n",
    ],
)
def test_explicit_declaration_requires_nonempty_catalogue_and_flows(source: str) -> None:
    with pytest.raises(ValueError, match="nonempty operations and flows"):
        Graph.from_yaml(source)


@pytest.mark.parametrize(
    ("flow_id", "operation_id"),
    [(None, "lint"), ("review", None), ("Bad", "lint"), ("review", "Bad")],
)
def test_result_requires_valid_paired_flow_and_operation_provenance(
    flow_id: str | None,
    operation_id: str | None,
) -> None:
    with pytest.raises(ValueError, match="provenance"):
        Provenance(
            "owner/repository",
            "a" * 40,
            10,
            1,
            "b" * 64,
            flow_id=flow_id,
            operation_id=operation_id,
        )


def test_flow_resolution_preserves_the_full_operation_contract() -> None:
    source = SOURCE.replace(
        "profiles: {default: {}}", "profiles: {default: {}, python: {extends: default}}"
    )
    source = source.replace(
        "lint: {run: make lint}",
        "lint: {title: Analysis, run: make lint, profile: python, env: {MODE: strict}, "
        "results: {sarif: lint.sarif}, timeout-minutes: 12, label: 'quality:lint', "
        "policy: {blocking: false, approvals: {files: true, node: true}}}",
    )
    graph = Graph.from_yaml(source)
    flow = graph.for_flow("review")
    node = flow.nodes[0]
    assert flow.flow_id == "review"
    assert flow.operations == ()
    assert flow.flows == ()
    assert node.operation_id == "lint"
    assert node.title == "Analysis"
    assert node.profile == "python"
    assert node.step.run == "make lint"
    assert node.environment == {"MODE": "strict"}
    assert node.timeout_minutes == 12
    assert node.result.path == "lint.sarif"
    assert node.policy.blocking is False
    assert node.policy.approvals.files is True
    assert node.policy.approvals.node is True
    assert node.failing_label is not None
    repeated = replace(
        graph,
        flows=(
            replace(
                graph.flows[0],
                nodes=(FlowNode("first", "lint"), FlowNode("second", "lint", ("first",))),
            ),
        ),
    )
    nodes = repeated.for_flow("review").nodes
    assert [item.title for item in nodes] == ["Analysis (first)", "Analysis (second)"]
    assert nodes[0].step == nodes[1].step
    assert nodes[1].needs == ("first",)


def test_explicit_provenance_round_trip_preserves_flow_and_operation() -> None:
    provenance = Provenance("owner/repository", "a" * 40, 10, 1, "b" * 64, 42, "review", "lint")
    assert provenance.to_value() == {
        "repository": "owner/repository",
        "headSha": "a" * 40,
        "workflowRunId": 10,
        "runAttempt": 1,
        "graphDigest": "b" * 64,
        "pullRequest": 42,
        "flowId": "review",
        "operationId": "lint",
    }
    assert Provenance.from_value(provenance.to_value()) == provenance


def test_aliased_operation_titles_fit_the_result_protocol() -> None:
    graph = Graph.from_yaml(SOURCE)
    flow = replace(graph.flows[0], nodes=(FlowNode("alias", "lint"),))
    operation = replace(graph.operations[0], title="a" * 247)
    maximum = replace(graph, operations=(operation,), flows=(flow,))
    assert len(maximum.for_flow("review").nodes[0].title) == 255
    with pytest.raises(ValueError, match="title exceeds"):
        replace(maximum, operations=(replace(operation, title="a" * 248),))


def test_primary_step_cannot_disagree_with_the_sequence() -> None:
    graph = Graph.from_yaml(SOURCE.replace("run: make lint", "steps: [{run: make lint}]"))
    with pytest.raises(ValueError, match="primary step"):
        replace(
            graph,
            operations=(replace(graph.operations[0], step=Step(run="true")), graph.operations[1]),
        )
