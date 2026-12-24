"""
Manage the isolated real GitLab laboratory for one pinned CE and Runner pair.

The laboratory is parameterized by any release pair recorded in
``scripts.gitlab_versions``. Every container operation addresses a rendered Compose file
inside the ignored state directory rather than the checked-in definition, so two versions
can be qualified one after another without rewriting tracked files. The ``probe``
operation classifies private-project ``CI_JOB_TOKEN`` reads and writes a versioned
PASS/BLOCKED/UNKNOWN report that can be recorded per release.

Importing this module and parsing arguments perform no I/O: no container starts, no
registry is contacted and no credential is read until an operation is dispatched.
"""

from __future__ import annotations

import argparse
import json
import os
import platform
import secrets
import shutil
import subprocess
import sys
import tomllib
from datetime import UTC, datetime, timedelta
from functools import partial
from pathlib import Path
from typing import TYPE_CHECKING, Self, cast

import anyio
import httpx

if __package__ in ("", None):  # pragma: no cover - exercised by the Compose workflow
    # The laboratory is invoked as ``python scripts/gitlab_lab.py`` from a container, so the
    # repository root is not importable by default. Make the sibling probe modules reachable
    # without requiring callers to set PYTHONPATH.
    sys.path.insert(0, str(Path(__file__).resolve().parents[1]))

from scripts.gitlab_capability import (
    PASS,
    REMEDIFICATION,
    SUCCESS_STATUSES,
    UNKNOWN_VERDICT,
    Capability,
    ProbeResult,
    expectations_for,
    publisher_capabilities,
    read_capabilities,
    report,
    sentinel_capability,
)
from scripts.gitlab_compose import LAB_COMPOSE, compose_command, render
from scripts.gitlab_markers import probe_bodies, seeded_marker
from scripts.gitlab_versions import (
    CE_REPOSITORY,
    CURRENT_LAB_SERIES,
    RUNNER_REPOSITORY,
    GitLabRelease,
    ce_image,
    profile_releases,
    profiles,
    release,
    runner_image,
)

if TYPE_CHECKING:
    from collections.abc import Callable, Sequence

    from quality_graph_core.result import JsonValue

ROOT = Path(__file__).resolve().parents[1]
LAB = ROOT / "tests/gitlab"
STATE = LAB / ".state"
DEFAULT_PORT = 8929
INTERNAL_SERVER = "http://gitlab:8929"
SENTINEL_VARIABLE = "QG_LAB_SENTINEL"
SENTINEL_VALUE = "overridable"
BOOTSTRAP = (
    "u = User.find_by_username!('root'); "
    "t = u.personal_access_tokens.find_or_initialize_by(name: 'qg-lab-bootstrap'); "
    "t.scopes = ['api']; t.expires_at = 30.days.from_now; "
    "t.set_token(File.read('/run/secrets/admin_token').strip); "
    "t.save!; puts 'Quality Graph lab administration initialized'"
)


def run(arguments: Sequence[str], *, data: bytes | None = None) -> bytes:
    """Execute an argv command without exposing its captured output."""
    result = anyio.run(partial(anyio.run_process, arguments, input=data, cwd=ROOT))
    return result.stdout


def compose(*arguments: str) -> bytes:
    """
    Address one rendered laboratory file in the configured Docker context.

    The addressed file comes from :func:`active_definition`, which :func:`pin` rendered
    for exactly one CE and Runner pair. The checked-in definition is a template and is
    only used directly when nothing has been pinned yet.
    """
    binary = shutil.which("docker-compose")
    if binary is None:
        message = "docker-compose is required for the real GitLab laboratory"
        raise RuntimeError(message)
    return run(compose_command(binary, docker_context(), active_definition(), *arguments))


def docker_context() -> str:
    """Name the only Docker context a laboratory run is allowed to touch."""
    return os.environ.get("QG_GITLAB_DOCKER_CONTEXT", "colima-qg-gitlab")


def pin(
    requested: str,
    digests: dict[str, str],
    *,
    port: int | None = None,
) -> GitLabRelease:
    """
    Render one release pair and remember it as the active laboratory pin.

    The active pin is persisted so that ``seed``, ``probe``, ``status`` and ``down``
    address the same rendered definition that ``up`` started, without the operator
    repeating the version, and so that seeded state can never be mistaken for the state
    of a different GitLab minor.
    """
    pinned = release(requested)
    resolved = resolve_port(pinned, port)
    destination = definition_path(pinned)
    render(LAB_COMPOSE, destination, pinned, digests, port=resolved)
    write_state(
        STATE / "pin.json",
        {
            "series": pinned.series,
            "ce_version": pinned.ce_version,
            "runner_version": pinned.runner_version,
            "definition": _display_path(destination),
            "port": resolved,
            "images": [ce_image(pinned, digests), runner_image(pinned, digests)],
        },
    )
    return pinned


def resolve_port(pinned: GitLabRelease, requested: int | None) -> int:
    """
    Choose the host loopback port for one rendered definition.

    The pair that the checked-in template already carries keeps the documented default
    port, so existing documentation, seeded state and the slow scenarios stay valid. Any
    other pair receives a deterministic port derived from its full series, so a second
    laboratory version cannot silently collide with a running one.
    """
    if requested is not None:
        return requested
    if pinned.lab_ce_digest and pinned.lab_runner_digest:
        return DEFAULT_PORT
    major, minor = (int(part) for part in pinned.series.split("."))
    return DEFAULT_PORT + major * 100 + minor


def definition_path(pinned: GitLabRelease) -> Path:
    """Name the rendered definition file for one release pair."""
    return STATE / "definitions" / f"gitlab-{pinned.ce_version}.yml"


def active_pin() -> dict[str, object]:
    """Report which release pair the laboratory is currently pinned to."""
    path = STATE / "pin.json"
    if not path.is_file():
        return {"port": DEFAULT_PORT}
    recorded = json.loads(path.read_text())
    return recorded if isinstance(recorded, dict) else {"port": DEFAULT_PORT}


def _display_path(path: Path) -> str:
    """Show a laboratory path relative to the repository when it lives inside it."""
    try:
        return str(path.relative_to(ROOT))
    except ValueError:
        return str(path)


def active_definition() -> Path:
    """Return the rendered definition that container operations must address."""
    recorded = active_pin().get("definition")
    if isinstance(recorded, str) and (ROOT / recorded).is_file():
        return ROOT / recorded
    return LAB_COMPOSE


def _active_series() -> str:
    """
    Report the series that the active pin rendered, defaulting to the current lab.

    Nothing is pinned in a fresh checkout, and the checked-in definition is exactly that
    current pair, so the default is a recorded version rather than a guess.
    """
    recorded = active_pin().get("series")
    return recorded if isinstance(recorded, str) and recorded else CURRENT_LAB_SERIES


def active_port() -> int:
    """Report the host loopback port that the active laboratory listens on."""
    port = active_pin().get("port")
    return port if isinstance(port, int) and not isinstance(port, bool) else DEFAULT_PORT


def active_server() -> str:
    """Report the host API origin of the active laboratory."""
    return f"http://127.0.0.1:{active_port()}"


def write_state(path: Path, value: object) -> None:
    """Persist one laboratory artifact with private permissions."""
    path.parent.mkdir(parents=True, exist_ok=True, mode=0o700)
    path.write_text(json.dumps(value, indent=2, sort_keys=True) + "\n")
    path.chmod(0o600)


def prepare() -> None:
    """Create local credentials only when absent."""
    STATE.mkdir(mode=0o700, parents=True, exist_ok=True)
    for name in ("root-password", "admin-token"):
        path = STATE / name
        if not path.exists():
            with os.fdopen(
                os.open(path, os.O_WRONLY | os.O_CREAT | os.O_EXCL, 0o600), "w"
            ) as output:
                output.write(secrets.token_urlsafe(36))


class ProbeClient:
    """
    Read a private project with nothing but one ``CI_JOB_TOKEN`` value.

    The capability under test is what a job token can see, so this client carries no
    administrator credential at all. Reusing :class:`LabClient` would attach the lab
    bootstrap token to every probe, and an administrator reading a private project is
    indistinguishable from a job token that was never able to. The response body is used
    only to decide whether the expected marker came back; it is never returned, logged or
    persisted.
    """

    def __init__(self, job_token: str) -> None:
        """Bind one captured job token to one laboratory API origin."""
        self.client = httpx.Client(
            base_url=f"{active_server()}/api/v4",
            headers={"JOB-TOKEN": job_token},
            timeout=30,
            trust_env=False,
        )

    def __enter__(self) -> Self:
        """Support the probe context manager."""
        return self

    def __exit__(self, *exception: object) -> None:
        """Release the probe connection."""
        self.client.close()

    def located(
        self,
        name: str,
        read: str,
        path: str,
        *,
        expected: str = "",
    ) -> tuple[int | None, ProbeResult]:
        """
        Locate a seeded resource through the job token, reporting refusal as a result.

        Listing the probe merge request and issue is itself one of the job-token reads
        that the gate performs, so it cannot be delegated to the seeding client: a
        resource that only an administrator can list proves nothing about the job token.
        A refusal here is therefore the negative finding, reported rather than raised.
        When the listing itself carries the expected marker it is also the positive
        evidence, so the same observation is never lost by requiring a second read.
        Only the leading identity is kept; no listed content is returned.
        """
        try:
            response = self.client.get(path)
        except httpx.HTTPError:
            return None, ProbeResult.missing(name, read)
        outcome = ProbeResult.observed_response(
            name, read, response.status_code, response.text, expected
        )
        listed = response.json() if response.status_code in SUCCESS_STATUSES else None
        if not isinstance(listed, list) or not listed or not isinstance(listed[0], dict):
            return None, outcome
        return identity(listed[0]), outcome

    def outcome(
        self,
        name: str,
        read: str,
        path: str,
        *,
        expected: str = "",
    ) -> ProbeResult:
        """
        Perform one capability probe and record only its status and payload state.

        A transport failure becomes an inconclusive observation instead of an exception,
        so one unreachable read cannot hide the results of the others.
        """
        try:
            response = self.client.get(path)
        except httpx.HTTPError:
            return ProbeResult.missing(name, read)
        return ProbeResult.observed_response(
            name, read, response.status_code, response.text, expected
        )

    def paged_outcomes(
        self,
        path: str,
        *,
        expected: str = "",
        pages: int = 3,
    ) -> tuple[ProbeResult, ...]:
        """
        Probe every page of a paginated read rather than only its first page.

        Pagination is part of the capability under test: the acknowledgement gate walks
        all notes pages, so a first page that succeeds in front of a later page that is
        refused is not a usable capability. Every page is recorded separately so the
        report shows where the read stopped.
        """
        separator = "&" if "?" in path else "?"
        return tuple(
            self.outcome(
                f"page-{page}",
                "notes",
                f"{path}{separator}per_page=20&page={page}",
                expected=expected,
            )
            for page in range(1, pages + 1)
        )


class LabClient:
    """Seed disposable projects through the real GitLab REST interface."""

    def __init__(self, source: GitLabRelease | Path | None = None) -> None:
        """
        Bind exactly one recorded credential to the actively pinned laboratory.

        ``LabClient()`` speaks for the lab-only bootstrap administrator, so seeding and
        e2e bookkeeping need no explicit release: the dialect comes from the active pin,
        exactly like the port the API is addressed on. Passing one explicit
        :class:`GitLabRelease` preserves that path for callers that already resolved
        one (``seed``), and passing a :class:`Path` binds the credential recorded in
        that file instead of the bootstrap token, so a reporter exercises only the
        access level its token carries and never the administrator's.
        """
        if isinstance(source, GitLabRelease):
            self.pinned = source
        else:
            self.pinned = release(_active_series())
        token = source if isinstance(source, Path) else STATE / "admin-token"
        self.client = httpx.Client(
            base_url=f"{active_server()}/api/v4",
            headers={"PRIVATE-TOKEN": token.read_text().strip()},
            timeout=60,
            trust_env=False,
        )

    def __enter__(self) -> Self:
        """Support the seeding context manager without opening anything early."""
        return self

    def __exit__(self, *exception: object) -> None:
        """Release the seeding connection."""
        self.client.close()

    def request(
        self,
        method: str,
        path: str,
        data: dict[str, JsonValue] | None = None,
    ) -> JsonValue:
        """Decode one successful lab API response."""
        response = self.client.request(method, path, json=data)
        response.raise_for_status()
        return cast("JsonValue", response.json())

    def project(self, path: str, namespace: int, *, visibility: str = "public") -> int:
        """Find or create an isolated seeded project with an explicit visibility."""
        existing = self.request("GET", f"/groups/{namespace}/projects?per_page=100")
        if isinstance(existing, list):
            for value in existing:
                if isinstance(value, dict) and value.get("path") == path:
                    return identity(value)
        return identity(
            self.request(
                "POST",
                "/projects",
                {
                    "name": path,
                    "path": path,
                    "namespace_id": namespace,
                    "visibility": visibility,
                    "initialize_with_readme": True,
                    "default_branch": "main",
                },
            )
        )

    def group(self, path: str, parent: int | None = None) -> int:
        """Find or create one namespace below the laboratory group."""
        existing = self.request("GET", f"/groups?search={path}&per_page=100")
        if isinstance(existing, list):
            for value in existing:
                if (
                    isinstance(value, dict)
                    and value.get("path") == path
                    and value.get("parent_id") == parent
                ):
                    return identity(value)
        return identity(
            self.request(
                "POST",
                "/groups",
                {
                    "name": path,
                    "path": path,
                    "parent_id": parent,
                    "visibility": "public",
                },
            )
        )

    def runner(self, project: int, name: str, *, protected: bool) -> None:
        """
        Register an isolated Docker executor for exactly one project.

        Releases recorded before the current runner-creation API (``POST /user/runners``
        with ``access_level``) register through the legacy ``POST /runners`` endpoint
        with the project registration token, because that is the registration path the
        pinned CE documents. Both paths write the same isolated, project-scoped
        executor configuration; only the request dialect differs.
        """
        path = STATE / f"{name}.toml"
        if not path.exists():
            if self.pinned.legacy_runner_registration:
                details = self.request("GET", f"/projects/{project}")
                registration_token = (
                    details.get("runners_token") if isinstance(details, dict) else None
                )
                if not isinstance(registration_token, str) or not registration_token:
                    message = "GitLab did not return the project runner registration token"
                    raise TypeError(message)
                result = self.request(
                    "POST",
                    "/runners",
                    {
                        "token": registration_token,
                        "description": name,
                        "tag_list": name,
                        "run_untagged": False,
                        "locked": False,
                    },
                )
            else:
                result = self.request(
                    "POST",
                    "/user/runners",
                    {
                        "runner_type": "project_type",
                        "project_id": project,
                        "description": name,
                        "tag_list": [name],
                        "run_untagged": False,
                        "access_level": "ref_protected" if protected else "not_protected",
                    },
                )
            token = result.get("token") if isinstance(result, dict) else None
            if not isinstance(token, str):
                message = "GitLab did not return a runner authentication token"
                raise TypeError(message)
            source = "\n".join(
                (
                    "concurrent = 2",
                    "check_interval = 1",
                    "[[runners]]",
                    f"name = {json.dumps(name)}",
                    f"url = {json.dumps(INTERNAL_SERVER)}",
                    f"token = {json.dumps(token)}",
                    'executor = "docker"',
                    "[runners.docker]",
                    'image = "python:3.12-slim"',
                    "privileged = false",
                    'volumes = ["/cache"]',
                    'network_mode = "qg-gitlab-lab"',
                    'pull_policy = "if-not-present"',
                    "",
                )
            )
            with os.fdopen(
                os.open(path, os.O_WRONLY | os.O_CREAT | os.O_EXCL, 0o600), "w"
            ) as output:
                output.write(source)
        service = "publisher-runner" if protected else "execution-runner"
        compose("--profile", "runners", "up", "-d", service)
        try:
            installed = compose("exec", "-T", service, "cat", "/etc/gitlab-runner/config.toml")
        except subprocess.CalledProcessError:
            installed = b""
        if installed != path.read_bytes():
            compose("cp", str(path), f"{service}:/etc/gitlab-runner/config.toml")
            compose("restart", service)

    def user(self, name: str) -> int:
        """Create a local test account without email delivery."""
        users = self.request("GET", f"/users?username={name}")
        if isinstance(users, list) and users:
            return identity(users[0])
        return identity(
            self.request(
                "POST",
                "/users",
                {
                    "username": name,
                    "name": name,
                    "email": f"{name}@example.test",
                    "password": secrets.token_urlsafe(36),
                    "skip_confirmation": True,
                },
            )
        )

    def member(self, project: int, user: int, access: int) -> None:
        """Grant only the intended test-project role to an account."""
        members = self.request("GET", f"/projects/{project}/members/all")
        if isinstance(members, list) and any(
            isinstance(member, dict) and member.get("id") == user for member in members
        ):
            return
        self.request(
            "POST", f"/projects/{project}/members", {"user_id": user, "access_level": access}
        )

    def token(self, user: int, name: str) -> Path:
        """Persist a lab-only token privately instead of exposing it in logs."""
        path = STATE / name
        if not path.exists():
            result = self.request(
                "POST",
                f"/users/{user}/personal_access_tokens",
                {
                    "name": name,
                    "scopes": ["api"],
                    "expires_at": (datetime.now(UTC) + timedelta(days=30)).date().isoformat(),
                },
            )
            token = result.get("token") if isinstance(result, dict) else None
            if not isinstance(token, str):
                message = "GitLab did not return a test authentication token"
                raise TypeError(message)
            with os.fdopen(
                os.open(path, os.O_WRONLY | os.O_CREAT | os.O_EXCL, 0o600), "w"
            ) as output:
                output.write(token)
        return path

    def variables(self, project: int, values: dict[str, str], *, protected: bool) -> None:
        """Set a project's explicit integration-test variables idempotently."""
        existing = self.request("GET", f"/projects/{project}/variables")
        names = (
            {str(item.get("key")) for item in existing if isinstance(item, dict)}
            if isinstance(existing, list)
            else set()
        )
        for name, value in values.items():
            endpoint = f"/projects/{project}/variables"
            self.request(
                "PUT" if name in names else "POST",
                f"{endpoint}/{name}" if name in names else endpoint,
                {
                    "key": name,
                    "value": value,
                    "protected": protected,
                    "masked": name == "QG_GITLAB_TOKEN",
                },
            )

    def webhook(self, consumer: int, publisher: int) -> None:
        """Connect consumer job/MR/note events to the protected publisher ref."""
        triggers = self.request("GET", f"/projects/{publisher}/triggers")
        trigger = (
            next(
                (
                    item
                    for item in triggers
                    if isinstance(item, dict) and item.get("description") == "qg-lab-probe"
                ),
                None,
            )
            if isinstance(triggers, list)
            else None
        )
        if trigger is None:
            created = self.request(
                "POST", f"/projects/{publisher}/triggers", {"description": "qg-lab-probe"}
            )
            trigger = created if isinstance(created, dict) else None
        token = trigger.get("token") if isinstance(trigger, dict) else None
        if not isinstance(token, str):
            message = "GitLab did not return a pipeline trigger token"
            raise TypeError(message)
        hooks = self.request("GET", f"/projects/{consumer}/hooks")
        if not hooks:
            self.request(
                "POST",
                f"/projects/{consumer}/hooks",
                {
                    "url": (
                        f"{INTERNAL_SERVER}/api/v4/projects/{publisher}/ref/main/trigger/pipeline"
                        f"?token={token}"
                    ),
                    "job_events": True,
                    "merge_requests_events": True,
                    "note_events": True,
                    "push_events": False,
                },
            )


def _probe_namespace(client: LabClient, team: int) -> dict[str, int]:
    """
    Create the private projects that the job-token probes require.

    Private visibility is the point: anonymous reads of a public project prove nothing
    about a private project, and the acknowledgement protocol only ever reads private
    consumer merge requests. ``probe-negative`` carries no Quality Graph configuration, so
    a publisher trigger can never reach it even if a laboratory host is misconfigured.
    """
    negative = client.project("probe-negative", team, visibility="private")
    positive = client.project("probe-positive", team, visibility="private")
    _seed_probe_notes(client, negative)
    _seed_probe_notes(client, positive)
    return {"probe_project": negative, "probe_positive": positive}


def _seed_probe_notes(client: LabClient, project: int) -> None:
    """
    Write one marker-bearing note from the bootstrap identity.

    The note gives a later probe a known payload to look for. It is written through the
    same REST read path that the probe exercises, so the probe measures whether a job
    token can read a note that exists, not whether a note was created.
    """
    existing = client.request("GET", f"/projects/{project}/issues?per_page=100")
    issue = existing[0] if isinstance(existing, list) and existing else None
    if issue is None:
        issue = client.request(
            "POST",
            f"/projects/{project}/issues",
            {"title": "Quality Graph job token probe", "labels": "quality-graph"},
        )
    marker = seeded_marker(str(identity(issue)))
    listed = client.request(
        "GET", f"/projects/{project}/issues/{identity(issue)}/notes?per_page=100"
    )
    notes = listed if isinstance(listed, list) else []
    bodies = [str(note.get("body")) for note in notes if isinstance(note, dict)]
    if not any(marker in body for body in bodies):
        client.request(
            "POST",
            f"/projects/{project}/issues/{identity(issue)}/notes",
            {"body": marker},
        )


def identity(value: JsonValue) -> int:
    """Require an API-generated integer identity."""
    number = value.get("id") if isinstance(value, dict) else None
    if not isinstance(number, int) or isinstance(number, bool):
        message = "GitLab did not return an integer resource identity"
        raise TypeError(message)
    return number


def seed() -> None:
    """
    Initialize administration and nested consumer/publisher projects.

    The seeded project identities are recorded together with the active CE and Runner
    pair, so results collected against one minor can never be attributed to another.
    A pair recorded as an execution-only pilot (``GitLabRelease.execution_only_seed``)
    seeds exactly what real execution success, failure and retry needs on that old CE:
    no publisher credential, no trigger, no webhook, no project publication settings and
    no instance-wide webhook setting, because acknowledging publication on an instance
    that documents neither job-token read is not a capability anyone can qualify. The
    publisher preflight is therefore expected to report BLOCKED on such a pin.
    """
    pinned = release(_active_series())
    sys.stdout.write(compose("exec", "-T", "gitlab", "gitlab-rails", "runner", BOOTSTRAP).decode())
    client = LabClient(pinned)
    try:
        group = client.group("qg-lab")
        team = client.group("team", group)
        consumer = client.project("consumer", team)
        publisher = client.project("publisher", team)
        values = {
            "server": active_server(),
            "internal_server": INTERNAL_SERVER,
            "consumer": consumer,
            "publisher": publisher,
        }
        client.runner(consumer, "qg-execution", protected=False)
        if pinned.execution_only_seed:
            values["publisher_user"] = None
        else:
            client.runner(publisher, "qg-publisher", protected=True)
            values["publisher_user"] = seed_runtime(client, consumer, publisher)
        values.update(_probe_namespace(client, team))
        values["pin"] = active_pin()
        write_state(STATE / "projects.json", values)
        sys.stdout.write(json.dumps(values, indent=2, sort_keys=True) + "\n")
    finally:
        client.client.close()


def seed_runtime(client: LabClient, consumer: int, publisher: int) -> int:
    """Prepare the same scoped publisher and offline installation used by the product."""
    bot = client.user("qg-publisher")
    reporter = client.user("qg-reporter")
    client.member(consumer, bot, 40)
    client.member(publisher, bot, 40)
    client.member(consumer, reporter, 20)
    client.request(
        "PUT",
        f"/projects/{publisher}",
        {
            # A modern project setting; only ever addressed on a publication-qualified pair.
            "ci_pipeline_variables_minimum_override_role": "no_one_allowed",
        },
    )
    client.request(
        "PUT",
        f"/projects/{consumer}",
        {
            "only_allow_merge_if_pipeline_succeeds": True,
            "allow_merge_on_skipped_pipeline": False,
        },
    )
    token = client.token(bot, "publisher-token")
    client.token(reporter, "reporter-token")
    packages = {
        "PIP_FIND_LINKS": "http://wheelhouse:8080",
        "PIP_TRUSTED_HOST": "wheelhouse",
        "PIP_NO_INDEX": "true",
        "QG_GITLAB_INSECURE_HTTP_HOST": "gitlab",
    }
    client.variables(consumer, packages, protected=False)
    client.variables(
        publisher,
        {
            **packages,
            "QG_GITLAB_TOKEN": token.read_text(),
            "QG_GITLAB_PROJECTS": json.dumps([consumer]),
        },
        protected=True,
    )
    _allow_internal_webhook_target(client)
    client.webhook(consumer, publisher)
    return bot


def _allow_internal_webhook_target(client: LabClient) -> None:
    """
    Allow only the internal GitLab origin as an outbound webhook destination.

    The consumer webhook targets ``http://gitlab:8929``, which GitLab classifies as a
    local network address. Enabling ``allow_local_requests_from_web_hooks_and_services``
    would open every project's hooks and services to the whole local network, so instead
    the laboratory relies on GitLab's supported outbound-local-request allowlist
    (``outbound_local_requests_whitelist``): the internal hostname is added to whatever
    entries the instance already records, nothing is removed, and the write is confirmed
    by reading the setting back. A pinned release that does not expose the allowlist, or
    a readback that does not carry the hostname, raises here, before any webhook is
    created, rather than leaving a hook that the instance will silently refuse.
    """
    host = httpx.URL(INTERNAL_SERVER).netloc.decode("ascii")
    settings = client.request("GET", "/application/settings")
    existing = (
        settings.get("outbound_local_requests_whitelist") if isinstance(settings, dict) else None
    )
    if not isinstance(existing, list):
        message = (
            "the pinned GitLab does not expose outbound_local_requests_whitelist; "
            "refusing to seed the webhook"
        )
        raise TypeError(message)
    preserved = [entry for entry in existing if isinstance(entry, str)]
    if host not in preserved:
        client.request(
            "PUT",
            "/application/settings",
            {"outbound_local_requests_whitelist": [*preserved, host]},
        )
    confirmed = client.request("GET", "/application/settings")
    readback = (
        confirmed.get("outbound_local_requests_whitelist") if isinstance(confirmed, dict) else None
    )
    if not isinstance(readback, list) or host not in readback:
        message = "GitLab did not confirm the internal webhook destination allowlist"
        raise RuntimeError(message)


def probe(project: str | None = None) -> dict[str, object]:
    """
    Report which private-project reads a ``CI_JOB_TOKEN`` can actually perform.

    The probes reproduce the two reads that ``qg_gitlab.runtime._acknowledged`` performs
    on every gate and on every retry: reading the merge request that must carry the
    current ``head_pipeline``, and reading the notes that must carry the publisher's
    markers. Both are executed against a private project, because anonymous access to a
    public project proves nothing about the permissions of a private project. Results are
    classified against what the pinned release documents, so a negative on 18.3 and a
    positive on 18.4 are recorded evidence rather than folklore.

    A job token only exists inside a running pipeline, so the probe reports every read as
    missing unless a real pipeline wrote the token captured by
    ``tests/gitlab/.state/probe-token``. The expected marker bodies likewise require the
    pipeline, job and declaration digest that a real publisher run recorded in the
    laboratory state; without them a read that succeeds classifies ``UNKNOWN`` rather than
    ``PASS``. The probes are never retried with the bootstrap
    administrator credential, because an administrator reading a private project looks
    identical to a capability that was never proven.
    """
    pinned = release(_active_series())
    records = json.loads((STATE / "projects.json").read_text())
    job_token = _job_token()
    reads: tuple[ProbeResult, ...] = ()
    observed: ProbeResult | None = None
    if job_token is not None:
        target = _probe_target(records, pinned, project)
        with ProbeClient(job_token) as client:
            reads = _read_probes(client, target, _probe_marker_bodies(records))
            observed = _sentinel_probe(client, records)
    capabilities = publisher_capabilities(
        read_capabilities(reads, expectations=expectations_for(pinned)),
        sentinel_capability(observed),
        (_publisher_identity(records),),
    )
    result = report(f"{pinned.ce_version}+runner-{pinned.runner_version}", capabilities)
    write_state(STATE / f"probe-{pinned.ce_version}.json", result)
    return result


def _probe_marker_bodies(records: dict[str, object]) -> dict[str, str]:
    """
    Rebuild the marker bodies that a job token must be able to read back.

    The bodies come from the pipeline, job and declaration digest that a real publisher
    run recorded in the laboratory state. Until such a run has recorded them, no expected
    marker exists, so a read that is not an explicit denial stays unconfirmed rather than
    being classified from a payload nobody wrote. Seeding cannot invent them: the marker
    seeds belong to a pipeline that has actually published.
    """
    pipeline = _optional_integer(records.get("probe_pipeline"))
    job = _optional_integer(records.get("probe_job"))
    digest = records.get("probe_digest")
    if pipeline is None or job is None or not isinstance(digest, str) or not digest.strip():
        return {}
    return probe_bodies(
        consumer=_integer(records.get("consumer"), "consumer project"),
        pipeline=pipeline,
        job=job,
        digest=digest.strip(),
        flow=str(records.get("probe_flow", "quality")),
    )


def _read_probes(
    client: ProbeClient,
    project: int,
    bodies: dict[str, str],
) -> tuple[ProbeResult, ...]:
    """
    Probe the merge-request and paginated note reads that the gate depends on.

    Every read carries the job token and nothing else. The bootstrap administrator
    credential is never substituted, because an administrator reading a private project
    looks exactly like a capability that was never proven.
    """
    # Listing is the first job-token read the gate performs. When it is refused, every
    # later read on the same resource is refused with it, so the refusal is recorded
    # against the read it belongs to instead of stopping the other probe.
    merge_request, listed = client.located(
        "merge-request",
        "merge-request",
        f"/projects/{project}/merge_requests?state=all&per_page=100",
        expected=bodies.get("merge_request", ""),
    )
    # The issue listing only locates the seeded issue; the marker is written into a note
    # body, which no listing carries, so no expectation is claimed for the listing itself.
    issue, listed_issue = client.located(
        "notes",
        "notes",
        f"/projects/{project}/issues?per_page=100",
    )
    return (
        listed,
        listed_issue,
        *(
            ()
            if merge_request is None
            else (
                client.outcome(
                    "merge-request",
                    "merge-request",
                    f"/projects/{project}/merge_requests/{merge_request}",
                    expected=bodies.get("merge_request", ""),
                ),
                *client.paged_outcomes(
                    f"/projects/{project}/merge_requests/{merge_request}/notes",
                    expected=bodies.get("notes", ""),
                ),
            )
        ),
        *(
            ()
            if issue is None
            else client.paged_outcomes(
                f"/projects/{project}/issues/{issue}/notes",
                expected=seeded_marker(str(issue)),
            )
        ),
    )


def _sentinel_probe(
    client: ProbeClient,
    records: dict[str, object],
) -> ProbeResult:
    """
    Require proof that a trigger-supplied pipeline variable cannot be overridden.

    A trigger-supplied sentinel variable would only exist if the pipeline accepted an
    override. Reading its presence with the trigger's own job token therefore proves the
    control that stops a trigger from replacing package indexes, tokens and the allowed
    project list. The value is never fetched or recorded.
    """
    service = _integer(records.get("publisher"), "publisher project")
    return client.outcome(
        "sentinel",
        "sentinel_denied",
        f"/projects/{service}/ci/variables/{SENTINEL_VARIABLE}",
        expected=SENTINEL_VALUE,
    )


def _publisher_identity(records: dict[str, object]) -> Capability:
    """
    Report whether the laboratory recorded which identity published the markers.

    The acknowledgement gate only accepts a marker written by the configured publisher
    account. The laboratory records that account's numeric identity at seeding time, so a
    missing identity means the bot-ownership check has no reference point and publication
    cannot be qualified on this version.
    """
    recorded = records.get("publisher_user")
    observed = isinstance(recorded, int) and not isinstance(recorded, bool)
    return Capability(
        name="publisher_identity",
        verdict=PASS if observed else UNKNOWN_VERDICT,
        detail=(
            "The seeded laboratory recorded the publisher identity that owns markers."
            if observed
            else "The seeded laboratory did not record the publisher identity that owns markers."
        ),
        remediation=REMEDIFICATION["publisher_identity"],
    )


def _probe_target(
    records: dict[str, object],
    pinned: GitLabRelease,
    requested: str | None,
) -> int:
    """Select the private project that matches the pinned release's expectation."""
    keys = {
        "negative": "probe_project",
        "positive": "probe_positive",
    }
    selected = requested or ("positive" if pinned.published_job_token_reads else "negative")
    if selected not in keys:
        message = f"probe target {selected!r} must be 'negative' or 'positive'"
        raise ValueError(message)
    value = records.get(keys[selected])
    if value is None:
        message = f"seed the laboratory before probing {pinned.ce_version}"
        raise ValueError(message)
    return _integer(value, "probe project")


def _job_token() -> str | None:
    """Read a job token captured by a real pipeline, when one was recorded."""
    path = STATE / "probe-token"
    return path.read_text().strip() if path.is_file() else None


def _optional_integer(value: object) -> int | None:
    """Read one laboratory artifact as an integer identity when one was recorded."""
    if isinstance(value, int) and not isinstance(value, bool):
        return value
    return None


def _integer(value: object, label: str) -> int:
    """Require a laboratory artifact to carry an integer identity."""
    if not isinstance(value, int) or isinstance(value, bool):
        message = f"laboratory state has no integer {label}"
        raise TypeError(message)
    return value


def matrix() -> None:
    """Print the recorded version matrix and the qualification each pair carries."""
    for selected in profiles():
        sys.stdout.write(f"{selected.name}: {selected.purpose}\n")
        for pinned in profile_releases(selected.name):
            images = _matrix_images(pinned)
            reads = ", ".join(pinned.job_token_reads) or "none documented"
            sys.stdout.write(
                f"  {pinned.series} CE {pinned.ce_version} + Runner {pinned.runner_version}: "
                f"{'/'.join(pinned.qualifications)}; job-token reads: {reads}; {images}\n"
            )
    sys.stdout.write(
        "Record a digest with --digest <repository>=<sha256:...> after resolving it for "
        "the upstream tag; nothing here invents one.\n"
    )


def _matrix_images(pinned: GitLabRelease) -> str:
    """Summarise whether a pair can already be pulled reproducibly."""
    recorded = pinned.lab_ce_digest and pinned.lab_runner_digest
    return "digests recorded" if recorded else "operator digest required"


def build_parser() -> argparse.ArgumentParser:
    """Expose the laboratory operations and the version it is parameterized by."""
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument(
        "operation",
        choices=("up", "pin", "seed", "probe", "matrix", "status", "logs", "down", "wheels"),
    )
    parser.add_argument(
        "--version",
        help="recorded CE release or minor series to pin, for example 18.3 or 18.4.0",
    )
    parser.add_argument(
        "--digest",
        action="append",
        default=[],
        metavar="REPOSITORY=SHA256",
        help="operator-resolved image digest, repeated once per laboratory image repository",
    )
    parser.add_argument(
        "--port",
        type=int,
        help="host loopback API port, for a second laboratory on another version",
    )
    parser.add_argument(
        "--target",
        choices=("negative", "positive"),
        help="force a private probe project instead of the pinned release's expectation",
    )
    return parser


def main(argv: Sequence[str] | None = None) -> int:
    """
    Run one explicit lab lifecycle operation and report its outcome.

    Only ``pin`` and ``probe`` return a meaningful status: ``probe`` exits non-zero when
    publication is not qualified on the pinned pair, so a recorded qualification can gate
    a job. Everything else either succeeds or raises.
    """
    arguments = build_parser().parse_args(argv)
    operations: dict[str, Callable[[], int]] = {
        "pin": lambda: _operation_pin(arguments),
        "up": lambda: _operation_up(arguments),
        "seed": _run_seed,
        "probe": lambda: _report(probe(arguments.target)),
        "matrix": _run_matrix,
        "wheels": _run_wheels,
        "status": lambda: _containers(("ps", "--all")),
        "logs": lambda: _containers(("logs", "--tail", "100", "gitlab")),
        "down": lambda: _containers(("--profile", "runners", "down")),
    }
    return operations[arguments.operation]()


def _run_seed() -> int:
    """Seed the pinned laboratory and report success."""
    seed()
    return 0


def _run_matrix() -> int:
    """Print the version matrix without contacting any instance."""
    matrix()
    return 0


def _run_wheels() -> int:
    """Publish candidate wheels into the pinned laboratory."""
    wheels()
    return 0


def _containers(arguments: tuple[str, ...]) -> int:
    """Echo one read-only container command against the pinned definition."""
    sys.stdout.write(compose(*arguments).decode())
    return 0


def _operation_up(arguments: argparse.Namespace) -> int:
    """Start exactly the pinned release pair, rendering it first when nothing is pinned."""
    prepare()
    if not (STATE / "pin.json").is_file():
        pin(
            arguments.version or CURRENT_LAB_SERIES,
            _digests(arguments.digest),
            port=arguments.port,
        )
    sys.stdout.write(f"Laboratory definition: {_display_path(active_definition())}\n")
    sys.stdout.flush()
    sys.stdout.write(compose("up", "-d", "--wait", "--wait-timeout", "900", "gitlab").decode())
    return 0


def _operation_pin(arguments: argparse.Namespace) -> int:
    """Render and report one release pair without starting a container."""
    pinned = pin(
        arguments.version or CURRENT_LAB_SERIES,
        _digests(arguments.digest),
        port=arguments.port,
    )
    sys.stdout.write(
        json.dumps(
            {
                "series": pinned.series,
                "ce_version": pinned.ce_version,
                "runner_version": pinned.runner_version,
                "definition": _display_path(active_definition()),
                "port": active_port(),
            },
            indent=2,
            sort_keys=True,
        )
        + "\n"
    )
    return 0


def _digests(entries: Sequence[str]) -> dict[str, str]:
    """
    Parse operator-supplied ``repository=digest`` pairs without inventing anything.

    Only the two laboratory repositories are accepted, so a typo cannot silently direct a
    laboratory service at an unrelated image.
    """
    resolved: dict[str, str] = {}
    for entry in entries:
        repository, separator, digest = entry.partition("=")
        if not separator or repository not in (CE_REPOSITORY, RUNNER_REPOSITORY):
            message = (
                f"--digest must be {CE_REPOSITORY}=<sha256:...> or {RUNNER_REPOSITORY}=<sha256:...>"
            )
            raise ValueError(message)
        resolved[repository] = digest.strip()
    return resolved


def _report(result: dict[str, object]) -> int:
    """Print one capability report and signal whether publication is qualified."""
    sys.stdout.write(json.dumps(result, indent=2, sort_keys=True) + "\n")
    return 0 if result.get("verdict") == PASS else 1


TARGET_ONLY_DEPENDENCIES = (
    # ``pip download`` evaluates environment markers against the interpreting host
    # interpreter, never against ``--python-version``. anyio requires
    # typing_extensions only on Python versions below 3.13, so a host newer than
    # the 3.12 lab target silently drops it from the wheelhouse and offline jobs
    # fail to install. The target requirement is therefore requested explicitly
    # rather than trusted to host marker evaluation.
    "typing_extensions>=4.16",
)


def wheelhouse_dependencies() -> list[str]:
    """
    Collect the non-local runtime dependencies lab jobs install offline.

    The requirements come from the declared dependencies of the installed packages,
    plus the target-only dependencies the host interpreter would not ask for. Local
    ``quality-graph-*`` packages ship as candidate wheels, so they are excluded here.
    """
    dependencies: list[str] = []
    for package in ("core", "gitlab"):
        config = tomllib.loads((ROOT / "packages" / package / "pyproject.toml").read_text())
        dependencies.extend(
            item
            for item in config["project"]["dependencies"]
            if not item.startswith("quality-graph-")
        )
    dependencies.extend(
        requirement for requirement in TARGET_ONLY_DEPENDENCIES if requirement not in dependencies
    )
    return dependencies


def wheels() -> None:
    """Refresh candidate wheels and Linux dependencies for isolated CI installation."""
    destination = STATE / "wheelhouse"
    destination.mkdir(parents=True, exist_ok=True)
    for package in ("core", "gitlab", "cli"):
        candidates = tuple((ROOT / "dist").glob(f"quality_graph_{package}-*-py3-none-any.whl"))
        if len(candidates) != 1:
            message = f"Build exactly one {package} wheel before preparing the lab"
            raise ValueError(message)
        shutil.copyfile(candidates[0], destination / candidates[0].name)
    architecture = "aarch64" if platform.machine() in {"arm64", "aarch64"} else "x86_64"
    run(
        (
            sys.executable,
            "-m",
            "pip",
            "download",
            "--dest",
            str(destination),
            "--only-binary=:all:",
            "--platform",
            f"manylinux2014_{architecture}",
            "--python-version",
            "312",
            "--implementation",
            "cp",
            "--abi",
            "cp312",
            *wheelhouse_dependencies(),
        )
    )
    compose("--profile", "runners", "up", "-d", "wheelhouse")
    sys.stdout.write("Candidate wheels and Linux dependencies are available to lab jobs.\n")


if __name__ == "__main__":
    sys.exit(main())
