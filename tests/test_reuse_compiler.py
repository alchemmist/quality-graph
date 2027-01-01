from __future__ import annotations

import json
import runpy
import time
from functools import partial
from typing import TYPE_CHECKING, TypedDict

import anyio
import pytest
import yaml

from qg_github.compiler import TRAIN_WORKFLOW, compile_graph
from quality_graph_core.graph import Graph

if TYPE_CHECKING:
    from pathlib import Path


SOURCE = """
version: 0
provider:
  name: github
  configuration:
    runtime:
      action: acme/qg@aaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaa
    release-train:
      repository: acme/demo
      workflow-dispatch: true
      schedule: '5 * * * *'
      artifact: bundle
profiles:
  default:
    runner: ubuntu-latest
    setup:
      - uses: actions/checkout@bbbbbbbbbbbbbbbbbbbbbbbbbbbbbbbbbbbbbbbb
operations:
  before: {run: ./before}
  check:
    run: bash check.sh
  package: {run: ./package}
flows:
  release:
    trigger: release-train
    nodes:
      before: {}
      check: {needs: [before]}
      package: {needs: [check]}
    reuse:
      check: {inputs: [src/**, check.sh], environment: tools-v1, max-age: 1d}
"""
IMAGE = "ubuntu24:20260117.5.0:Linux:X64"
NOW = 1_800_000_000
HIT = {
    "reason": "hit",
    "head": "a" * 40,
    "base": "b" * 40,
    "run": 25,
    "job": 127,
    "key": "f" * 64,
    "image": IMAGE,
    "executed": NOW - 60,
    "expires": NOW - 60 + 86400,
}


Step = TypedDict(
    "Step",
    {
        "name": str,
        "run": str,
        "if": str,
        "env": dict[str, str],
        "with": dict[str, str],
        "continue-on-error": bool,
    },
    total=False,
)
Job = TypedDict(
    "Job",
    {
        "name": str,
        "if": str,
        "steps": list[Step],
        "needs": list[str],
        "permissions": dict[str, str],
    },
)


class Workflow(TypedDict):
    on: dict[str, dict[str, dict[str, dict[str, str | bool]]]]
    jobs: dict[str, Job]


def workflow(source: str = SOURCE) -> Workflow:
    compiled = compile_graph(Graph.from_yaml(source))
    train = next(item for item in compiled.files if item.path == TRAIN_WORKFLOW)
    result: Workflow = yaml.safe_load(train.content)
    return result


def test_planner_follows_admission_without_weakening_dependencies() -> None:
    train = workflow()
    dispatch = train["on"]["workflow_dispatch"]["inputs"]["force-fresh"]
    assert dispatch["type"] == "boolean"
    assert dispatch["default"] is False
    jobs = train["jobs"]
    planner = jobs["qg-reuse"]
    assert planner["name"] == "QG reuse / ${{ needs.qg-admit.outputs.base }}"
    assert planner["needs"] == ["qg-admit"]
    assert planner["permissions"] == {"contents": "read", "actions": "read"}
    assert len(planner["steps"]) == 1
    step = planner["steps"][0]
    assert step["env"].get("GH_TOKEN") == "${{ github.token }}"
    assert step["env"]["QG_FORCE"] == "${{ inputs.force-fresh }}"
    assert len(step["run"]) <= 21_000
    assert "LEASE_TOKEN" not in str(planner)
    assert "checkout" not in str(jobs["qg-admit"])
    assert jobs["before"]["needs"] == ["qg-admit"]
    assert jobs["check"]["needs"] == ["before", "qg-admit", "qg-reuse"]
    assert jobs["package"]["needs"] == ["check", "qg-admit"]
    assert set(jobs["qg-verified"]["needs"]) == jobs.keys() - {"qg-verified"}
    for name in ("before", "qg-reuse", "check", "package", "qg-verified"):
        assert jobs[name]["if"] == (
            "github.run_attempt == '1' && needs.qg-admit.outputs.reason == 'admitted'"
        )
    assert "github.token" not in str(jobs["check"])
    assert "LEASE_TOKEN" not in str(jobs["check"])
    assert jobs["check"]["name"] == "QG release / check / ${{ needs.qg-reuse.outputs.image }}"
    assert jobs["package"]["steps"][1]["continue-on-error"] is True
    disabled = workflow(SOURCE.partition("    reuse:")[0])
    assert disabled["on"]["workflow_dispatch"] == {}
    assert "qg-reuse" not in disabled["jobs"]
    verify = jobs["qg-verified"]["steps"][0]
    assert disabled["jobs"]["qg-verified"]["steps"][0]["run"] == verify["run"]


def test_no_dispatch_does_not_reference_inputs() -> None:
    train = workflow(SOURCE.replace("      workflow-dispatch: true\n", ""))
    assert "workflow_dispatch" not in train["on"]
    assert "inputs.force-fresh" not in str(train)
    assert train["jobs"]["qg-reuse"]["steps"][0]["env"]["QG_FORCE"] == "false"


def test_reserved_job_and_step_names_cannot_collide() -> None:
    source = SOURCE.replace("run: ./before", "title: qg-admit, run: ./before").replace(
        "- uses: actions", "- name: QG execute\n        uses: actions"
    )
    jobs = workflow(source)["jobs"]
    assert jobs["before"]["name"] == "QG release / before"
    names = [step["name"] for step in jobs["check"]["steps"]]
    assert len(set(names)) == len(names)


def test_contract_changes_invalidate_evidence() -> None:
    def policy(source: str) -> dict[str, str | int | list[str]]:
        env = workflow(source)["jobs"]["qg-reuse"]["steps"][0]["env"]
        value: dict[str, str | int | list[str]] = json.loads(env["QG_POLICIES"])["check"]
        return value

    current = policy(SOURCE)
    assert current == {
        "inputs": ["src/**", "check.sh"],
        "environment": "tools-v1",
        "max_age": 86400,
        "contract": current["contract"],
    }
    for original, change in (
        ("bash check.sh", "bash check.sh --strict"),
        ("b" * 40, "c" * 40),
        ("a" * 40, "d" * 40),
        ("1d", "2d"),
        ("tools-v1", "tools-v2"),
        ("src/**", "src/lib/**"),
    ):
        assert policy(SOURCE.replace(original, change))["contract"] != current["contract"]


@pytest.mark.parametrize(
    ("old", "new"),
    [
        ("before", "qg-reuse"),
        ("artifact: bundle", "artifact: bundle\n      waivers: {issue: 42, tests: [check]}"),
        ("ubuntu-latest", "self-hosted"),
        ("setup:", "env: {ImageOS: fake}\n    setup:"),
        ("setup:", "services: {db: postgres}\n    setup:"),
        ("setup:", "container: python\n    setup:"),
        ("setup:", "setup:\n      - run: echo unsafe"),
        ("b" * 40, "v7"),
        ("b" * 40, "b" * 40 + "\n        with: {persist-credentials: 'true'}"),
        ("b" * 40, "b" * 40 + "\n        with: {sparse-checkout: src}"),
        ("b" * 40, "b" * 40 + "\n        env: {CUSTOM: flag}"),
        ("run: bash", "title: ${{ github.sha }}\n    run: bash"),
        ("run: bash", "shell: sh\n    run: bash"),
        ("run: bash", "working-directory: ${{ vars.DIR }}\n    run: bash"),
    ],
)
def test_forbid_unsafe_generated_checks(old: str, new: str) -> None:
    with pytest.raises(ValueError, match="reuse"):
        workflow(SOURCE.replace(old, new))


@pytest.fixture
def runner(tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> Path:
    monkeypatch.chdir(tmp_path)
    monkeypatch.setattr(time, "time", lambda: NOW)
    for key, value in {
        "GITHUB_STEP_SUMMARY": "summary",
        "GITHUB_OUTPUT": "output",
        "GITHUB_SERVER_URL": "https://github.com",
        "GITHUB_REPOSITORY": "acme/demo",
        "GITHUB_RUN_ID": "33",
        "QG_NODE_ID": "check",
        "QG_HEAD_SHA": "c" * 40,
        "QG_BASE_SHA": "d" * 40,
        "QG_GRAPH_DIGEST": "e" * 64,
        "QG_FORCE": "false",
        "QG_IMAGE": IMAGE,
        "QG_MAX_AGE": "86400",
        "QG_DECISIONS": json.dumps({"check": HIT}),
        "ImageOS": "ubuntu24",
        "ImageVersion": "20260117.5.0",
        "RUNNER_OS": "Linux",
        "RUNNER_ARCH": "X64",
    }.items():
        monkeypatch.setenv(key, value)
    return tmp_path


def run_script(runner: Path, step: Step) -> dict[str, str]:
    script = runner / "step.py"
    script.write_text(step["run"])
    runpy.run_path(str(script), run_name="__main__")
    return dict(line.split("=", 1) for line in (runner / "output").read_text().splitlines())


def test_force_fresh_planner_runs_both_embedded_resources(
    runner: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    step = workflow()["jobs"]["qg-reuse"]["steps"][0]
    monkeypatch.setenv("QG_POLICIES", step["env"]["QG_POLICIES"])
    monkeypatch.setenv("QG_FORCE", "true")
    outputs = run_script(runner, step)
    assert outputs["image"] == IMAGE
    assert json.loads(outputs["decisions"])["check"]["reason"] != "hit"


def test_hit_skips_all_original_steps(runner: Path, capsys: pytest.CaptureFixture[str]) -> None:
    guard, image, reused, checkout, execute, collect, upload, enforce = workflow()["jobs"]["check"][
        "steps"
    ]
    assert guard["env"]["QG_DECISIONS"] == "${{ needs.qg-reuse.outputs.decisions }}"
    outputs = run_script(runner, guard)
    assert outputs["hit"] == outputs["matched"] == "true"
    assert image["name"] == "QG image"
    assert image["if"] == "steps.reuse.outputs.matched == 'true'"
    assert reused["name"] == "QG reused"
    assert reused["if"] == "steps.reuse.outputs.hit == 'true'"
    assert checkout["if"] == execute["if"] == "steps.reuse.outputs.hit != 'true'"
    for step in (collect, upload, enforce):
        assert step["if"] == "always() && steps.reuse.outputs.hit != 'true'"
    assert "Reused check" in outputs["summary"]
    assert "a" * 40 in outputs["summary"]
    assert "https://github.com/acme/demo/actions/runs/25/job/127" in outputs["summary"]
    receipt = json.loads(capsys.readouterr().out)
    assert receipt["action"] == "reused"
    assert receipt["head"] == "c" * 40
    assert receipt["age"] == 60
    assert receipt["source"] == HIT


@pytest.mark.parametrize(
    ("key", "value", "reason"),
    [
        ("QG_DECISIONS", "", "invalid-decision"),
        ("QG_DECISIONS", '{"check":{"reason":"hit"}}', "invalid-decision"),
        ("QG_DECISIONS", '{"check":{},"check":{"reason":"miss"}}', "invalid-decision"),
        ("QG_DECISIONS", '{"check":{"reason":"conflict"}}', "conflict"),
        ("QG_DECISIONS", json.dumps({"check": {**HIT, "job": True}}), "invalid-decision"),
        ("QG_DECISIONS", json.dumps({"check": {**HIT, "image": "x"}}), "invalid-decision"),
        (
            "QG_DECISIONS",
            json.dumps({"check": {**HIT, "expires": NOW + 100000}}),
            "invalid-decision",
        ),
        ("QG_FORCE", "true", "force-fresh"),
        ("ImageVersion", "20260118.1.0", "image-mismatch"),
        ("RUNNER_ARCH", "ARM64", "image-mismatch"),
        ("QG_IMAGE", "", "image-mismatch"),
        ("GITHUB_RUN_ID", "25", "invalid-decision"),
    ],
)
def test_malformed_or_unsupported_decisions_run_fresh(
    runner: Path, monkeypatch: pytest.MonkeyPatch, key: str, value: str, reason: str
) -> None:
    monkeypatch.setenv(key, value)
    output = run_script(runner, workflow()["jobs"]["check"]["steps"][0])
    assert output["hit"] == "false"
    assert "summary" not in output
    assert output["matched"] == ("false" if reason == "image-mismatch" else "true")
    assert (runner / "summary").read_text() == f"Executing check: {reason}\n"


def test_expiry_after_prerequisite_runs_real_failing_check(
    runner: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    monkeypatch.setattr(time, "time", lambda: NOW + 86400)
    guard, _, _, checkout, execute, collect, _, enforce = workflow()["jobs"]["check"]["steps"]
    assert run_script(runner, guard)["hit"] == "false"
    assert (runner / "summary").read_text() == "Executing check: expired\n"
    assert checkout["with"]["persist-credentials"] == "false"
    assert checkout["with"]["ref"] == "${{ github.sha }}"
    assert execute["name"] == "QG execute"
    assert "continue-on-error" not in execute
    assert collect["with"]["command-outcome"] == "${{ steps.quality-command.outcome }}"
    assert enforce["name"] == "QG enforce"
    (runner / "check.sh").write_text("echo checked >> count\nexit 1\n")
    shell = partial(anyio.run_process, check=False)
    assert anyio.run(shell, ["bash", "-e", "-c", execute["run"]]).returncode == 1
    assert (runner / "count").read_text() == "checked\n"
    monkeypatch.setenv("EXIT_CODE", "1")
    assert anyio.run(shell, ["bash", "-e", "-c", enforce["run"]]).returncode == 1
