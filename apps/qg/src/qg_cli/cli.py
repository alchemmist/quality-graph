"""Command-line interface for Quality Graph."""

from __future__ import annotations

import argparse
import sys
from importlib import import_module
from pathlib import Path
from typing import TYPE_CHECKING

from qg_cli import __version__
from qg_cli.project import InitializationOptions as ProjectInitialization
from qg_cli.project import Project
from qg_cli.providers import load_doctor
from quality_graph_core.result import (
    FailureKind,
    GitLabProvenance,
    Metric,
    Provenance,
    Result,
    ResultStatus,
)
from quality_graph_core.schema import graph_schema_json, producer_schema_json, result_schema_json

if TYPE_CHECKING:
    from collections.abc import Sequence


def parser() -> argparse.ArgumentParser:
    """Build the public command-line parser."""
    result = argparse.ArgumentParser(prog="qg", description="Quality Graph")
    result.add_argument("--version", action="version", version=__version__)
    commands = result.add_subparsers(dest="command")
    initialize = commands.add_parser("init", help="Create a starter Quality Graph declaration")
    initialize.add_argument("--root", default=".")
    initialize.add_argument("--runtime-action", default="")
    initialize.add_argument("--provider", default="github")
    initialize.add_argument("--default-branch", default="main")
    initialize.add_argument("--preset", choices=("oss", "internal"), default="oss")
    initialize.add_argument(
        "--execution-only",
        action="store_true",
        help="Omit presentation credentials from the starter declaration",
    )
    initialize.add_argument("--force", action="store_true")
    generate = commands.add_parser("generate", help="Generate committed provider CI configuration")
    generate.add_argument("--root", default=".")
    validate_project = commands.add_parser("validate", help="Validate declaration freshness")
    validate_project.add_argument("--root", default=".")
    generated_files = commands.add_parser(
        "generated-files", help="List compiler-owned artifact paths"
    )
    generated_files.add_argument("--root", default=".")
    github = commands.add_parser("github", help="Synchronize GitHub repository settings")
    github_commands = github.add_subparsers(dest="github_command")
    required_checks = github_commands.add_parser(
        "required-checks", help="Manage required status checks"
    )
    required_checks_commands = required_checks.add_subparsers(dest="required_checks_command")
    synchronize = required_checks_commands.add_parser(
        "sync", help="Synchronize required checks from qg.yaml"
    )
    synchronize.add_argument("--root", default=".")
    graph_schema = commands.add_parser("schema", help="Render the graph JSON Schema")
    graph_schema.add_argument("--output", default="-")
    result_command = commands.add_parser("result", help="Work with native result JSON")
    result_commands = result_command.add_subparsers(dest="result_command")
    validate = result_commands.add_parser("validate", help="Validate native result JSON")
    validate.add_argument("path", help="JSON file path or - for stdin")
    schema = result_commands.add_parser("schema", help="Render the result JSON Schema")
    schema.add_argument("--producer", action="store_true", help="Render the producer input schema")
    schema.add_argument("--output", default="-", help="Output path or - for stdout")
    schema.add_argument("--schema-version", type=int, choices=(0, 1), default=0)
    emit = result_commands.add_parser("emit", help="Emit a minimal native result")
    _emission_arguments(emit)
    doctor = commands.add_parser("doctor", help="Run a read-only provider deployment preflight")
    doctor.add_argument("--provider", required=True, help="Provider whose preflight to run")
    return result


def _emission_arguments(emit: argparse.ArgumentParser) -> None:
    emit.add_argument("--node-id", required=True)
    emit.add_argument("--title", required=True)
    emit.add_argument("--status", choices=tuple(ResultStatus), required=True)
    emit.add_argument("--failure-kind", choices=tuple(FailureKind))
    emit.add_argument("--summary", default="")
    emit.add_argument("--metric", action="append", default=[])
    emit.add_argument("--provider", choices=("github", "gitlab"), default="github")
    emit.add_argument("--repository")
    emit.add_argument("--server-url")
    emit.add_argument("--project-id", type=int)
    emit.add_argument("--pipeline-id", type=int)
    emit.add_argument("--job-id", type=int)
    emit.add_argument("--target-project-id", type=int)
    emit.add_argument("--merge-request", type=int)
    emit.add_argument("--pull-request", type=int)
    emit.add_argument("--flow-id")
    emit.add_argument("--operation-id")
    emit.add_argument("--head-sha", required=True)
    emit.add_argument("--workflow-run-id", type=int)
    emit.add_argument("--run-attempt", type=int)
    emit.add_argument("--graph-digest", required=True)
    emit.add_argument("--output", default="-")


def main(arguments: Sequence[str] | None = None) -> int:
    """Run the Quality Graph command-line interface."""
    command_parser = parser()
    tokens = sys.argv[1:] if arguments is None else list(arguments)
    doctor_arguments: list[str] = []
    if _requests_provider_help(tokens):
        forwarded = [argument for argument in tokens if argument not in {"-h", "--help"}]
        args, forwarded_arguments = command_parser.parse_known_args(forwarded)
        doctor_arguments = [*forwarded_arguments, "--help"]
    elif tokens and tokens[0] == "doctor":
        args, doctor_arguments = command_parser.parse_known_args(tokens)
    else:
        args = command_parser.parse_args(tokens)
    try:
        if args.command in {"init", "generate", "generated-files", "validate", "schema"}:
            return _project_command(args)
        if args.command == "result":
            return _result_command(command_parser, args)
        if args.command == "github":
            return _github_command(command_parser, args)
        if args.command == "doctor":
            return _doctor_command(args, doctor_arguments)
    except (ModuleNotFoundError, OSError, RuntimeError, TypeError, ValueError) as error:
        command_parser.error(str(error))
    command_parser.print_help()
    return 0


def _requests_provider_help(tokens: list[str]) -> bool:
    """Report whether doctor help should come from the provider-owned parser."""
    if not tokens or tokens[0] != "doctor":
        return False
    has_provider = any(
        argument == "--provider" or argument.startswith("--provider=") for argument in tokens
    )
    return has_provider and any(argument in {"-h", "--help"} for argument in tokens[1:])


def _doctor_command(args: argparse.Namespace, provider_arguments: Sequence[str]) -> int:
    """Run the provider-owned read-only doctor preflight."""
    return load_doctor(args.provider)(provider_arguments)


def _github_command(command_parser: argparse.ArgumentParser, args: argparse.Namespace) -> int:
    if args.github_command != "required-checks" or args.required_checks_command != "sync":
        command_parser.print_help()
        return 0
    project = Project.open(Path(args.root))
    github = import_module("qg_github.github")
    synchronization = import_module("qg_github.required_checks")
    port = github.HttpGitHubPort.from_environment()
    plan = synchronization.plan_required_checks(port, project.graph)
    sys.stdout.write(plan.render())
    sys.stdout.flush()
    synchronization.apply_required_checks(port, plan)
    result = "Applied required-check synchronization.\n" if plan.changed else "No changes.\n"
    sys.stdout.write(result)
    return 0


def _project_command(args: argparse.Namespace) -> int:
    if args.command == "init":
        if args.provider == "github":
            if args.execution_only:
                message = "--execution-only requires a provider-native start declaration"
                raise ValueError(message)
            Project.initialize(
                Path(args.root),
                args.runtime_action,
                default_branch=args.default_branch,
                preset=args.preset,
                force=args.force,
            )
        else:
            Project.initialize_provider(
                Path(args.root),
                args.provider,
                ProjectInitialization(
                    default_branch=args.default_branch,
                    preset=args.preset,
                    execution_only=args.execution_only,
                    force=args.force,
                ),
            )
        return 0
    if args.command == "generate":
        Project.open(Path(args.root)).generate()
        return 0
    if args.command == "generated-files":
        project = Project.open(Path(args.root))
        sys.stdout.write("".join(f"{path}\n" for path in project.generated_files()))
        return 0
    if args.command == "schema":
        _write_text(args.output, graph_schema_json())
        return 0
    report = Project.open(Path(args.root)).validate()
    if report.current:
        return 0
    sys.stderr.write("\n".join(report.problems) + "\n")
    return 1


def _result_command(command_parser: argparse.ArgumentParser, args: argparse.Namespace) -> int:
    if args.result_command == "validate":
        Result.from_json(_read_text(args.path))
        return 0
    if args.result_command == "schema":
        _write_text(
            args.output,
            producer_schema_json() if args.producer else result_schema_json(args.schema_version),
        )
        return 0
    if args.result_command == "emit":
        _write_text(args.output, _emitted_result(args).to_json())
        return 0
    command_parser.print_help()
    return 0


def _emitted_result(args: argparse.Namespace) -> Result:
    metrics = tuple(_metric(raw) for raw in args.metric)
    failure = FailureKind(args.failure_kind) if args.failure_kind is not None else None
    return Result(
        args.node_id,
        args.title,
        ResultStatus(args.status),
        _emission_provenance(args),
        failure,
        args.summary,
        metrics,
    )


def _emission_provenance(args: argparse.Namespace) -> Provenance | GitLabProvenance:
    required = (
        ("server_url", "project_id", "pipeline_id", "job_id")
        if args.provider == "gitlab"
        else ("repository", "workflow_run_id", "run_attempt")
    )
    missing = ["--" + field.replace("_", "-") for field in required if getattr(args, field) is None]
    if missing:
        message = f"{args.provider} results require {', '.join(missing)}"
        raise ValueError(message)
    if args.provider == "gitlab":
        return GitLabProvenance(
            args.server_url,
            args.project_id,
            args.head_sha,
            args.pipeline_id,
            args.job_id,
            args.graph_digest,
            args.target_project_id,
            args.merge_request,
            args.flow_id,
            args.operation_id,
        )
    return Provenance(
        args.repository,
        args.head_sha,
        args.workflow_run_id,
        args.run_attempt,
        args.graph_digest,
        args.pull_request,
        args.flow_id,
        args.operation_id,
    )


def _metric(value: str) -> Metric:
    label, separator, metric_value = value.partition("=")
    if not separator:
        message = "--metric must use label=value"
        raise ValueError(message)
    return Metric(label, metric_value)


def _read_text(path: str) -> str:
    return sys.stdin.read() if path == "-" else Path(path).read_text()


def _write_text(path: str, value: str) -> None:
    if path == "-":
        sys.stdout.write(value)
    else:
        output = Path(path)
        output.parent.mkdir(parents=True, exist_ok=True)
        output.write_text(value)
