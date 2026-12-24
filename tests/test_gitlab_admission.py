from __future__ import annotations

import io
import zipfile
from dataclasses import replace
from typing import TYPE_CHECKING

import httpx
import pytest

from qg_gitlab import admission
from qg_gitlab import api as gitlab_api
from qg_gitlab.admission import Expectation, admit, archive_result
from qg_gitlab.api import HttpGitLab
from qg_gitlab.compiler import graph_digest, starter
from quality_graph_core.graph import Graph
from quality_graph_core.result import FailureKind, GitLabProvenance, Result, ResultStatus

if TYPE_CHECKING:
    from collections.abc import Sequence

    from quality_graph_core.result import JsonValue

SERVER = "https://gitlab.example.test"
HEAD = "a" * 40
PATH = ".qg/results/mr/quality.json"
ARCHIVE_ENDPOINT = "/api/v4/projects/10/jobs/50/artifacts"
RESULT_ENDPOINT = f"{ARCHIVE_ENDPOINT}/{PATH}"


def expected() -> Expectation:
    graph = Graph.from_yaml(starter("main"))
    return Expectation(10, 20, 3, 40, HEAD, "mr", graph, graph)


def result() -> Result:
    graph = expected().graph
    return Result(
        "quality",
        "Quality",
        ResultStatus.PASSED,
        GitLabProvenance(SERVER, 10, HEAD, 40, 50, graph_digest(graph), 20, 3, "mr", "quality"),
    )


def archive(value: Result, path: str = PATH) -> bytes:
    buffer = io.BytesIO()
    with zipfile.ZipFile(buffer, "w") as output:
        output.writestr(path, value.to_json())
    return buffer.getvalue()


def job() -> dict[str, JsonValue]:
    return {
        "id": 50,
        "name": "qg:mr:quality",
        "status": "success",
        "allow_failure": False,
        "pipeline": {"id": 40, "project_id": 10, "sha": HEAD},
    }


def evaluate(jobs: list[JsonValue], payload: bytes | None) -> admission.NodeEvidence:
    def respond(request: httpx.Request) -> httpx.Response:
        if request.url.path.endswith("/jobs"):
            return httpx.Response(200, json=jobs)
        if payload is None:
            return httpx.Response(404)
        return httpx.Response(200, content=payload)

    with HttpGitLab(SERVER, "fake-token", transport=httpx.MockTransport(respond)) as api:
        return admit(api, expected())["quality"]


def test_current_result_is_bound_to_one_native_job() -> None:
    admitted = evaluate([job()], archive(result()))
    assert admitted.status is ResultStatus.PASSED
    assert admitted.job_id == 50
    assert admitted.result == result()


@pytest.mark.parametrize(
    "status", ["created", "pending", "preparing", "running", "scheduled", "waiting_for_resource"]
)
def test_active_execution_does_not_admit_an_old_result(status: str) -> None:
    observed = job()
    observed["status"] = status
    admitted = evaluate([observed], archive(result()))
    assert admitted.status is ResultStatus.IN_PROGRESS
    assert admitted.result is None


@pytest.mark.parametrize("status", ["canceled", "canceling", "skipped", "manual", "unknown"])
def test_non_successful_native_state_does_not_admit_success(status: str) -> None:
    observed = job()
    observed["status"] = status
    admitted = evaluate([observed], archive(result()))
    assert admitted.status is not ResultStatus.PASSED
    assert admitted.result is None


@pytest.mark.parametrize(
    ("field", "value"),
    [("id", 41), ("project_id", 11), ("sha", "b" * 40), ("id", True), ("project_id", True)],
)
def test_native_pipeline_metadata_must_match(field: str, value: JsonValue) -> None:
    observed = job()
    pipeline = observed["pipeline"]
    assert isinstance(pipeline, dict)
    pipeline[field] = value
    admitted = evaluate([observed], archive(result()))
    assert admitted.status is ResultStatus.FAILED
    assert admitted.result is None


@pytest.mark.parametrize("count", [0, 2])
def test_missing_or_ambiguous_native_jobs_fail_closed(count: int) -> None:
    assert evaluate([job() for _ in range(count)], archive(result())).status is ResultStatus.FAILED


@pytest.mark.parametrize(
    ("field", "value"),
    [
        ("jobId", 49),
        ("jobId", 51),
        ("pipelineId", 41),
        ("projectId", 11),
        ("targetProjectId", 21),
        ("mergeRequest", 4),
        ("headSha", "b" * 40),
        ("graphDigest", "f" * 64),
        ("flowId", "another"),
        ("operationId", "another"),
        ("serverUrl", "https://another.example.test"),
    ],
)
def test_foreign_result_provenance_never_establishes_success(field: str, value: JsonValue) -> None:
    source = result().to_value()
    provenance = source["provenance"]
    assert isinstance(provenance, dict)
    provenance[field] = value
    observed = evaluate([job()], archive(Result.from_value(source)))
    assert observed.status is ResultStatus.FAILED
    assert observed.result is None


@pytest.mark.parametrize(("field", "value"), [("node_id", "other"), ("title", "Other")])
def test_result_identity_must_match_the_declaration(field: str, value: str) -> None:
    changed = (
        replace(result(), node_id=value) if field == "node_id" else replace(result(), title=value)
    )
    assert evaluate([job()], archive(changed)).status is ResultStatus.FAILED


def test_failed_job_cannot_be_reclassified_as_passed() -> None:
    observed = job()
    observed["status"] = "failed"
    assert evaluate([observed], archive(result())).result is None


@pytest.mark.parametrize("allowed", [True, False])
def test_only_native_allowed_quality_failure_can_be_approved(*, allowed: bool) -> None:
    observed = job()
    observed.update(status="failed", allow_failure=allowed)
    quality = replace(result(), status=ResultStatus.FAILED, failure_kind=FailureKind.QUALITY)
    admitted = evaluate([observed], archive(quality))
    assert admitted.status is ResultStatus.FAILED
    assert (admitted.result is not None) is allowed


def test_command_failure_is_retained_as_failure() -> None:
    observed = job()
    observed["status"] = "failed"
    failed = replace(result(), status=ResultStatus.FAILED, failure_kind=FailureKind.COMMAND)
    admitted = evaluate([observed], archive(failed))
    assert admitted.status is ResultStatus.FAILED
    assert admitted.result == failed


def test_successful_job_cannot_supply_a_failed_or_unfinished_result() -> None:
    for status in (ResultStatus.FAILED, ResultStatus.WAITING, ResultStatus.IN_PROGRESS):
        candidate = replace(
            result(),
            status=status,
            failure_kind=FailureKind.QUALITY if status is ResultStatus.FAILED else None,
        )
        assert evaluate([job()], archive(candidate)).result is None


@pytest.mark.parametrize("path", ["../outside.json", "/absolute.json", "bad\\path.json"])
def test_archive_traversal_is_rejected(path: str) -> None:
    with pytest.raises(ValueError, match="unsafe"):
        archive_result(archive(result(), path), PATH)


def test_archive_file_and_size_limits_are_enforced(monkeypatch: pytest.MonkeyPatch) -> None:
    payload = archive(result())
    monkeypatch.setattr(admission, "MAX_ARCHIVE_FILES", 0)
    with pytest.raises(ValueError, match="too many"):
        archive_result(payload, PATH)
    monkeypatch.setattr(admission, "MAX_ARCHIVE_FILES", 100)
    monkeypatch.setattr(admission, "MAX_EXPANDED_BYTES", 1)
    with pytest.raises(ValueError, match="expanded size"):
        archive_result(payload, PATH)


def test_missing_result_and_corrupt_archives_fail_closed() -> None:
    for payload in (None, b"not a ZIP archive", archive(result(), "other.json")):
        assert evaluate([job()], payload).status is ResultStatus.FAILED


@pytest.mark.parametrize(
    ("status", "expected_status"),
    [
        ("success", ResultStatus.PASSED),
        ("running", ResultStatus.IN_PROGRESS),
        ("canceled", ResultStatus.CANCELLED),
        ("canceling", ResultStatus.CANCELLED),
        ("failed", ResultStatus.FAILED),
        ("manual", ResultStatus.FAILED),
    ],
)
def test_native_admission_job_is_required_and_observed(
    status: str, expected_status: ResultStatus
) -> None:
    native = {
        "id": 51,
        "name": "qg-internal:admission:mr",
        "status": status,
        "pipeline": {"id": 40, "project_id": 10, "sha": HEAD},
    }

    def respond(request: httpx.Request) -> httpx.Response:
        return (
            httpx.Response(200, json=[job(), native])
            if request.url.path.endswith("/jobs")
            else httpx.Response(200, content=archive(result()))
        )

    with HttpGitLab(SERVER, "fake-token", transport=httpx.MockTransport(respond)) as api:
        observed = admit(api, expected())[admission.BOOTSTRAP_KEY]
    assert observed.status is expected_status
    assert observed.job_id == 51


@pytest.mark.parametrize(
    "metadata",
    [
        None,
        {"id": 41, "project_id": 10, "sha": HEAD},
        {"id": 40, "project_id": 11, "sha": HEAD},
        {"id": 40, "project_id": 10, "sha": "b" * 40},
    ],
)
def test_admission_job_requires_matching_pipeline_metadata(metadata: JsonValue) -> None:
    native = {
        "id": 51,
        "name": "qg-internal:admission:mr",
        "status": "success",
        "pipeline": metadata,
    }

    def respond(request: httpx.Request) -> httpx.Response:
        return (
            httpx.Response(200, json=[job(), native])
            if request.url.path.endswith("/jobs")
            else httpx.Response(200, content=archive(result()))
        )

    with HttpGitLab(SERVER, "fake-token", transport=httpx.MockTransport(respond)) as api:
        assert admit(api, expected())[admission.BOOTSTRAP_KEY].status is ResultStatus.FAILED


def test_archive_limits_accept_the_exact_boundary(monkeypatch: pytest.MonkeyPatch) -> None:
    original = result()
    monkeypatch.setattr(admission, "MAX_ARCHIVE_FILES", 1)
    monkeypatch.setattr(admission, "MAX_EXPANDED_BYTES", len(original.to_json().encode()))
    assert archive_result(archive(original), PATH) == original


def bundled(entries: Sequence[tuple[str, bytes]]) -> bytes:
    """Build one archive from ordered exact entries."""
    buffer = io.BytesIO()
    with zipfile.ZipFile(buffer, "w") as output:
        for name, content in entries:
            output.writestr(name, content)
    return buffer.getvalue()


def report_archive(value: Result, *, count: int = 1, size: int = 0) -> bytes:
    """Bundle one exact result with a multi-file human-facing report."""
    return bundled(
        [(PATH, value.to_json().encode())]
        + [(f"playwright-report/data/report-{index}.bin", b"r" * size) for index in range(count)]
    )


def routed(
    jobs: list[JsonValue],
    archive_response: httpx.Response,
    result_response: httpx.Response,
) -> tuple[admission.NodeEvidence, list[str]]:
    """Admit one node through explicit per-endpoint artifact responses."""
    paths: list[str] = []

    def respond(request: httpx.Request) -> httpx.Response:
        paths.append(request.url.path)
        if request.url.path.endswith("/jobs"):
            return httpx.Response(200, json=jobs)
        if request.url.path == ARCHIVE_ENDPOINT:
            return archive_response
        if request.url.path == RESULT_ENDPOINT:
            return result_response
        return httpx.Response(404)

    with HttpGitLab(SERVER, "fake-token", transport=httpx.MockTransport(respond)) as api:
        return admit(api, expected())["quality"], paths


def test_playwright_reports_with_more_than_one_hundred_files_are_admitted() -> None:
    value = result()
    admitted = evaluate([job()], report_archive(value, count=500, size=64))
    assert admitted.status is ResultStatus.PASSED
    assert admitted.result == value


def test_archive_admits_exactly_ten_thousand_entries_and_no_more() -> None:
    value = result()
    assert archive_result(report_archive(value, count=admission.MAX_ARCHIVE_FILES - 1), PATH) == (
        value
    )
    with pytest.raises(ValueError, match="too many"):
        archive_result(report_archive(value, count=admission.MAX_ARCHIVE_FILES), PATH)


def test_report_entries_do_not_consume_the_result_expansion_budget(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    value = result()
    monkeypatch.setattr(admission, "MAX_EXPANDED_BYTES", len(value.to_json().encode()))
    assert archive_result(report_archive(value, count=3, size=100_000), PATH) == value


def test_duplicate_result_validation_is_preserved() -> None:
    value = result()
    with pytest.warns(UserWarning, match="Duplicate name"):
        identical = bundled([(PATH, value.to_json().encode()), (PATH, value.to_json().encode())])
    assert archive_result(identical, PATH) == value
    with pytest.warns(UserWarning, match="Duplicate name"):
        conflicting = bundled(
            [
                (PATH, value.to_json().encode()),
                (PATH, replace(value, title="Other").to_json().encode()),
            ]
        )
    with pytest.raises(ValueError, match="conflicting duplicate"):
        archive_result(conflicting, PATH)


def test_oversized_archive_separates_evidence_from_large_reports(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    value = result()
    monkeypatch.setattr(gitlab_api, "MAX_RESPONSE_BYTES", 2_000)
    evidence, paths = routed(
        [job()],
        httpx.Response(200, content=report_archive(value, size=8_192)),
        httpx.Response(200, content=value.to_json().encode()),
    )
    assert evidence.status is ResultStatus.PASSED
    assert evidence.result == value
    assert paths[-2:] == [ARCHIVE_ENDPOINT, RESULT_ENDPOINT]


def test_missing_single_file_after_oversized_archive_fails_closed(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    monkeypatch.setattr(gitlab_api, "MAX_RESPONSE_BYTES", 2_000)
    evidence, _paths = routed(
        [job()],
        httpx.Response(200, content=report_archive(result(), size=8_192)),
        httpx.Response(404),
    )
    assert evidence.status is ResultStatus.FAILED
    assert evidence.result is None


def test_oversized_single_file_result_fails_closed(monkeypatch: pytest.MonkeyPatch) -> None:
    monkeypatch.setattr(gitlab_api, "MAX_RESPONSE_BYTES", 2_000)
    evidence, _paths = routed(
        [job()],
        httpx.Response(200, content=report_archive(result(), size=8_192)),
        httpx.Response(200, content=b"x" * 4_096),
    )
    assert evidence.status is ResultStatus.FAILED
    assert evidence.result is None


def test_single_file_result_keeps_exact_provenance_validation(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    provenance = result().provenance
    assert isinstance(provenance, GitLabProvenance)
    foreign = replace(result(), provenance=replace(provenance, job_id=51))
    monkeypatch.setattr(gitlab_api, "MAX_RESPONSE_BYTES", 2_000)
    evidence, _paths = routed(
        [job()],
        httpx.Response(200, content=report_archive(result(), size=8_192)),
        httpx.Response(200, content=foreign.to_json().encode()),
    )
    assert evidence.status is ResultStatus.FAILED
    assert evidence.result is None


def test_archive_validation_failures_never_use_single_files() -> None:
    value = result()
    with pytest.warns(UserWarning, match="Duplicate name"):
        conflicting = bundled(
            [
                (PATH, value.to_json().encode()),
                (PATH, replace(value, title="Other").to_json().encode()),
            ]
        )
    payloads = (
        bundled([("playwright-report/index.html", b"<html></html>")]),
        bundled([(PATH, value.to_json().encode()), ("../escape.json", b"{}")]),
        b"not a ZIP archive",
        conflicting,
    )
    for payload in payloads:
        evidence, paths = routed(
            [job()],
            httpx.Response(200, content=payload),
            httpx.Response(200, content=value.to_json().encode()),
        )
        assert evidence.status is ResultStatus.FAILED
        assert evidence.result is None
        assert RESULT_ENDPOINT not in paths
