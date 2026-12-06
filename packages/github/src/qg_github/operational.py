"""Admission and revision evidence for read-only GitHub operational checks."""

from __future__ import annotations

import re
from dataclasses import dataclass
from typing import TYPE_CHECKING

if TYPE_CHECKING:
    from collections.abc import Mapping

    from quality_graph_core.result import JsonValue


@dataclass(frozen=True)
class AdmissionPolicy:
    """Configure the trusted repository and deployment producers."""

    repository: str
    default_branch: str
    environments: frozenset[str]
    app_ids: frozenset[int]


@dataclass(frozen=True)
class RunnerRevision:
    """Trusted workflow ref/SHA and GITHUB_SHA from the runner, not user inputs."""

    workflow_ref: str
    workflow_sha: str
    event_sha: str | None = None


def revision_receipt(
    *,
    event: str,
    payload: Mapping[str, JsonValue],
    policy: AdmissionPolicy,
    revision: RunnerRevision,
) -> dict[str, str]:
    """Consume runner metadata and GitHub's event file, never dispatch inputs."""
    if revision.workflow_ref != f"refs/heads/{policy.default_branch}" or not _sha(
        revision.workflow_sha
    ):
        message = "untrusted workflow revision"
        raise ValueError(message)
    repo = payload.get("repository")
    if not isinstance(repo, dict) or repo.get("full_name") != policy.repository:
        message = "unexpected event repository"
        raise ValueError(message)
    receipt = {
        "trigger": event,
        "declaration_sha": revision.workflow_sha,
        "repository": policy.repository,
    }
    if event in {"schedule", "workflow_dispatch"}:
        return receipt
    if event != "deployment_status":
        message = "unexpected operational event"
        raise ValueError(message)
    deployment = payload.get("deployment")
    status = payload.get("deployment_status")
    if not isinstance(deployment, dict) or not isinstance(status, dict):
        message = "missing deployment evidence"
        raise TypeError(message)
    for record in (deployment, status):
        app = record.get("performed_via_github_app")
        app_id = app.get("id") if isinstance(app, dict) else None
        if type(app_id) is not int or app_id not in policy.app_ids:
            message = "untrusted deployment producer"
            raise ValueError(message)
    environment = deployment.get("environment")
    sha = deployment.get("sha")
    if (
        status.get("state") != "success"
        or not isinstance(environment, str)
        or environment not in policy.environments
        or status.get("environment") != environment
        or not isinstance(sha, str)
        or not _sha(sha)
        or sha != revision.event_sha
    ):
        message = "deployment outside operational check policy"
        raise ValueError(message)
    return {**receipt, "deployed_sha": sha, "environment": environment}


def _sha(value: str) -> bool:
    return re.fullmatch(r"[0-9a-f]{40}", value) is not None
