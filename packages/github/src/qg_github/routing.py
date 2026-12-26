"""Verify branch activity against completed GitHub jobs, never result artifacts."""

from __future__ import annotations

from dataclasses import dataclass, field
from typing import TYPE_CHECKING

from qg_github.artifacts import ArtifactError
from quality_graph_core.result import ResultStatus

if TYPE_CHECKING:
    from collections.abc import Mapping

    from quality_graph_core.graph import Graph
    from quality_graph_core.result import JsonValue, Result


@dataclass(frozen=True)
class Routing:
    """Record the nodes accounted for without portable results."""

    decisions: Mapping[str, bool] = field(default_factory=dict)
    inactive: frozenset[str] = frozenset()
    blocked: frozenset[str] = frozenset()


def verify_routing(
    graph: Graph,
    jobs: Mapping[str, Mapping[str, JsonValue]],
    results: Mapping[str, Result],
) -> Routing:
    """
    Track possible routes separately from GitHub's transitive failure() guard.

    A blocked decision rules out neither port. Conversely, an inactive path can
    still carry a failed ancestor into a join selected by a different path.
    """
    nodes = {node.id: node for node in graph.nodes}
    decisions: dict[str, bool] = {}
    inactive: set[str] = set()
    blocked: set[str] = set()
    failed_ancestry: set[str] = set()
    for key in graph.node_order():
        node = nodes[key]
        job = jobs[key]
        planned = decision_outcome(key, job) if job.get("planned") else None
        if not failed_ancestry.isdisjoint(node.needs):
            failed_ancestry.add(key)
        incoming = (
            parent not in inactive
            and (
                parent in blocked
                or parent not in node.ports
                or decisions[parent] == node.ports[parent]
            )
            for parent in node.needs
        )
        active = any(incoming) if node.join_active else all(incoming)
        if not active or key in failed_ancestry:
            if (planned is None and job.get("conclusion") != "skipped") or key in results:
                reason = "upstream failure" if active else "inactive branch"
                message = f"execution contradicts {reason} for node {key}"
                raise ArtifactError(message)
            (blocked if active else inactive).add(key)
        elif node.condition is not None:
            if key in results:
                message = f"unexpected result artifact for decision {key}"
                raise ArtifactError(message)
            decisions[key] = planned if planned is not None else decision_outcome(key, job)
        else:
            _verify_active_job(key, job, results.get(key))
            if job.get("conclusion") in ("failure", "cancelled", "timed_out"):
                failed_ancestry.add(key)
    return Routing(decisions, frozenset(inactive), frozenset(blocked))


def decision_outcome(key: str, job: Mapping[str, JsonValue]) -> bool:
    """Read exactly one successful marker from a completed decision job."""
    steps = job.get("steps")
    prefix = f"Decision {key}" if job.get("planned") else "Decision"
    markers = {f"{prefix}: true": True, f"{prefix}: false": False}
    if job.get("conclusion") == "success" and isinstance(steps, list):
        outcomes = [
            markers[name]
            for step in steps
            if isinstance(step, dict)
            and isinstance(name := step.get("name"), str)
            and name in markers
            and step.get("conclusion") == "success"
        ]
        if len(outcomes) == 1:
            return outcomes[0]
    message = f"failed or ambiguous decision evidence for node {key}"
    raise ArtifactError(message)


def _verify_active_job(key: str, job: Mapping[str, JsonValue], result: Result | None) -> None:
    conclusion = job.get("conclusion")
    if conclusion == "skipped":
        message = f"unexpected skipped job for active node {key}"
        raise ArtifactError(message)
    if result is None:
        return
    if result.status in {ResultStatus.WAITING, ResultStatus.IN_PROGRESS} or (
        conclusion != "success" and result.status in {ResultStatus.PASSED, ResultStatus.SKIPPED}
    ):
        message = f"result contradicts completed workflow job for node {key}"
        raise ArtifactError(message)
