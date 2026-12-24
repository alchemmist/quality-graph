"""Cover the publication, admission and dependency-view edges the flows cannot reach."""

from __future__ import annotations

import struct
from typing import TYPE_CHECKING, Self

import pytest

from qg_gitlab import mr_graph, publication
from qg_gitlab.admission import BOOTSTRAP_KEY, Expectation, NodeEvidence, archive_result
from qg_gitlab.api import GitLabError
from qg_gitlab.mr_graph import ACKNOWLEDGED_BLOCK, NO_DEPENDENCY_LINE, dependency_view
from qg_gitlab.mr_graph import NO_DIAGRAM_BLOCK as BARE_BLOCK
from qg_gitlab.mr_graph import TRUNCATION_NOTICE as BARE_NOTICE
from qg_gitlab.publication import Publication, _summary
from tests.test_gitlab_admission import PATH, archive, result
from tests.test_gitlab_mr_graph import HEAD, admitted, decided, declared

if TYPE_CHECKING:
    from types import TracebackType

    from quality_graph_core.graph import Graph
    from quality_graph_core.result import JsonValue

from quality_graph_core.result import ResultStatus

SERVER = "https://gitlab.example.test"


def expectation(graph: Graph) -> Expectation:
    return Expectation(1, 2, 4, 200, HEAD, "mr", graph, graph)


def evidences(graph: Graph) -> dict[str, NodeEvidence]:
    observed = admitted(graph)
    observed[BOOTSTRAP_KEY] = NodeEvidence(
        BOOTSTRAP_KEY,
        ResultStatus.PASSED,
        90,
        f"{SERVER}/jobs/90",
        reason="admission accepted the trusted gate",
        native_status="success",
    )
    return observed


class FakeScanGitLab:
    """Serve one canned scan page set, or fail the scan, without a live network call."""

    failing = False
    items: tuple[dict[str, JsonValue], ...] = ()

    def __init__(
        self,
        url: str,
        token: str,
        *,
        api_url: str | None = None,
        job_token: bool = False,
    ) -> None:
        """Accept exactly the transport constructor signature."""
        self.server_url = url
        self.api_url = api_url
        self.token = token
        self.job_token = job_token

    def __enter__(self) -> Self:
        """Serve the fake transport while the reconcile context is open."""
        return self

    def __exit__(
        self,
        exc_type: type[BaseException] | None,
        exc_value: BaseException | None,
        traceback: TracebackType | None,
    ) -> None:
        """Close the fake transport without inspecting the context exit."""

    def pages(self, path: str) -> tuple[dict[str, JsonValue], ...]:
        if self.failing:
            raise GitLabError(500, path)
        return self.items


def configure_environment(monkeypatch: pytest.MonkeyPatch) -> None:
    monkeypatch.setenv("QG_GITLAB_PROJECTS", "[7]")
    monkeypatch.setenv("QG_GITLAB_TOKEN", "publisher-value")
    monkeypatch.setenv("QG_GITLAB_SERVER_URL", SERVER)
    monkeypatch.setattr(publication, "HttpGitLab", FakeScanGitLab)


def test_a_missing_projects_variable_fails_closed(monkeypatch: pytest.MonkeyPatch) -> None:
    monkeypatch.delenv("QG_GITLAB_PROJECTS", raising=False)
    with pytest.raises(ValueError, match="QG_GITLAB_PROJECTS must be set"):
        publication.publish_from_environment()


def test_a_failing_project_scan_is_reported_without_aborting(
    monkeypatch: pytest.MonkeyPatch, capsys: pytest.CaptureFixture[str]
) -> None:
    configure_environment(monkeypatch)
    monkeypatch.setattr(FakeScanGitLab, "failing", True)
    assert publication.publish_from_environment() == 1
    assert "GitLab project scan failed: project=7" in capsys.readouterr().err


def test_malformed_merge_request_identities_fail_one_at_a_time(
    monkeypatch: pytest.MonkeyPatch, capsys: pytest.CaptureFixture[str]
) -> None:
    configure_environment(monkeypatch)
    monkeypatch.setattr(FakeScanGitLab, "items", ({"iid": None}, {"iid": 0}))
    assert publication.publish_from_environment() == 1
    out, err = capsys.readouterr()
    assert "scanned=2 published=0 skipped=0 failed=2" in out
    assert err.count("GitLab publication failed") == 2


def test_a_summary_beyond_the_note_limit_is_rejected(monkeypatch: pytest.MonkeyPatch) -> None:
    graph = declared({"lint": ("Lint", [])})
    monkeypatch.setattr(publication, "NOTE_BUDGET", 1)
    with pytest.raises(ValueError, match="exceed the note limit"):
        _summary(expectation(graph), evidences(graph), decided(graph), "success")


def test_additional_findings_are_replaced_by_one_notice(monkeypatch: pytest.MonkeyPatch) -> None:
    graph = declared({"lint": ("Lint", [])})
    evidence = evidences(graph)
    results = decided(graph)
    expected = expectation(graph)
    raising, fitting = 1, 100_000
    while fitting - raising > 1:
        candidate = (raising + fitting) // 2
        monkeypatch.setattr(publication, "NOTE_BUDGET", candidate)
        try:
            _summary(expected, evidence, results, "success")
        except ValueError:
            raising = candidate
        else:
            fitting = candidate
    monkeypatch.setattr(publication, "NOTE_BUDGET", fitting)
    body = _summary(expected, evidence, results, "success")
    assert "Additional findings omitted; see job logs." in body
    assert "admission accepted the trusted gate" not in body


def test_listing_entries_shrink_before_the_view_gives_up_entirely(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    """The last entries go one at a time when a rendered line outgrows its reserve."""
    graph = declared({"a": ("A", []), "b": ("B", ["a"])})
    measured = "_entry_width"
    monkeypatch.setattr(mr_graph, measured, lambda _state, _width: 10)
    budget = len(BARE_BLOCK) + len(BARE_NOTICE) + 40
    view = dependency_view(graph, admitted(graph), decided(graph), budget)
    assert view.text == ACKNOWLEDGED_BLOCK
    assert view.nodes == 0
    assert view.shown == 0
    assert view.omitted == len(graph.nodes)


def test_an_empty_listing_names_that_nothing_was_reported() -> None:
    """A kept diagram with no room for entries still says what the note budget hid."""
    member = "_listed"
    listed = getattr(mr_graph, member)
    assert listed((), ("lint",)) == ["", NO_DEPENDENCY_LINE]
    assert listed((), ()) == []


def encrypted(payload: bytes) -> bytes:
    """Mark every archive entry encrypted without changing anything else."""
    raw = bytearray(payload)
    end = payload.rfind(b"PK\x05\x06")
    assert end >= 0
    offset = struct.unpack_from("<I", payload, end + 16)[0]
    while payload[offset : offset + 4] == b"PK\x01\x02":
        raw[offset + 8] |= 1
        local = struct.unpack_from("<I", payload, offset + 42)[0]
        assert payload[local : local + 4] == b"PK\x03\x04"
        raw[local + 6] |= 1
        size, extra = struct.unpack_from("<HH", payload, offset + 28)
        offset += 46 + size + extra
    return bytes(raw)


def test_an_unreadable_archive_entry_fails_closed_before_result_parsing() -> None:
    with pytest.raises(ValueError, match="unreadable result entry"):
        archive_result(encrypted(archive(result())), PATH)


def test_one_reconciled_merge_request_is_logged_with_secret_free_timings(
    monkeypatch: pytest.MonkeyPatch, capsys: pytest.CaptureFixture[str]
) -> None:
    """A published outcome is reported once per merge request without success exits."""
    configure_environment(monkeypatch)
    monkeypatch.setattr(FakeScanGitLab, "items", ({"iid": 5},))
    publication_method = "publish_merge_request"
    monkeypatch.setattr(
        publication,
        publication_method,
        lambda _api, project, mr_id: Publication(project, mr_id, 200, "success", changed=True),
    )
    assert publication.publish_from_environment() == 0
    out = capsys.readouterr().out
    assert "project=7 mr=5 pipeline=200 state=success" in out
    assert "project=7 scanned=1 published=1 skipped=0 failed=0" in out
    assert "projects=1 published=1 skipped=0 failed=0" in out


def test_a_merge_request_that_never_became_current_is_skipped(
    monkeypatch: pytest.MonkeyPatch, capsys: pytest.CaptureFixture[str]
) -> None:
    """A reconcile pass counts a non-current merge request without retrying it."""
    configure_environment(monkeypatch)
    monkeypatch.setattr(FakeScanGitLab, "items", ({"iid": 5},))
    publication_method = "publish_merge_request"
    monkeypatch.setattr(publication, publication_method, lambda _api, _project, _mr: None)
    assert publication.publish_from_environment() == 0
    out = capsys.readouterr().out
    assert "project=7 scanned=1 published=0 skipped=1 failed=0" in out
    assert "projects=1 published=0 skipped=1 failed=0" in out
