from dataclasses import replace

import pytest

from quality_graph_core.graph import DependencyPolicy, Graph
from quality_graph_core.projection import project_event


def test_projection_preserves_dependencies_or_removes_them_explicitly() -> None:
    source = (
        "version: 0\nprofiles: {default: {}}\nnodes:\n"
        "  build: {run: build, events: [push]}\n"
        "  test: {run: test, needs: [build]}\n"
    )
    graph = Graph.from_yaml(source)
    assert project_event(graph, "push").nodes[1].needs == ("build",)
    with pytest.raises(ValueError, match="excludes dependencies"):
        project_event(graph, "pull-request")
    independent = Graph.from_yaml(source + "execution: {pull-request: {dependencies: none}}\n")
    selected = project_event(independent, "pull-request")
    assert [(node.id, node.needs) for node in selected.nodes] == [("test", ())]


def test_projection_keeps_explicit_operation_placement_and_empty_membership() -> None:
    graph = Graph.from_yaml(
        "version: 0\nprofiles: {default: {}}\noperations: {check: {run: check}}\n"
        "flows: {review: {trigger: pull-request, nodes: {lint: {operation: check}}}}\n"
    )
    selected = project_event(graph, "pull-request", flow_id="review")
    assert selected.flow_id == "review"
    assert selected.nodes[0].operation_id == "check"
    with pytest.raises(ValueError, match="expected one flow"):
        project_event(graph, "push")
    legacy = Graph.from_yaml(
        "version: 0\nprofiles: {default: {}}\nnodes: {lint: {run: lint, events: [push]}}\n"
    )
    assert project_event(legacy, "pull-request").nodes == ()
    with pytest.raises(ValueError, match="legacy"):
        project_event(legacy, "push", flow_id="review")


def test_projection_preserves_nested_decisions_and_active_join() -> None:
    graph = Graph.from_yaml(
        "version: 0\nprofiles: {default: {}, tools: {}}\n"
        "operations: {check: {profile: tools, run: check}}\n"
        "flows:\n  review:\n    trigger: pull-request\n    nodes:\n"
        "      setup: {operation: check}\n"
        "      gate: {type: decision, condition: {event: pull_request}, needs: [setup]}\n"
        "      code: {type: decision, condition: {changed: ['src/**', '*.py']},\n"
        "             needs: [gate.true]}\n"
        "      lint: {operation: check, needs: [code.true, setup]}\n"
        "      docs: {operation: check, needs: [code.false]}\n"
        "      other: {operation: check, needs: [gate.false]}\n"
        "      finish: {operation: check, needs: [lint, docs, other], join: active}\n"
    )
    review = project_event(graph, "pull-request", flow_id="review")
    assert review.node_order() == ("setup", "gate", "code", "other", "lint", "docs", "finish")
    for node, placement in zip(review.nodes, graph.flows[0].nodes, strict=True):
        assert node.needs == placement.needs
        assert node.condition == placement.condition
        assert node.ports == placement.ports
        assert node.join_active == placement.join_active
    setup, gate, code, lint, docs, other, finish = review.nodes
    assert setup.condition is None
    assert setup.ports == {}
    assert setup.join_active is False
    assert gate.condition == {"event": "pull_request"}
    assert gate.needs == ("setup",)
    assert gate.profile == "default"
    assert gate.operation_id == "gate"
    assert code.condition == {"changed": ["src/**", "*.py"]}
    assert code.needs == ("gate",)
    assert code.ports == {"gate": True}
    assert lint.needs == ("code", "setup")
    assert lint.ports == {"code": True}
    assert docs.ports == {"code": False}
    assert other.ports == {"gate": False}
    assert finish.join_active is True
    assert finish.needs == ("lint", "docs", "other")
    assert finish.operation_id == "check"
    assert finish.profile == "tools"


def test_projection_cannot_drop_active_join_edges() -> None:
    graph = Graph.from_yaml(
        "version: 0\nprofiles: {default: {}}\noperations: {check: {run: check}}\n"
        "flows:\n  review:\n    trigger: pull-request\n    nodes:\n"
        "      check: {}\n"
        "      finish: {operation: check, join: active, needs: [check]}\n"
    )
    resolved = graph.for_flow("review")
    with pytest.raises(ValueError, match="require graph dependencies"):
        project_event(replace(resolved, execution={"push": DependencyPolicy.NONE}), "push")
