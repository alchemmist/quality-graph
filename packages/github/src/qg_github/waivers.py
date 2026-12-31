"""Compile opt-in release test waivers, isolated from lease and candidate credentials."""

from __future__ import annotations

import json
import re
from importlib.resources import files
from typing import TYPE_CHECKING

from quality_graph_core.json_values import JSON

if TYPE_CHECKING:
    from quality_graph_core.graph import Flow
    from quality_graph_core.result import JsonValue


GITHUB_AUTH_EXPRESSION = "${{ github.token }}"


def _script(*parts: str) -> str:
    return "".join(
        files("qg_github").joinpath(f"{part}.py.in").read_text(encoding="utf-8")
        for part in ("waiver", *parts)
    )


def _supervise(job: dict[str, JsonValue], issue: str, count: int) -> None:
    steps = JSON.array(job["steps"], "steps")
    command, collect, upload, enforce = [JSON.object(step, "step") for step in steps[-4:]]
    inputs = JSON.object(collect["with"], "collection")
    permissions = JSON.object(job["permissions"], "permissions")
    if (
        command.get("id") != "quality-command"
        or "run" not in command
        or command.get("shell", "bash") != "bash"
        or inputs["adapter"] != "exit-code"
        or job["runs-on"] != "ubuntu-latest"
        or "container" in job
        or any(value == "write" for value in permissions.values())
    ):
        message = "release waivers require hosted read-only single bash exit-code tests"
        raise ValueError(message)
    reserved = {"Run waivable test", "Collect waiver acknowledgement"}
    if any(JSON.object(step, "setup").get("name") in reserved for step in steps[:-4]):
        message = "release waiver step names are reserved"
        raise ValueError(message)
    permissions.update(issues="read", actions="read")
    env = JSON.object(command.setdefault("env", {}), "command environment")
    env.update(
        {
            "WAIVER_ISSUE": issue,
            "QG_WAIVER_AUTH": GITHUB_AUTH_EXPRESSION,
            "QG_POLL_WEIGHT": str(count),
            "QG_SCRIPT": command["run"],
            "QG_EXPLICIT_BASH": str(int("shell" in command)),
        }
    )
    command.update(
        {"name": "Run waivable test", "shell": "python", "run": _script("authorize", "supervise")}
    )
    job["outputs"] = {"decision": "${{ steps.quality-command.outputs.decision }}"}
    waived = (
        "steps.quality-command.outcome == 'success' && "
        "steps.quality-command.outputs.decision != 'passed'"
    )
    for step in (collect, upload, enforce):
        step["if"] = f"always() && !({waived})"
    steps.append(
        {
            "name": "Collect waiver acknowledgement",
            "if": waived,
            "shell": "bash",
            "env": {"DIGEST": "${{ steps.quality-command.outputs.decision }}"},
            "run": '[[ "$DIGEST" =~ ^[0-9a-f]{64}$ ]]\n'
            'echo "Waiver acknowledgement: $DIGEST" >> "$GITHUB_STEP_SUMMARY"',
        }
    )


def _policy(
    value: JsonValue, flow: Flow, review_operations: frozenset[str]
) -> tuple[str, list[str]]:
    policy = JSON.object(value, "release waivers")
    issue = JSON.integer(policy.get("issue"), "release issue")
    tests = [JSON.string(node, "test") for node in JSON.array(policy.get("tests"), "tests")]
    eligible = {
        node.id
        for node in flow.nodes
        if not node.needs
        and node.id == node.operation
        and node.operation in review_operations
        and re.fullmatch(r"(?:[a-z0-9]+[-_])*tests?", node.id)
        and not re.search(
            r"deploy|artifact|integrity|publish|safety|package|promote|release", node.id
        )
    }
    if (
        issue <= 0
        or policy.keys() != {"issue", "tests"}
        or not tests
        or len(set(tests)) != len(tests)
        or set(tests) - eligible
    ):
        message = "release waivers require unique root test nodes and a positive issue number"
        raise ValueError(message)
    return str(issue), tests


def configure_waivers(
    jobs: dict[str, JsonValue], flow: Flow, value: JsonValue, review_operations: frozenset[str]
) -> None:
    """Authorize on a separate runner and recheck before candidate upload."""
    issue, tests = _policy(value, flow, review_operations)
    names = {node.id: f"QG release / {node.id}" for node in flow.nodes}
    for node, name in names.items():
        job = JSON.object(jobs[node], "job")
        job["name"] = name
        if node in tests:
            _supervise(job, issue, len(tests))
    env: dict[str, JsonValue] = {
        "QG_WAIVER_AUTH": GITHUB_AUTH_EXPRESSION,
        "WAIVER_ISSUE": issue,
        "WAIVER_NODES": json.dumps({node: names[node] for node in tests}),
    }
    jobs["qg-watchdog"] = {
        "runs-on": "ubuntu-latest",
        "needs": ["qg-admit"],
        "if": "github.run_attempt == '1' && needs.qg-admit.outputs.reason == 'admitted'",
        "permissions": {"actions": "write", "issues": "write"},
        "outputs": {"approved": "${{ steps.watch.outputs.approved }}"},
        "steps": [
            {
                "id": "watch",
                "shell": "python",
                "run": _script("authorize", "watchdog"),
                "env": {**env, "PROJECT_JOBS": json.dumps(list(names.values()))},
            }
        ],
    }
    verify = JSON.object(jobs["qg-verified"], "verification")
    JSON.array(verify["needs"], "needs").append("qg-watchdog")
    JSON.object(verify["permissions"], "permissions")["issues"] = "read"
    JSON.array(verify["steps"], "steps").insert(
        1,
        {
            "name": "Verify waiver acknowledgements",
            "shell": "python",
            "run": _script("authorize", "evidence"),
            "env": {
                **env,
                "RESULTS": "${{ toJSON(needs) }}",
                "APPROVED": "${{ needs.qg-watchdog.outputs.approved }}",
            },
        },
    )
