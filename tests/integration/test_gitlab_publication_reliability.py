"""Verify publisher reliability: failure isolation, staleness and timing metrics."""

from __future__ import annotations

import copy
from typing import TYPE_CHECKING

import httpx
import pytest

from qg_gitlab import publication
from qg_gitlab.admission import Expectation, NodeEvidence, admit
from qg_gitlab.api import HttpGitLab
from qg_gitlab.compiler import graph_digest
from qg_gitlab.markers import execution_marker, gate_marker
from qg_gitlab.publication import SUMMARY_MARKER, Publication, publish_merge_request
from qg_gitlab.runtime import main
from quality_graph_core.result import GitLabProvenance, Result, ResultStatus
from tests.integration.test_gitlab_commands_http import configured
from tests.integration.test_gitlab_publication_http import (
    BASE,
    HEAD,
    archive,
    graph_for,
    result_for,
    scenario,
)

if TYPE_CHECKING:
    from collections.abc import Mapping

    from quality_graph_core.result import JsonValue
    from tests.integration.fake_gitlab import FakeGitLabScenario

pytestmark = pytest.mark.integration


def obj(value: JsonValue) -> dict[str, JsonValue]:
    assert isinstance(value, dict)
    return value


def array(value: JsonValue) -> list[JsonValue]:
    assert isinstance(value, list)
    return value


def reconcile(fake: FakeGitLabScenario, project: int = 1, mr: int = 4) -> Publication | None:
    """Run one direct reconciliation against the fake GitLab instance."""
    with HttpGitLab(fake.base_url, "publisher-token") as api:
        return publish_merge_request(api, project, mr)


def project_scenario(
    fake: FakeGitLabScenario, project: int, *, mr: int = 4, pipeline: int = 200, job: int = 90
) -> dict[str, JsonValue]:
    """Build one green publication scenario for an arbitrary project identifier."""
    graph, source = graph_for(fake)
    result = Result(
        "quality",
        "Quality",
        ResultStatus.PASSED,
        GitLabProvenance(
            fake.base_url,
            project,
            HEAD,
            pipeline,
            job,
            graph_digest(graph),
            project,
            mr,
            "mr",
            "quality",
        ),
    )
    return {
        "actor": 7,
        "jobs": {
            f"{project}:{pipeline}": [
                {
                    "id": job,
                    "name": "qg:mr:quality",
                    "status": "success",
                    "allow_failure": False,
                    "pipeline": {"id": pipeline, "project_id": project, "sha": HEAD},
                    "web_url": f"{fake.base_url}/jobs/{job}",
                },
                {
                    "id": job + 1,
                    "name": "qg-internal:admission:mr",
                    "status": "success",
                    "pipeline": {"id": pipeline, "project_id": project, "sha": HEAD},
                },
            ]
        },
        "artifacts": {f"{project}:{job}": archive([result])},
        "merge_requests": {
            f"{project}:{mr}": {
                "id": mr,
                "iid": mr,
                "state": "opened",
                "sha": HEAD,
                "head_pipeline": {"id": pipeline, "project_id": project},
                "target_branch": "main",
            }
        },
        "resources": {
            f"/projects/{project}/merge_requests": [{"iid": mr}],
            f"/projects/{project}/repository/branches/main": {
                "commit": {"id": BASE},
                "protected": True,
            },
            f"/projects/{project}/pipelines/{pipeline}": {
                "id": pipeline,
                "project_id": project,
                "sha": HEAD,
                "source": "merge_request_event",
            },
            f"/projects/{project}/repository/files/qg.yaml/raw": source,
        },
    }


def publisher_environment(
    fake: FakeGitLabScenario, monkeypatch: pytest.MonkeyPatch, projects: str
) -> None:
    """Configure the trusted publisher entrypoint for the local fake instance."""
    monkeypatch.setenv("QG_GITLAB_PROJECTS", projects)
    monkeypatch.setenv("QG_GITLAB_TOKEN", "publisher-token")
    monkeypatch.setenv("CI_SERVER_URL", fake.base_url)
    for name in ("CI_API_V4_URL", "QG_GITLAB_SERVER_URL", "QG_GITLAB_API_URL"):
        monkeypatch.delenv(name, raising=False)


def test_a_failing_project_scan_does_not_abort_sibling_projects(
    fake_gitlab: FakeGitLabScenario,
    monkeypatch: pytest.MonkeyPatch,
    capsys: pytest.CaptureFixture[str],
) -> None:
    value = project_scenario(fake_gitlab, 2)
    value["failures"] = {"GET /api/v4/projects/1/merge_requests": 500}
    fake_gitlab.reset(value)
    publisher_environment(fake_gitlab, monkeypatch, "[1, 2]")
    assert main(["publish"]) == 1
    output = capsys.readouterr()
    assert "GitLab project scan failed: project=1" in output.err
    assert "project=2 mr=4 pipeline=200 state=success" in output.out
    notes = obj(fake_gitlab.snapshot()["notes"])["2:4"]
    assert any(SUMMARY_MARKER in str(obj(note).get("body")) for note in notes)


def test_one_merge_request_transport_failure_does_not_abort_the_scan(
    fake_gitlab: FakeGitLabScenario,
    monkeypatch: pytest.MonkeyPatch,
    capsys: pytest.CaptureFixture[str],
) -> None:
    first = project_scenario(fake_gitlab, 1)
    second = project_scenario(fake_gitlab, 1, mr=5, pipeline=201, job=95)
    value: dict[str, JsonValue] = {
        "jobs": {**obj(first["jobs"]), **obj(second["jobs"])},
        "artifacts": {**obj(first["artifacts"]), **obj(second["artifacts"])},
        "merge_requests": {**obj(first["merge_requests"]), **obj(second["merge_requests"])},
        "resources": {
            **obj(first["resources"]),
            **obj(second["resources"]),
            "/projects/1/merge_requests": [{"iid": 4}, {"iid": 5}],
        },
    }
    fake_gitlab.reset(value)
    original = HttpGitLab.request

    def failing_request(
        request_api: HttpGitLab,
        method: str,
        path: str,
        data: Mapping[str, JsonValue] | None = None,
    ) -> JsonValue:
        if path.startswith("/projects/1/merge_requests/4"):
            message = "connection reset by peer"
            raise httpx.ConnectError(message)
        return original(request_api, method, path, data)

    monkeypatch.setattr(HttpGitLab, "request", failing_request)
    publisher_environment(fake_gitlab, monkeypatch, "[1]")
    assert main(["publish"]) == 1
    output = capsys.readouterr()
    assert "project=1 mr=4" in output.err
    assert "project=1 mr=5 pipeline=201 state=success" in output.out
    notes = obj(fake_gitlab.snapshot()["notes"])
    assert not notes.get("1:4")
    assert any(SUMMARY_MARKER in str(obj(note).get("body")) for note in array(notes["1:5"]))


def test_concurrent_summary_writes_cannot_duplicate_managed_notes(
    fake_gitlab: FakeGitLabScenario, monkeypatch: pytest.MonkeyPatch
) -> None:
    fake_gitlab.reset(scenario(fake_gitlab, [result_for(fake_gitlab)]))

    def admit_with_concurrent_publisher(
        api: HttpGitLab, expected: Expectation, jobs: tuple[dict[str, JsonValue], ...]
    ) -> dict[str, NodeEvidence]:
        evidence = admit(api, expected, jobs)
        api.request(
            "POST",
            f"/projects/{expected.target_project_id}/merge_requests/{expected.merge_request}/notes",
            {"body": f"{SUMMARY_MARKER}\n## Quality Graph\n\nconcurrent"},
        )
        return evidence

    monkeypatch.setattr(publication, "admit", admit_with_concurrent_publisher)
    outcome = reconcile(fake_gitlab)
    assert outcome is not None
    assert outcome.state == "success"
    notes = obj(fake_gitlab.snapshot()["notes"])["1:4"]
    summaries = [obj(note) for note in notes if SUMMARY_MARKER in str(obj(note).get("body"))]
    assert len(summaries) == 1
    assert "Pipeline **200**: **success**" in str(summaries[0].get("body"))
    assert "concurrent" not in str(summaries[0].get("body"))


def test_stale_heads_do_not_receive_labels_from_an_older_snapshot(
    fake_gitlab: FakeGitLabScenario,
) -> None:
    value = configured(fake_gitlab, "plain comment")
    current = obj(obj(value["merge_requests"])["1:4"])
    changed = {**current, "sha": "b" * 40, "head_pipeline": {"id": 201, "project_id": 1}}
    value["mr_snapshots"] = {
        "1:4": [
            current,
            copy.deepcopy(current),
            copy.deepcopy(current),
            copy.deepcopy(current),
            changed,
        ]
    }
    fake_gitlab.reset(value)
    outcome = reconcile(fake_gitlab)
    assert outcome is not None
    assert outcome.state == "failed"
    snapshot = fake_gitlab.snapshot()
    assert obj(obj(snapshot["merge_requests"])["1:4"]).get("labels") == ["unrelated"]
    assert obj(snapshot.get("labels", {})).get("1") is None
    notes = obj(snapshot["notes"])["1:4"]
    assert any(SUMMARY_MARKER in str(obj(note).get("body")) for note in notes)
    statuses = array(snapshot["statuses"])
    assert [obj(status).get("status") for status in statuses] == ["failed"]


def test_superseded_publication_leaves_only_pipeline_bound_artifacts(
    fake_gitlab: FakeGitLabScenario,
) -> None:
    value = scenario(fake_gitlab, [result_for(fake_gitlab)])
    current = obj(obj(value["merge_requests"])["1:4"])
    changed = {**current, "sha": "b" * 40, "head_pipeline": {"id": 201, "project_id": 1}}
    value["mr_snapshots"] = {
        "1:4": [current, copy.deepcopy(current), copy.deepcopy(current), changed]
    }
    fake_gitlab.reset(value)
    assert reconcile(fake_gitlab) is None
    snapshot = fake_gitlab.snapshot()
    assert obj(snapshot["notes"]).get("1:4", []) == []
    statuses = array(snapshot["statuses"])
    assert [obj(status).get("pipeline_id") for status in statuses] == [200]
    assert obj(statuses[0]).get("sha") == HEAD


def test_publisher_markers_track_only_the_current_job_attempt(
    fake_gitlab: FakeGitLabScenario,
) -> None:
    graph, _source = graph_for(fake_gitlab)
    digest = graph_digest(graph)
    value = scenario(fake_gitlab, [])
    value["artifacts"] = {"1:95": archive([result_for(fake_gitlab, 95)])}
    jobs = obj(value["jobs"])["1:200"]
    assert isinstance(jobs, list)
    obj(jobs[0]).update(id=95)
    jobs.append({**obj(jobs[0]), "id": 90, "retried": True})
    fake_gitlab.reset(value)
    outcome = reconcile(fake_gitlab)
    assert outcome is not None
    assert outcome.state == "success"
    notes = obj(fake_gitlab.snapshot()["notes"])["1:4"]
    bodies = [str(obj(note).get("body")) for note in notes]
    assert any(gate_marker(1, 200, "mr", digest) in body for body in bodies)
    assert any(execution_marker(1, 200, 95, digest) in body for body in bodies)
    assert not any(execution_marker(1, 200, 90, digest) in body for body in bodies)


def test_publisher_reports_secret_free_reconcile_metrics(
    fake_gitlab: FakeGitLabScenario,
    monkeypatch: pytest.MonkeyPatch,
    capsys: pytest.CaptureFixture[str],
) -> None:
    value = scenario(fake_gitlab, [result_for(fake_gitlab)])
    obj(value["resources"])["/projects/1/merge_requests"] = [{"iid": 4}]
    fake_gitlab.reset(value)
    publisher_environment(fake_gitlab, monkeypatch, "[1]")
    assert main(["publish"]) == 0
    output = capsys.readouterr()
    lines = output.out.strip().splitlines()
    assert len(lines) == 3
    merge_request, project, run = lines
    assert merge_request.startswith("project=1 mr=4 pipeline=200 state=success ")
    metrics = dict(part.split("=", 1) for part in merge_request.split()[4:])
    assert set(metrics) == {
        "expectation",
        "admission",
        "commands",
        "status",
        "note",
        "labels",
        "seconds",
    }
    assert all(float(metric) >= 0 for metric in metrics.values())
    assert project.startswith("project=1 scanned=1 published=1 skipped=0 failed=0 seconds=")
    assert run.startswith("projects=1 published=1 skipped=0 failed=0 seconds=")
    assert "publisher-token" not in output.out + output.err


def test_failed_reconciliations_report_their_project_and_mr(
    fake_gitlab: FakeGitLabScenario,
    monkeypatch: pytest.MonkeyPatch,
    capsys: pytest.CaptureFixture[str],
) -> None:
    value = scenario(fake_gitlab, [result_for(fake_gitlab)])
    resources = obj(value["resources"])
    resources["/projects/1/merge_requests"] = [{"iid": 4}]
    obj(resources["/projects/1/repository/branches/main"])["protected"] = False
    fake_gitlab.reset(value)
    publisher_environment(fake_gitlab, monkeypatch, "[1]")
    assert main(["publish"]) == 1
    output = capsys.readouterr()
    assert "project=1 mr=4" in output.err
    assert "protected MR target branch" in output.err
