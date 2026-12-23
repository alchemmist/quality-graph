"""Bind fork runs without REST associations using GitHub-owned repository history."""

from __future__ import annotations

import re
from typing import TYPE_CHECKING
from urllib.parse import quote

from qg_github.github import GitHubPort, paged

if TYPE_CHECKING:
    from quality_graph_core.result import JsonValue

UTC_SECOND = re.compile(r"\d{4}-\d{2}-\d{2}T\d{2}:\d{2}:\d{2}Z")
HISTORY = (
    "query($id:ID!){node(id:$id){... on PullRequest{"
    "timelineItems(itemTypes:[BASE_REF_CHANGED_EVENT,BASE_REF_DELETED_EVENT],first:1){filteredCount}}}}"
)


def fork_pull(port: GitHubPort, run: dict[str, JsonValue]) -> dict[str, JsonValue] | None:
    """Require a unique source branch across open and closed PRs, without filtering by base."""
    source = run.get("head_repository")
    target = run.get("repository")
    ref = run.get("head_branch")
    if not isinstance(source, dict) or not isinstance(target, dict) or not isinstance(ref, str):
        return None
    name = source.get("full_name")
    if (
        not isinstance(name, str)
        or "/" not in name
        or name == port.repository
        or target.get("full_name") != port.repository
    ):
        return None
    selector = quote(f"{name.split('/')[0]}:{ref}", safe="")
    pulls = paged(port, f"/pulls?state=all&head={selector}")
    if len(pulls) != 1:
        return None
    pull = pulls[0]
    for key, repo in [("head", source), ("base", target)]:
        side = pull.get(key)
        identity = side.get("repo") if isinstance(side, dict) else None
        if (
            not isinstance(identity, dict)
            or not isinstance(repo.get("id"), int)
            or identity.get("id") != repo["id"]
            or identity.get("full_name") != repo.get("full_name")
        ):
            return None
    head = pull["head"]
    if (
        not isinstance(head, dict)
        or head.get("sha") != run.get("head_sha")
        or head.get("ref") != ref
    ):
        return None
    return pull if pull.get("state") == "open" else None


def stable_base(
    port: GitHubPort, pull: dict[str, JsonValue], run: dict[str, JsonValue], branch: str, sha: str
) -> bool:
    """Require an unchanged target branch and a base tip established before the run."""
    created = run.get("created_at")
    opened = pull.get("created_at")
    if not all(isinstance(v, str) and UTC_SECOND.fullmatch(v) for v in (opened, created)) or str(
        opened
    ) > str(created):
        return False
    ref = f"refs/heads/{branch}"
    activity = port.request(
        "GET", f"/activity?ref={quote(ref, safe='')}&direction=desc&per_page=100"
    )
    if not _tip_at_start(activity, ref, str(created), sha):
        return False
    response = port.request(
        "POST", "/graphql", {"query": HISTORY, "variables": {"id": pull.get("node_id")}}
    )
    if not isinstance(response, dict) or "errors" in response:
        return False
    value: JsonValue = response
    for key in ("data", "node", "timelineItems", "filteredCount"):
        value = value.get(key) if isinstance(value, dict) else None
    return type(value) is int and value == 0


def _tip_at_start(activity: JsonValue, ref: str, created: str, sha: str) -> bool:
    """Walk only contiguous normal pushes and merges back to the last pre-run tip."""
    if not isinstance(activity, list):
        return False
    expected = None
    newer = None
    for item in activity:
        if not isinstance(item, dict) or item.get("ref") != ref:
            return False
        stamp = item.get("timestamp")
        after = item.get("after")
        if (
            not isinstance(stamp, str)
            or not UTC_SECOND.fullmatch(stamp)
            or stamp == created
            or (newer is not None and stamp > newer)
            or (expected is not None and after != expected)
        ):
            return False
        if stamp < created:
            return after == sha
        before = item.get("before")
        if (
            item.get("activity_type") not in ("push", "pr_merge")
            or not isinstance(before, str)
            or not re.fullmatch(r"[0-9a-f]{40}", before)
            or not isinstance(after, str)
            or not re.fullmatch(r"[0-9a-f]{40}", after)
        ):
            return False
        expected, newer = before, stamp
    return False
