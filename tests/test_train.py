from __future__ import annotations

import json
import sqlite3
from concurrent.futures import ThreadPoolExecutor
from pathlib import Path

import pytest
import yaml
from examples.train.lease import Lane, Receipt, transaction

from qg_github.compiler import compile_graph, event_projection
from quality_graph_core.graph import Graph

ROOT = Path("examples/train")
SOURCE = (ROOT / "qg.yaml").read_text()


def test_protected_train_is_independent_of_review() -> None:
    graph = Graph.from_yaml(SOURCE)
    assert event_projection(graph, "release-train").nodes == graph.for_flow("release").nodes
    compiled = compile_graph(graph)
    for item in compiled.files:
        assert (ROOT / item.path).read_text() == item.content
    workflow = yaml.safe_load((ROOT / ".github/workflows/quality-graph-train.yml").read_text())
    assert workflow["on"] == {"schedule": [{"cron": "7,22,37,52 * * * *"}], "workflow_dispatch": {}}
    assert "concurrency" not in workflow
    jobs = workflow["jobs"]
    guard = jobs["qg-admit"]["if"]
    for term in (
        "acme/demo",
        "fork == false",
        "refs/heads/",
        "default_branch",
        "ref_protected",
        "workflow_sha == github.sha",
    ):
        assert term in guard
    assert jobs["qg-admit"]["environment"] == "qg-admission"
    assert jobs["qg-verified"]["needs"] == ["verify", "accept", "package", "qg-admit"]
    assert jobs["accept"]["needs"] == ["verify", "qg-admit"]
    assert jobs["package"]["needs"] == ["accept", "qg-admit"]
    for name in ("verify", "accept", "package"):
        job = jobs[name]
        assert "outputs.reason == 'admitted'" in job["if"]
        assert job["steps"][0]["with"]["ref"] == job["env"]["QG_HEAD_SHA"] == "${{ github.sha }}"
        assert job["env"]["QG_BASE_SHA"] == "${{ needs.qg-admit.outputs.base }}"
        assert "LEASE_TOKEN" not in str(job)


@pytest.mark.parametrize(
    ("old", "new"),
    [
        ("7,22,37,52", "1,58"),
        ("7,22,37,52", "60"),
        ("acme/demo", "acme/'"),
        ("workflow-dispatch", "dispatch"),
        ("trigger: release-train", "trigger: release-train\n    concurrency: lane"),
        ("persist-credentials", "ref"),
        ("trigger: release-train", "trigger: {push: {branches: [main]}}"),
    ],
)
def test_invalid_train(old: str, new: str) -> None:
    with pytest.raises(ValueError, match=r"release|UTC"):
        compile_graph(Graph.from_yaml(SOURCE.replace(old, new)))


def test_racing_ticks_and_deployment(tmp_path: Path) -> None:
    path = tmp_path / "lane.db"
    db = sqlite3.connect(path)
    db.execute("CREATE TABLE lane(id INTEGER PRIMARY KEY,data TEXT)")
    db.execute("INSERT INTO lane VALUES(1,?)", (json.dumps({"deployed": "P"}),))
    db.commit()
    db.close()

    def tick(trigger: str) -> str:
        with transaction(path) as lane:
            return lane.admit({"head_sha": "A", "trigger": trigger}, 0)["reason"]

    with ThreadPoolExecutor(2) as pool:
        results = list(pool.map(tick, ["schedule", "workflow_dispatch"]))
    assert results.count("admitted") == results.count("busy") == 1
    with transaction(path) as lane:
        assert lane.owner
        assert lane.admit({"head_sha": "C"}, 900)["reason"] == "busy"
        receipt: Receipt = {**lane.owner, "base_sha": "P", "artifact": {"id": 1}}
        lane.claim(receipt)
        assert lane.admit({"head_sha": "D"}, 1800)["reason"] == "busy"
        with pytest.raises(ValueError, match="changed"):
            lane.claim({**receipt, "artifact": {"id": 2}})
        lane.claim(receipt)
        lane.confirmed(receipt)
        assert lane.admit({"head_sha": "A"}, 2220)["reason"] == "unchanged"
        assert lane.admit({"head_sha": "E"}, 2700)["base_sha"] == "A"
        with pytest.raises(ValueError, match="stale"):
            lane.claim(receipt)


def test_recovery_and_retry_budget() -> None:
    lane = Lane("P")
    request = {"head_sha": "A", "trigger": "schedule"}
    for now in range(3):
        assert lane.admit(request, now)["reason"] == "admitted"
        lane.failed(request, infrastructure=True)
    assert lane.admit(request, 4)["reason"] == "retry-exhausted"
    assert lane.admit({**request, "trigger": "workflow_dispatch"}, 5)["reason"] == "admitted"
    lane.recover(30000, terminal_without_candidate=False)
    assert lane.admit(request, 30001)["reason"] == "busy"
    lane.recover(30002, terminal_without_candidate=True)
    assert lane.admit(request, 30003)["reason"] == "quality-failed"


def test_dispatch_only_preserves_profile_routing() -> None:
    runner = "${{ vars.TRAIN_RUNNERS == 'enabled' && 'socrat' || 'ubuntu-latest' }}"
    source = SOURCE.replace("runner: ubuntu-latest", f"runner: {runner}").replace(
        "      schedule: '7,22,37,52 * * * *'\n", ""
    )
    project = compile_graph(Graph.from_yaml(source))
    train = yaml.safe_load(
        next(item.content for item in project.files if item.path.name == "quality-graph-train.yml")
    )
    assert train["on"] == {"workflow_dispatch": {}}
    assert train["jobs"]["verify"]["runs-on"] == runner
    assert train["jobs"]["qg-admit"]["runs-on"] == "ubuntu-latest"


def test_reuse_example_keeps_current_bundle_and_all_required_jobs() -> None:
    graph = Graph.from_yaml((ROOT / "reuse.yaml").read_text())
    train = next(
        item for item in compile_graph(graph).files if item.path.name.endswith("-train.yml")
    )
    jobs = yaml.safe_load(train.content)["jobs"]
    original = yaml.safe_load((ROOT / train.path).read_text())["jobs"]
    assert set(jobs["qg-verified"]["needs"]) == set(jobs) - {"qg-verified"}
    assert jobs["qg-verified"]["if"] == original["qg-verified"]["if"]
    assert jobs["qg-verified"]["steps"][0]["run"] == original["qg-verified"]["steps"][0]["run"]
    assert jobs["package"]["needs"] == ["accept", "qg-admit"]
    assert set(jobs["accept"]["needs"]) == {"syntax", "verify", "qg-admit"}
    assert jobs["qg-reuse"]["needs"] == ["qg-admit"]
    assert jobs["qg-reuse"]["if"] == jobs["syntax"]["if"]
    assert "qg-reuse" in jobs["syntax"]["needs"]
    assert "qg-reuse" not in jobs["verify"]["needs"]
