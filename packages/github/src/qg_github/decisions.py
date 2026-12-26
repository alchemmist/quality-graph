"""Compile flow routing to isolated GitHub jobs and explicit edge predicates."""

from __future__ import annotations

import json
from typing import TYPE_CHECKING

if TYPE_CHECKING:
    from collections.abc import Mapping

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

_CHANGED = """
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
paths = [":(top,glob)" + glob for glob in condition["changed"]]
decision = bool(subprocess.check_output([
    "git", "diff", "--name-only", "--no-renames", "-z", base, head, "--", *paths
]))
"""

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
