"""Exercise the generated job conditions against the unbatched logical DAG."""

import ast
import json
from itertools import product

import pytest
import yaml

from qg_github.compiler import compile_graph
from quality_graph_core.graph import Graph
from tests.test_github_decision_compiler import SOURCE

BATCH = SOURCE.replace("branch: main", "changed: ['src/**']").replace(
    "event: pull_request", "changed: ['tests/**']"
)


def _selected(condition: str, values: dict[str, str]) -> bool:
    """Interpret the emitted subset of GitHub expressions, including short-circuiting."""

    def evaluate(node: ast.expr) -> str | bool:
        if isinstance(node, ast.BoolOp):
            value = evaluate(node.values[0])
            for term in node.values[1:]:
                if bool(value) == isinstance(node.op, ast.And):
                    value = evaluate(term)
            return value
        if isinstance(node, ast.Compare):
            return evaluate(node.left) == evaluate(node.comparators[0])
        if isinstance(node, ast.Constant):
            return str(node.value)
        if isinstance(node, ast.Call):
            assert ast.unparse(node.func) == "fromJSON"
            return bool(json.loads(str(evaluate(node.args[0]))))
        if isinstance(node, ast.Name):
            assert node.id == "true"
            return True
        return values[ast.unparse(node)]

    text = condition[3:-2].replace("!cancelled() && !failure()", "true")
    text = " ".join(text.replace("&&", " and ").replace("||", " or ").split())
    return bool(evaluate(ast.parse(text, mode="eval").body))


@pytest.mark.parametrize(("route", "nested"), list(product(["true", "false"], repeat=2)))
def test_planned_selection_matches_individual_jobs(route: str, nested: str) -> None:
    # The selective push still uses individual jobs for this same DAG.
    pr, push = [
        yaml.safe_load(f.content)["jobs"] for f in compile_graph(Graph.from_yaml(BATCH)).files[:2]
    ]
    values = {
        "needs.qg_paths.result": "success",
        "needs.qg_paths.outputs.route": route,
        "needs.qg_paths.outputs.nested": nested,
        "needs.route.outputs.decision": route,
        "needs.nested.outputs.decision": nested,
        "needs.route.result": "success",
    }
    for key in ("nested", "lint", "test", "report", "finish"):
        expected = _selected(push[key]["if"], values)
        if key != "nested":
            assert _selected(pr[key]["if"], values) == expected
        values[f"needs.{key}.result"] = "success" if expected else "skipped"
    assert values["needs.finish.result"] == "success"


@pytest.mark.parametrize("result", ["failure", "cancelled"])
def test_live_join_cannot_mask_failed_prerequisite(result: str) -> None:
    jobs = yaml.safe_load(compile_graph(Graph.from_yaml(BATCH)).files[0].content)["jobs"]
    condition = jobs["report"]["if"]
    assert "!cancelled() && !failure()" in condition
    values = {
        "needs.lint.result": result,
        "needs.test.result": "skipped",
        "needs.qg_paths.result": "success",
        "needs.qg_paths.outputs.route": "false",
    }
    assert not _selected(condition, values)
    values["needs.lint.result"] = "skipped"
    assert _selected(condition, values)
    values["needs.qg_paths.outputs.route"] = ""
    with pytest.raises(json.JSONDecodeError):
        _selected(condition, values)


def test_mixed_decisions_keep_real_dependencies() -> None:
    source = BATCH.replace(
        "    route: {",
        "    gate: {type: decision, condition: {branch: dev}}\n    route: {needs: [gate.true], ",
    )
    jobs = yaml.safe_load(compile_graph(Graph.from_yaml(source)).files[0].content)["jobs"]
    assert jobs["test"]["needs"] == ["qg_paths", "gate"]
    assert "needs.gate.outputs.decision == 'true'" in jobs["test"]["if"]


def large_graph() -> Graph:
    source = yaml.safe_load(SOURCE)
    source["operations"] = {f"check-{i}": {"run": "echo ok"} for i in range(64)}
    nodes = {
        f"path-{i}": {"type": "decision", "condition": {"changed": [f"area-{i}/**"]}}
        for i in range(53)
    }
    nodes.update({f"check-{i}": {"needs": [f"path-{i % 53}.true"]} for i in range(64)})
    source["dags"]["checks"] = nodes
    return Graph.from_yaml(yaml.safe_dump(source, sort_keys=False))


def test_large_plan_job_count() -> None:
    compiled = compile_graph(large_graph())
    pr, push = [yaml.safe_load(f.content)["jobs"] for f in compiled.files[:2]]
    assert (len(push), len(pr)) == (117, 65)
    assert len(pr["qg_paths"]["outputs"]) == 53
    assert all(pr[key]["needs"] == ["qg_paths"] for key in pr if key != "qg_paths")


def test_planner_name_cannot_shadow_a_user_job() -> None:
    source = BATCH.replace(
        "run: make lint", "run: make lint, title: 'Quality Graph: changed paths'"
    )
    jobs = yaml.safe_load(compile_graph(Graph.from_yaml(source)).files[0].content)["jobs"]
    assert jobs["qg_paths"]["name"] != jobs["lint"]["name"]


def test_repeated_diamonds_fail_before_emitting_an_oversized_expression() -> None:
    source = yaml.safe_load(BATCH)
    nodes = source["dags"]["checks"]
    left, right = "route", "nested"
    for index in range(25):
        key = f"diamond-{index}"
        nodes[key] = {
            "type": "decision",
            "condition": {"changed": ["src/**"]},
            "needs": [f"{left}.true", f"{right}.true"],
        }
        left, right = right, key
    nodes["finish"]["needs"] = [f"{right}.true"]
    with pytest.raises(ValueError, match="expression too long for finish"):
        compile_graph(Graph.from_yaml(yaml.safe_dump(source, sort_keys=False)))
