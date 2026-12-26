"""Execute the pinned GitHub Action runtime behind generated workflows."""

from __future__ import annotations

import base64
import json
import os
import sys
from dataclasses import dataclass, replace
from pathlib import Path
from typing import TYPE_CHECKING, cast

from qg_github.annotations import escape_data, publish_annotations
from qg_github.approvals import approval_ledger
from qg_github.commands import CommandOutcome
from qg_github.commands import dispatch_pr_command as handle_command
from qg_github.github import HttpGitHubPort
from qg_github.publication import (
    publish_workflow_run,
    read_event_json,
    watch_workflow_run,
)
from qg_github.reconciliation import (
    default_branch_for_event,
    reconcile_fork_event,
    reconcile_open_pulls,
)
from qg_github.reporting import append_job_summary
from quality_graph_core.adapters import AdapterContext
from quality_graph_core.collection import collect_report
from quality_graph_core.graph import AdapterKind, ApprovalPolicy, LuaAdapter
from quality_graph_core.json_values import JSON
from quality_graph_core.policy import ApprovalTarget, enforce_execution, policy_controls
from quality_graph_core.result import (
    ControlKind,
    FailureKind,
    JsonValue,
    Provenance,
    Result,
    ResultStatus,
    Severity,
)

if TYPE_CHECKING:
    from collections.abc import Mapping, Sequence


@dataclass(frozen=True)
class CollectionRequest:
    """Carry trusted workflow context and declared adapter inputs."""

    context: AdapterContext
    adapter: AdapterKind
    report_path: str | None
    workspace: Path
    result_path: Path
    summary_path: Path | None
    output_path: Path
    approval_policy: ApprovalPolicy
    presentation: str = "github-pr"
    lua: LuaAdapter | None = None
    blocking_severities: tuple[Severity, ...] = ()

    @classmethod
    def from_environment(
        cls,
        environment: Mapping[str, str],
        event: Mapping[str, JsonValue],
    ) -> CollectionRequest:
        """Build a request from explicit GitHub Action environment values."""
        adapter = AdapterKind(_required(environment, "QG_ADAPTER"))
        report = environment.get("QG_REPORT_PATH") or None
        workspace = Path(_required(environment, "GITHUB_WORKSPACE"))
        node_id = _required(environment, "QG_NODE_ID")
        result_path = (
            Path(_required(environment, "RUNNER_TEMP")) / "quality-graph" / f"{node_id}.json"
        )
        summary = environment.get("GITHUB_STEP_SUMMARY")
        provenance = _provenance(environment, event)
        presentation = environment.get("QG_PRESENTATION") or "github-pr"
        if presentation not in {"github-pr", "none"}:
            message = f"unsupported collection presentation: {presentation}"
            raise ValueError(message)
        context = AdapterContext(
            node_id,
            _required(environment, "QG_TITLE"),
            environment.get("QG_COMMAND_OUTCOME", "success") == "success",
            provenance,
        )
        return cls(
            context,
            adapter,
            report,
            workspace,
            result_path,
            Path(summary) if summary else None,
            Path(_required(environment, "GITHUB_OUTPUT")),
            ApprovalPolicy(
                _boolean(environment, "QG_APPROVAL_FINDINGS"),
                _boolean(environment, "QG_APPROVAL_FILES"),
                _boolean(environment, "QG_APPROVAL_NODE"),
            ),
            presentation,
            LuaAdapter(
                adapter,
                report,
                base64.b64decode(environment.get("QG_LUA_SOURCE", ""), validate=True).decode(),
                environment.get("QG_LUA_FILE") or None,
            )
            if adapter is AdapterKind.LUA
            else None,
            tuple(
                Severity(level)
                for level in environment.get("QG_BLOCKING_SEVERITIES", "").split(",")
                if level
            ),
        )


def collect(request: CollectionRequest) -> Result:
    """Collect one command outcome through its selected adapter."""
    result = collect_report(
        request.context,
        request.adapter,
        request.workspace,
        request.report_path,
        lua=request.lua,
    )
    return _with_policy_controls(request, enforce_execution(result, request.blocking_severities))


def _with_policy_controls(request: CollectionRequest, result: Result) -> Result:
    if request.presentation != "github-pr":
        return replace(result, controls=())
    controls = policy_controls(result.node_id, result.findings, request.approval_policy)
    return replace(result, controls=controls)


def publish_collection(request: CollectionRequest, result: Result) -> int:
    """Write result, summary, annotations, and Action outputs."""
    request.result_path.parent.mkdir(parents=True, exist_ok=True)
    request.result_path.write_text(result.to_json())
    if request.summary_path is not None:
        append_job_summary(request.summary_path, result)
    if request.presentation == "github-pr":
        publish_annotations(result.annotations)
    exit_code = _result_exit_code(result)
    request.output_path.parent.mkdir(parents=True, exist_ok=True)
    with request.output_path.open("a") as output:
        output.write(f"result-path={request.result_path}\n")
        output.write(f"exit-code={exit_code}\n")
    return exit_code


def main(arguments: Sequence[str] | None = None) -> int:
    """Run one generated-workflow runtime operation."""
    operation = list(arguments if arguments is not None else sys.argv[1:])
    if operation == ["approval-gate"]:
        event = _read_event(Path(os.environ["GITHUB_EVENT_PATH"]))
        approvals = approval_ledger(
            HttpGitHubPort.from_environment(),
            JSON.integer(event.get("number"), "pull request number"),
        )
        avoid = ApprovalTarget(ControlKind.NODE, os.environ["QG_NODE_ID"]) in approvals
        with Path(os.environ["GITHUB_OUTPUT"]).open("a") as output:
            output.write(f"avoid={str(avoid).lower()}\n")
    elif operation == ["collect"]:
        event = _read_event(Path(os.environ["GITHUB_EVENT_PATH"]))
        request = CollectionRequest.from_environment(os.environ, event)
        context = request.context
        result = (
            Result(
                context.node_id,
                context.title,
                ResultStatus.SKIPPED,
                context.provenance,
                summary="Command not executed: whole-node approval.",
            )
            if os.environ.get("QG_EXECUTION_AVOIDED") == "true"
            else collect(request)
        )
        publish_collection(request, result)
    elif operation == ["publish"]:
        event = read_event_json(Path(os.environ["GITHUB_EVENT_PATH"]).read_text())
        port = HttpGitHubPort.from_environment()
        if not reconcile_fork_event(port, event):
            publish_workflow_run(port, event)
    elif operation == ["watch"]:
        event = read_event_json(Path(os.environ["GITHUB_EVENT_PATH"]).read_text())
        port = HttpGitHubPort.from_environment()
        if not reconcile_fork_event(port, event):
            watch_workflow_run(port, event)
    elif operation == ["reconcile"]:
        _reconcile()
    elif operation == ["scheduled-command"]:
        event = read_event_json(Path(os.environ["GITHUB_EVENT_PATH"]).read_text())
        branch = default_branch_for_event(os.environ, event, "issue_comment")
        _command_outputs(
            handle_command(HttpGitHubPort.from_environment(), event, default_branch=branch)
        )
    elif operation == ["command"]:
        event = read_event_json(Path(os.environ["GITHUB_EVENT_PATH"]).read_text())
        _command_outputs(handle_command(HttpGitHubPort.from_environment(), event))
    else:
        message = f"Unsupported Quality Graph runtime operation: {' '.join(operation)}"
        raise SystemExit(message)
    return 0


def _reconcile() -> None:
    event = read_event_json(Path(os.environ["GITHUB_EVENT_PATH"]).read_text())
    branch = default_branch_for_event(
        os.environ, event, "schedule", "workflow_dispatch", "workflow_run"
    )
    if os.environ["GITHUB_EVENT_NAME"] == "workflow_run":
        run = JSON.object(event.get("workflow_run"), "workflow run")
        if event.get("action") != "completed" or run.get("event") != "pull_request":
            message = "expected a completed pull request workflow"
            raise ValueError(message)
    sink = os.environ.get("GITHUB_STEP_SUMMARY")
    reconcile_open_pulls(HttpGitHubPort.from_environment(), branch, Path(sink) if sink else None)


def _command_outputs(outcome: CommandOutcome) -> None:
    if outcome.recovery_run:
        with Path(os.environ["GITHUB_OUTPUT"]).open("a") as output:
            output.write(
                f"recovery-run={outcome.recovery_run}\nrecovery-titles={json.dumps(outcome.recovery_titles)}\n"
            )


def entrypoint(arguments: Sequence[str] | None = None) -> int:
    """Expose runtime failures as safe public workflow annotations."""
    try:
        return main(arguments)
    except Exception as error:
        name = type(error).__name__
        detail = escape_data(str(error))
        sys.stderr.write(f"::error title=Quality Graph runtime::{name}: {detail}\n")
        raise


def _provenance(
    environment: Mapping[str, str],
    event: Mapping[str, JsonValue],
) -> Provenance:
    pull = event.get("pull_request")
    pull_number: int | None = None
    head_sha = _required(environment, "GITHUB_SHA")
    if isinstance(pull, dict):
        number = pull.get("number")
        head = pull.get("head")
        if isinstance(number, int) and not isinstance(number, bool):
            pull_number = number
        if isinstance(head, dict) and isinstance(head.get("sha"), str):
            head_sha = cast("str", head["sha"])
    return Provenance(
        _required(environment, "GITHUB_REPOSITORY"),
        head_sha,
        int(_required(environment, "GITHUB_RUN_ID")),
        int(_required(environment, "GITHUB_RUN_ATTEMPT")),
        _required(environment, "QG_GRAPH_DIGEST"),
        pull_number,
        environment.get("QG_FLOW_ID") or None,
        environment.get("QG_OPERATION_ID") or None,
    )


def _read_event(path: Path) -> dict[str, JsonValue]:
    value = cast("JsonValue", json.loads(path.read_text()))
    if not isinstance(value, dict):
        message = "GitHub event payload must be an object"
        raise TypeError(message)
    return value


def _required(environment: Mapping[str, str], name: str) -> str:
    value = environment.get(name)
    if not value:
        message = f"Required environment variable is missing: {name}"
        raise ValueError(message)
    return value


def _boolean(environment: Mapping[str, str], name: str) -> bool:
    value = _required(environment, name)
    if value not in {"true", "false"}:
        message = f"Environment variable must be true or false: {name}"
        raise ValueError(message)
    return value == "true"


def _result_exit_code(result: Result) -> int:
    if result.status not in {ResultStatus.FAILED, ResultStatus.CANCELLED}:
        return 0
    return 1 if result.failure_kind in {FailureKind.QUALITY, FailureKind.COMMAND} else 2


if __name__ == "__main__":
    raise SystemExit(entrypoint())
