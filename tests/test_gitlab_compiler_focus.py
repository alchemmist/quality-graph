"""Cover the GitLab projection and starter branches left open elsewhere."""

from __future__ import annotations

from typing import TYPE_CHECKING

import pytest
import yaml

from qg_gitlab.compiler import compile_graph, execution_graphs
from qg_gitlab.compiler import starter as unconfigured_starter
from quality_graph_core.graph import Graph

if TYPE_CHECKING:
    from quality_graph_core.result import JsonValue


def flow_source(presentation: str = "none") -> dict[str, JsonValue]:
    """Rebuild the starter around one declared branch flow."""
    source = yaml.safe_load(unconfigured_starter("main"))
    assert isinstance(source, dict)
    configuration = source["provider"]["configuration"]
    assert isinstance(configuration, dict)
    configuration["publisher-user-id"] = 42
    source["operations"] = source.pop("nodes")
    source["flows"] = {
        "main": {
            "trigger": {"push": {"branches": ["main"]}},
            "presentation": presentation,
            "nodes": {"quality": {}},
        }
    }
    return source


def test_gitlab_projection_rejects_foreign_presentations() -> None:
    graph = Graph.from_yaml(yaml.safe_dump(flow_source("github-pr")))
    # The projection itself defends against presentations that the shared
    # capability validation layer would otherwise let pass for push flows.
    with pytest.raises(ValueError, match="none or gitlab-mr"):
        execution_graphs(graph)


def test_execution_only_starter_compiles_without_a_publisher_identity() -> None:
    graph = Graph.from_yaml(unconfigured_starter("main", execution_only=True))
    generated = compile_graph(graph)
    workflow = yaml.safe_load(generated.files[0].content)
    assert sorted(workflow) == [
        "default",
        "qg:main:quality",
        "qg:review:quality",
        "stages",
        "workflow",
    ]
    review = workflow["qg:review:quality"]
    assert "$CI_MERGE_REQUEST_TARGET_BRANCH_NAME" in review["rules"][0]["if"]
    assert review["rules"][0]["if"].endswith('== "main"')
    assert "qg-internal:admission:mr" not in workflow
    assert "((" not in review["rules"][0]["if"]
