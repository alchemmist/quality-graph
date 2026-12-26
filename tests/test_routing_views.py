"""Exercise the dashboard and dependency view against the same projected flow."""

from qg_github.dashboard import (
    DashboardNode,
    DashboardRun,
    final_dashboard,
    live_dashboard,
    pending_dashboard,
    render_dashboard,
)
from qg_gitlab.mr_graph import dependency_view, node_identifier
from quality_graph_core.graph import Graph
from quality_graph_core.result import Metric, ResultStatus
from tests.test_dashboard import result
from tests.test_gitlab_mr_graph import admitted

SOURCE = """
version: 0
profiles: {default: {}}
operations:
  fast: {run: make fast}
  full: {run: make full}
  smoke: {run: make smoke}
  finish: {run: make finish}
flows:
  review:
    trigger: pull-request
    nodes:
      gate: {type: decision, condition: {branch: private-branch}}
      fast: {needs: [gate.false]}
      nested: {type: decision, condition: {changed: ['src/**']}, needs: [gate.true]}
      full: {needs: [nested.true]}
      smoke: {needs: [nested.false]}
      finish: {needs: [fast, full, smoke], join: active}
"""


def test_dashboard_keeps_routing_separate_from_job_titles_status_and_metrics() -> None:
    graph = Graph.from_yaml(SOURCE).for_flow("review")
    run = DashboardRun(10, 1, "a" * 40, "https://example.test/run/10")
    nodes = tuple(DashboardNode.from_node(node) for node in graph.nodes)
    assert [node.title for node in nodes] == [node.title for node in graph.nodes]
    gate = result("gate", ResultStatus.PASSED, metrics=(Metric("Route", "false"),))
    final = final_dashboard(graph, {"gate": gate}, run)
    live = live_dashboard(nodes, {"gate": ResultStatus.PASSED}, run)
    for model in (pending_dashboard(graph, run), live, final):
        text = render_dashboard(model)
        assert "| Routing |" in text
        assert "| Decision |" in text
        assert "| `gate` → `false` |" in text
        assert "| Decision · `gate` → `true` |" in text
        assert "| `nested` → `true` |" in text
        assert "| `nested` → `false` |" in text
        assert "| Active join · `fast`, `full`, `smoke` |" in text
        assert "private-branch" not in text
        assert "src/**" not in text
    assert "✅ passed | Decision | Route: false |" in render_dashboard(final)


def test_diagram_and_text_distinguish_named_edges_and_active_joins() -> None:
    graph = Graph.from_yaml(SOURCE).for_flow("review")
    evidence = admitted(graph)
    view = dependency_view(graph, evidence, {}, 100_000)
    diagram, listing = view.text.split("Check dependencies")
    gate, fast, nested, full, smoke, finish = (node_identifier(node.id) for node in graph.nodes)
    assert f'{gate}{{"Decision: Gate/passed/no result"}}' in diagram
    assert f"{gate} -->|false| {fast}" in diagram
    assert f"{gate} -->|true| {nested}" in diagram
    assert f"{nested} -->|true| {full}" in diagram
    assert f"{nested} -->|false| {smoke}" in diagram
    assert f'{finish}[["Active join: Finish/passed/no result"]]' in diagram
    assert f"{fast} --> {finish}" in diagram
    assert "**Gate** (Decision)" in listing
    assert "needs `Gate` → `false`" in listing
    assert "needs `Nested` → `true`" in listing
    assert "**Finish** (Active join)" in listing
    assert "needs `Fast`, `Full`, `Smoke`" in listing
    assert "private-branch" not in view.text
    assert "src/**" not in view.text
    for budget in range(0, view.width, 37):
        assert dependency_view(graph, evidence, {}, budget).width <= budget


def test_active_join_can_itself_be_a_decision() -> None:
    source = SOURCE.replace(
        "finish: {needs:", "ready: {type: decision, condition: {branch: main}, needs:"
    )
    graph = Graph.from_yaml(source).for_flow("review")
    latest = DashboardNode.from_node(graph.nodes[-1])
    assert latest.routing == "Decision · Active join · `fast`, `full`, `smoke`"
    evidence = admitted(graph)
    del evidence["nested"]
    view = dependency_view(graph, evidence, {}, 100_000)
    assert f'{node_identifier("ready")}{{"Decision · Active join: Ready/' in view.text
    assert "**Ready** (Decision · Active join)" in view.text
    assert node_identifier("nested") not in view.text
