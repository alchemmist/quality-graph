"""Compare effective PR contracts without relaxing execution verification."""

from __future__ import annotations

from dataclasses import replace
from typing import TYPE_CHECKING

from qg_github.compiler import pr_contract
from quality_graph_core.json_values import JSON

if TYPE_CHECKING:
    from quality_graph_core.graph import Graph, Node
    from quality_graph_core.result import JsonValue


def _selectors(node: Node) -> set[str]:
    if not node.condition or "changed" not in node.condition:
        return set()
    return {JSON.string(item, "glob") for item in JSON.array(node.condition["changed"], "changed")}


def _expansion_conflict(base: Graph, old: Node, new: Node) -> str | None:
    before, after = _selectors(old), _selectors(new)
    if not before or not after:
        return f"decision {old.id} condition: only changed-path additions are allowed"
    # Graph validation excludes pathspec magic and exclusions. Git matches the
    # union of these :(top,glob) selectors, so only false -> true is possible.
    field = f"decision {old.id} condition.changed"
    if removed := before - after:
        return f"{field}: removed {min(removed)}; preserve every existing selector"
    if not (added := after - before):
        return f"{field}: reordered without adding selectors"
    delta = f"{field} +{min(added)}"
    for pattern in sorted(after):
        if any("**" in part and part != "**" for part in pattern.split("/")):
            return f"{field}: unsupported glob {pattern}"
    # Only this predicate's false output can disappear. All other predicates
    # are fixed or independently checked here. Both all(needs) and active
    # any(needs) propagate increasing activity; blocked work fails publication.
    for node in base.nodes:
        if node.ports.get(old.id) is False:
            return f"{delta}: false-branch consumer {node.id} could be skipped"
    return None


def _first_field(old: dict[str, JsonValue], new: dict[str, JsonValue]) -> str:
    key = next(
        k
        for k in sorted(old.keys() | new.keys())
        if k not in old or k not in new or old[k] != new[k]
    )
    left, right = old.get(key), new.get(key)
    if isinstance(left, dict) and isinstance(right, dict):
        return f"{key}.{_first_field(left, right)}"
    return key


def contract_conflict(base: Graph, head: Graph) -> str | None:
    """Normalize only proven expansions, then compare the entire existing contract."""
    required = {node.id: node for node in base.nodes}
    existing = []
    for node in head.nodes:
        if node.id not in required:
            continue
        old = required[node.id]
        if set(node.needs) - required.keys():
            return f"node {node.id} needs a new dependency"
        if node.condition != old.condition and (reason := _expansion_conflict(base, old, node)):
            return reason
        existing.append(replace(node, condition=old.condition))
    if missing := required.keys() - {node.id for node in existing}:
        return f"node {min(missing)} removed"
    trusted = pr_contract(base)
    candidate = pr_contract(replace(head, nodes=tuple(existing)))
    if trusted == candidate:
        return None
    return _describe_difference(base, trusted, candidate)


def _describe_difference(
    base: Graph, trusted: dict[str, JsonValue], candidate: dict[str, JsonValue]
) -> str:
    for node, left, right in zip(
        base.nodes,
        JSON.array(trusted["nodes"], "nodes"),
        JSON.array(candidate["nodes"], "nodes"),
        strict=True,
    ):
        if left != right:
            field = _first_field(JSON.object(left, "node"), JSON.object(right, "node"))
            return f"node {node.id} {field} changed"
    field = _first_field(trusted, candidate)
    for node in base.nodes:
        if field.startswith(f"profiles.{node.profile}."):
            return f"node {node.id} {field} changed"
    return f"{field} changed"
