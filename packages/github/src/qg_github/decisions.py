"""Compile flow routing to isolated GitHub jobs and explicit edge predicates."""

from __future__ import annotations

import json
from dataclasses import dataclass
from textwrap import indent
from typing import TYPE_CHECKING

if TYPE_CHECKING:
    from collections.abc import Iterable, Mapping

    from quality_graph_core.graph import FlowNode, Node
    from quality_graph_core.result import JsonValue


MAX_EXPRESSION_LENGTH = 21_000


class DecisionScript(str):
    """Mark generated multi-line code for literal YAML block formatting."""

    __slots__ = ()


def routing_contract(node: FlowNode | Node) -> dict[str, JsonValue]:
    """Bind routing to both the graph digest and the trusted PR contract."""
    value: dict[str, JsonValue] = {}
    if node.condition is not None:
        value["condition"] = dict(node.condition)
    if node.ports:
        value["ports"] = dict(node.ports)
    if node.join_active:
        value["joinActive"] = True
    return value


def dependency_condition(node: Node) -> str:
    """Bypass implicit success() even downstream of joins with skipped ancestors."""
    guards = ["!cancelled() && !failure()"]
    active = []
    for name in node.needs:
        result = f"needs.{name}.result"
        edge = valid = f"{result} == 'success'"
        if name in node.ports:
            output = f"needs.{name}.outputs.decision"
            edge += f" && {output} == '{str(node.ports[name]).lower()}'"
            valid += f" &&\n    ({output} == 'true' || {output} == 'false')"
        if node.join_active:
            guards.append(f"({result} == 'skipped' || {valid})")
        active.append(edge)
    operator = " ||\n   " if node.join_active else " &&\n   "
    guards.append(f"({operator.join(active)})")
    return _expression(node, guards)


def _expression(node: Node, guards: list[str]) -> str:
    expression = DecisionScript("${{\n  " + " &&\n  ".join(guards) + "\n}}")

    if len(expression) > MAX_EXPRESSION_LENGTH:
        message = f"GitHub dependency expression too long for {node.id}; split the join"
        raise ValueError(message)
    return expression


_EVENT = """
import json, os

condition = json.loads(os.environ["QG_CONDITION"])
event = os.environ["GITHUB_EVENT_NAME"]
if event not in ("pull_request", "push"):
    raise SystemExit("Missing or unsupported decision event")
"""

_MATCH = """
if "branch" in condition:
    key = "GITHUB_HEAD_REF" if event == "pull_request" else "GITHUB_REF_NAME"
    branch = os.environ[key]
    if not branch:
        raise SystemExit("Missing branch")
    decision = branch == condition["branch"]
else:
    decision = event == condition["event"]
"""

_GITHUB_AUTH_EXPRESSION = "${{ github.token }}"

_FETCH = """
import base64, re, subprocess

with open(os.environ["GITHUB_EVENT_PATH"]) as stream:
    payload = json.load(stream)
if event == "pull_request":
    pr = payload["pull_request"]
    base, head = pr["base"]["sha"], pr["head"]["sha"]
else:
    base, head = payload["before"], payload["after"]
if not all(re.fullmatch("[0-9a-f]{40}", sha) for sha in (base, head)):
    raise SystemExit("Invalid commit")

url = os.environ["GITHUB_SERVER_URL"] + "/" + os.environ["GITHUB_REPOSITORY"] + ".git"
credentials = "x-access-token:" + os.environ.pop("GH_TOKEN")
encoded = base64.b64encode(credentials.encode()).decode()
os.environ["AUTH"] = "Authorization: Basic " + encoded
new_branch = event == "push" and base == "0" * 40
if event == "pull_request":
    number = payload.get("number")
    if type(number) is not int or number < 1:
        raise SystemExit("Invalid pull request number")
    refs = [f"refs/pull/{number}/head:refs/qg/pr-head", base]
else:
    refs = [head] if new_branch else [base, head]
subprocess.run(["git", "init", "--bare", "-q"], check=True)
fetch = ["git", "--config-env=http.extraHeader=AUTH", "fetch", "--no-tags",
         "--filter=blob:none", url]
subprocess.run([*fetch, *refs], check=True)
if event == "pull_request":
    tip = subprocess.check_output(["git", "rev-parse", "refs/qg/pr-head"]).decode().strip()
    if tip != head:
        subprocess.run([*fetch, head], check=True)
if new_branch:
    base = subprocess.check_output(["git", "mktree"], input=b"").decode().strip()
if event == "pull_request":
    base = subprocess.check_output(["git", "merge-base", base, head]).decode().strip()
"""

_DIFF = """paths = [":(top,glob)" + glob for glob in condition["changed"]]
decision = bool(subprocess.check_output([
    "git", "diff", "--name-only", "--no-renames", "-z", base, head, "--", *paths
]))
"""

_CHANGED = _FETCH + _DIFF

_OUTPUT = """
with open(os.environ["GITHUB_OUTPUT"], "a") as stream:
    print("decision=" + str(decision).lower(), file=stream)
"""


def decision_job(title: str, condition: Mapping[str, JsonValue]) -> dict[str, JsonValue]:
    """Publish one boolean output and one successful, independently visible marker."""
    environment: dict[str, JsonValue] = {
        "QG_CONDITION": json.dumps(dict(condition)).replace("$", r"\u0024")
    }
    changed = "changed" in condition
    if changed:
        environment["GH_TOKEN"] = _GITHUB_AUTH_EXPRESSION
    output = "steps.evaluate.outputs.decision"
    steps: list[JsonValue] = [
        {
            "name": "Evaluate decision",
            "id": "evaluate",
            "shell": "python3 -I {0}",
            "env": environment,
            "run": DecisionScript((_EVENT + (_CHANGED if changed else _MATCH) + _OUTPUT).strip()),
        },
        {
            "name": "Validate decision output",
            "if": f"{output} != 'true' && {output} != 'false'",
            "run": "exit 1",
        },
    ]
    steps.extend(
        {"name": f"Decision: {port}", "if": f"{output} == '{port}'", "run": ":"}
        for port in ("true", "false")
    )
    return {
        "name": title,
        "runs-on": "ubuntu-latest",
        "permissions": {"contents": "read"} if changed else {},
        "outputs": {"decision": "${{ steps.evaluate.outputs.decision }}"},
        "steps": steps,
    }


_BATCH = (
    """
values = {}
for key, condition in condition.items():
"""
    + indent(_DIFF, "    ")
    + """    values[key] = decision
with open(os.environ["GITHUB_OUTPUT"], "a") as stream:
    for key, value in values.items():
        print(key + "=" + str(value).lower(), file=stream)
"""
)

_VALIDATE = """
import json, os
outputs = json.loads(os.environ["OUTPUTS"])
for key in os.environ["EXPECTED"].split():
    if outputs.get(key) not in ("true", "false"):
        raise SystemExit("Missing or invalid changed output: " + key)
"""


@dataclass(frozen=True)
class PathPlan:
    """Physical job identity and logical predicates shared by compiler and publisher."""

    id: str
    title: str
    nodes: dict[str, Node]

    def job(self) -> dict[str, JsonValue]:
        """Fetch only trusted repository refs; never check out or execute PR code."""
        patterns = {key: dict(node.condition) for key, node in self.nodes.items() if node.condition}
        steps: list[JsonValue] = [
            {
                "name": "Evaluate changed paths",
                "id": "evaluate",
                "shell": "python3 -I {0}",
                "env": {
                    "GH_TOKEN": _GITHUB_AUTH_EXPRESSION,
                    "QG_CONDITION": json.dumps(patterns).replace("$", r"\u0024"),
                },
                "run": DecisionScript((_EVENT + _FETCH + _BATCH).strip()),
            },
            {
                "name": "Validate changed outputs",
                "shell": "python3 -I {0}",
                "env": {
                    "OUTPUTS": "${{ toJSON(steps.evaluate.outputs) }}",
                    "EXPECTED": " ".join(patterns),
                },
                "run": DecisionScript(_VALIDATE.strip()),
            },
        ]
        outputs: dict[str, JsonValue] = {}
        for key in patterns:
            output = f"steps.evaluate.outputs.{key}"
            outputs[key] = "${{ " + output + " }}"
            steps.extend(
                {"name": f"Decision {key}: {port}", "if": f"{output} == '{port}'", "run": ":"}
                for port in ("true", "false")
            )
        return {
            "name": self.title,
            "runs-on": "ubuntu-latest",
            "permissions": {"contents": "read"},
            "outputs": outputs,
            "steps": steps,
        }

    def route(self, node: Node, job: dict[str, JsonValue]) -> None:
        """Inline virtual decision edges, stopping at each real job boundary."""
        needs: dict[str, None] = {}
        guards = {"!cancelled() && !failure()": None}

        def edge(child: Node, key: str) -> str:
            if key in self.nodes:
                needs[self.id] = None
                guards[f"needs.{self.id}.result == 'success'"] = None
                output = f"needs.{self.id}.outputs.{key}"
                # Job outputs may be withheld after step validation. Force an expression
                # error instead of treating a missing value as an unselected port.
                valid = f"({output} == 'true' || {output} == 'false')"
                guards[f"fromJSON({valid} && 'true' || 'invalid')"] = None
                parent = self.nodes[key]
                live = activation(parent) if parent.needs else "true"
            else:
                needs[key] = None
                result = f"needs.{key}.result"
                live = f"{result} == 'success'"
                guards[f"({result} == 'skipped' || {live})"] = None
                output = f"needs.{key}.outputs.decision"
            if key not in child.ports:
                return live
            if key not in self.nodes:
                valid = f"{output} == 'true' || {output} == 'false'"
                guards[f"(needs.{key}.result == 'skipped' || {valid})"] = None
            expected = str(child.ports[key]).lower()
            return f"({live} && {output} == '{expected}')"

        expressions: dict[str, str] = {}

        def activation(child: Node) -> str:
            if child.id in expressions:
                return expressions[child.id]
            operator = " || " if child.join_active else " && "
            value = "(" + operator.join(edge(child, key) for key in child.needs) + ")"
            if len(value) > MAX_EXPRESSION_LENGTH:
                message = f"GitHub dependency expression too long for {node.id}; split the join"
                raise ValueError(message)
            expressions[child.id] = value
            return value

        active = activation(node)
        job["needs"] = list(needs)
        job["if"] = _expression(node, [*guards, active])


def path_plan(nodes: Iterable[Node]) -> PathPlan | None:
    """Keep singleton workflows unchanged and avoid user job/title collisions."""
    all_nodes = tuple(nodes)
    changed = {n.id: n for n in all_nodes if n.condition and "changed" in n.condition}
    if len(changed) <= 1:
        return None
    title = "Quality Graph: changed paths"
    while any(n.title == title for n in all_nodes):
        title += " (planner)"
    return PathPlan("qg_paths", title, changed)  # Underscores are reserved by the node schema.
