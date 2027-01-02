"""Compile an admitted, read-only evidence planner and in-job release check branches."""

from __future__ import annotations

import hashlib
import json
import re
from importlib.resources import files
from typing import TYPE_CHECKING

from qg_github.decisions import DecisionScript
from qg_github.waivers import GITHUB_AUTH_EXPRESSION
from quality_graph_core.json_values import JSON

if TYPE_CHECKING:
    from quality_graph_core.graph import Flow
    from quality_graph_core.result import JsonValue


_IMAGE = "${{ needs.qg-reuse.outputs.image }}"
_MISS = "steps.reuse.outputs.hit != 'true'"
_JOB_ENV = {
    "QG_HEAD_SHA",
    "QG_BASE_SHA",
    "QG_ARTIFACT",
    "QG_FLOW_ID",
    "QG_OPERATION_ID",
    "QG_NODE_ID",
    "QG_NODE_TITLE",
    "QG_GRAPH_DIGEST",
}
_STEP_COUNT = 5


def _script(*names: str) -> DecisionScript:
    return DecisionScript(
        "\n".join(files("qg_github").joinpath(name).read_text(encoding="utf-8") for name in names)
    )


def _checkout(step: dict[str, JsonValue]) -> None:
    inputs = JSON.object(step.get("with", {}), "checkout inputs")
    if (
        not re.fullmatch(r"actions/checkout@[a-f0-9]{40}", str(step.get("uses")))
        or step.keys() - {"name", "uses", "with"}
        or inputs.keys() - {"ref", "fetch-depth", "persist-credentials"}
        or inputs.get("persist-credentials", "false") != "false"
    ):
        message = "release reuse requires only commit-pinned checkout without custom setup"
        raise ValueError(message)
    inputs["persist-credentials"] = "false"
    step.update({"name": "QG checkout", "if": _MISS})


def _branch(job: dict[str, JsonValue], max_age: int, force: str) -> None:
    env = JSON.object(job["env"], "job environment")
    steps = JSON.array(job["steps"], "steps")
    if (
        job["runs-on"] != "ubuntu-latest"
        or job.keys() & {"container", "services", "outputs", "continue-on-error"}
        or env.keys() != _JOB_ENV
        or "${{" in str(job["name"])
        or len(steps) != _STEP_COUNT
    ):
        message = "release reuse requires ubuntu-latest, no custom environment and checkout only"
        raise ValueError(message)
    checkout, command, collect, upload, enforce = [JSON.object(step, "step") for step in steps]
    inputs = JSON.object(collect["with"], "collection")
    if (
        command.get("id") != "quality-command"
        or "run" not in command
        or command.get("shell", "bash") != "bash"
        or command.keys() & {"with", "env", "if"}
        or "${{" in str(command)
        or inputs["adapter"] != "exit-code"
        or inputs["report-path"]
    ):
        message = "release reuse requires one static Bash exit-code check without reports"
        raise ValueError(message)
    _checkout(checkout)
    command.pop("continue-on-error")
    command.update({"name": "QG execute", "if": _MISS})
    enforce["name"] = "QG enforce"
    for step in (collect, upload, enforce):
        step["if"] = f"always() && {_MISS}"
    JSON.array(job["needs"], "needs").append("qg-reuse")
    job["name"] = f"QG release / {env['QG_NODE_ID']} / {_IMAGE}"
    job["steps"] = [
        {
            "name": "Check passing evidence",
            "id": "reuse",
            "shell": "python",
            "run": _script("reuse_consumer.py.in"),
            "env": {
                "QG_DECISIONS": "${{ needs.qg-reuse.outputs.decisions }}",
                "QG_IMAGE": _IMAGE,
                "QG_MAX_AGE": str(max_age),
                "QG_FORCE": force,
            },
        },
        {
            "name": "QG image",
            "if": "steps.reuse.outputs.matched == 'true'",
            "run": "echo 'Runner image matches the planner'",
        },
        {
            "name": "QG reused",
            "if": "steps.reuse.outputs.hit == 'true'",
            "env": {"SUMMARY": "${{ steps.reuse.outputs.summary }}"},
            "run": 'printf "%s\\n" "$SUMMARY" >> "$GITHUB_STEP_SUMMARY"',
        },
        *steps,
    ]


def configure_reuse(
    jobs: dict[str, JsonValue], flow: Flow, digest: str, admitted: str, *, dispatch: bool
) -> None:
    """Keep every project prerequisite and satisfy hits inside eligible jobs only."""
    if any(name.lower() == "qg-reuse" for name in jobs):
        message = "qg-reuse is a reserved release train job"
        raise ValueError(message)
    force = "${{ inputs.force-fresh }}" if dispatch else "false"
    policies: dict[str, JsonValue] = {}
    for node in flow.nodes:
        job = JSON.object(jobs[node.id], "job")
        if node.id not in flow.reuse:
            job["name"] = f"QG release / {node.id}"
            continue
        policy = flow.reuse[node.id]
        _branch(job, policy.max_age, force)
        contract = json.dumps([digest, flow.id, node.id, job], sort_keys=True)
        policies[node.id] = {
            "inputs": list(policy.inputs),
            "environment": policy.environment,
            "max_age": policy.max_age,
            "contract": hashlib.sha256(contract.encode()).hexdigest(),
        }
    jobs["qg-reuse"] = {
        "name": "QG reuse / ${{ needs.qg-admit.outputs.base }}",
        "runs-on": "ubuntu-latest",
        "needs": ["qg-admit"],
        "if": admitted,
        "permissions": {"contents": "read", "actions": "read"},
        "timeout-minutes": 5,
        "outputs": {
            "decisions": "${{ steps.plan.outputs.decisions }}",
            "image": "${{ steps.plan.outputs.image }}",
        },
        "steps": [
            {
                "id": "plan",
                "shell": "python",
                "run": _script("reuse_history.py", "reuse_planner.py.in"),
                "env": {
                    "GH_TOKEN": GITHUB_AUTH_EXPRESSION,
                    "QG_POLICIES": DecisionScript(json.dumps(policies, sort_keys=True, indent=2)),
                    "QG_FORCE": force,
                    "QG_BASE": "${{ needs.qg-admit.outputs.base }}",
                },
            }
        ],
    }
