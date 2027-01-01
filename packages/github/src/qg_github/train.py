"""Compile protected GitHub release trains without giving project jobs a lease credential."""

from __future__ import annotations

import re
from importlib.resources import files
from typing import TYPE_CHECKING

from qg_github.reuse import configure_reuse
from qg_github.waivers import GITHUB_AUTH_EXPRESSION, configure_waivers
from quality_graph_core.graph import DependencyPolicy
from quality_graph_core.json_values import JSON

if TYPE_CHECKING:
    from quality_graph_core.graph import Flow, Graph
    from quality_graph_core.result import JsonValue


MIN_INTERVAL = 5
LEASE_AUTH_EXPRESSION = "${{ secrets.QG_LEASE_TOKEN }}"
ADMITTED = "github.run_attempt == '1' && needs.qg-admit.outputs.reason == 'admitted'"


def _schedule(value: JsonValue) -> str:
    cron = JSON.string(value, "release train schedule")
    if re.fullmatch(r"[0-5]?\d(?:,[0-5]?\d)* \* \* \* \*", cron, re.ASCII):
        minutes = sorted(int(part) for part in cron.split()[0].split(","))
        if all(
            b - a >= MIN_INTERVAL
            for a, b in zip(minutes, [*minutes[1:], minutes[0] + 60], strict=True)
        ):
            return cron
    message = "expected hourly UTC minute list at least five minutes apart"
    raise ValueError(message)


def _events(config: dict[str, JsonValue], flow: Flow) -> dict[str, JsonValue]:
    events: dict[str, JsonValue] = {}
    if "schedule" in config:
        events["schedule"] = [{"cron": _schedule(config["schedule"])}]
    if JSON.boolean(config.get("workflow-dispatch", False), "workflow-dispatch"):
        dispatch: dict[str, JsonValue] = {}
        if flow.reuse:
            dispatch["inputs"] = {
                "force-fresh": {
                    "description": "Execute all checks without reusing passing evidence",
                    "type": "boolean",
                    "default": False,
                }
            }
        events["workflow_dispatch"] = dispatch
    if not events or config.keys() - {
        "repository",
        "artifact",
        "waivers",
        "schedule",
        "workflow-dispatch",
    }:
        message = "release-train needs schedule or workflow-dispatch and no unknown fields"
        raise ValueError(message)
    return events


def _script(name: str) -> str:
    resources = files("qg_github")
    return resources.joinpath("identity.sh.in").read_text(encoding="utf-8") + resources.joinpath(
        name
    ).read_text(encoding="utf-8")


def _receipt(action: str, kind: str) -> dict[str, JsonValue]:
    return {
        "uses": action,
        "with": {
            "name": f"qg-{kind}-${{{{ github.run_attempt }}}}",
            "path": f"{kind}.json",
            "if-no-files-found": "error",
        },
    }


def _gate(job: dict[str, JsonValue], name: str) -> None:
    needs = JSON.array(job.setdefault("needs", []), "needs")
    needs.append("qg-admit")
    job["if"] = ADMITTED
    env = JSON.object(job["env"], "job environment")
    env.update(
        QG_HEAD_SHA="${{ github.sha }}",
        QG_BASE_SHA="${{ needs.qg-admit.outputs.base }}",
        QG_ARTIFACT=name,
    )
    for value in JSON.array(job["steps"], "steps"):
        step = JSON.object(value, "step")
        if str(step.get("uses")).lower().startswith("actions/checkout@"):
            inputs = JSON.object(step.setdefault("with", {}), "checkout inputs")
            if any(key.lower() in {"repository", "ref"} for key in inputs):
                message = "release train owns checkout repository and ref"
                raise ValueError(message)
            inputs.update(ref="${{ github.sha }}")
            inputs["fetch-depth"] = "0"


def configure_train(
    workflow: dict[str, JsonValue],
    flow: Flow,
    graph: Graph,
    digest: str,
    upload: str,
) -> None:
    """Gate every job directly and emit evidence only after every job succeeds."""
    config = JSON.object(graph.provider.values["release-train"], "release-train")
    repo = JSON.string(config.get("repository"), "release repository")
    artifact = JSON.string(config.get("artifact"), "release artifact")
    if not re.fullmatch(r"[\w.-]+/[\w.-]+", repo, re.ASCII) or not re.fullmatch(
        r"[\w.-]+", artifact, re.ASCII
    ):
        message = "invalid release repository or artifact"
        raise ValueError(message)
    if (
        flow.concurrency
        or flow.dependencies != DependencyPolicy.GRAPH
        or any(
            node.condition
            or node.join_active
            or node.id.lower() in {"qg-admit", "qg-verified", "qg-watchdog"}
            for node in flow.nodes
        )
    ):
        message = (
            "release train requires an unconditional graph without concurrency or reserved jobs"
        )
        raise ValueError(message)
    if flow.reuse and "waivers" in config:
        message = "release train reuse cannot be combined with waivers"
        raise ValueError(message)
    workflow.pop("concurrency")
    events = _events(config, flow)
    workflow["on"] = events
    workflow["name"] = "Quality Graph (release train)"
    jobs = JSON.object(workflow["jobs"], "jobs")
    name = artifact + "-${{ github.run_id }}-${{ github.run_attempt }}"
    for value in jobs.values():
        _gate(JSON.object(value, "job"), name)
    identity: dict[str, JsonValue] = {
        "FLOW": flow.id,
        "GRAPH": digest,
        "GH_TOKEN": GITHUB_AUTH_EXPRESSION,
    }
    jobs["qg-admit"] = {
        "if": (
            f"github.repository == '{repo}' "
            "&& github.event.repository.fork == false "
            "&& github.ref == format('refs/heads/{0}', github.event.repository.default_branch) "
            "&& github.ref_protected "
            "&& github.workflow_sha == github.sha "
            "&& github.run_attempt == '1' "
            "&& (github.event_name == 'schedule' || github.event_name == 'workflow_dispatch')"
        ),
        "runs-on": "ubuntu-latest",
        "environment": "qg-admission",
        "timeout-minutes": 3,
        "outputs": {
            "reason": "${{ steps.resolve.outputs.reason }}",
            "base": "${{ steps.resolve.outputs.base }}",
        },
        "steps": [
            {
                "id": "resolve",
                "shell": "bash",
                "run": _script("admit.sh.in"),
                "env": {
                    **identity,
                    "RESOLVER": "${{ vars.QG_RESOLVER }}",
                    "LEASE_TOKEN": LEASE_AUTH_EXPRESSION,
                },
            },
            _receipt(upload, "admission"),
        ],
    }
    if flow.reuse:
        configure_reuse(jobs, flow, digest, ADMITTED, dispatch="workflow_dispatch" in events)
    jobs["qg-verified"] = {
        "runs-on": "ubuntu-latest",
        "permissions": {"actions": "read"},
        "needs": list(jobs),
        "if": ADMITTED,
        "steps": [
            {
                "shell": "bash",
                "run": _script("verify.sh.in"),
                "env": {**identity, "BASE": "${{ needs.qg-admit.outputs.base }}", "ARTIFACT": name},
            },
            _receipt(upload, "candidate"),
        ],
    }
    if "waivers" in config:
        review_operations = frozenset(
            node.operation
            for review in graph.flows
            if review.trigger == "pull-request"
            for node in review.nodes
        )
        configure_waivers(jobs, flow, config["waivers"], review_operations)
