"""Exercise the generated publisher with GitHub's HTTP boundary replaced."""

import json
import runpy
import subprocess
from datetime import UTC, datetime
from pathlib import Path
from typing import Any

import pytest

from qg_github.compiler import PUSH_CHECK
from tests.test_compiler import workflow


def test_push_check_permissions() -> None:
    publisher = workflow(PUSH_CHECK)
    assert publisher["on"]["workflow_run"] == {
        "workflows": ["Quality Graph (push)"],
        "types": ["requested", "in_progress", "completed"],
    }
    job = publisher["jobs"]["publish"]
    assert job["permissions"] == {"actions": "read", "checks": "write"}
    assert len(job["steps"]) == 1


@pytest.fixture
def script(monkeypatch: pytest.MonkeyPatch, tmp_path: Path) -> Path:
    script = tmp_path / "push.py"
    script.write_text(workflow(PUSH_CHECK)["jobs"]["publish"]["steps"][0]["run"])
    monkeypatch.setenv("GITHUB_REPOSITORY", "owner/repo")
    monkeypatch.setenv("RUN_ID", "17")
    return script


@pytest.mark.parametrize("result", ["success", "failure", "cancelled", "timed_out"])
def test_push_check_lifecycle(monkeypatch: pytest.MonkeyPatch, script: Path, result: str) -> None:
    run: dict[str, Any] = {
        "id": 17,
        "path": ".github/workflows/quality-graph-push.yml",
        "event": "push",
        "repository": {"id": 1},
        "head_repository": {"id": 1},
        "head_sha": "a" * 40,
        "html_url": "https://github.com/owner/repo/actions/runs/17",
        "run_attempt": 1,
        "status": "pending",
        "updated_at": datetime.now(UTC).isoformat(),
    }
    checks: list[dict[str, Any]] = []
    writes = []

    def request(command: list[str], **kwargs: str) -> str:
        _, _, url, _, method = command[:5]
        path = url.removeprefix("repos/owner/repo/").split("?")[0]
        if method == "GET":
            if path == "actions/runs/17":
                return json.dumps(run)
            if path == "actions/workflows/quality-graph-push.yml/runs":
                return json.dumps({"workflow_runs": [run]})
            assert path == f"commits/{run['head_sha']}/check-runs"
            return json.dumps({"check_runs": checks})
        body = json.loads(kwargs["input"])
        writes.append(method)
        if method == "POST":
            assert path == "check-runs"
            checks.append({"id": 33, "app": {"slug": "github-actions"}, **body})
        else:
            assert (method, path) == ("PATCH", "check-runs/33")
            checks[0].update(body)
        return "{}"

    monkeypatch.setattr(subprocess, "check_output", request)

    def publish() -> None:
        runpy.run_path(str(script))

    run["head_repository"] = {"id": 2}
    publish()
    assert not writes
    run["head_repository"] = run["repository"]
    publish()
    publish()
    (check,) = checks
    assert check["status"] == "queued"
    assert check["head_sha"] == run["head_sha"]
    assert check["details_url"] == run["html_url"]
    run.update(status="completed", conclusion="cancelled")
    publish()
    assert check["conclusion"] == "cancelled"
    run.update(status="in_progress", run_attempt=2, conclusion=None)
    publish()
    assert check["status"] == "in_progress"
    run.update(status="completed", run_attempt=1, conclusion="success")
    publish()
    assert check["status"] == "in_progress"
    monkeypatch.setenv("RUN_ID", "")
    run.update(run_attempt=2, conclusion=result)
    publish()
    assert check["status"] == "completed"
    assert check["conclusion"] == result
    run.update(status="pending", conclusion=None)
    publish()
    assert writes == ["POST", "PATCH", "PATCH", "PATCH"]
