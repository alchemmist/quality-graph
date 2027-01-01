import json
import re

import pytest
import yaml

from qg_github.compiler import compile_graph
from quality_graph_core.graph import Graph, ReusePolicy
from quality_graph_core.schema import graph_schema_value

SOURCE = (
    "version: 0\n"
    "provider:\n"
    "  name: github\n"
    "  configuration:\n"
    "    runtime: {action: 'owner/runtime@1111111111111111111111111111111111111111'}\n"
    "    release-train: {repository: acme/demo, workflow-dispatch: true, artifact: source}\n"
    "profiles:\n"
    "  default:\n"
    "    runner: ubuntu-latest\n"
    "    setup:\n"
    "      - uses: actions/checkout@3d3c42e5aac5ba805825da76410c181273ba90b1\n"
    "        with: {persist-credentials: 'false'}\n"
    "operations:\n"
    "  lint: {run: python scripts/lint.py}\n"
    "  prepare: {run: make prepare}\n"
    "dags:\n"
    "  quality:\n"
    "    prepare: {}\n"
    "    changed: {type: decision, condition: {changed: ['app/**']}, needs: [prepare]}\n"
    "    backend: {operation: lint, needs: [changed.true]}\n"
    "flows:\n"
    "  release:\n"
    "    trigger: release-train\n"
    "    dag: quality\n"
    "    selection: full\n"
)
INLINE = SOURCE.partition("    dag: quality")[0] + "    nodes: {backend: {operation: lint}}\n"
POLICY = (
    "    reuse:\n"
    "      backend:\n"
    "        inputs: [app/**, .config/pyproject.toml, scripts/lint.py]\n"
    "        environment: backend-tools-v3\n"
    "        max-age: 7d\n"
)


def test_reuse_is_opt_in_for_projected_placements_and_preserves_order() -> None:
    original = Graph.from_yaml(SOURCE)
    assert original.flows[0].reuse == {}
    original_manifest = next(
        item for item in compile_graph(original).files if item.path.name == "manifest.json"
    )
    assert "reuse" not in json.loads(original_manifest.content)["flows"]["release"]

    graph = Graph.from_yaml(SOURCE + POLICY)
    assert graph.for_flow("release").nodes == original.for_flow("release").nodes
    assert graph.flows[0].nodes[-1].needs == ("prepare",)
    assert graph.flows[0].reuse == {
        "backend": ReusePolicy(
            ("app/**", ".config/pyproject.toml", "scripts/lint.py"), "backend-tools-v3", 604800
        )
    }
    compiled = compile_graph(graph)
    manifest = next(item for item in compiled.files if item.path.name == "manifest.json")
    assert json.loads(manifest.content)["flows"]["release"]["reuse"] == {
        "backend": {
            "inputs": ["app/**", ".config/pyproject.toml", "scripts/lint.py"],
            "environment": "backend-tools-v3",
            "maxAgeSeconds": 604800,
        }
    }
    for old, new in (("7d", "30d"), ("backend-tools-v3", "v4"), ("app/**", "src/**")):
        changed = compile_graph(Graph.from_yaml(SOURCE + POLICY.replace(old, new)))
        assert changed.graph_digest != compiled.graph_digest


def test_reuse_accepts_inline_nodes_and_checks_effective_overrides() -> None:
    assert Graph.from_yaml(INLINE + POLICY).flows[0].reuse["backend"].max_age == 604800
    overridden = SOURCE.replace("make prepare", "git log") + "    overrides: {backend: prepare}\n"
    with pytest.raises(ValueError, match="reuse backend"):
        Graph.from_yaml(overridden + POLICY)


@pytest.mark.parametrize(
    ("old", "new"),
    [
        ("release-train\n", "pull-request\n"),
        ("backend:\n", "lint:\n"),
        ("backend:\n", "changed:\n"),
        ("backend:\n", "not_a_node:\n"),
        ("backend:\n", "other:\n"),
        ("max-age: 7d", "max-age: 7d\n        unknown: true"),
        ("max-age: 7d", ""),
        ("backend-tools-v3", "' '"),
        ("backend-tools-v3", "'${{ vars.VERSION }}'"),
        ("backend-tools-v3", "x" * 129),
        ("[app/**, .config/pyproject.toml, scripts/lint.py]", "[]"),
        ("app/**,", "scripts/lint.py,"),
        ("app/**,", "".join(f"src{i}," for i in range(25))),
    ],
)
def test_reject_invalid_reuse(old: str, new: str) -> None:
    with pytest.raises((ValueError, TypeError), match="reuse"):
        Graph.from_yaml((SOURCE + POLICY).replace(old, new))


def test_reuse_bounded_and_only_for_graph_dependencies() -> None:
    with pytest.raises(ValueError, match="reuse"):
        Graph.from_yaml(SOURCE + "    reuse: {}\n")
    with pytest.raises(ValueError, match="reuse"):
        Graph.from_yaml(INLINE + "    dependencies: none\n" + POLICY)
    data = yaml.safe_load(SOURCE + POLICY)
    policies = data["flows"]["release"]["reuse"]
    policies.update({f"node{i}": policies["backend"] for i in range(16)})
    with pytest.raises(ValueError, match="reuse supports at most"):
        Graph.from_yaml(yaml.safe_dump(data))
    with pytest.raises(ValueError, match="max-age"):
        ReusePolicy(("app/**",), "tools", 0)


@pytest.mark.parametrize(
    "contract",
    [
        "steps: [{run: make lint}]",
        "uses: owner/action@v1",
        "run: make lint, policy: {blocking: false}",
        "run: make lint, policy: {blocking-severities: [warning]}",
        "run: make lint, artifacts: {paths: [out]}",
        "run: make lint, after-script: [cleanup]",
        "run: make lint, results: {exit-code: log}",
        "run: make lint, results: {junit: junit.xml}",
        "run: make lint, shell: custom",
        "run: make lint, with: {mode: strict}",
        "run: echo $QG_BASE_SHA",
        "run: 'echo ${{ github.sha }}'",
        "run: git fsck",
        "run: /usr/bin/date",
        "run: 'make lint && make deploy'",
    ],
)
def test_reuse_requires_a_blocking_snapshot_command(contract: str) -> None:
    with pytest.raises(ValueError, match="reuse backend"):
        Graph.from_yaml(SOURCE.replace("run: python scripts/lint.py", contract) + POLICY)


def test_reuse_schema_and_loader_agree_on_paths_and_age() -> None:
    flow = graph_schema_value()["$defs"]["flow"]
    assert flow["dependentSchemas"]["reuse"]["properties"]["trigger"]["const"] == "release-train"
    policy = flow["properties"]["reuse"]["additionalProperties"]
    assert policy["additionalProperties"] is False
    assert policy["required"] == ["inputs", "environment", "max-age"]
    inputs = policy["properties"]["inputs"]
    assert inputs["minItems"] == 1
    assert inputs["uniqueItems"]
    pattern = inputs["items"]["pattern"]
    for path in (
        "",
        "**",
        "/abs",
        ".git/**",
        "../a",
        "a/../b",
        "a/",
        "a//b",
        "a/*",
        "*.py",
        "a/**/b",
    ):
        assert not re.fullmatch(pattern, path)
        with pytest.raises(ValueError, match="reuse inputs"):
            Graph.from_yaml(SOURCE + POLICY.replace("app/**", repr(path)))
    with pytest.raises(ValueError, match="reuse inputs"):
        Graph.from_yaml(SOURCE + POLICY.replace("app/**", "x" * 256))
    age_pattern = policy["properties"]["max-age"]["pattern"]
    for age in ("0d", "01d", "-1d", "31d", "1h", "1.5d", "999d"):
        assert not re.fullmatch(age_pattern, age)
        with pytest.raises(ValueError, match="reuse max-age"):
            Graph.from_yaml(SOURCE + POLICY.replace("7d", age))
