"""Authenticate and dispatch pull-request Quality Graph commands."""

from __future__ import annotations

import base64
import re
import urllib.parse
from dataclasses import dataclass
from enum import StrEnum

from qg_github.approvals import ApprovalRecord, append_approval_record
from qg_github.artifacts import ArtifactError, ArtifactExpectation
from qg_github.comments import find_managed_comment
from qg_github.compiler import compile_graph
from qg_github.controls import control_states, decode_control_marker
from qg_github.dashboard import DASHBOARD_MARKER
from qg_github.declarations import Execution, read_pr_results
from qg_github.github import GITHUB_PAGE_SIZE, GitHubError, GitHubPort
from qg_github.presentation import pr_presentation_graph
from qg_github.reconciliation import verified_command_run
from quality_graph_core.graph import Graph
from quality_graph_core.json_values import JSON
from quality_graph_core.policy import ApprovalTarget, EffectiveGraph, effective_graph
from quality_graph_core.result import ControlKind, JsonValue, ResultStatus

COMMAND_RE = re.compile(
    r"^/qg(?:\s+(help|status|ignore|remove-ignore|ignore-file|remove-ignore-file)"
    r"(?:\s+(\S+))?)?$"
)
DEFAULT_BOT_LOGIN = "github-actions[bot]"


class CommandName(StrEnum):
    """Represent the supported administrator command surface."""

    HELP = "help"
    STATUS = "status"
    IGNORE = "ignore"
    REMOVE_IGNORE = "remove-ignore"
    IGNORE_FILE = "ignore-file"
    REMOVE_IGNORE_FILE = "remove-ignore-file"


@dataclass(frozen=True)
class Command:
    """Carry one parsed canonical command."""

    name: CommandName
    arguments: tuple[str, ...] = ()

    @property
    def text(self) -> str:
        """Render the canonical command text."""
        suffix = f" {','.join(self.arguments)}" if self.arguments else ""
        return f"/qg {self.name.value}{suffix}"


@dataclass(frozen=True)
class CommandRequest:
    """Carry one command candidate extracted from an issue-comment event."""

    comment_id: int
    body: str
    actor: str | None
    pull_request: int | None
    previous_dashboard_body: str | None = None


@dataclass(frozen=True)
class CommandOutcome:
    """Describe whether a command was handled and changed approval state."""

    handled: bool
    authorized: bool = False
    changed: bool = False
    recovery_run: int = 0
    recovery_titles: tuple[str, ...] = ()


@dataclass(frozen=True)
class CommandContext:
    """Carry the latest graph, run, and active semantic targets."""

    graph: Graph
    run_id: int
    state: EffectiveGraph
    pending_targets: frozenset[ApprovalTarget]


def parse_command(value: str) -> Command | None:
    """Parse one complete canonical `/qg` comment."""
    match = COMMAND_RE.fullmatch(value.strip())
    if match is None:
        return None
    name = CommandName(match.group(1) or "status")
    raw = match.group(2)
    if name in {CommandName.HELP, CommandName.STATUS}:
        return Command(name) if raw is None else None
    if raw is None:
        return None
    arguments = tuple(item.strip() for item in raw.split(","))
    if not all(arguments) or "all" in arguments:
        return None
    return Command(name, arguments)


def command_request(
    event_value: JsonValue,
    *,
    bot_logins: tuple[str, ...] = (DEFAULT_BOT_LOGIN,),
) -> CommandRequest | None:
    """Extract a direct command or one canonical checkbox transition."""
    event = JSON.object(event_value, "issue comment event")
    comment = JSON.object(event.get("comment"), "issue comment")
    comment_id = JSON.integer(comment.get("id"), "comment id")
    body = JSON.string(comment.get("body"), "comment body").strip()
    issue = JSON.object(event.get("issue"), "issue")
    number = JSON.optional_integer(issue.get("number"), "issue number")
    pull_request = number if issue.get("pull_request") is not None else None
    author = comment.get("user")
    author_login = (
        JSON.optional_string(author.get("login"), "comment author")
        if isinstance(author, dict)
        else None
    )
    if body == "/qg" or body.startswith("/qg "):
        return CommandRequest(comment_id, body, author_login, pull_request)
    if event.get("action") != "edited" or author_login not in bot_logins:
        return None
    changes = JSON.object(event.get("changes"), "comment changes")
    body_change = JSON.object(changes.get("body"), "comment body change")
    previous = JSON.string(body_change.get("from"), "previous comment body")
    before = control_states(previous)
    after = control_states(body)
    changed = [marker for marker in before.keys() & after.keys() if before[marker] != after[marker]]
    if len(changed) != 1:
        return None
    commands = decode_control_marker(changed[0])
    if commands is None:
        return None
    apply, reverse = commands
    sender = JSON.object(event.get("sender"), "event sender")
    actor = JSON.optional_string(sender.get("login"), "event sender login")
    selected = apply if after[changed[0]] else reverse
    return CommandRequest(comment_id, selected, actor, pull_request, previous)


def handle_command(
    port: GitHubPort, event_value: JsonValue, *, admitted_pull: dict[str, JsonValue] | None = None
) -> CommandOutcome:
    """Authenticate, record, and trigger one Quality Graph command."""
    request = command_request(event_value)
    if request is None:
        return CommandOutcome(handled=False)
    if request.previous_dashboard_body is not None:
        port.request(
            "PATCH",
            f"/issues/comments/{request.comment_id}",
            {"body": request.previous_dashboard_body},
        )
    command = parse_command(request.body)
    if command is None or request.pull_request is None or request.actor is None:
        _react(port, request.comment_id, "confused")
        return CommandOutcome(handled=True)
    if command.name in {CommandName.HELP, CommandName.STATUS}:
        reply = (
            _help_body()
            if command.name is CommandName.HELP
            else _status_body(port, request.pull_request, admitted_pull)
        )
        _reply(port, request.pull_request, reply)
        _react(port, request.comment_id, "+1")
        return CommandOutcome(handled=True, authorized=True)
    context = _command_context(port, request.pull_request, admitted_pull)
    if context is None or not _authorized(port, request.actor, context.graph.administrator_roles):
        if context is None:
            _reply(
                port, request.pull_request, "Command not applied: no run for the current PR head."
            )
        _react(port, request.comment_id, "confused")
        return CommandOutcome(handled=True)
    targets = _command_targets(command, context)
    if isinstance(targets, str):
        _reply(port, request.pull_request, targets)
        _react(port, request.comment_id, "confused")
        return CommandOutcome(handled=True, authorized=True)
    _react(port, request.comment_id, "eyes")
    record = ApprovalRecord(
        command.name in {CommandName.IGNORE, CommandName.IGNORE_FILE},
        targets,
        request.actor,
        request.comment_id,
    )
    append_approval_record(port, request.pull_request, record)
    return _apply_rerun(port, request, context, record)


def _apply_rerun(
    port: GitHubPort, request: CommandRequest, context: CommandContext, record: ApprovalRecord
) -> CommandOutcome:
    targets = record.targets
    run_path = f"/actions/runs/{context.run_id}"
    pending = context.pending_targets.intersection(targets)
    if not record.add and (
        pending
        or any(
            target.kind is ControlKind.NODE
            and target.target in context.state.results
            and context.state.results[target.target].status is ResultStatus.SKIPPED
            for target in targets
        )
    ):
        run = JSON.object(port.request("GET", run_path), "workflow run")
        if pending or run.get("status") != "completed":
            titles = tuple(
                node.title
                for node in context.graph.nodes
                if ApprovalTarget(ControlKind.NODE, node.id) in targets
            )
            _react(port, request.comment_id, "hooray")
            return CommandOutcome(
                handled=True,
                authorized=True,
                changed=True,
                recovery_run=context.run_id,
                recovery_titles=titles,
            )
        port.request("POST", f"{run_path}/rerun")
    elif (
        not pending
        or JSON.object(port.request("GET", run_path), "workflow run").get("status") == "completed"
    ):
        port.request("POST", f"{run_path}/rerun-failed-jobs")
    _react(port, request.comment_id, "hooray")
    return CommandOutcome(handled=True, authorized=True, changed=True)


def dispatch_pr_command(
    port: GitHubPort, event_value: JsonValue, *, default_branch: str | None = None
) -> CommandOutcome:
    """Dispatch comment events only when the trusted declaration enables PR presentation."""
    request = command_request(event_value)
    if request is None or request.pull_request is None:
        return CommandOutcome(handled=False)
    pull = JSON.object(port.request("GET", f"/pulls/{request.pull_request}"), "pull request")
    base = JSON.object(pull.get("base"), "pull request base")
    if default_branch is not None and (
        base.get("ref") != default_branch or pull.get("state") != "open"
    ):
        return CommandOutcome(handled=False)
    base_sha = JSON.string(base.get("sha"), "pull request base SHA")
    graph = Graph.from_yaml(
        _repository_file(port, "qg.yaml", base_sha),
        lambda path: _repository_file(port, path, base_sha),
    )
    if pr_presentation_graph(graph) is None:
        return CommandOutcome(handled=False)
    return handle_command(port, event_value, admitted_pull=pull)


def _status_body(port: GitHubPort, number: int, admitted_pull: dict[str, JsonValue] | None) -> str:
    pull = admitted_pull or JSON.object(port.request("GET", f"/pulls/{number}"), "pull request")
    head_sha = JSON.string(JSON.object(pull.get("head"), "head").get("sha"), "head SHA")
    summary = f"Quality Graph status for `{head_sha}`: "
    dashboard = find_managed_comment(port, number, DASHBOARD_MARKER)
    link = f" · [Dashboard](#issuecomment-{dashboard.id})" if dashboard else ""
    run = _latest_run(port, number, pull, head_sha)
    if run is None:
        return summary + "no current Quality Graph execution found." + link
    run_id = JSON.integer(run.get("id"), "workflow run id")
    if run.get("run_attempt") is None:
        return (
            summary + f"run #{run_id} has no verified attempt. Result admission incomplete." + link
        )
    attempt = JSON.integer(run.get("run_attempt"), "workflow run attempt")
    status = JSON.string(run.get("status"), "workflow run status")
    url = f"https://github.com/{port.repository}/actions/runs/{run_id}/attempts/{attempt}"
    summary += f"[Run #{run_id}, attempt {attempt}]({url}) is {status.replace('_', ' ')}. "
    if status != "completed":
        return summary + "Final result admission is pending." + link
    base_sha = JSON.string(JSON.object(pull.get("base"), "base").get("sha"), "base SHA")
    try:
        execution = _run_results(port, number, head_sha, _base_graph(port, base_sha), run)
    except (ArtifactError, GitHubError):
        return (
            summary + "Result admission incomplete: artifact evidence could not be verified." + link
        )
    total = len(execution.graph.nodes)
    admitted = total - len(execution.missing)
    admission = "complete" if admitted == total else "incomplete"
    summary += f"Result admission {admission} ({admitted}/{total} nodes)."
    if blocked := execution.routing.blocked:
        summary += f" Blocked by upstream failure: {', '.join(sorted(blocked))}."
    return summary + link


# pragma: no mutate start
def _command_context(
    port: GitHubPort, number: int, admitted_pull: dict[str, JsonValue] | None = None
) -> CommandContext | None:
    pull = admitted_pull or JSON.object(port.request("GET", f"/pulls/{number}"), "pull request")
    head = JSON.object(pull.get("head"), "pull request head")
    base = JSON.object(pull.get("base"), "pull request base")
    head_sha = JSON.string(head.get("sha"), "pull request head SHA")
    base_sha = JSON.string(base.get("sha"), "pull request base SHA")
    run = _latest_run(port, number, pull, head_sha)
    if run is None:
        return None
    run_id = JSON.integer(run.get("id"), "workflow run id")
    base_graph = _base_graph(port, base_sha)
    execution = _run_results(port, number, head_sha, base_graph, run)
    graph, results = execution.graph, execution.results
    active = run.get("status") in ("requested", "waiting", "pending", "queued", "in_progress")
    trusted = pr_presentation_graph(base_graph)
    pending = frozenset(
        ApprovalTarget(ControlKind.NODE, node.id)
        for node in (trusted.nodes if trusted else ())
        if node.policy.approvals.node and node.id not in results and active
    )
    state = effective_graph(graph, results, set())
    return CommandContext(graph, run_id, state, pending)


def _base_graph(port: GitHubPort, base_sha: str) -> Graph:
    return Graph.from_yaml(
        _repository_file(port, "qg.yaml", base_sha),
        lambda path: _repository_file(port, path, base_sha),
    )


def _run_results(
    port: GitHubPort,
    number: int,
    head_sha: str,
    graph: Graph,
    run: dict[str, JsonValue],
) -> Execution:
    compiled = compile_graph(graph)
    projected = pr_presentation_graph(graph)
    if projected is None:
        message = "GitHub PR presentation is disabled"
        raise ValueError(message)
    graph = projected
    run_id = JSON.integer(run.get("id"), "workflow run id")
    attempt = JSON.integer(run.get("run_attempt", 1), "workflow run attempt")
    expectation = ArtifactExpectation(
        port.repository,
        number,
        head_sha,
        run_id,
        compiled.graph_digest,
        frozenset(node.id for node in graph.nodes),
        graph.flow_id,
        {node.id: node.operation_id for node in graph.nodes if node.operation_id is not None},
        run_attempt=attempt,
    )
    return read_pr_results(port, graph, expectation, completed=run.get("status") == "completed")


def _latest_run(
    port: GitHubPort, number: int, pull: dict[str, JsonValue], head_sha: str
) -> dict[str, JsonValue] | None:
    source = JSON.object(pull.get("head"), "PR head").get("repo")
    if isinstance(source, dict) and source.get("full_name") != port.repository:
        base = JSON.object(pull.get("base"), "PR base")
        return verified_command_run(
            port,
            number,
            JSON.string(base.get("ref"), "base branch"),
            head_sha,
            JSON.string(base.get("sha"), "base SHA"),
        )
    runs: list[dict[str, JsonValue]] = []
    page = 1
    while True:
        path = (
            "/actions/workflows/quality-graph.yml/runs?event=pull_request"
            f"&per_page={GITHUB_PAGE_SIZE}&page={page}"
        )
        response = JSON.object(port.request("GET", path), "workflow runs")
        values = JSON.array(response.get("workflow_runs", []), "workflow runs")
        runs.extend(
            run
            for value in values
            for run in (JSON.object(value, "workflow run"),)
            if run.get("head_sha") == head_sha
            and any(
                JSON.object(pull, "workflow pull request").get("number") == number
                for pull in JSON.array(run.get("pull_requests", []), "workflow pull requests")
            )
        )
        if len(values) < GITHUB_PAGE_SIZE:
            break
        page += 1
    return max(runs, key=lambda run: JSON.integer(run.get("id"), "workflow run id"), default=None)


# pragma: no mutate end
def _authorized(port: GitHubPort, actor: str, roles: tuple[str, ...]) -> bool:
    login = urllib.parse.quote(actor, safe="")
    try:
        response = port.request("GET", f"/collaborators/{login}/permission")
    except RuntimeError:
        return False
    data = JSON.object(response, "collaborator permission")
    permission = JSON.optional_string(data.get("permission"), "collaborator permission")
    return permission in roles


def _command_targets(
    command: Command,
    context: CommandContext,
) -> tuple[ApprovalTarget, ...] | str:
    targets: list[ApprovalTarget] = []
    for argument in command.arguments:
        if command.name in {CommandName.IGNORE_FILE, CommandName.REMOVE_IGNORE_FILE}:
            candidates: tuple[ApprovalTarget, ...] = (ApprovalTarget(ControlKind.FILE, argument),)
        else:
            candidates = (
                ApprovalTarget(ControlKind.FINDING, argument),
                ApprovalTarget(ControlKind.NODE, argument),
            )
        selected = next(
            (
                candidate
                for candidate in candidates
                if candidate in context.state.targets or candidate in context.pending_targets
            ),
            None,
        )
        if selected is None:
            return _rejection_message(context, candidates)
        targets.append(selected)
    if context.pending_targets.intersection(targets) and set(targets) - context.pending_targets:
        return "Submit pending-node and result-level approvals as separate commands."
    return tuple(dict.fromkeys(targets))


def _rejection_message(context: CommandContext, candidates: tuple[ApprovalTarget, ...]) -> str:
    for node in context.graph.nodes:
        if ApprovalTarget(ControlKind.NODE, node.id) not in candidates:
            continue
        result = context.state.results.get(node.id)
        if result is None:
            return f"No admitted result is available for `{node.id}`."
        reason = f"Whole-node approval is disabled for `{node.id}`."
        if any(control.kind is ControlKind.FINDING for control in result.controls):
            return reason + " Use an individual finding instead."
        return reason + " This result has no individually approvable findings."
    return "Unknown Quality Graph target. Check the current dashboard for available targets."


# pragma: no mutate start
def _repository_file(port: GitHubPort, path: str, ref: str) -> str:
    encoded_path = urllib.parse.quote(path, safe="")
    encoded_ref = urllib.parse.quote(ref, safe="")
    response = JSON.object(
        port.request("GET", f"/contents/{encoded_path}?ref={encoded_ref}"),
        "repository file",
    )
    content = JSON.string(response.get("content"), "repository file content")
    return base64.b64decode(content.replace("\n", ""), validate=True).decode()


def _react(port: GitHubPort, comment_id: int, content: str) -> None:
    port.request(
        "POST",
        f"/issues/comments/{comment_id}/reactions",
        {"content": content},
    )


def _reply(port: GitHubPort, number: int, body: str) -> None:
    port.request("POST", f"/issues/{number}/comments", {"body": body})


def _help_body() -> str:
    return """Quality Graph commands:

- `/qg status`
- `/qg ignore <finding-or-node>`
- `/qg remove-ignore <finding-or-node>`
- `/qg ignore-file <path>`
- `/qg remove-ignore-file <path>`"""


# pragma: no mutate end
