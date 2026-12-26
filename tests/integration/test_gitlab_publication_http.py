from __future__ import annotations

import base64
import io
import zipfile
from dataclasses import replace
from typing import TYPE_CHECKING

import pytest
import yaml

from qg_gitlab import api as gitlab_api
from qg_gitlab import publication
from qg_gitlab.api import HttpGitLab
from qg_gitlab.compiler import graph_digest, starter
from qg_gitlab.markers import execution_marker
from qg_gitlab.publication import SUMMARY_MARKER, publish_merge_request
from quality_graph_core.graph import Graph
from quality_graph_core.result import FailureKind, GitLabProvenance, Result, ResultStatus

if TYPE_CHECKING:
    from qg_gitlab.admission import Expectation
    from quality_graph_core.result import JsonValue
    from tests.integration.fake_gitlab import FakeGitLabScenario

pytestmark = pytest.mark.integration
HEAD = "a" * 40
BASE = "b" * 40
RESULT_PATH = ".qg/results/mr/quality.json"


def graph_for(fake: FakeGitLabScenario) -> tuple[Graph, str]:
    value = yaml.safe_load(starter("main"))
    value["provider"]["configuration"].update({"server-url": fake.base_url, "publisher-user-id": 7})
    source = yaml.safe_dump(value)
    return Graph.from_yaml(source), source


def result_for(fake: FakeGitLabScenario, job: int = 90) -> Result:
    graph, _source = graph_for(fake)
    provenance = GitLabProvenance(
        fake.base_url, 1, HEAD, 200, job, graph_digest(graph), 1, 4, "mr", "quality"
    )
    return Result("quality", "Quality", ResultStatus.PASSED, provenance)


def archive(results: list[Result]) -> str:
    payload = io.BytesIO()
    with zipfile.ZipFile(payload, "w") as output:
        for index, result in enumerate(results):
            if index:
                with pytest.warns(UserWarning, match="Duplicate name"):
                    output.writestr(RESULT_PATH, result.to_json())
            else:
                output.writestr(RESULT_PATH, result.to_json())
    return base64.b64encode(payload.getvalue()).decode()


def scenario(
    fake: FakeGitLabScenario, results: list[Result], status: str = "success"
) -> dict[str, JsonValue]:
    _graph, source = graph_for(fake)
    return {
        "actor": 7,
        "jobs": {
            "1:200": [
                {
                    "id": 90,
                    "name": "qg:mr:quality",
                    "status": status,
                    "allow_failure": False,
                    "pipeline": {"id": 200, "project_id": 1, "sha": HEAD},
                    "web_url": f"{fake.base_url}/jobs/90",
                },
                {
                    "id": 91,
                    "name": "qg-internal:admission:mr",
                    "status": "success",
                    "pipeline": {"id": 200, "project_id": 1, "sha": HEAD},
                },
            ]
        },
        "artifacts": {"1:90": archive(results)} if results else {},
        "merge_requests": {
            "1:4": {
                "id": 4,
                "iid": 4,
                "state": "opened",
                "sha": HEAD,
                "head_pipeline": {"id": 200, "project_id": 1},
                "target_branch": "main",
            }
        },
        "resources": {
            "/projects/1/repository/branches/main": {"commit": {"id": BASE}, "protected": True},
            "/projects/1/pipelines/200": {
                "id": 200,
                "project_id": 1,
                "sha": HEAD,
                "source": "merge_request_event",
            },
            "/projects/1/repository/files/qg.yaml/raw": source,
        },
    }


def report_archive(result: Result, *, count: int = 1, size: int = 0) -> str:
    """Bundle one exact result with a multi-file human-facing report archive."""
    payload = io.BytesIO()
    with zipfile.ZipFile(payload, "w") as output:
        output.writestr(RESULT_PATH, result.to_json())
        for index in range(count):
            output.writestr(f"playwright-report/data/report-{index}.bin", b"r" * size)
    return base64.b64encode(payload.getvalue()).decode()


def publish(fake: FakeGitLabScenario) -> str:
    with HttpGitLab(fake.base_url, "publisher-token") as api:
        outcome = publish_merge_request(api, 1, 4)
    assert outcome is not None
    return outcome.state


def test_gitlab_publishes_one_idempotent_owned_summary(fake_gitlab: FakeGitLabScenario) -> None:
    fake_gitlab.reset(scenario(fake_gitlab, [result_for(fake_gitlab)]))
    assert publish(fake_gitlab) == "success"
    first = fake_gitlab.snapshot()
    assert publish(fake_gitlab) == "success"
    second = fake_gitlab.snapshot()
    assert "```mermaid" in str(first["notes"])
    assert first["notes"] == second["notes"]
    assert first["statuses"] == second["statuses"]


@pytest.mark.parametrize("job", [89, 91])
def test_gitlab_rejects_past_and_future_job_results(
    fake_gitlab: FakeGitLabScenario, job: int
) -> None:
    fake_gitlab.reset(scenario(fake_gitlab, [result_for(fake_gitlab, job)]))
    assert publish(fake_gitlab) == "failed"


@pytest.mark.parametrize("status", ["failed", "canceled", "skipped", "manual"])
def test_gitlab_passed_artifact_cannot_override_native_execution(
    fake_gitlab: FakeGitLabScenario, status: str
) -> None:
    fake_gitlab.reset(scenario(fake_gitlab, [result_for(fake_gitlab)], status))
    assert publish(fake_gitlab) == ("canceled" if status == "canceled" else "failed")


def test_gitlab_missing_artifact_is_not_success(fake_gitlab: FakeGitLabScenario) -> None:
    fake_gitlab.reset(scenario(fake_gitlab, []))
    assert publish(fake_gitlab) == "failed"


@pytest.mark.parametrize("reverse", [False, True])
def test_gitlab_conflicting_duplicate_archive_entries_fail_closed(
    fake_gitlab: FakeGitLabScenario, *, reverse: bool
) -> None:
    passed = result_for(fake_gitlab)
    failed = replace(passed, status=ResultStatus.FAILED, failure_kind=FailureKind.COMMAND)
    results = [passed, failed]
    fake_gitlab.reset(scenario(fake_gitlab, list(reversed(results)) if reverse else results))
    assert publish(fake_gitlab) == "failed"


def test_gitlab_identical_duplicate_evidence_is_idempotent(fake_gitlab: FakeGitLabScenario) -> None:
    result = result_for(fake_gitlab)
    fake_gitlab.reset(scenario(fake_gitlab, [result, result]))
    assert publish(fake_gitlab) == "success"


def test_gitlab_rerun_without_artifact_does_not_reuse_previous_success(
    fake_gitlab: FakeGitLabScenario,
) -> None:
    value = scenario(fake_gitlab, [])
    value["artifacts"] = {"1:89": archive([result_for(fake_gitlab, 89)])}
    fake_gitlab.reset(value)
    assert publish(fake_gitlab) == "failed"
    requests = fake_gitlab.snapshot()["requests"]
    assert isinstance(requests, list)
    assert not any(
        isinstance(request, dict) and "/jobs/89/artifacts" in str(request["path"])
        for request in requests
    )


def test_gitlab_rejects_wrong_execution_project(fake_gitlab: FakeGitLabScenario) -> None:
    result = result_for(fake_gitlab)
    assert isinstance(result.provenance, GitLabProvenance)
    result = replace(result, provenance=replace(result.provenance, project_id=2))
    fake_gitlab.reset(scenario(fake_gitlab, [result]))
    assert publish(fake_gitlab) == "failed"


def test_gitlab_running_job_does_not_publish_its_previous_artifact(
    fake_gitlab: FakeGitLabScenario,
) -> None:
    fake_gitlab.reset(scenario(fake_gitlab, [result_for(fake_gitlab, 89)], "running"))
    assert publish(fake_gitlab) == "pending"


def test_gitlab_publishes_reports_with_more_than_one_hundred_files(
    fake_gitlab: FakeGitLabScenario,
) -> None:
    value = scenario(fake_gitlab, [])
    value["artifacts"] = {"1:90": report_archive(result_for(fake_gitlab), count=500, size=64)}
    fake_gitlab.reset(value)
    assert publish(fake_gitlab) == "success"


def test_gitlab_oversized_archive_fails_closed_without_a_single_file_request(
    fake_gitlab: FakeGitLabScenario, monkeypatch: pytest.MonkeyPatch
) -> None:
    monkeypatch.setattr(gitlab_api, "MAX_RESPONSE_BYTES", 8_000)
    value = scenario(fake_gitlab, [])
    value["artifacts"] = {"1:90": report_archive(result_for(fake_gitlab), size=65_536)}
    fake_gitlab.reset(value)
    assert publish(fake_gitlab) == "failed"
    paths = [
        str(request["path"])
        for request in fake_gitlab.snapshot()["requests"]
        if isinstance(request, dict)
    ]
    single = "/api/v4/projects/1/jobs/90/artifacts/.qg/results/mr/quality.json"
    assert single not in paths
    assert "/api/v4/projects/1/jobs/90/artifacts" in paths


def test_gitlab_retry_updates_the_owned_summary_in_place(
    fake_gitlab: FakeGitLabScenario,
) -> None:
    """Regression: a retried job attempt must update the one managed note, not duplicate it."""
    graph, _source = graph_for(fake_gitlab)
    digest = graph_digest(graph)
    fake_gitlab.reset(scenario(fake_gitlab, [result_for(fake_gitlab, 90)]))
    assert publish(fake_gitlab) == "success"
    retry = scenario(fake_gitlab, [result_for(fake_gitlab, 95)])
    jobs = retry["jobs"]["1:200"]
    assert isinstance(jobs, list)
    obj_or_dict = jobs[0]
    assert isinstance(obj_or_dict, dict)
    first = dict(obj_or_dict)
    first.update(id=95, web_url=f"{fake_gitlab.base_url}/jobs/95")
    jobs[0] = first
    retry["artifacts"] = {"1:95": archive([result_for(fake_gitlab, 95)])}
    fake_gitlab.reset(retry)
    with HttpGitLab(fake_gitlab.base_url, "publisher-token") as api:
        outcome = publish_merge_request(api, 1, 4)
    assert outcome is not None
    assert outcome.state == "success"
    assert outcome.changed, "a new job attempt must change the published artefacts"
    snapshot = fake_gitlab.snapshot()
    notes = snapshot["notes"]["1:4"]
    assert isinstance(notes, list)
    managed = [
        note for note in notes if isinstance(note["body"], str) and SUMMARY_MARKER in note["body"]
    ]
    assert len(managed) == 1, "the retried summary must replace the managed note, not add one"
    body = str(managed[0]["body"])
    assert execution_marker(1, 200, 95, digest) in body
    assert execution_marker(1, 200, 90, digest) not in body
    assert f"{fake_gitlab.base_url}/jobs/95" in body
    assert "jobs/90" not in body
    assert "[logs: Quality]" in body
    assert len(body) <= 900_000
    posts = [
        request
        for request in snapshot["requests"]
        if isinstance(request["path"], str)
        and request["path"].endswith("/notes")
        and request["method"] == "POST"
    ]
    assert len(posts) == 1, "the retry must reuse the existing managed note via PUT"


def test_retry_during_admission_drops_stale_status(
    fake_gitlab: FakeGitLabScenario, monkeypatch: pytest.MonkeyPatch
) -> None:
    fake_gitlab.reset(scenario(fake_gitlab, [result_for(fake_gitlab)]))
    original = publication.current_jobs
    calls = 0

    def read(api: HttpGitLab, expected: Expectation) -> tuple[dict[str, JsonValue], ...]:
        nonlocal calls
        calls += 1
        jobs = original(api, expected)
        if calls == 1:
            return jobs
        return tuple(
            {**row, "id": 95, "status": "running"} if row["id"] == 90 else row for row in jobs
        )

    monkeypatch.setattr(publication, "current_jobs", read)
    with HttpGitLab(fake_gitlab.base_url, "publisher-token") as api:
        assert publish_merge_request(api, 1, 4) is None
    assert not fake_gitlab.snapshot().get("statuses")
