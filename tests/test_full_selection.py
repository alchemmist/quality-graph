"""Compile the migration example through both GitHub execution paths."""

import json
from pathlib import Path

import pytest
import yaml

from qg_github.compiler import compile_graph
from qg_github.routing import verify_routing
from quality_graph_core.graph import Graph

SOURCE = (
    (Path(__file__).parents[1] / "docs/flows.md")
    .read_text()
    .split("<!-- docs-smoke: full-selection -->", 1)[1]
    .split("```yaml", 1)[1]
    .split("```", 1)[0]
    .replace("QG_RELEASE_SHA", "1" * 40)
)


def test_full_workflow_and_manifest_share_the_concrete_plan() -> None:
    graph = Graph.from_yaml(SOURCE)
    compiled = compile_graph(graph)
    assert compiled == compile_graph(Graph.from_yaml(SOURCE.replace(", selection: selective", "")))
    files = {item.path.name: item.content for item in compiled.files}
    manifest = json.loads(files["manifest.json"])
    main = files["quality-graph-push.yml"]
    jobs = yaml.safe_load(main)["jobs"]
    expected = {
        "suite": [],
        "browser": ["suite"],
        "build": ["browser"],
        "unit": ["suite"],
        "integration": ["suite"],
        "coverage": ["unit", "integration"],
        "audit": [],
        "accept": ["suite", "browser", "build", "unit", "integration", "coverage"],
        "image": ["accept"],
    }
    assert {key: job.get("needs", []) for key, job in jobs.items()} == expected
    assert all("if" not in job for job in jobs.values())
    assert all(token not in main for token in ("outputs.decision", "QG_CONDITION", "approval-gate"))
    assert jobs["coverage"]["env"]["BASE"] == "${{ github.event.before }}"
    for flow, filename, operation in (
        ("review", "quality-graph.yml", "diff"),
        ("main", "quality-graph-push.yml", "baseline"),
    ):
        rendered = yaml.safe_load(files[filename])["jobs"]
        nodes = manifest["flows"][flow]["nodes"]
        logical = {n["id"]: n["needs"] for n in nodes}
        physical = {key: job.get("needs", []) for key, job in rendered.items()}
        if flow == "review":
            assert (len(logical), len(physical)) == (11, 8)
            assert logical["bundle"] == ["browser", "ui"]
            assert physical["build"] == ["qg_paths", "browser", "suite"]
            assert physical["unit"] == ["qg_paths", "suite"]
            assert physical["coverage"] == logical["coverage"]
        else:
            assert logical == physical
        assert next(n for n in nodes if n["id"] == "coverage")["operation"] == operation
        steps = rendered["coverage"]["steps"]
        env = rendered["coverage"]["env"]
        assert env["QG_OPERATION_ID"] == operation
        assert env["QG_FLOW_ID"] == flow
        assert env["QG_GRAPH_DIGEST"] == compiled.graph_digest
        assert steps[-1]["id"] == "quality-command"
        assert "continue-on-error" not in steps[-1]
    join = yaml.safe_load(files["quality-graph.yml"])["jobs"]["build"]["if"]
    assert "!cancelled() && !failure()" in join
    assert "needs.qg_paths.outputs.ui == 'false'" in join


@pytest.mark.parametrize(
    ("paths", "checks"),
    [
        (["docs/a"], set()),
        (["build/a"], {"build"}),
        (["server/src/a"], {"unit", "integration", "coverage"}),
        (["web/a"], {"browser", "build"}),
        (["web/a", "server/src/b"], {"browser", "build", "unit", "integration", "coverage"}),
    ],
)
def test_selective_routes(paths: list[str], checks: set[str]) -> None:
    graph = Graph.from_yaml(SOURCE).for_flow("review")
    jobs = {}
    for node in graph.nodes:
        if node.condition is None:
            active = node.id in checks | {"suite", "audit"}
            jobs[node.id] = {"conclusion": "success" if active else "skipped"}
        elif node.id == "tests" and "unit" not in checks:
            jobs[node.id] = {"conclusion": "skipped"}
        else:
            patterns = node.condition["changed"]
            assert isinstance(patterns, list)
            matched = any(
                path.startswith(str(pattern).removesuffix("**"))
                for path in paths
                for pattern in patterns
            )
            jobs[node.id] = {
                "conclusion": "success",
                "steps": [{"name": f"Decision: {str(matched).lower()}", "conclusion": "success"}],
            }
    routing = verify_routing(graph, jobs, {})
    assert set(jobs) - routing.inactive - routing.decisions.keys() == checks | {"suite", "audit"}


def test_converging_selectors_deduplicate_and_preserve_explicit_local_needs() -> None:
    source = SOURCE.replace("[tests.true]", "[tests.true, backend.true, suite]").replace(
        "after-required: true", "after-required: true, needs: [audit, ui.true]"
    )
    nodes = {node.id: node for node in Graph.from_yaml(source).for_flow("main").nodes}
    assert nodes["unit"].needs == ("suite",)
    assert nodes["accept"].needs == (
        "audit",
        "suite",
        "browser",
        "build",
        "unit",
        "integration",
        "coverage",
    )


@pytest.mark.parametrize(
    ("old", "new", "error"),
    [
        ("selection: full", "selection: all", "flow main: selection"),
        ("changed: ['web/**']", "event: push", "flow main: .*non-change decision ui"),
        ("changed: ['server/**']", "branch: trusted", "flow main: .*non-change decision backend"),
        (
            "integration: {needs: [tests.true]}",
            "integration: {needs: [tests.false]}",
            "flow main: tests.false at integration",
        ),
        ("[browser, ui.false]", "[audit, ui.false]", "flow main: ui.false at bundle"),
        ("join: active", "", "flow main: ui.false at bundle"),
        ("coverage: baseline", "coverage: diff", "diff-only"),
        ("needs: [accept]", "needs: [bundle]", "requires a .true"),
        ("needs: [accept]", "needs: [missing]", "unknown dependencies"),
        ("after-required: true", "after-required: true, needs: [image]", "cycle"),
    ],
)
def test_invalid_full_routes(old: str, new: str, error: str) -> None:
    with pytest.raises(ValueError, match=error):
        Graph.from_yaml(SOURCE.replace(old, new))


def test_gate_tracks_effective_policy_and_new_independent_checks() -> None:
    source = yaml.safe_load(SOURCE)
    source["operations"]["baseline"]["policy"] = {"blocking": False}
    source["operations"]["security"] = {"run": "echo security"}
    source["dags"]["quality"]["security"] = {}
    source["dags"]["quality"]["backend"].pop("needs")
    graph = Graph.from_yaml(yaml.safe_dump(source))
    nodes = {node.id: node for node in graph.for_flow("main").nodes}
    assert nodes["unit"].needs == ()
    assert set(nodes["accept"].needs) == {
        "browser",
        "build",
        "integration",
        "security",
        "suite",
        "unit",
    }
    assert nodes["coverage"].needs == ("unit", "integration")


def test_full_selection_requires_shared_graph_dependencies() -> None:
    source = yaml.safe_load(SOURCE)
    main = source["flows"]["main"]
    main["dependencies"] = "none"
    with pytest.raises(ValueError, match="requires graph dependencies"):
        Graph.from_yaml(yaml.safe_dump(source))
    source["flows"]["main"] = {
        "trigger": main["trigger"],
        "nodes": {"suite": {}},
        "selection": "full",
    }
    with pytest.raises(ValueError, match="full requires a shared DAG"):
        Graph.from_yaml(yaml.safe_dump(source))
