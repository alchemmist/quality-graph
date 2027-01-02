from __future__ import annotations

import json
from datetime import datetime
from types import SimpleNamespace
from typing import TYPE_CHECKING
from unittest.mock import Mock

import pytest

from qg_github.reuse_history import history

if TYPE_CHECKING:
    from quality_graph_core.result import JsonValue

A, B, C = (char * 40 for char in "abc")
BASE = "d" * 40
WORKFLOW = "e" * 40
IMAGE = "ubuntu24:20260101.1:Linux:X64"
PATH = ".github/workflows/quality-graph-train.yml"
REPO: dict[str, JsonValue] = {"id": 71, "full_name": "acme/demo", "fork": False}
CURRENT = "2026-01-03T00:00:00Z"
AGE = 7 * 86400


def run(number: int, head: str) -> dict[str, JsonValue]:
    return {
        "id": 100 + number,
        "run_number": number,
        "run_attempt": 1,
        "repository": REPO,
        "head_repository": REPO,
        "workflow_id": 928,
        "path": PATH,
        "event": "schedule",
        "head_sha": head,
        "head_branch": "main",
        "conclusion": "failure",
    }


def step(name: str, conclusion: str = "success", day: int = 1) -> dict[str, JsonValue]:
    return {
        "name": name,
        "status": "completed",
        "conclusion": conclusion,
        "completed_at": f"2026-01-0{day}T08:02:00Z",
    }


def jobs(number: int, head: str) -> list[dict[str, JsonValue]]:
    names = [
        "qg-admit",
        "QG reuse / " + BASE,
        *[f"QG release / {n} / {IMAGE}" for n in ("api", "web")],
    ]
    return [
        {
            "id": number * 10 + i,
            "name": name,
            "run_id": 100 + number,
            "run_attempt": 1,
            "head_sha": head,
            "started_at": f"2026-01-0{number}T08:00:00Z",
            "completed_at": f"2026-01-0{number}T08:03:00Z",
            "status": "completed",
            "conclusion": "success",
            "steps": [
                step("QG image"),
                step("QG reused", "skipped"),
                step("QG execute", day=number),
                step("QG enforce"),
                step("Post QG checkout"),
            ],
        }
        for i, name in enumerate(names)
    ]


class Timeline:
    def __init__(self) -> None:
        """Keep the sources independent of the mock Actions REST transport."""
        self.runs = [run(3, C), run(2, B), run(1, A)]
        self.sources = {101: jobs(1, A), 102: jobs(2, B)}
        self.snapshots = {
            A: (WORKFLOW, {"api": "1" * 64, "web": "1" * 64}),
            B: (WORKFLOW, {"api": "2" * 64, "web": "2" * 64}),
            C: (WORKFLOW, {"api": "1" * 64, "web": "2" * 64}),
        }
        self.requests: list[str] = []
        self.connection = Mock()
        self.connection.request.side_effect = self.request
        self.response = self.connection.getresponse.return_value
        self.response.status = 200
        self.missing = 0
        self.age = AGE

    def request(self, method: str, path: str, *, headers: dict[str, str]) -> None:
        assert method == "GET"
        assert headers["Authorization"] == "Bearer test"
        assert path.startswith("/repos/acme/demo/actions/")
        route = path.removeprefix("/repos/acme/demo/actions/")
        self.requests.append(route)
        if route == "workflows/quality-graph-train.yml/runs?per_page=31":
            page = {"total_count": len(self.runs), "workflow_runs": self.runs}
        else:
            source = int(route.split("/")[1])
            assert route == f"runs/{source}/attempts/1/jobs?per_page=100"
            batch = self.sources[source]
            page = {"total_count": len(batch) + self.missing, "jobs": batch}
        self.response.read.return_value = json.dumps(page).encode()

    def decide(self) -> dict[str, dict[str, int | str]]:
        return history(
            {node: {"max_age": self.age} for node in ("api", "web")},
            self.snapshots.__getitem__,
            IMAGE,
        )


@pytest.fixture
def timeline(monkeypatch: pytest.MonkeyPatch) -> Timeline:
    timeline = Timeline()
    for key, value in {
        "GITHUB_REPOSITORY": "acme/demo",
        "GITHUB_REPOSITORY_ID": "71",
        "GITHUB_RUN_ID": "103",
        "GITHUB_RUN_NUMBER": "3",
        "GITHUB_RUN_ATTEMPT": "1",
        "GITHUB_WORKFLOW_REF": f"acme/demo/{PATH}@refs/heads/main",
        "GITHUB_REF_NAME": "main",
        "GITHUB_WORKFLOW_SHA": C,
        "GITHUB_SHA": C,
        "GITHUB_API_URL": "https://api.github.com",
        "GH_TOKEN": "test",
    }.items():
        monkeypatch.setenv(key, value)
    monkeypatch.setattr(
        "qg_github.reuse_history.HTTPSConnection", Mock(return_value=timeline.connection)
    )
    monkeypatch.setattr(
        "qg_github.reuse_history.time",
        SimpleNamespace(time=lambda: datetime.fromisoformat(CURRENT).timestamp()),
    )
    return timeline


def test_two_failed_trains_supply_independent_original_passes(timeline: Timeline) -> None:
    timeline.sources[101][3]["conclusion"] = "failure"
    timeline.sources[102][2]["conclusion"] = "failure"
    decisions = timeline.decide()
    executed = int(datetime.fromisoformat("2026-01-01T08:02:00Z").timestamp())
    assert decisions["api"] == {
        "reason": "hit",
        "run": 101,
        "job": 12,
        "head": A,
        "base": BASE,
        "image": IMAGE,
        "executed": executed,
        "expires": executed + AGE,
        "key": "1" * 64,
    }
    assert decisions["web"]["head"] == B
    assert len(timeline.requests) == 3
    assert timeline.connection.close.call_count == 3


def test_later_workflow_cancellation_does_not_cancel_completed_job(timeline: Timeline) -> None:
    timeline.runs[1]["conclusion"] = "cancelled"
    assert timeline.decide()["web"]["reason"] == "hit"
    timeline.sources[102][3]["conclusion"] = "cancelled"
    assert timeline.decide()["web"] == {"reason": "not-passed"}


def test_conflicts_are_per_key_and_ordered_by_actual_job_times(timeline: Timeline) -> None:
    timeline.snapshots[B] = timeline.snapshots[C]
    timeline.sources[102][2]["conclusion"] = "failure"
    assert timeline.decide()["api"] == {"reason": "not-passed"}
    timeline.sources[102][2]["started_at"] = "2026-01-01T08:03:00Z"
    assert timeline.decide()["api"] == {"reason": "conflict"}
    timeline.sources[101][2]["completed_at"] = "2026-01-01T08:02:30Z"
    timeline.sources[102][2]["started_at"] = "2025-12-30T08:00:00Z"
    timeline.sources[102][2]["completed_at"] = "2025-12-30T08:03:00Z"
    assert timeline.decide()["api"]["head"] == A


def test_reuse_only_never_mints_a_new_original_execution(timeline: Timeline) -> None:
    timeline.snapshots[B] = timeline.snapshots[C]
    timeline.sources[102][2]["steps"] = [
        step("QG image"),
        step("QG reused"),
        step("QG execute", "skipped"),
        step("QG enforce", "skipped"),
    ]
    assert timeline.decide()["api"]["run"] == 101
    timeline.age = 86400
    decisions = timeline.decide()
    assert decisions["api"] == {"reason": "expired"}
    assert decisions["web"]["run"] == 102


@pytest.mark.parametrize(
    "invalid",
    [
        {"head_repository": {**REPO, "fork": True}},
        {"repository": {**REPO, "id": 72}},
        {"repository": {**REPO, "full_name": "other/demo"}},
        {"workflow_id": 929},
        {"path": ".github/workflows/pretend.yml"},
        {"run_attempt": 2},
        {"event": "pull_request"},
        {"head_sha": "garbage"},
        {"run_number": 1},
        {"id": 103},
    ],
)
def test_untrusted_or_gapped_run_list_aborts_lookup(
    timeline: Timeline,
    invalid: dict[str, JsonValue],
) -> None:
    timeline.runs[1].update(invalid)
    with pytest.raises(ValueError, match="release history"):
        timeline.decide()


@pytest.mark.parametrize(
    ("index", "invalid"),
    [
        (0, {"conclusion": "skipped"}),
        (1, {"name": "QG reuse / forged"}),
        (1, {"status": "in_progress"}),
        (1, {"name": "QG reuse / " + A}),
        (2, {"run_attempt": 2}),
        (2, {"run_id": 102}),
        (2, {"head_sha": B}),
        (2, {"completed_at": "2026-01-01T08:00:01Z"}),
        (2, {"started_at": "2026-01-01T08:02:01"}),
        (2, {"id": 0}),
        (2, {"id": 11}),
        (2, {"name": "other-job"}),
    ],
)
def test_invalid_source_metadata_aborts_lookup(
    timeline: Timeline,
    index: int,
    invalid: dict[str, JsonValue],
) -> None:
    timeline.sources[101][index].update(invalid)
    with pytest.raises(ValueError, match="release history"):
        timeline.decide()


@pytest.mark.parametrize(
    ("index", "invalid"),
    [
        (0, step("QG image", "skipped")),
        (1, step("QG reused")),
        (2, step("QG execute", "skipped")),
        (2, step("QG execute", "failure")),
        (2, step("Collect waiver acknowledgement")),
        (3, step("QG enforce", "failure")),
        (4, step("Post QG checkout", "failure")),
        (4, step("QG execute")),
    ],
)
def test_job_success_is_not_command_success(
    timeline: Timeline,
    index: int,
    invalid: dict[str, JsonValue],
) -> None:
    steps = timeline.sources[101][2]["steps"]
    assert isinstance(steps, list)
    steps[index] = invalid
    assert timeline.decide()["api"] == {"reason": "not-passed"}


def test_duplicate_job_and_truncated_jobs_are_not_authoritative(timeline: Timeline) -> None:
    timeline.sources[101].append({**timeline.sources[101][2], "id": 35})
    with pytest.raises(ValueError, match="release history"):
        timeline.decide()
    timeline.sources[101].pop()
    timeline.missing = 100
    with pytest.raises(ValueError, match="release history"):
        timeline.decide()


def test_no_reuse_across_images_branches_revisions_or_unadmitted_ticks(timeline: Timeline) -> None:
    timeline.sources[101][2]["name"] = "QG release / api / different-image"
    for job in timeline.sources[102][1:]:
        job["conclusion"] = "skipped"
    misses = {node: {"reason": "no-match"} for node in ("api", "web")}
    assert timeline.decide() == misses
    timeline.requests.clear()
    timeline.runs[2]["head_branch"] = "elsewhere"
    timeline.snapshots[B] = ("f" * 40, timeline.snapshots[B][1])
    assert timeline.decide() == misses
    assert len(timeline.requests) == 1


def test_unavailable_or_oversized_history_aborts_lookup(timeline: Timeline) -> None:
    timeline.response.status = 429
    with pytest.raises(ValueError, match="release history"):
        timeline.decide()
    timeline.response.status = 200
    timeline.response.read.side_effect = lambda limit: b"x" * limit
    with pytest.raises(ValueError, match="release history"):
        timeline.decide()
    assert timeline.connection.close.call_count == 2


def test_previous_attempt_at_identical_head_still_requires_verified_job(timeline: Timeline) -> None:
    timeline.runs[1]["head_sha"] = C
    timeline.sources[102] = jobs(2, C)
    timeline.sources[102][2]["conclusion"] = "failure"
    decisions = timeline.decide()
    assert decisions["api"] == {"reason": "not-passed"}
    assert decisions["web"]["head"] == C
    assert decisions["web"]["run"] == 102


def test_missing_current_run_or_oversized_run_page_is_a_gap(timeline: Timeline) -> None:
    timeline.runs.pop(0)
    with pytest.raises(ValueError, match="release history"):
        timeline.decide()
    timeline.runs = [run(number, A) for number in range(32, 0, -1)]
    with pytest.raises(ValueError, match="release history"):
        timeline.decide()


def test_partial_or_empty_inputs_never_match_unobserved_keys(timeline: Timeline) -> None:
    timeline.snapshots[C] = (WORKFLOW, {"web": "2" * 64})
    timeline.snapshots[B] = (WORKFLOW, {})
    assert timeline.decide() == {"api": {"reason": "no-match"}, "web": {"reason": "no-match"}}
    assert len(timeline.requests) == 1


@pytest.mark.parametrize(("ticks", "hit"), [(11, True), (20, False)])
def test_idle_ticks_share_snapshots_but_job_pages_are_bounded(
    timeline: Timeline, monkeypatch: pytest.MonkeyPatch, ticks: int, *, hit: bool
) -> None:
    current = ticks + 2
    monkeypatch.setenv("GITHUB_RUN_ID", str(100 + current))
    monkeypatch.setenv("GITHUB_RUN_NUMBER", str(current))
    timeline.runs = [run(current, C)]
    for number in range(current - 1, 1, -1):
        timeline.runs.append(run(number, B))
        batch = jobs(number, B)
        for job in batch[1:]:
            job["conclusion"] = "skipped"
        timeline.sources[100 + number] = batch
    timeline.runs.append(run(1, A))
    assert (timeline.decide()["api"]["reason"] == "hit") is hit
    assert len(timeline.requests) == 1 + min(20, ticks + 1)


def test_revision_budget_stops_before_unknown_older_head(
    timeline: Timeline, monkeypatch: pytest.MonkeyPatch
) -> None:
    monkeypatch.setenv("GITHUB_RUN_ID", "112")
    monkeypatch.setenv("GITHUB_RUN_NUMBER", "12")
    timeline.runs = [run(12, C)]
    for number in range(11, 1, -1):
        head = f"{number:040x}"
        timeline.runs.append(run(number, head))
        timeline.snapshots[head] = (WORKFLOW, {})
    timeline.runs.append(run(1, A))
    assert timeline.decide()["api"]["reason"] == "no-match"
    assert len(timeline.requests) == 1
