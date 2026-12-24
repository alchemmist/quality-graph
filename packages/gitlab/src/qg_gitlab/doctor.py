"""Preflight a trusted GitLab publisher deployment through read-only checks."""

from __future__ import annotations

import argparse
import enum
import ipaddress
import os
import re
import sys
import textwrap
import urllib.parse
from dataclasses import dataclass
from pathlib import Path
from typing import TYPE_CHECKING

import httpx
import yaml

from qg_gitlab.api import GitLabError, HttpGitLab, integer, object_value, string
from qg_gitlab.compiler import (
    GENERATED_HEADER,
    RUNTIME_VERSION,
    compile_graph,
    configuration,
    execution_graphs,
    graph_digest,
    publishes_mr,
)
from quality_graph_core.graph import Graph
from quality_graph_core.workspace import read_lua_file

if TYPE_CHECKING:
    from collections.abc import Mapping, Sequence

    from quality_graph_core.provider import GeneratedProject
    from quality_graph_core.result import JsonValue

MINIMUM_SERVER_VERSION = (18, 4, 0)
MAINTAINER_ACCESS = 40
NOT_FOUND_STATUS = 404
OPERATOR_VARIABLE = "QG_GITLAB_DOCTOR_TOKEN"
DECLARATION_FILE = "qg.yaml"
MANIFEST_PATH = ".qg/gitlab.json"
PUBLISHER_PATH = ".qg/gitlab-publisher.yml"
SERVICE_CI_PATH = ".gitlab-ci.yml"
ADMITTED_FILES = frozenset(
    {
        DECLARATION_FILE,
        MANIFEST_PATH,
        PUBLISHER_PATH,
        ".gitlab-ci.yml",
        ".qg/gitlab-ci.yml",
    }
)
REF_RE = re.compile(r"^[0-9a-fA-F]{40,64}$")
PUBLISH_COMMAND = ["qg-gitlab publish"]
RUNTIME_PIN = f"quality-graph-gitlab=={RUNTIME_VERSION}"
RUNNER_ATTESTATION = "runner-isolation"
CONTROL_ATTESTATION = "secret-controls"
ALL_ATTESTATIONS = frozenset({RUNNER_ATTESTATION, CONTROL_ATTESTATION})
EXIT_BLOCKED = 1
EXIT_UNKNOWN = 2
DETAIL_LIMIT = 300
VERSION_RE = re.compile(r"^(\d+)\.(\d+)\.(\d+)")
OVERRIDE_ROLES = {0: "no_one_allowed", 30: "developer", 40: "maintainer", 50: "owner"}
READ_FAILURES = (
    GitLabError,
    httpx.HTTPError,
    OSError,
    TypeError,
    ValueError,
    yaml.YAMLError,
)

RE_DECLARATION = (
    "Run the doctor from a trusted checkout of the consumer repository whose reviewed "
    f"{DECLARATION_FILE} compiles with the installed provider version."
)
RE_DECLARATION_PUBLISHER = (
    "Set publisher-user-id in the declaration to the numeric ID of the dedicated publisher account."
)
RE_DECLARATION_PUBLICATION = (
    "The doctor is a publisher preflight; declare presentation: gitlab-mr for the merge-request "
    "flow before configuring a publisher."
)
RE_OPERATOR_LOGIN = (
    "Create a short-lived personal access token with api scope for a trusted operator account and "
    "export it in the named environment variable; never use CI_JOB_TOKEN or the publisher token."
)
RE_ORIGIN = (
    "Use an HTTPS server-url, or a loopback laboratory host, so the operator token is never sent "
    "without transport security; the doctor ignores QG_GITLAB_INSECURE_HTTP_HOST."
)
RE_API_ORIGIN = (
    "Remove --api-url, or name the declared instance host with it. Without the override every "
    "read goes to the api-url declared by the trusted checkout, so the operator token reaches "
    "exactly one trusted peer; the flag is the only way to name a different one."
)
RE_IDENTITY = "GitLab answered with a different identity than requested; verify the numeric ID."
RE_READ = (
    "Rerun with a trusted operator token that has api scope and read access; verify the project "
    "number and the declared server URL."
)
RE_VERSION_MINIMUM = (
    "Upgrade to a currently maintained, fully patched release at or above 18.4, where the "
    "job-token reads required by the publisher acknowledgement protocol exist; rehearse the "
    "upgrade, required stops and restore on staging first."
)
RE_VERSION_PATCH = (
    "Pin the latest fully patched release of the maintained minor; initial .0 releases are not "
    "fully patched."
)
RE_VERSION_PARSE = (
    "Report the exact server version; the doctor cannot qualify a release it cannot parse."
)
RE_OPERATOR = (
    "The operator token was rejected; use a short-lived personal access token with api scope."
)
RE_PUBLISHER_USER = (
    "Point publisher-user-id at the numeric ID of a dedicated, active publisher account; the "
    "publisher additionally verifies its own /user identity on every run."
)
RE_BOT_ACCESS = (
    "Grant the publisher account effective Maintainer access to the consumer and service "
    "projects, and confirm the operator token can read project members."
)
RE_MERGE_CHECKS = (
    "Enable the 'Pipelines must succeed' merge check and disable 'Skipped pipelines are "
    "considered successful' in the consumer project settings."
)
RE_DEFAULT_BRANCH = (
    "Align the consumer project default branch with default-branch in the declaration, or update "
    "the declaration."
)
RE_BRANCH_PROTECTION = (
    "Protect the branch, allow push and merge only to Maintainers or above, and disable direct "
    "developer push and merge access."
)
RE_DEPLOYED = (
    "Commit the generated file to the protected branch from the same trusted revision, or rerun "
    "the doctor from a checkout of that revision."
)
RE_VARIABLES_OVERRIDE = (
    "Set the service project's minimum pipeline variable override role to 'No one allowed' so "
    "trigger or schedule variables cannot alter the publisher environment."
)
RE_SHARED_RUNNERS = (
    "Disable shared runners for the service project; the publisher must run only on its "
    "dedicated protected runner."
)
RE_PUBLISHER_CONTENT = (
    "Deploy exactly the generated publisher file as the service project CI; the publisher must "
    "not check out the consumer, cache state or run an unpinned image."
)
RE_PROJECTS_DISTINCT = (
    "The publisher service project must be a separate project from the consumer it publishes."
)
RE_CONSUMER_RUNNERS = (
    "Register or enable the execution runner for the consumer project so quality pipelines can "
    "start; this diagnostic does not gate the publisher."
)


class Status(enum.StrEnum):
    """Report one capability outcome without coercion."""

    PASS = enum.auto()
    BLOCKED = "blocked"
    UNKNOWN = "unknown"


class Scope(enum.StrEnum):
    """Separate publisher capabilities from execution-only diagnostics."""

    PUBLICATION = "publication"
    EXECUTION = "execution"


@dataclass(frozen=True)
class Check:
    """Describe one preflight capability with its operator remediation."""

    capability: str
    status: Status
    detail: str
    remediation: str = ""
    scope: Scope = Scope.PUBLICATION


@dataclass(frozen=True)
class Report:
    """Carry the complete read-only preflight result without secrets."""

    server_url: str
    api_url: str
    summary: tuple[tuple[str, str], ...]
    checks: tuple[Check, ...]


@dataclass(frozen=True)
class Options:
    """Collect the explicit operator inputs for one preflight run."""

    root: Path
    consumer_project: int
    service_project: int
    token_environment: str
    api_url: str | None
    attestations: frozenset[str]


@dataclass(frozen=True)
class Plan:
    """Bind the trusted local declaration to the deployed publisher identity."""

    graph: Graph
    settings: Mapping[str, JsonValue]
    generated: GeneratedProject
    publisher_user_id: int


def main(
    arguments: Sequence[str] | None = None, *, transport: httpx.BaseTransport | None = None
) -> int:
    """Run the read-only preflight and report a fail-closed exit code."""
    args = _parser().parse_args(arguments)
    attestations = frozenset(
        marker
        for marker, enabled in (
            (RUNNER_ATTESTATION, args.attest_runner_isolation),
            (CONTROL_ATTESTATION, args.attest_secret_controls),
        )
        if enabled
    )
    options = Options(
        args.root,
        args.consumer_project,
        args.service_project,
        args.token_env,
        args.api_url,
        attestations,
    )
    report = _run(options, transport)
    sys.stdout.write(render(report))
    sys.stdout.flush()
    return exit_code(report)


def _parser() -> argparse.ArgumentParser:
    """Build the doctor argument surface owned by the GitLab provider."""
    result = argparse.ArgumentParser(
        prog="qg doctor --provider gitlab",
        description="Read-only fail-closed preflight of the trusted GitLab publisher deployment",
    )
    result.add_argument(
        "--root", type=Path, default=Path.cwd(), help="trusted consumer checkout root"
    )
    result.add_argument(
        "--consumer-project", type=int, required=True, help="numeric consumer project ID"
    )
    result.add_argument(
        "--service-project", type=int, required=True, help="numeric publisher service project ID"
    )
    result.add_argument(
        "--token-env",
        default=OPERATOR_VARIABLE,
        help="environment variable holding the short-lived operator token",
    )
    result.add_argument(
        "--api-url",
        help=(
            "explicitly trusted API origin; defaults to the declared api-url or server-url, and "
            "overrides the declared value only with an explicit operator flag"
        ),
    )
    result.add_argument(
        "--attest-runner-isolation",
        action="store_true",
        help="attest that the publisher runner is dedicated, protected and isolated",
    )
    result.add_argument(
        "--attest-secret-controls",
        action="store_true",
        help="attest that the publisher variables are masked, protected and rotating",
    )
    return result


def _run(options: Options, transport: httpx.BaseTransport | None) -> Report:
    """Resolve every trusted input, then run the read-only capability checks."""
    resolved = _plan(options)
    if not isinstance(resolved, Plan):
        return _early_report("-", "-", "not qualified", resolved)
    plan = resolved
    server = _canonical(string(plan.settings["server-url"], "server URL"))
    # The connection is made to the canonical origin, so the host this function decides to trust,
    # the host the certificate is validated against, and the host named in the report are one and
    # the same string: no userinfo, port alias, letter case or trailing dot can move the operator
    # token to a peer that was never named.
    api_url = _canonical(_effective_api_url(options, plan))
    declaration = _declaration_label(plan)
    token = os.environ.get(options.token_environment, "")
    if not token:
        return _early_report(
            server,
            api_url,
            declaration,
            _blocked(
                "operator-token",
                f"no token is set in {options.token_environment}",
                RE_OPERATOR_LOGIN,
            ),
        )
    origin = _origin_problem(server, api_url)
    if origin is not None:
        return _early_report(
            server, api_url, declaration, _blocked("api-origin", origin, RE_ORIGIN)
        )
    if options.api_url is not None and _host(api_url) != _host(server):
        return _early_report(
            server,
            api_url,
            declaration,
            _blocked(
                "api-origin",
                f"--api-url {api_url} would send the operator token to {_host(api_url)}, which "
                f"is not the declared instance host {_host(server)}",
                RE_API_ORIGIN,
            ),
        )
    try:
        # The connection uses the canonical origins, so the host this decision was made about is the
        # host the operator token is sent to, with no userinfo, port alias, case or trailing dot
        # left to redirect it.
        with HttpGitLab(server, token, api_url=api_url, transport=transport) as api:
            return Preflight(api, plan, options).report()
    except ValueError as error:
        return _early_report(
            server, api_url, declaration, _blocked("api-origin", _describe(error), RE_ORIGIN)
        )


def _plan(options: Options) -> Plan | Check:
    """Load and validate the trusted local declaration for a publisher preflight."""
    try:
        graph = Graph.from_yaml(
            (options.root / DECLARATION_FILE).read_text(),
            lambda path: read_lua_file(options.root, path),
        )
        settings = configuration(graph)
        flows = execution_graphs(graph)
        publishes = any(
            event == "pull-request" and publishes_mr(graph, flow_id)
            for flow_id, event, _graph in flows
        )
        if not publishes:
            return _blocked(
                "declaration-publication",
                "no merge-request flow declares gitlab-mr presentation",
                RE_DECLARATION_PUBLICATION,
            )
        if "publisher-user-id" not in settings:
            return _blocked(
                "declaration-publisher",
                "the declaration does not declare publisher-user-id",
                RE_DECLARATION_PUBLISHER,
            )
        generated = compile_graph(graph)
    except READ_FAILURES as error:
        return _blocked("declaration", _describe(error), RE_DECLARATION)
    publisher = integer(settings["publisher-user-id"], "publisher user ID")
    return Plan(graph, settings, generated, publisher)


def _effective_api_url(options: Options, plan: Plan) -> str:
    """Resolve the API origin the preflight would use for every read."""
    if options.api_url is not None:
        return options.api_url
    if "api-url" in plan.settings:
        return string(plan.settings["api-url"], "API URL")
    return f"{string(plan.settings['server-url'], 'server URL')}/api/v4"


def _origin_problem(server: str, api_url: str | None) -> str | None:
    """
    Reject any origin the preflight would not trust with the operator token.

    A reported URL has its userinfo removed, so an override that carries a password cannot leak it
    into the report, and the host is canonicalized so a trailing dot or mixed case cannot turn one
    host into two different security decisions.
    """
    for value in (server, api_url):
        if value is None or value == "-":
            continue
        parsed = httpx.URL(value)
        host = _host(value)
        try:
            loopback = ipaddress.ip_address(host).is_loopback
        except ValueError:
            loopback = host == "localhost"
        if parsed.scheme != "https" and not loopback:
            return f"{_display(value)} does not use HTTPS or a loopback host"
    return None


def _display(value: str) -> str:
    """
    Render one URL for the report without the userinfo it may carry.

    The token is sent to the host the client connects to, never to a username written into the URL,
    so the report drops userinfo: an operator can read back the destination without the report ever
    echoing a credential that was pasted into the override.
    """
    parsed = httpx.URL(value)
    return str(parsed.copy_with(username=None, password=None, query=None, fragment=None))


def _canonical(value: str) -> str:
    """
    Rewrite one validated URL to the exact origin the client will connect to.

    Credentials are dropped and the host is casefolded with any trailing dot removed, so the host
    the trust decision was made about, the host the certificate is validated against, and the host
    the report names are one and the same string. The port is kept exactly as declared, because a
    port is part of the peer an operator chose to reach.
    """
    parsed = urllib.parse.urlsplit(value)
    host = _host(value)
    if ":" in host:
        host = f"[{host}]"
    netloc = f"{host}:{parsed.port}" if parsed.port is not None else host
    rebuilt = urllib.parse.urlunsplit((parsed.scheme, netloc, parsed.path, "", ""))
    return rebuilt.rstrip("/")


def _host(value: str) -> str:
    """
    Render the host one URL would carry the operator token to.

    The token authenticates the operator to one peer, so the identity that matters is the host the
    client actually connects to. Credentials, ports, letter casing and trailing dots are normalized
    away, because a client cannot pin a name different from the peer it reached and the peer
    presents one certificate for that host. Scheme is not compared, so a loopback laboratory host
    stays usable; transport security itself is qualified separately by ``_origin_problem``.
    """
    return (httpx.URL(value).host or "").rstrip(".").casefold()


def _early_report(server: str, api_url: str, declaration: str, check: Check) -> Report:
    """
    Report one blocking capability without contacting the instance.

    Every early report names the effective API URL, because an operator who typed an override must
    be able to read back exactly where the operator token would have gone.
    """
    return Report(
        server,
        _display(api_url),
        (
            ("server version", "not reported"),
            ("consumer project", "not reported"),
            ("service project", "not reported"),
            ("publisher bot", "not reported"),
            ("operator", "not reported"),
            ("declaration", declaration),
        ),
        (check,),
    )


def _blocked(capability: str, detail: str, remediation: str) -> Check:
    """Report one capability that cannot pass in its current state."""
    return Check(capability, Status.BLOCKED, detail, remediation)


def _prerequisite(capability: str, prerequisite: str) -> Check:
    """Report one capability that could not run because a prerequisite failed."""
    return Check(
        capability,
        Status.BLOCKED,
        f"could not be verified because {prerequisite} did not pass",
        f"Resolve {prerequisite} first, then rerun the preflight.",
    )


def _describe(error: BaseException) -> str:
    """Bound any failure detail without credentials or response bodies."""
    return str(error)[:DETAIL_LIMIT]


def _parse_version(raw: str) -> tuple[int, int, int] | None:
    """Extract the numeric release triple from one server version string."""
    match = VERSION_RE.match(raw)
    if match is None:
        return None
    return int(match[1]), int(match[2]), int(match[3])


def _override_role(value: JsonValue) -> str | None:
    """Normalize the pipeline variable override role without coercion."""
    if isinstance(value, str) and value:
        return value
    if isinstance(value, int) and not isinstance(value, bool):
        return OVERRIDE_ROLES.get(value)
    return None


def _string_field(document: Mapping[str, JsonValue] | None, key: str) -> str | None:
    """Read one string field without treating missing data as a value."""
    if document is None:
        return None
    value = document.get(key)
    return value if isinstance(value, str) else None


def _project_label(document: Mapping[str, JsonValue] | None, project: int) -> str:
    """Render one project identity for the report header."""
    name = _string_field(document, "path_with_namespace")
    return f"{project} ({name})" if name else f"{project} (name unavailable)"


def _tags(settings: Mapping[str, JsonValue], key: str) -> str:
    """Render one declared tag list for operator remediation text."""
    value = settings.get(key)
    if not isinstance(value, list):
        return "unset"
    tags = tuple(tag for tag in value if isinstance(tag, str))
    if len(tags) != len(value):
        return "unset"
    return ", ".join(tags)


def _generated_ci_problem(api: HttpGitLab, project: int, sha: str | None, path: str) -> str | None:
    """Verify a direct, unconditional local include at the protected revision."""
    if path == SERVICE_CI_PATH:
        return None
    if sha is None:
        return "consumer branch revision is unverified"
    try:
        root = yaml.safe_load(api.download(_raw_path(project, SERVICE_CI_PATH, sha)))
    except READ_FAILURES:
        return "cannot read the protected consumer root CI file"
    if not isinstance(root, dict) or any(str(key).startswith("qg:") for key in root):
        return "invalid root CI or overlapping qg: jobs"
    includes = root.get("include")
    entries = includes if isinstance(includes, list) else [includes]
    if entries == [{"local": path}] or entries == [{"local": "/" + path}]:
        return None
    return f"verify a single unconditional local include of {path} in {SERVICE_CI_PATH}"


def _raw_path(project: int, path: str, sha: str) -> str:
    """
    Encode one repository file read pinned to an exact commit.

    Every read is pinned to a full commit SHA that this preflight read from a branch it already
    verified is protected, and to a compiler-owned path, so neither a branch name nor a chosen file
    path can move a comparison onto a different revision or file. A rejected read is reported by
    the check that asked for it, never as a match.
    """
    if REF_RE.fullmatch(sha) is None:
        message = f"{sha} is not a full commit SHA, so a file read cannot be pinned to it"
        raise ValueError(message)
    if path not in ADMITTED_FILES:
        message = f"{path} is not a Quality Graph generated file, so it is not read"
        raise ValueError(message)
    quoted = urllib.parse.quote(path, safe="")
    return f"/projects/{project}/repository/files/{quoted}/raw?ref={sha}"


def _level_problems(key: str, levels: object) -> list[str]:
    """List every access-rule weakness on one protection rule list."""
    if not isinstance(levels, list):
        return [f"{key} was not reported"]
    problems: list[str] = []
    for entry in levels:
        if not isinstance(entry, dict):
            problems.append(f"{key} reported an unusable rule")
            continue
        label = entry.get("access_level_description")
        description = label if isinstance(label, str) and label else "an unnamed rule"
        level = entry.get("access_level")
        # Level 0 means "no one allowed", which is the strictest rule, so it passes; any positive
        # level below Maintainer hands the branch to a role that must not reach it.
        if not isinstance(level, int) or isinstance(level, bool):
            problems.append(f"{key} reported {description} without a usable level")
        elif level == 0:
            continue
        elif level < MAINTAINER_ACCESS:
            problems.append(f"{key} includes {description} below Maintainer")
    return problems


def _protection_problems(value: Mapping[str, JsonValue]) -> list[str]:
    """List every protection weakness on one protected-branch document."""
    problems: list[str] = []
    if value.get("name") is not None and not isinstance(value.get("name"), str):
        problems.append("the protected branch name is not a string")
    force_push = value.get("allow_force_push")
    if force_push is None:
        problems.append("the force-push setting was not reported")
    elif force_push is not True and force_push is not False:
        problems.append("the force-push setting is not a boolean")
    elif force_push:
        problems.append("force push is not blocked for direct pushers")
    for key in ("push_access_levels", "merge_access_levels"):
        problems.extend(_level_problems(key, value.get(key)))
    if value.get("developers_can_push") or value.get("developers_can_merge"):
        problems.append("developer push or merge access is enabled")
    return problems


def _publisher_problems(value: object, settings: Mapping[str, JsonValue]) -> list[str]:
    """List every trust weakness in the deployed publisher pipeline."""
    if not isinstance(value, dict):
        return ["the deployed publisher configuration is not a mapping"]
    publish = value.get("publish")
    if not isinstance(publish, dict):
        return ["the deployed publisher job is missing"]
    problems: list[str] = []
    if "cache" in value or "cache" in publish:
        problems.append("a cache is configured")
    variables = publish.get("variables")
    if not isinstance(variables, dict) or variables.get("GIT_STRATEGY") != "none":
        problems.append("repository checkout is not disabled")
    if publish.get("script") != PUBLISH_COMMAND:
        problems.append("the script is not the pinned publish command")
    image = publish.get("image")
    if (
        not isinstance(image, str)
        or image.endswith(":latest")
        or (":" not in image and "@" not in image)
    ):
        problems.append("the image is not pinned to a tag or digest")
    before_script = publish.get("before_script")
    if not isinstance(before_script, list) or not any(
        isinstance(step, str) and RUNTIME_PIN in step for step in before_script
    ):
        problems.append(f"the runtime is not pinned to {RUNTIME_PIN}")
    if publish.get("tags") != settings.get("publisher-tags"):
        problems.append("the job tags do not match the declaration")
    return problems


def _projects_distinct(options: Options) -> Check:
    """Reject a service project that is the consumer itself."""
    if options.consumer_project == options.service_project:
        return _blocked(
            "projects-distinct",
            "the consumer and service projects are identical",
            RE_PROJECTS_DISTINCT,
        )
    return Check(
        "projects-distinct",
        Status.PASS,
        f"consumer {options.consumer_project} and service {options.service_project} differ",
    )


def render(report: Report) -> str:
    """Format one preflight report as operator-readable text without secrets."""
    lines = ["GitLab publisher preflight", ""]
    width = max((len(label) for label, _value in report.summary), default=0)
    lines.extend(f"{label:<{width}}  {value}" for label, value in report.summary)
    publication = tuple(check for check in report.checks if check.scope is Scope.PUBLICATION)
    execution = tuple(check for check in report.checks if check.scope is Scope.EXECUTION)
    lines.append("")
    lines.append("publication checks:")
    for check in publication:
        lines.extend(_check_lines(check))
    if execution:
        lines.append("")
        lines.append("execution-only diagnostics (never gate publication):")
        for check in execution:
            lines.extend(_check_lines(check))
    blocked = sum(1 for check in publication if check.status is Status.BLOCKED)
    unknown = sum(1 for check in publication if check.status is Status.UNKNOWN)
    lines.append("")
    lines.append(f"publication result: {blocked} blocked, {unknown} unknown")
    return "\n".join(lines) + "\n"


def _check_lines(check: Check) -> list[str]:
    """Format one capability with its status, detail and remediation."""
    prefix = f"  {check.status.value.upper():<7}  {check.capability:<30}  "
    lines = [f"{prefix}{check.detail}"]
    if check.remediation:
        indent = " " * len(prefix)
        wrapped = textwrap.wrap(
            check.remediation,
            width=100,
            initial_indent=f"{indent}remediation: ",
            subsequent_indent=indent,
        )
        lines.extend(wrapped)
    return lines


def exit_code(report: Report) -> int:
    """Fail closed: only fully passing publication checks exit successfully."""
    publication = tuple(check for check in report.checks if check.scope is Scope.PUBLICATION)
    if any(check.status is Status.BLOCKED for check in publication):
        return EXIT_BLOCKED
    if any(check.status is Status.UNKNOWN for check in publication):
        return EXIT_UNKNOWN
    return 0


def _declaration_label(plan: Plan) -> str:
    """Summarize the trusted declaration the preflight verifies against."""
    settings = plan.settings
    return " ".join(
        (
            f"branch={string(settings['default-branch'], 'default branch')}",
            f"ci-path={string(settings['ci-path'], 'CI path')}",
            f"runtime={RUNTIME_VERSION}",
            f"image={string(settings['image'], 'execution image')}",
            f"runner-tags={_tags(settings, 'runner-tags')}",
            f"publisher-tags={_tags(settings, 'publisher-tags')}",
        )
    )


class Preflight:
    """Accumulate independent read-only checks against one GitLab instance."""

    def __init__(self, api: HttpGitLab, plan: Plan, options: Options) -> None:
        """Bind the transport, trusted plan and explicit operator inputs."""
        self.api = api
        self.plan = plan
        self.options = options

    def report(self) -> Report:
        """Run every capability check in a stable operator-readable order."""
        version_check, version = self._server_version()
        operator_check, operator = self._operator()
        publisher_check, publisher = self._publisher_user()
        consumer_check, consumer = self._project("consumer-project", self.options.consumer_project)
        service_check, service = self._project("service-project", self.options.service_project)
        merge_check, default_branch_check = self._consumer_settings(consumer)
        override_check, shared_runners_check = self._service_settings(service)
        consumer_branch, consumer_sha = self._branch(
            "consumer-branch-protection",
            self.options.consumer_project,
            self._declared_branch(),
        )

        service_branch, service_sha = self._branch(
            "service-branch-protection",
            self.options.service_project,
            _string_field(service, "default_branch"),
        )
        # A check that did not pass hands back no revision, so a malformed branch document cannot
        # steer a later read: every file read is pinned to a commit this preflight verified at the
        # head of a protected branch, whatever the branch response claimed.
        consumer_sha = consumer_sha if consumer_branch.status is Status.PASS else None
        service_sha = service_sha if service_branch.status is Status.PASS else None
        ci_layout = _generated_ci_problem(
            self.api, self.options.consumer_project, consumer_sha, self._ci_path()
        )
        deployed_publisher, publisher_payload = self._publisher_deployed(service_sha, ci_layout)
        checks = (
            self._origin_check(),
            version_check,
            operator_check,
            _projects_distinct(self.options),
            consumer_check,
            service_check,
            publisher_check,
            self._bot_access("bot-access-consumer", self.options.consumer_project),
            self._bot_access("bot-access-service", self.options.service_project),
            merge_check,
            default_branch_check,
            override_check,
            shared_runners_check,
            consumer_branch,
            self._declaration_deployed("consumer-declaration-deployed", consumer_sha),
            (
                _blocked("consumer-ci-deployed", ci_layout, RE_DECLARATION)
                if ci_layout is not None
                else self._generated_deployed(
                    "consumer-ci-deployed",
                    consumer_sha,
                    self._ci_path(),
                    self._generated(self._ci_path()),
                )
            ),
            self._generated_deployed(
                "consumer-manifest-deployed",
                consumer_sha,
                MANIFEST_PATH,
                self._generated(MANIFEST_PATH),
            ),
            service_branch,
            deployed_publisher,
            self._publisher_content(publisher_payload),
            self._attested(
                "publisher-runner-isolation", RUNNER_ATTESTATION, self._runner_remediation()
            ),
            self._attested(
                "publisher-secret-controls", CONTROL_ATTESTATION, self._secret_remediation()
            ),
            self._consumer_runners(),
        )
        summary = (
            ("server URL", self.api.server_url),
            ("API URL", self.api.api_url),
            ("server version", version or "not reported"),
            ("consumer project", _project_label(consumer, self.options.consumer_project)),
            ("service project", _project_label(service, self.options.service_project)),
            ("publisher bot", publisher or "not reported"),
            ("operator", operator or "not reported"),
            ("declaration", self._declaration_label()),
        )
        return Report(self.api.server_url, self.api.api_url, summary, checks)

    def _origin_check(self) -> Check:
        """Report the effective API origin the preflight trusted."""
        return Check(
            "api-origin",
            Status.PASS,
            f"trusted HTTPS origin with API {self.api.api_url}",
        )

    def _server_version(self) -> tuple[Check, str | None]:
        """Qualify the server release against the acknowledgement protocol."""
        try:
            value = object_value(self.api.request("GET", "/version"), "version response")
            raw = string(value.get("version"), "server version")
        except READ_FAILURES as error:
            return _blocked("server-version", _describe(error), RE_READ), None
        minimum = ".".join(str(part) for part in MINIMUM_SERVER_VERSION)
        parsed = _parse_version(raw)
        if parsed is None:
            return _blocked(
                "server-version", f"{raw} is not a recognizable release", RE_VERSION_PARSE
            ), raw
        if parsed < MINIMUM_SERVER_VERSION:
            return _blocked("server-version", f"{raw} predates {minimum}", RE_VERSION_MINIMUM), raw
        if parsed[2] == 0:
            return _blocked(
                "server-version", f"{raw} is an initial .0 release", RE_VERSION_PATCH
            ), raw
        return Check("server-version", Status.PASS, f"{raw} is at or above {minimum}"), raw

    def _operator(self) -> tuple[Check, str | None]:
        """Identify the operator identity behind the short-lived token."""
        try:
            value = object_value(self.api.request("GET", "/user"), "operator")
            identity = integer(value.get("id"), "operator ID")
            name = string(value.get("username"), "operator username")
        except READ_FAILURES as error:
            return _blocked("operator", _describe(error), RE_OPERATOR), None
        label = f"{identity} ({name})"
        return Check("operator", Status.PASS, f"authenticated as {label}"), label

    def _publisher_user(self) -> tuple[Check, str | None]:
        """Confirm the declared publisher account exists and is active."""
        publisher = self.plan.publisher_user_id
        try:
            value = object_value(self.api.request("GET", f"/users/{publisher}"), "publisher user")
            identity = integer(value.get("id"), "publisher user ID")
            name = string(value.get("username"), "publisher username")
            state = string(value.get("state"), "publisher state")
        except READ_FAILURES as error:
            return _blocked("publisher-user", _describe(error), RE_PUBLISHER_USER), None
        label = f"{identity} ({name})"
        if identity != publisher:
            return _blocked(
                "publisher-user", f"GitLab returned user {identity} for {publisher}", RE_IDENTITY
            ), label
        if state != "active":
            return _blocked(
                "publisher-user", f"the publisher account is {state}", RE_PUBLISHER_USER
            ), label
        return Check("publisher-user", Status.PASS, f"{label} is active"), label

    def _project(self, capability: str, project: int) -> tuple[Check, dict[str, JsonValue] | None]:
        """Read one project document and confirm its numeric identity."""
        try:
            value = object_value(self.api.request("GET", f"/projects/{project}"), "project")
            identity = integer(value.get("id"), "project ID")
        except READ_FAILURES as error:
            return _blocked(capability, _describe(error), RE_READ), None
        if identity != project:
            return _blocked(
                capability,
                f"GitLab returned project {identity} for {project}",
                RE_IDENTITY,
            ), None
        return Check(
            capability,
            Status.PASS,
            _project_label(value, project),
        ), value

    def _bot_access(self, capability: str, project: int) -> Check:
        """Require effective Maintainer access for the publisher account."""
        publisher = self.plan.publisher_user_id
        try:
            member = object_value(
                self.api.request("GET", f"/projects/{project}/members/all/{publisher}"),
                "membership",
            )
            access = integer(member.get("access_level"), "access level")
        except GitLabError as error:
            if error.status in {403, 404}:
                return _blocked(
                    capability,
                    f"the publisher account has no effective access to project {project}",
                    RE_BOT_ACCESS,
                )
            return _blocked(capability, _describe(error), RE_READ)
        except READ_FAILURES as error:
            return _blocked(capability, _describe(error), RE_READ)
        if access < MAINTAINER_ACCESS:
            return _blocked(
                capability,
                f"effective access level {access} is below Maintainer",
                RE_BOT_ACCESS,
            )
        return Check(capability, Status.PASS, f"effective access level {access}")

    def _consumer_settings(self, project: Mapping[str, JsonValue] | None) -> tuple[Check, Check]:
        """Check the consumer merge policy and declared default branch."""
        if project is None:
            return (
                _prerequisite("consumer-merge-checks", "consumer-project"),
                _prerequisite("consumer-default-branch", "consumer-project"),
            )
        problems: list[str] = []
        required = project.get("only_allow_merge_if_pipeline_succeeds")
        if required is None:
            problems.append("the pipeline requirement was not reported")
        elif required is not True:
            problems.append("merging does not require a successful pipeline")
        skipped = project.get("allow_merge_on_skipped_pipeline")
        if skipped is None:
            problems.append("the skipped-pipeline setting was not reported")
        elif skipped:
            problems.append("skipped pipelines may satisfy the merge check")
        merge_check = (
            _blocked("consumer-merge-checks", "; ".join(problems), RE_MERGE_CHECKS)
            if problems
            else Check(
                "consumer-merge-checks",
                Status.PASS,
                "merging requires a successful pipeline",
            )
        )
        declared = self._declared_branch()
        default_branch = _string_field(project, "default_branch")
        branch_check = (
            Check("consumer-default-branch", Status.PASS, f"the default branch is {declared}")
            if default_branch == declared
            else _blocked(
                "consumer-default-branch",
                f"the project default branch is {default_branch or 'not reported'}",
                RE_DEFAULT_BRANCH,
            )
        )
        return merge_check, branch_check

    def _service_settings(self, project: Mapping[str, JsonValue] | None) -> tuple[Check, Check]:
        """Check the service project variable and runner policy."""
        if project is None:
            return (
                _prerequisite("service-variables-override", "service-project"),
                _prerequisite("service-shared-runners", "service-project"),
            )
        role = _override_role(project.get("ci_pipeline_variables_minimum_override_role"))
        override_check = (
            Check(
                "service-variables-override",
                Status.PASS,
                "no one may override pipeline variables",
            )
            if role == "no_one_allowed"
            else _blocked(
                "service-variables-override",
                f"the minimum override role is {role or 'not reported'}",
                RE_VARIABLES_OVERRIDE,
            )
        )
        shared = project.get("shared_runners_enabled")
        runners_check = (
            Check("service-shared-runners", Status.PASS, "shared runners are disabled")
            if shared is False
            else _blocked(
                "service-shared-runners",
                "shared runners are enabled" if shared else "the runner setting was not reported",
                RE_SHARED_RUNNERS,
            )
        )
        return override_check, runners_check

    def _branch(
        self, capability: str, project: int, branch: str | None
    ) -> tuple[Check, str | None]:
        """Verify branch protection and return its exact head commit."""
        if branch is None:
            return _prerequisite(capability, "service-project"), None
        quoted = urllib.parse.quote(branch, safe="")
        # GitLab reports the access rules for a protected branch only on the exact
        # /protected_branches/:name document; the /repository/branches/:name document this
        # preflight reads for the head commit does not carry them.
        try:
            protection = object_value(
                self.api.request("GET", f"/projects/{project}/protected_branches/{quoted}"),
                "protected branch",
            )
            value = object_value(
                self.api.request("GET", f"/projects/{project}/repository/branches/{quoted}"),
                "branch",
            )
            sha = string(
                object_value(value.get("commit"), "branch commit").get("id"),
                "branch commit SHA",
            )
        except GitLabError as error:
            # A 404 from the protection document means the branch carries no protection rules at
            # all, not that the read failed.
            unprotected = error.status == NOT_FOUND_STATUS
            return (
                _blocked(
                    capability,
                    f"branch {branch} is not protected" if unprotected else _describe(error),
                    RE_BRANCH_PROTECTION if unprotected else RE_READ,
                ),
                None,
            )
        except READ_FAILURES as error:
            return _blocked(capability, _describe(error), RE_READ), None
        problems = _protection_problems(protection)
        if value.get("protected") is not True:
            problems.append(f"branch {branch} is not protected")
        if REF_RE.fullmatch(sha) is None:
            problems.append(f"{sha} is not a full commit SHA, so no file read can be pinned to it")
        if problems:
            return _blocked(
                capability,
                f"branch {branch}: {'; '.join(problems)}",
                RE_BRANCH_PROTECTION,
            ), None
        return Check(
            capability,
            Status.PASS,
            f"branch {branch} is protected for Maintainers",
        ), sha

    def _declaration_deployed(self, capability: str, sha: str | None) -> Check:
        """
        Compare the deployed declaration with the trusted local declaration.

        The head SHA is re-qualified before any read: only a protected branch that reported a full
        commit SHA may pin a file read, so an unchecked revision can never be reported as a match.
        """
        project = self.options.consumer_project
        if sha is None or REF_RE.fullmatch(sha) is None:
            return _prerequisite(capability, "consumer-branch-protection")
        try:
            source = self.api.download(_raw_path(project, DECLARATION_FILE, sha)).decode()
            deployed = Graph.from_yaml(
                source,
                lambda path: self.api.download(_raw_path(project, path, sha)).decode(),
            )
        except READ_FAILURES as error:
            return _blocked(
                capability,
                f"{DECLARATION_FILE} could not be read: {_describe(error)}",
                RE_DEPLOYED,
            )
        if graph_digest(deployed) != graph_digest(self.plan.graph):
            return _blocked(
                capability,
                f"the deployed {DECLARATION_FILE} differs from the trusted local declaration",
                RE_DEPLOYED,
            )
        return Check(
            capability,
            Status.PASS,
            f"the deployed {DECLARATION_FILE} matches the trusted declaration digest",
        )

    def _generated_deployed(
        self, capability: str, sha: str | None, path: str, expected: str | None
    ) -> Check:
        """Compare one deployed generated file with the compiler output."""
        if sha is None or REF_RE.fullmatch(sha) is None:
            return _prerequisite(capability, "consumer-branch-protection")
        if expected is None:
            return _blocked(
                capability,
                f"the compiler did not generate {path}",
                RE_DECLARATION,
            )
        if path.endswith(".yml") and not expected.startswith(GENERATED_HEADER):
            return _blocked(
                capability,
                f"the generated {path} does not carry the Quality Graph overwrite marker",
                RE_DECLARATION,
            )
        try:
            deployed = self.api.download(
                _raw_path(self.options.consumer_project, path, sha)
            ).decode()
        except READ_FAILURES as error:
            return _blocked(
                capability, f"{path} could not be read: {_describe(error)}", RE_DEPLOYED
            )
        if deployed != expected:
            return _blocked(
                capability,
                f"the deployed {path} does not match the generated file",
                RE_DEPLOYED,
            )
        return Check(capability, Status.PASS, f"the deployed {path} matches the generated file")

    def _publisher_deployed(
        self, sha: str | None, unresolved: str | None
    ) -> tuple[Check, bytes | None]:
        """Read the deployed service CI and compare it with the generated publisher."""
        capability = "service-publisher-deployed"
        expected = self._generated(PUBLISHER_PATH)
        if unresolved is not None:
            return _blocked(capability, unresolved, RE_DECLARATION), None
        if sha is None or REF_RE.fullmatch(sha) is None:
            return _prerequisite(capability, "service-branch-protection"), None
        if expected is None:
            return _blocked(
                capability,
                f"the compiler did not generate {PUBLISHER_PATH}",
                RE_DECLARATION,
            ), None
        try:
            payload = self.api.download(
                _raw_path(self.options.service_project, SERVICE_CI_PATH, sha)
            )
            deployed = payload.decode()
        except READ_FAILURES as error:
            return (
                _blocked(
                    capability,
                    f"{SERVICE_CI_PATH} could not be read: {_describe(error)}",
                    RE_DEPLOYED,
                ),
                None,
            )
        if deployed != expected:
            return (
                _blocked(
                    capability,
                    f"the deployed {SERVICE_CI_PATH} does not match the generated publisher",
                    RE_DEPLOYED,
                ),
                payload,
            )
        return (
            Check(
                capability,
                Status.PASS,
                f"the deployed {SERVICE_CI_PATH} matches the generated publisher",
            ),
            payload,
        )

    def _publisher_content(self, payload: bytes | None) -> Check:
        """Assert the trust invariants of the deployed publisher pipeline."""
        capability = "publisher-content"
        if payload is None:
            return _prerequisite(capability, "service-publisher-deployed")
        try:
            value: object = yaml.safe_load(payload.decode())
        except (UnicodeDecodeError, yaml.YAMLError) as error:
            return _blocked(
                capability,
                f"the deployed publisher CI is not valid YAML: {error}",
                RE_PUBLISHER_CONTENT,
            )
        problems = _publisher_problems(value, self.plan.settings)
        if problems:
            return _blocked(capability, "; ".join(problems), RE_PUBLISHER_CONTENT)
        return Check(
            capability,
            Status.PASS,
            "checkout-free, serialized, pinned image and pinned runtime",
        )

    def _attested(self, capability: str, marker: str, remediation: str) -> Check:
        """Report one operator-attested control without silently passing it."""
        if marker in self.options.attestations:
            return Check(capability, Status.PASS, "attested by the operator")
        return Check(capability, Status.UNKNOWN, "not attested by the operator", remediation)

    def _runner_remediation(self) -> str:
        """Describe the runner controls the API cannot verify."""
        tags = _tags(self.plan.settings, "publisher-tags")
        return (
            "Confirm in the runner settings, then rerun with --attest-runner-isolation: the "
            f"publisher runner is enabled only for the service project, runs only on protected "
            f"refs, is locked to the project, is tagged exactly {tags}, shares those tags with no "
            "execution or shared runner, and has no host container socket."
        )

    def _secret_remediation(self) -> str:
        """Describe the secret controls the API cannot verify without exposing values."""
        return (
            "Confirm in the service project settings, then rerun with "
            "--attest-secret-controls: QG_GITLAB_TOKEN is masked, protected and short-lived with "
            f"a rotation plan; QG_GITLAB_PROJECTS is protected and lists exactly consumer project "
            f"{self.options.consumer_project}; any server or API URL override is protected; "
            "inherited group variables, schedules and other credentials were reviewed."
        )

    def _consumer_runners(self) -> Check:
        """Report an execution-only diagnostic about consumer runner availability."""
        capability = "consumer-runners"
        try:
            value = self.api.request("GET", f"/projects/{self.options.consumer_project}/runners")
        except READ_FAILURES as error:
            return Check(
                capability,
                Status.UNKNOWN,
                _describe(error),
                RE_CONSUMER_RUNNERS,
                Scope.EXECUTION,
            )
        if not isinstance(value, list) or not value:
            return Check(
                capability,
                Status.UNKNOWN,
                "no runner is enabled for the consumer project",
                RE_CONSUMER_RUNNERS,
                Scope.EXECUTION,
            )
        return Check(
            capability,
            Status.PASS,
            f"{len(value)} runner(s) are enabled",
            scope=Scope.EXECUTION,
        )

    def _generated(self, path: str) -> str | None:
        """Return one generated file for comparison with the deployed revision."""
        for item in self.plan.generated.files:
            if str(item.path) == path:
                return item.content
        return None

    def _declared_branch(self) -> str:
        """Return the declared protected default branch."""
        return string(self.plan.settings["default-branch"], "default branch")

    def _ci_path(self) -> str:
        """Return the declared generated CI path."""
        return string(self.plan.settings["ci-path"], "CI path")

    def _declaration_label(self) -> str:
        """Summarize the trusted declaration the preflight was verified against."""
        return _declaration_label(self.plan)
