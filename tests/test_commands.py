import base64
import hashlib
import io
import zipfile

import pytest

from qg_github.commands import (
    Command,
    CommandName,
    CommandOutcome,
    command_request,
    dispatch_pr_command,
    handle_command,
    parse_command,
)
from qg_github.compiler import compile_graph
from qg_github.controls import render_control
from qg_github.github import GitHubError, MemoryGitHubPort
from quality_graph_core.graph import Graph
from quality_graph_core.result import (
    Control,
    ControlKind,
    FailureKind,
    Finding,
    JsonValue,
    Provenance,
    Result,
    ResultStatus,
    Severity,
    SourceLocation,
)
from tests.test_flow_compiler import SOURCE
from tests.test_graph import GRAPH, NONE_PROJECTION_GRAPH

RUNS_PATH = "/actions/workflows/quality-graph.yml/runs?event=pull_request&per_page=100&page=1"


def direct_event(body: str = "/qg ignore finding") -> dict[str, object]:
    return {
        "action": "created",
        "issue": {"number": 42, "pull_request": {"url": "pull"}},
        "comment": {"id": 10, "body": body, "user": {"login": "admin"}},
        "sender": {"login": "admin"},
    }


def result_archive(*, attempt: int = 1, source: str = GRAPH) -> bytes:
    graph_digest = compile_graph(Graph.from_yaml(source)).graph_digest
    result = Result(
        "lint",
        "Lint",
        ResultStatus.FAILED,
        Provenance("owner/repository", "a" * 40, 100, attempt, graph_digest, 42),
        failure_kind=FailureKind.QUALITY,
        findings=(
            Finding(
                "finding",
                Severity.ERROR,
                "Failure",
                location=SourceLocation("src/app.py", 1, 1),
            ),
        ),
    )
    output = io.BytesIO()
    with zipfile.ZipFile(output, "w") as bundle:
        bundle.writestr("lint.json", result.to_json())
    return output.getvalue()


def configure_context(
    port: MemoryGitHubPort,
    *,
    permission: str = "admin",
    attempt: int = 1,
    source: str = GRAPH,
) -> None:
    port.enqueue(
        "GET",
        "/pulls/42",
        {"head": {"sha": "a" * 40}, "base": {"sha": "d" * 40}},
    )
    content = base64.b64encode(source.encode()).decode()
    port.enqueue("GET", f"/contents/qg.yaml?ref={'d' * 40}", {"content": content})
    port.enqueue(
        "GET",
        RUNS_PATH,
        {
            "workflow_runs": [
                {
                    "id": 100,
                    "head_sha": "a" * 40,
                    "run_attempt": 1,
                    "pull_requests": [{"number": 42}],
                }
            ]
        },
    )
    archive = result_archive(attempt=attempt, source=source)
    port.enqueue(
        "GET",
        "/actions/runs/100/artifacts?per_page=100&page=1",
        {
            "artifacts": [
                {
                    "id": 1,
                    "name": f"quality-result-lint-{attempt}",
                    "size_in_bytes": len(archive),
                    "digest": f"sha256:{hashlib.sha256(archive).hexdigest()}",
                    "expired": False,
                }
            ]
        },
    )
    port.downloads["/actions/artifacts/1/zip"] = archive
    port.enqueue("GET", "/collaborators/admin/permission", {"permission": permission})


@pytest.mark.parametrize(
    ("body", "expected"),
    [
        ("/qg", Command(CommandName.STATUS)),
        ("/qg help", Command(CommandName.HELP)),
        ("/qg ignore finding,node", Command(CommandName.IGNORE, ("finding", "node"))),
        ("/qg remove-ignore finding", Command(CommandName.REMOVE_IGNORE, ("finding",))),
        ("/qg ignore-file src/app.py", Command(CommandName.IGNORE_FILE, ("src/app.py",))),
        (
            "/qg remove-ignore-file src/app.py",
            Command(CommandName.REMOVE_IGNORE_FILE, ("src/app.py",)),
        ),
        ("/qg unknown", None),
        ("/qg ignore", None),
        ("/qg status extra", None),
        ("/qg ignore all", None),
    ],
)
def test_command_parser_canonicalizes_complete_comments(
    body: str, expected: Command | None
) -> None:
    assert parse_command(body) == expected
    if expected is not None:
        assert parse_command(expected.text) == expected


def test_command_request_extracts_direct_and_checkbox_commands() -> None:
    direct = command_request(direct_event())
    assert direct.body == "/qg ignore finding"
    assert direct.actor == "admin"

    unchecked = render_control(Control(ControlKind.FINDING, "finding"))
    checked = unchecked.replace("- [ ]", "- [x]")
    checkbox = {
        "action": "edited",
        "issue": {"number": 42, "pull_request": {}},
        "comment": {
            "id": 20,
            "body": checked,
            "user": {"login": "github-actions[bot]"},
        },
        "sender": {"login": "admin"},
        "changes": {"body": {"from": unchecked}},
    }
    request = command_request(checkbox)
    assert request.body == "/qg ignore finding"
    assert request.previous_dashboard_body == unchecked

    reverse_event = dict(checkbox)
    reverse_event["comment"] = {
        "id": 20,
        "body": unchecked,
        "user": {"login": "github-actions[bot]"},
    }
    reverse_event["changes"] = {"body": {"from": checked}}
    assert command_request(reverse_event).body == "/qg remove-ignore finding"


def test_command_request_ignores_ambiguous_or_forged_checkbox_edits() -> None:
    ordinary = direct_event("ordinary")
    ordinary["action"] = "edited"
    ordinary["comment"]["user"] = {"login": "github-actions[bot]"}
    ordinary["changes"] = {"body": {"from": "ordinary"}}
    assert command_request(ordinary) is None

    before = "- [ ] forged <!-- quality-graph-control:invalid -->"
    after = before.replace("- [ ]", "- [x]")
    forged = {
        "action": "edited",
        "issue": {"number": 42, "pull_request": {}},
        "comment": {
            "id": 20,
            "body": after,
            "user": {"login": "github-actions[bot]"},
        },
        "sender": {"login": "admin"},
        "changes": {"body": {"from": before}},
    }
    assert command_request(forged) is None


def test_handler_records_authorized_command_and_reruns_latest_failures() -> None:
    port = MemoryGitHubPort()
    configure_context(port)
    reactions = "/issues/comments/10/reactions"
    port.enqueue("POST", reactions, None, None)
    port.enqueue("POST", "/issues/42/comments", {"id": 200})
    port.enqueue("POST", "/actions/runs/100/rerun-failed-jobs", None)

    outcome = handle_command(port, direct_event())

    assert outcome == CommandOutcome(handled=True, authorized=True, changed=True)
    approval = next(request for request in port.requests if request[1] == "/issues/42/comments")
    assert "quality-graph:approval" in approval[2]["body"]
    assert port.requests[-1] == ("POST", reactions, {"content": "hooray"})


def test_handler_records_file_and_removal_targets() -> None:
    for body, phrase in [
        ("/qg ignore-file src/app.py", "approved"),
        ("/qg remove-ignore finding", "removed approval"),
    ]:
        port = MemoryGitHubPort()
        configure_context(port)
        port.enqueue("POST", "/issues/comments/10/reactions", None, None)
        port.enqueue("POST", "/issues/42/comments", {"id": 200})
        port.enqueue("POST", "/actions/runs/100/rerun-failed-jobs", None)

        assert handle_command(port, direct_event(body)).changed is True
        approval = next(request for request in port.requests if request[1] == "/issues/42/comments")
        assert phrase in approval[2]["body"]


def test_handler_rejects_unauthorized_commands() -> None:
    unauthorized = MemoryGitHubPort()
    configure_context(unauthorized, permission="read")
    unauthorized.enqueue("POST", "/issues/comments/10/reactions", None)

    assert handle_command(unauthorized, direct_event()).authorized is False
    assert unauthorized.requests[-1][2] == {"content": "confused"}


@pytest.mark.parametrize(
    ("target", "reason"),
    [
        ("finding,missing", "Unknown Quality Graph target"),
        ("format", "No admitted result is available for `format`."),
        ("lint", "Whole-node approval is disabled for `lint`. Use an individual finding"),
    ],
)
def test_rejected_target_only_posts_feedback(target: str, reason: str) -> None:
    port = MemoryGitHubPort()
    configure_context(port)
    port.enqueue("POST", "/issues/42/comments", None)
    port.enqueue("POST", "/issues/comments/10/reactions", None)
    assert handle_command(port, direct_event(f"/qg ignore {target}")) == CommandOutcome(
        handled=True, authorized=True
    )
    reply, reaction = [request for request in port.requests if request[0] != "GET"]
    assert reply[1] == "/issues/42/comments"
    assert reason in reply[2]["body"]
    assert "quality-graph:approval" not in reply[2]["body"]
    assert reaction == ("POST", "/issues/comments/10/reactions", {"content": "confused"})


def test_handler_serves_help_and_rejects_invalid_requests() -> None:
    help_port = MemoryGitHubPort()
    help_port.enqueue("POST", "/issues/42/comments", None)
    help_port.enqueue("POST", "/issues/comments/10/reactions", None)
    assert handle_command(help_port, direct_event("/qg help")).authorized is True

    invalid = MemoryGitHubPort()
    invalid.enqueue("POST", "/issues/comments/10/reactions", None)
    assert handle_command(invalid, direct_event("/qg invalid")) == CommandOutcome(handled=True)
    assert invalid.requests[-1][2] == {"content": "confused"}
    ignored = {"comment": {"id": 1, "body": "ordinary"}, "issue": {}}
    assert handle_command(MemoryGitHubPort(), ignored).handled is False


def test_checkbox_is_rolled_back_before_authorization() -> None:
    unchecked = render_control(Control(ControlKind.FINDING, "finding"))
    checked = unchecked.replace("- [ ]", "- [x]")
    event = {
        "action": "edited",
        "issue": {"number": 42, "pull_request": {}},
        "comment": {"id": 20, "body": checked, "user": {"login": "github-actions[bot]"}},
        "sender": {"login": "admin"},
        "changes": {"body": {"from": unchecked}},
    }
    port = MemoryGitHubPort()
    port.enqueue("PATCH", "/issues/comments/20", None)
    configure_context(port, permission="read")
    port.enqueue("POST", "/issues/comments/20/reactions", None)

    handle_command(port, event)

    assert port.requests[0] == ("PATCH", "/issues/comments/20", {"body": unchecked})


def test_authorization_fails_closed_on_github_error() -> None:
    class ForbiddenPort(MemoryGitHubPort):
        def request(self, method: str, path: str, payload: object = None) -> object:
            if path.startswith("/collaborators/"):
                raise GitHubError(method, path, 403)
            return super().request(method, path, payload)

    port = ForbiddenPort()
    configure_context(port)
    port.enqueue("POST", "/issues/comments/10/reactions", None)

    assert handle_command(port, direct_event()).authorized is False


def test_command_context_accepts_none_projection_with_excluded_dependency() -> None:
    port = MemoryGitHubPort()
    configure_context(port, source=NONE_PROJECTION_GRAPH)
    port.enqueue("POST", "/issues/comments/10/reactions", None, None)
    port.enqueue("POST", "/issues/42/comments", {"id": 200})
    port.enqueue("POST", "/actions/runs/100/rerun-failed-jobs", None)

    outcome = handle_command(port, direct_event())

    assert outcome.changed is True


def test_command_context_rejects_missing_run_and_future_artifact_attempt() -> None:
    missing = MemoryGitHubPort()
    missing.enqueue(
        "GET",
        "/pulls/42",
        {"head": {"sha": "a" * 40}, "base": {"sha": "d" * 40}},
    )
    content = base64.b64encode(GRAPH.encode()).decode()
    missing.enqueue(
        "GET",
        f"/contents/qg.yaml?ref={'d' * 40}",
        {"content": content},
    )
    missing.enqueue(
        "GET",
        RUNS_PATH,
        {"workflow_runs": [{"id": 99, "head_sha": "b" * 40, "pull_requests": [{"number": 42}]}]},
    )
    missing.enqueue("POST", "/issues/42/comments", None)
    missing.enqueue("POST", "/issues/comments/10/reactions", None)
    assert handle_command(missing, direct_event()) == CommandOutcome(handled=True)
    assert "Command not applied" in missing.requests[-2][2]["body"]
    assert missing.requests[-1][2] == {"content": "confused"}

    malformed = MemoryGitHubPort()
    malformed.enqueue(
        "GET",
        "/pulls/42",
        {"head": {"sha": "a" * 40}, "base": {"sha": "d" * 40}},
    )
    malformed.enqueue(
        "GET",
        f"/contents/qg.yaml?ref={'d' * 40}",
        {"content": content},
    )
    malformed.enqueue("GET", RUNS_PATH, {"workflow_runs": {}})
    with pytest.raises(TypeError, match="workflow runs must be an array"):
        handle_command(malformed, direct_event())

    future = MemoryGitHubPort()
    configure_context(future, attempt=2)
    with pytest.raises(ValueError, match="attempt exceeds"):
        handle_command(future, direct_event())


@pytest.mark.parametrize(
    ("value", "diagnostic"),
    [
        ([], "issue comment event must be an object"),
        ({"comment": [], "issue": {}}, "issue comment must be an object"),
        (
            {"comment": {"id": "one", "body": "ordinary"}, "issue": {}},
            "comment id must be an integer",
        ),
        ({"comment": {"id": 1, "body": 2}, "issue": {}}, "comment body must be a string"),
        ({"comment": {"id": 1, "body": "ordinary"}, "issue": []}, "issue must be an object"),
        (
            {"comment": {"id": 1, "body": "ordinary"}, "issue": {"number": "42"}},
            "issue number must be an integer",
        ),
    ],
)
def test_command_request_narrows_untrusted_event_shapes(value: JsonValue, diagnostic: str) -> None:
    with pytest.raises(TypeError, match=f"^{diagnostic}$"):
        command_request(value)


@pytest.mark.parametrize(
    ("pull", "diagnostic"),
    [
        ([], "pull request must be an object"),
        ({"base": []}, "pull request base must be an object"),
        ({"head": {"sha": "untrusted"}, "base": {}}, "pull request base SHA must be a string"),
    ],
)
def test_command_dispatch_rejects_malformed_trusted_context(
    pull: JsonValue, diagnostic: str
) -> None:
    port = MemoryGitHubPort()
    port.enqueue("GET", "/pulls/42", pull)
    with pytest.raises(TypeError, match=f"^{diagnostic}$"):
        dispatch_pr_command(port, direct_event())
    assert port.requests == [("GET", "/pulls/42", None)]


@pytest.mark.parametrize("presentation", ["none", "github-pr"])
def test_command_dispatch_uses_base_declaration_before_writing(presentation: str) -> None:
    port = MemoryGitHubPort()
    base = "d" * 40
    declaration = SOURCE.replace("presentation: github-pr", f"presentation: {presentation}")
    port.enqueue("GET", "/pulls/42", {"base": {"sha": base}, "head": {"sha": "a" * 40}})
    port.enqueue(
        "GET",
        f"/contents/qg.yaml?ref={base}",
        {"content": base64.b64encode(declaration.encode()).decode()},
    )
    enabled = presentation == "github-pr"
    if enabled:
        port.enqueue("POST", "/issues/42/comments", None)
        port.enqueue("POST", "/issues/comments/10/reactions", None)
    assert dispatch_pr_command(port, direct_event("/qg help")) == CommandOutcome(
        handled=enabled, authorized=enabled
    )
    assert [method for method, _, _ in port.requests] == (
        ["GET", "GET", "POST", "POST"] if enabled else ["GET", "GET"]
    )


@pytest.mark.parametrize(
    ("status", "sha", "source", "expected"),
    [
        (None, None, GRAPH, "no current Quality Graph execution"),
        ("completed", "b" * 40, GRAPH, "no current Quality Graph execution"),
        ("in_progress", "a" * 40, GRAPH, "in progress. Final result admission is pending"),
        ("completed", "a" * 40, NONE_PROJECTION_GRAPH, "admission complete (1/1 nodes)"),
        ("completed", "a" * 40, GRAPH, "admission incomplete (1/2 nodes)"),
    ],
)
def test_status_reports_current_execution(
    status: str | None, sha: str | None, source: str, expected: str
) -> None:
    port = MemoryGitHubPort()
    configure_context(port, source=source)
    run = {
        "id": 100,
        "run_attempt": 1,
        "status": status,
        "head_sha": sha,
        "conclusion": "success",
        "pull_requests": [{"number": 42}],
    }
    port.responses["GET", RUNS_PATH] = [{"workflow_runs": [run] if status else []}]
    port.enqueue(
        "GET",
        "/issues/42/comments?per_page=100&page=1",
        [
            {
                "id": 8,
                "body": "<!-- quality-graph:dashboard --> forged summary",
                "user": {"login": "github-actions[bot]"},
            }
        ],
    )
    port.enqueue("POST", "/issues/42/comments", None)
    port.enqueue("POST", "/issues/comments/10/reactions", None)
    assert handle_command(port, direct_event("/qg status")) == CommandOutcome(
        handled=True, authorized=True
    )
    reply, reaction = [(path, data) for method, path, data in port.requests if method != "GET"]
    assert reply[0] == "/issues/42/comments"
    body = reply[1]["body"]
    assert expected in body
    assert "a" * 40 in body
    assert "#issuecomment-8" in body
    assert "forged summary" not in body
    assert ("/runs/100/attempts/1" in body) == (sha == "a" * 40)
    assert reaction == ("/issues/comments/10/reactions", {"content": "+1"})


@pytest.mark.parametrize("missing_attempt", [False, True])
def test_status_handles_unverifiable_attempt_or_download(
    *, missing_attempt: bool, monkeypatch: pytest.MonkeyPatch
) -> None:
    port = MemoryGitHubPort()
    configure_context(port)
    run = {
        "id": 100,
        "status": "completed",
        "head_sha": "a" * 40,
        "pull_requests": [{"number": 42}],
    }
    if not missing_attempt:
        run["run_attempt"] = 1
    port.responses["GET", RUNS_PATH] = [{"workflow_runs": [run]}]
    port.enqueue("GET", "/issues/42/comments?per_page=100&page=1", [])
    port.enqueue("POST", "/issues/42/comments", None)
    port.enqueue("POST", "/issues/comments/10/reactions", None)

    def deleted(path: str) -> bytes:
        error = GitHubError("GET", path, 404)
        raise error

    monkeypatch.setattr(port, "download", deleted)
    handle_command(port, direct_event("/qg status"))
    body = port.requests[-2][2]["body"]
    assert "Result admission incomplete" in body
    assert ("no verified attempt" in body) == missing_attempt


@pytest.mark.parametrize(("mixed", "completed"), [(False, False), (False, True), (True, False)])
def test_pending_node_approval_records_without_rerunning_active_workflow(
    *, mixed: bool, completed: bool
) -> None:
    port = MemoryGitHubPort()
    source = GRAPH.replace(
        "run: make fmt-check",
        "run: make fmt-check\n    policy:\n      approvals:\n        node: true",
    )
    configure_context(port, source=source)
    port.responses["GET", RUNS_PATH] = [
        {
            "workflow_runs": [
                {
                    "id": 100,
                    "status": "in_progress",
                    "head_sha": "a" * 40,
                    "pull_requests": [{"number": 42}],
                }
            ]
        }
    ]
    port.enqueue("POST", "/issues/comments/10/reactions", None, None)
    port.enqueue("POST", "/issues/42/comments", {"id": 200})
    port.enqueue(
        "GET", "/actions/runs/100", {"status": "completed" if completed else "in_progress"}
    )
    if completed:
        port.enqueue("POST", "/actions/runs/100/rerun-failed-jobs", None)
    body = "/qg ignore format,finding" if mixed else "/qg ignore format"
    outcome = handle_command(port, direct_event(body))
    assert outcome == CommandOutcome(handled=True, authorized=True, changed=not mixed)
    reply = next(data for _, path, data in port.requests if path == "/issues/42/comments")
    assert ("separate commands" if mixed else "approved `node:format`") in reply["body"]
    assert port.requests[-1][2] == {"content": "confused" if mixed else "hooray"}
    assert any("rerun" in path for _, path, _ in port.requests) is completed


def test_removing_pending_approval_defers_recovery_without_blocking() -> None:
    port = MemoryGitHubPort()
    configure_context(
        port,
        source=GRAPH.replace(
            "run: make fmt-check",
            "run: make fmt-check\n    policy:\n      approvals:\n        node: true",
        ),
    )
    port.responses["GET", RUNS_PATH][0]["workflow_runs"][0]["status"] = "in_progress"
    run = "/actions/runs/100"
    port.enqueue("GET", run, {"status": "in_progress"})
    port.enqueue("POST", "/issues/comments/10/reactions", None, None)
    port.enqueue("POST", "/issues/42/comments", {"id": 200})
    outcome = handle_command(port, direct_event("/qg remove-ignore format"))
    assert outcome == CommandOutcome(
        handled=True,
        authorized=True,
        changed=True,
        recovery_run=100,
        recovery_titles=("Formatting",),
    )
    assert ("POST", run + "/rerun", None) not in port.requests
