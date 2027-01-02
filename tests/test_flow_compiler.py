from __future__ import annotations

import base64
import json
from dataclasses import replace

import pytest
import yaml

from qg_github.compiler import compile_graph, event_projection, project_graph
from quality_graph_core.graph import DependencyPolicy, Graph

SOURCE = (
    "version: 0\n"
    "runtime: {native-checks: false, "
    "action: 'owner/runtime@1111111111111111111111111111111111111111'}\n"
    "profiles: {default: {}}\n"
    "operations: {lint: {run: make lint}, test: {run: make test}}\n"
    "flows:\n"
    "  review:\n"
    "    trigger: pull-request\n"
    "    presentation: github-pr\n"
    "    nodes: {lint: {}, test: {needs: [lint]}}\n"
    "  main:\n"
    "    trigger: {push: {branches: [main]}}\n"
    "    nodes: {lint: {}, test: {needs: [lint]}}\n"
)


def test_github_rejects_cleanup_and_artifacts_declared_on_operations() -> None:
    source = SOURCE.replace(
        "operations: {lint: {run: make lint}, test: {run: make test}}",
        "operations: {lint: {run: make lint, artifacts: {paths: [playwright-report]}}, "
        "test: {run: make test, after-script: [docker compose down]}}",
    )

    with pytest.raises(ValueError, match="does not support node after-script"):
        compile_graph(Graph.from_yaml(source))


def test_compile_explicit_flows_separates_pr_and_push() -> None:
    compiled = compile_graph(Graph.from_yaml(SOURCE))
    files = {str(item.path): item.content for item in compiled.files}
    review = yaml.safe_load(files[".github/workflows/quality-graph.yml"])
    main = yaml.safe_load(files[".github/workflows/quality-graph-push.yml"])
    manifest = json.loads(files[".quality-graph/manifest.json"])

    assert review["jobs"]["test"]["needs"] == ["lint"]
    assert "needs" not in main["jobs"]["test"]
    assert set(manifest["flows"]) == {"review", "main"}
    collect = main["jobs"]["lint"]["steps"][1]["with"]
    assert collect["flow-id"] == "main"
    assert collect["operation-id"] == "lint"
    assert collect["presentation"] == "none"
    assert compile_graph(Graph.from_yaml(SOURCE)) == compiled


def test_explicit_flow_selection_and_named_concurrency() -> None:
    graph = Graph.from_yaml(SOURCE)
    assert event_projection(graph, "push").nodes == graph.for_flow("main").nodes
    assert project_graph(graph, "push").flow_id == "main"
    with pytest.raises(ValueError, match="original declaration"):
        compile_graph(graph.for_flow("review"))
    with pytest.raises(ValueError, match="no flow"):
        project_graph(graph, "missing")
    only_main = replace(graph, flows=(replace(graph.flows[1], concurrency="checks"),))
    files = {str(item.path): item.content for item in compile_graph(only_main).files}
    assert set(files) == {
        ".github/workflows/quality-graph-push.yml",
        ".github/workflows/quality-graph-push-check.yml",
        ".quality-graph/manifest.json",
    }
    workflow = yaml.safe_load(files[".github/workflows/quality-graph-push.yml"])
    assert workflow["concurrency"] == {"group": "quality-graph-checks", "cancel-in-progress": False}


def test_pr_and_branch_checks_share_operations_without_sharing_jobs() -> None:
    graph = Graph.from_yaml(SOURCE)

    assert project_graph(graph, "push") == graph.for_flow("main")
    push = event_projection(graph, "push")
    assert push.dependencies is DependencyPolicy.NONE
    assert push.nodes == graph.for_flow("main").nodes
    pr = event_projection(graph, "pull-request")
    assert pr.dependencies is DependencyPolicy.GRAPH
    assert pr.nodes == graph.for_flow("review").nodes
    compiled = compile_graph(graph)
    assert {str(item.path) for item in compiled.files} == {
        ".github/workflows/quality-graph.yml",
        ".github/workflows/quality-graph-push.yml",
        ".github/workflows/quality-graph-publish.yml",
        ".github/workflows/quality-graph-push-check.yml",
        ".quality-graph/manifest.json",
    }


def test_flow_command_and_unicode_title_are_bound_to_manifest_digest() -> None:
    source = SOURCE.replace("lint: {run: make lint}", "lint: {run: make lint, title: Révision}")
    original = compile_graph(Graph.from_yaml(source))
    updated = compile_graph(Graph.from_yaml(source.replace("make lint", "make lint-strict")))
    assert original.graph_digest != updated.graph_digest
    manifest = next(item.content for item in updated.files if item.path.suffix == ".json")
    assert '"title": "Révision"' in manifest
    assert json.loads(manifest)["graphDigest"] == updated.graph_digest


def test_github_rejects_unsupported_flow_combinations() -> None:
    graph = Graph.from_yaml(SOURCE)
    with pytest.raises(ValueError, match="default branch is invalid"):
        compile_graph(Graph.from_yaml(SOURCE.replace("branches: [main]", "branches: [bad..ref]")))
    with pytest.raises(ValueError, match="one pull-request"):
        compile_graph(replace(graph, flows=(*graph.flows, replace(graph.flows[0], id="other"))))
    with pytest.raises(ValueError, match="unique placement titles"):
        compile_graph(
            replace(
                graph, operations=(graph.operations[0], replace(graph.operations[1], title="Lint"))
            )
        )


def test_explicit_manifest_and_workflow_provenance_are_complete() -> None:
    compiled = compile_graph(Graph.from_yaml(SOURCE))
    files = {str(item.path): item.content for item in compiled.files}
    manifest = json.loads(files[".quality-graph/manifest.json"])
    assert manifest["manifestVersion"] == 1
    assert manifest["graphDigest"] == compiled.graph_digest
    assert manifest["_generated"].startswith("Generated by Quality Graph.")
    assert "nodes" not in manifest
    assert manifest["flows"] == {
        "review": {
            "trigger": "pull-request",
            "branches": [],
            "inputs": {},
            "dependencies": "graph",
            "presentation": "github-pr",
            "concurrency": None,
            "execution": "github-actions",
            "nodes": [
                {"id": "lint", "operation": "lint", "needs": [], "checkpoint": {}},
                {"id": "test", "operation": "test", "needs": ["lint"], "checkpoint": {}},
            ],
        },
        "main": {
            "trigger": "push",
            "branches": ["main"],
            "inputs": {},
            "dependencies": "none",
            "presentation": "none",
            "concurrency": None,
            "execution": "github-actions",
            "nodes": [
                {"id": "lint", "operation": "lint", "needs": [], "checkpoint": {}},
                {"id": "test", "operation": "test", "needs": ["lint"], "checkpoint": {}},
            ],
        },
    }
    assert manifest["operations"]["lint"] == {
        "id": "lint",
        "title": "Lint",
        "profile": "default",
        "step": {"run": "make lint"},
        "result": {"adapter": "exit-code"},
        "env": {},
        "diffOnly": False,
        "policy": {
            "blocking": True,
            "blockingSeverities": ["error"],
            "approvals": {"findings": True, "files": False, "node": False},
        },
    }
    assert set(manifest["operations"]) == {"lint", "test"}
    assert [path.name for path in compiled.retired_files] == ["quality-graph-train.yml"]
    for path, flow_id, trigger, presentation in (
        (".github/workflows/quality-graph.yml", "review", "pull_request", "github-pr"),
        (".github/workflows/quality-graph-push.yml", "main", "push", "none"),
    ):
        workflow = yaml.safe_load(files[path])
        assert workflow["on"] == {trigger: {"branches": ["main"]}}
        assert workflow["jobs"]["lint"]["env"] == {
            "QG_FLOW_ID": flow_id,
            "QG_OPERATION_ID": "lint",
            "QG_NODE_ID": "lint",
            "QG_NODE_TITLE": "Lint",
            "QG_GRAPH_DIGEST": compiled.graph_digest,
        }
        inputs = workflow["jobs"]["lint"]["steps"][1]["with"]
        assert inputs == {
            "operation": "collect",
            "node-id": "lint",
            "title": "Lint",
            "adapter": "exit-code",
            "report-path": "",
            "command-outcome": "${{ steps.quality-command.outcome }}",
            "graph-digest": compiled.graph_digest,
            "approval-findings": "true" if presentation == "github-pr" else "false",
            "approval-files": "false",
            "approval-node": "false",
            "flow-id": flow_id,
            "operation-id": "lint",
            "presentation": presentation,
        }
    publisher = yaml.safe_load(files[".github/workflows/quality-graph-publish.yml"])
    assert publisher["on"]["workflow_run"]["workflows"] == ["Quality Graph"]
    assert (
        publisher["jobs"]["publish"]["steps"][0]["uses"]
        == "owner/runtime@1111111111111111111111111111111111111111"
    )


def test_required_check_requires_pr_presentation() -> None:
    graph = Graph.from_yaml(SOURCE)
    with pytest.raises(ValueError, match=r"merge\.required"):
        compile_graph(
            replace(
                graph,
                flows=(graph.flows[1],),
                provider=replace(
                    graph.provider, values={**graph.provider.values, "merge": {"required": True}}
                ),
            )
        )


def test_required_check_accepts_enabled_pr_presentation() -> None:
    graph = Graph.from_yaml(SOURCE)
    graph = replace(
        graph,
        provider=replace(
            graph.provider, values={**graph.provider.values, "merge": {"required": True}}
        ),
    )
    assert any(
        str(item.path) == ".github/workflows/quality-graph-publish.yml"
        for item in compile_graph(graph).files
    )


SHARDS = (
    "version: 0\n"
    "runtime: {action: 'owner/runtime@1111111111111111111111111111111111111111'}\n"
    "profiles: {default: {}}\n"
    "operations:\n"
    "  chart:\n"
    "    items: [api, web, worker, cron]\n"
    '    run: ./ci/check-chart "$QG_ITEM"\n'
    "    results: {junit: 'reports/{item}.xml'}\n"
    "flows:\n"
    "  review:\n"
    "    trigger: pull-request\n"
    "    presentation: github-pr\n"
    "    nodes: {chart-api: {}, chart-web: {}, chart-worker: {}, chart-cron: {}}\n"
)


def test_shards_compile_as_four_explicit_jobs() -> None:
    graph = Graph.from_yaml(SHARDS)
    explicit = yaml.safe_load(SHARDS)
    template = explicit["operations"].pop("chart")
    for item in template.pop("items"):
        explicit["operations"][f"chart-{item}"] = {
            **template,
            "env": {"QG_ITEM": item},
            "results": {"junit": f"reports/{item}.xml"},
        }
    compiled = compile_graph(graph)
    assert compiled == compile_graph(Graph.from_yaml(yaml.safe_dump(explicit, sort_keys=False)))
    files = {str(file.path): file.content for file in compiled.files}
    jobs = yaml.safe_load(files[".github/workflows/quality-graph.yml"])["jobs"]
    for operation in explicit["operations"]:
        collect = jobs[operation]["steps"][1]["with"]
        assert (collect["flow-id"], collect["operation-id"]) == ("review", operation)


@pytest.mark.parametrize(
    ("original", "invalid", "message"),
    [
        ("[api, web, worker, cron]", "[]", "1 to 64"),
        ("[api, web, worker, cron]", str(["api"] * 65), "1 to 64"),
        ("api, web", "api, api", "unique"),
        ("api, web", "api, '../web'", "invalid operation item"),
        ("  chart:", "  chart-api: {run: other}\n  chart:", "unique"),
        ("    items:", "    env: {QG_ITEM: override}\n    items:", "cannot override"),
        ("reports/{item}.xml", "reports/shared.xml", "must contain"),
    ],
)
def test_invalid_shards(original: str, invalid: str, message: str) -> None:
    with pytest.raises(ValueError, match=message):
        Graph.from_yaml(SHARDS.replace(original, invalid))


def test_titled_shard_steps() -> None:
    source = SHARDS.replace(
        'run: ./ci/check-chart "$QG_ITEM"',
        "title: Check chart\n    steps: [{run: check, env: {MODE: strict}}]",
    )
    graph = Graph.from_yaml(source)
    compile_graph(graph)
    for op in graph.operations:
        assert op.title == f"Check chart ({op.environment['QG_ITEM']})"
        assert op.steps[0].environment == {"MODE": "strict"}
    with pytest.raises(ValueError, match="steps cannot override QG_ITEM"):
        Graph.from_yaml(source.replace("MODE: strict", "QG_ITEM: api"))


@pytest.mark.parametrize("file", ["", "report.lua"])
def test_lua_adapter_is_bound_to_both_quality_workflows(file: str) -> None:
    code = "return {reportVersion=0,status=json.decode(input).status}"
    source = f"file: {file}" if file else f"code: '{code}'"
    declaration = SOURCE.replace(
        "run: make lint", f"run: make lint, results: {{lua: {{input: out, {source}}}}}"
    )
    graph = Graph.from_yaml(declaration, {file: code}.__getitem__)
    files = {str(item.path): item.content for item in compile_graph(graph).files}
    manifest = json.loads(files[".quality-graph/manifest.json"])
    result = manifest["operations"]["lint"]["result"]
    assert result == {
        "adapter": "lua",
        "path": "out",
        "code": code,
        **({"file": file} if file else {}),
    }
    for suffix in ("", "-push"):
        workflow = yaml.safe_load(files[f".github/workflows/quality-graph{suffix}.yml"])
        steps = workflow["jobs"]["lint"]["steps"]
        inputs = next(step["with"] for step in steps if step.get("id") == "quality-result")
        assert inputs["lua-file"] == file
        assert base64.b64decode(inputs["lua-source"], validate=True).decode() == code
        assert inputs["report-path"] == "out"


SHARED = (
    SOURCE.split("operations:", 1)[0] + "operations:\n"
    "  lint: {run: make lint}\n"
    "  diff: {run: make diff, diff-only: true, "
    "env: {BASE: '${{ github.event.pull_request.base.sha }}'}}\n"
    "  full: {run: make full, env: {BASE: '${{ github.event.before }}'}}\n"
    "  audit: {run: make audit, policy: {blocking: false}}\n"
    "  accept: {run: make accept}\n"
    "  build: {run: make build}\n"
    "dags:\n"
    "  checks:\n"
    "    lint: {}\n"
    "    coverage: {operation: diff, needs: [lint]}\n"
    "    audit: {}\n"
    "flows:\n"
    "  review: {trigger: pull-request, presentation: github-pr, dag: checks}\n"
    "  main:\n"
    "    trigger: {push: {branches: [main]}}\n"
    "    dag: checks\n"
    "    overrides: {coverage: full}\n"
    "    nodes:\n"
    "      accept: {after-required: true}\n"
    "      build: {needs: [accept]}\n"
)


@pytest.mark.parametrize("blocking", [True, False])
def test_shared_checks_gate_push_on_every_blocking_job(*, blocking: bool) -> None:
    source = SHARED.replace("blocking: false", f"blocking: {str(blocking).lower()}")
    files = {item.path.name: item.content for item in compile_graph(Graph.from_yaml(source)).files}
    review = yaml.safe_load(files["quality-graph.yml"])["jobs"]
    main = yaml.safe_load(files["quality-graph-push.yml"])["jobs"]
    assert review["coverage"]["needs"] == main["coverage"]["needs"] == ["lint"]
    assert review["coverage"]["env"]["BASE"] == "${{ github.event.pull_request.base.sha }}"
    assert main["coverage"]["env"]["BASE"] == "${{ github.event.before }}"
    assert "accept" not in review
    assert set(main) == {"lint", "coverage", "audit", "accept", "build"}
    assert main["accept"]["needs"] == ["lint", "coverage"] + (["audit"] if blocking else [])
    assert "if" not in main["accept"]
    assert main["build"]["needs"] == ["accept"]


@pytest.mark.parametrize(
    ("old", "new", "error"),
    [
        ("dag: checks", "dag: missing", "unknown DAG"),
        ("coverage: full", "missing: full", "unknown override"),
        ("coverage: full", "coverage: missing", "unknown operation"),
        ("coverage: full", "coverage: diff", "diff-only"),
        ("build: {needs: [accept]}", "lint: {}", "identifiers must be unique"),
        ("after-required: true", "after-required: true, needs: [build]", "cycle"),
        ("dag: checks\n", "dag: checks\n    dependencies: none\n", "requires graph"),
        ("    dag: checks\n    overrides: {coverage: full}\n", "", "after-required"),
        ("needs: [lint]", "needs: [missing]", "unknown dependencies"),
        ("after-required: true", "after-required: true, needs: [missing]", "unknown dependencies"),
    ],
)
def test_invalid_shared_graph_is_rejected(old: str, new: str, error: str) -> None:
    with pytest.raises(ValueError, match=error):
        Graph.from_yaml(SHARED.replace(old, new))
