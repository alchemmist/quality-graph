"""Admission and revision evidence for read-only GitHub operational checks."""

from __future__ import annotations

import re
from collections.abc import Mapping


def revision_receipt(
    *,
    event: str,
    payload: Mapping[str, object],
    repository: str,
    default_branch: str,
    workflow_ref: str,
    workflow_sha: str,
    environments: frozenset[str],
    app_ids: frozenset[int],
) -> dict[str, str]:
    """Consume runner metadata and GitHub's event file, never dispatch inputs."""
    if workflow_ref != f"refs/heads/{default_branch}" or not _sha(workflow_sha):
        raise ValueError("untrusted workflow revision")
    repo = payload.get("repository")
    if not isinstance(repo, dict) or repo.get("full_name") != repository:
        raise ValueError("unexpected event repository")
    receipt = {"trigger": event, "declaration_sha": workflow_sha, "repository": repository}
    if event in {"schedule", "workflow_dispatch"}:
        return receipt
    if event != "deployment_status":
        raise ValueError("unexpected operational event")
    deployment = payload.get("deployment")
    status = payload.get("deployment_status")
    if not isinstance(deployment, dict) or not isinstance(status, dict):
        raise ValueError("missing deployment evidence")
    for record in (deployment, status):
        app = record.get("performed_via_github_app")
        if not isinstance(app, dict) or type(app.get("id")) is not int or app["id"] not in app_ids:
            raise ValueError("untrusted deployment producer")
    environment = deployment.get("environment")
    sha = deployment.get("sha")
    if (
        status.get("state") != "success"
        or not isinstance(environment, str)
        or environment not in environments
        or status.get("environment") != environment
        or not isinstance(sha, str)
        or not _sha(sha)
    ):
        raise ValueError("deployment outside operational check policy")
    return {**receipt, "deployed_sha": sha, "environment": environment}


def _sha(value: str) -> bool:
    return re.fullmatch(r"[0-9a-f]{40}", value) is not None
