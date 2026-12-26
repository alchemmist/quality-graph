"""Maintain a compact link to the trusted dashboard in GitHub PR descriptions."""

from __future__ import annotations

import logging
import re
from typing import TYPE_CHECKING

if TYPE_CHECKING:
    from qg_github.github import GitHubPort

_MARK = "<!-- quality-graph:dashboard-link -->"
_HEADING = re.compile(r"^### \*\*User description\*\*[ \t]*(?:\r?\n|\Z)", re.MULTILINE)
_LOG = logging.getLogger(__name__)


def linked_description(body: str, url: str, comment_id: int) -> str:
    """Update only our exact inline token, retaining adjacent links and author whitespace."""
    prefix = f"[Quality Graph]({url}#issuecomment-"
    link = f"{prefix}{comment_id}){_MARK}"
    if _MARK in body:
        return re.sub(
            re.escape(prefix) + r"[0-9]+\)" + re.escape(_MARK), lambda _: link, body, count=1
        )
    newline = "\r\n" if "\r\n" in body else "\n"
    heading = _HEADING.search(body)
    index = heading.end() if heading else 0
    before, after = body[:index], body[index:]
    if before and not before.endswith("\n"):
        before += newline
    return before + link + (newline * 2 + after if after else "")


def ensure_dashboard_link(port: GitHubPort, number: int, comment_id: int) -> None:
    """Read fresh PR text and abandon a pending edit if another writer intervenes."""
    path = f"/pulls/{number}"
    try:
        pull = port.request("GET", path)
        if not isinstance(pull, dict) or pull.get("state") != "open" or "body" not in pull:
            return
        raw = pull["body"]
        url = pull.get("html_url")
        if not isinstance(url, str) or not isinstance(raw, str | None):
            return
        updated = linked_description(raw or "", url, comment_id)
        if updated == raw:
            return
        latest = port.request("GET", path)
        if (
            isinstance(latest, dict)
            and latest.get("state") == "open"
            and latest.get("body", False) == raw
        ):
            port.request("PATCH", path, {"body": updated})
    except (RuntimeError, ValueError):
        _LOG.warning("Could not link the Quality Graph dashboard on PR #%d", number)
