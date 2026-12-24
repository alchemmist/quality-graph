"""Check that the dependency view renders safely and stays inside its note budget."""

from __future__ import annotations

import yaml

from qg_gitlab.admission import NodeEvidence
from qg_gitlab.compiler import graph_digest, starter
from qg_gitlab.mr_graph import View, dependency_view, job_link, native_label
from quality_graph_core.graph import Graph
from quality_graph_core.result import GitLabProvenance, Result, ResultStatus

URL = "https://gitlab.example"
HEAD = "a" * 40
QUOTE = chr(34)
MARKUP = frozenset("\"'[]{}`;")
ENTRY_MINIMUM = 264  # the shortest listing entry this chain could ever render


def declared(nodes: dict[str, tuple[str, list[str]]]) -> Graph:
    """Declare one GitLab graph from check identifier to title and dependencies."""
    value = yaml.safe_load(starter("main"))
    value["nodes"] = {
        node: {"title": title, "run": "make check", "needs": needs}
        for node, (title, needs) in nodes.items()
    }
    return Graph.from_yaml(yaml.safe_dump(value))


def chain(count: int) -> Graph:
    """Declare a dependency chain, where every check needs the one before it."""
    nodes = {
        f"check-{index}": (f"check-{index}", [f"check-{index - 1}"])
        for index in range(1, count + 1)
    }
    nodes["check-1"] = ("check-1", [])
    return declared(nodes)


def admitted(graph: Graph, status: ResultStatus = ResultStatus.PASSED) -> dict[str, NodeEvidence]:
    """Admit one finished job per check, with its native state and job link."""
    return {
        node.id: NodeEvidence(node.id, status, 90, f"{URL}/jobs/90", native_status="success")
        for node in graph.nodes
    }


def decided(graph: Graph, status: ResultStatus = ResultStatus.PASSED) -> dict[str, Result]:
    """Carry one policy result per check so effective state can differ from execution."""
    provenance = GitLabProvenance(URL, 1, HEAD, 200, 90, graph_digest(graph), 1, 4, "mr", "quality")
    return {node.id: Result(node.id, node.title, status, provenance) for node in graph.nodes}


def test_dependency_view_names_dependencies_and_both_states() -> None:
    projected = declared({"lint": ("Lint", []), "test": ("Test", ["lint"])})
    view = dependency_view(projected, admitted(projected), decided(projected), 100_000)
    assert view.nodes == 2
    assert view.omitted == 0
    assert "[logs: Lint](https://gitlab.example/jobs/90)" in view.text
    assert "needs `Lint`" in view.text
    assert "qg_" in view.text
    assert "flowchart TD" in view.text


def test_dependency_view_keeps_native_and_effective_state_apart() -> None:
    projected = declared({"deploy": ("Deploy", [])})
    evidence = {
        "deploy": NodeEvidence(
            "deploy", ResultStatus.FAILED, 91, f"{URL}/jobs/91", native_status="failed"
        )
    }
    view = dependency_view(projected, evidence, decided(projected, ResultStatus.PASSED), 100_000)
    assert "failed/passed" in view.text
    assert native_label("", ResultStatus.SKIPPED.value) == "stopped"
    assert native_label("", ResultStatus.PASSED.value) == "not run"
    undecided = dependency_view(projected, evidence, {}, 100_000)
    assert undecided.text.count("failed/no result") == 1


def test_dependency_view_drops_diagram_before_listing_entries() -> None:
    projected, evidence, results = chain(11), admitted(chain(11)), decided(chain(11))
    full = dependency_view(projected, evidence, results, 100_000)
    narrow = dependency_view(projected, evidence, results, ENTRY_MINIMUM + 20)
    assert full.nodes == 11
    assert full.shown == 11
    assert narrow.nodes == 0
    assert narrow.shown == 1
    assert "```mermaid" not in narrow.text
    assert "- **check-1**" in narrow.text
    assert "- **check-9**" not in narrow.text
    assert "omitted" in narrow.text


def test_dependency_view_shrinks_the_diagram_before_dropping_it() -> None:
    projected, evidence, results = chain(11), admitted(chain(11)), decided(chain(11))
    partial = dependency_view(projected, evidence, results, 1000)
    assert partial.nodes > 0
    assert partial.nodes < 11
    given_up = len(chain(11).nodes) - partial.nodes
    assert f"%% {given_up} checks are not shown in this diagram" in partial.text


def test_dependency_view_never_exceeds_the_note_budget() -> None:
    projected = chain(11)
    evidence = admitted(projected)
    results = decided(projected)
    for budget in range(0, 2000, 7):
        view = dependency_view(projected, evidence, results, budget)
        assert view.width <= budget
        if budget >= ENTRY_MINIMUM:
            assert view.shown >= 1, budget


def test_dependency_view_stops_at_the_diagram_node_limit() -> None:
    projected = declared({f"check-{index:03d}": (f"check-{index:03d}", []) for index in range(120)})
    view = dependency_view(projected, admitted(projected), decided(projected), 500_000)
    assert view.nodes == 100
    assert view.shown == 120
    assert "%% 20 checks are not shown in this diagram" in view.text


def test_dependency_view_neutralizes_declaration_text_and_links() -> None:
    projected = declared(
        {
            "quote": ('a "b" [c] --> |d| `e`', []),
            "same": ("same", []),
            "twin": ("same", []),
        }
    )
    evidence = {
        node.id: NodeEvidence(node.id, ResultStatus.PASSED, 92, "javascript:alert(1)")
        for node in projected.nodes
    }
    view = dependency_view(projected, evidence, {}, 100_000)
    diagram = view.text.split("Check dependencies")[0]
    statements = [line.strip() for line in diagram.splitlines() if line.startswith("  qg_")]
    assert len(statements) == 3, "every projected check should appear in the diagram"
    assert all(statement.count("[") == 1 and statement.endswith("]") for statement in statements)
    labels = [statement.split("[", 1)[1][:-1] for statement in statements]
    assert all(label[0] == QUOTE and label[-1] == QUOTE for label in labels)
    inner = "".join(label[1:-1] for label in labels)
    assert not MARKUP.intersection(inner)
    assert "-->" not in inner
    assert "|d|" not in inner
    assert "javascript:" not in view.text
    assert "**same (same)**" in view.text
    assert "**same (twin)**" in view.text
    assert job_link("javascript:alert(1)", "logs") == ""
    assert job_link(f"{URL}/jobs/92", "logs") == f"[logs: logs]({URL}/jobs/92)"


def test_dependency_view_only_reports_checks_with_admitted_evidence() -> None:
    projected = declared({"lint": ("Lint", []), "test": ("Test", ["lint"])})
    evidence = {node.id: NodeEvidence(node.id, ResultStatus.PASSED, 93) for node in projected.nodes}
    evidence.pop("test")
    view = dependency_view(projected, evidence, {}, 100_000)
    assert isinstance(view, View)
    assert view.shown == 1
    assert view.omitted == 1
    assert "**Lint**" in view.text
    assert "**Test**" not in view.text
