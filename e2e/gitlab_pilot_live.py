"""
Run the GitLab production pilot as a real, execution-only local pipeline.

The laboratory that :mod:`scripts.gitlab_lab` manages is parameterized by a pinned CE and
Runner pair, and ``16.11`` is recorded as qualified for *execution only*: neither
private-project read that the acknowledgement gate performs is documented for a job token
there, so trusted publication must stay off and the publisher preflight is expected to
report BLOCKED. This module drives exactly that profile against a disposable local
instance — no external GitLab account, no production project and no publisher credential.

One run performs the pilot release gate for the execution-only pair:

1. require the running instance to identify itself as the recorded pilot pair, so evidence
   can never be attributed to a GitLab that nobody pinned;
2. create one isolated private project, so a pilot run cannot disturb the shared consumer
   project that the full publication scenario uses;
3. write a baseline commit, generate the pilot declaration with the real compiler, and
   push the generated CI, the jobs-only include and the hand-maintained root file that
   includes it;
4. require the instance's own CI Lint API to accept the *merged* configuration — root file
   plus include — because a locally rendered file is not what the server runs;
5. open a merge request from a random pilot branch and prove the same graph also starts on
   an ordinary branch push;
6. wait for real jobs on the ``qg-execution`` runner, whose installed runtime comes from
   the offline wheelhouse, and observe success, a quality failure, a retry of that failed
   job and a native cancellation;
7. read the real job trace and artifact back to prove the pinned runtime was installed from
   the offline index, that the publication write credential never reached a check job, and
   that the declared JUnit finding survived into the admitted result;
8. write one sanitized evidence document into the ignored laboratory state directory.

Secrets are never part of that contract. The only credential read is an operator-supplied
file named by ``--token-file`` — never a command-line argument — and every payload that
comes back from the instance is passed through the run's :class:`Redactor` *before* it is
inspected, and again before it is persisted. The redactor drops registered secret values
byte for byte, redacts credential-shaped keys, bearer tokens and ``key=value`` secrets,
collapses URI authorities, elides tracebacks and bounds text, and :func:`write_evidence`
refuses to persist an oversized document.

Nothing here starts a container, contacts a registry, seeds an instance or registers a
runner: importing this module and parsing its arguments perform no I/O. The instance, its
offline wheelhouse and a runner carrying the ``qg-execution`` tag must already be running,
which is what ``make gitlab-up gitlab-seed gitlab-wheels`` produces.
"""

from __future__ import annotations

import argparse
import json
import os
import re
import secrets
import sys
import time
from dataclasses import dataclass, replace
from datetime import UTC, datetime
from pathlib import Path
from typing import TYPE_CHECKING, Self, cast

import httpx
import yaml
from scripts.gitlab_capability import BLOCKED
from scripts.gitlab_lab import STATE
from scripts.gitlab_versions import PILOT_SERIES, GitLabRelease, ce_image, release, runner_image

from qg_gitlab.compiler import RUNTIME_VERSION, compile_graph
from quality_graph_core.graph import Graph

if TYPE_CHECKING:
    from collections.abc import Callable, Iterable, Mapping, Sequence
    from types import TracebackType
    from typing import Any

    from quality_graph_core.result import JsonValue

ROOT = Path(__file__).resolve().parents[1]

# The laboratory is reachable on host loopback only, on both origins the task pins: the
# operator addresses it as 127.0.0.1:8929 and its containers address it as gitlab:8929.
DEFAULT_PORT = 8929
SERVER = f"http://127.0.0.1:{DEFAULT_PORT}"
INTERNAL_SERVER = f"http://gitlab:{DEFAULT_PORT}"
DEFAULT_TOKEN_FILE = STATE / "pilot-token"
DEFAULT_TIMEOUT = 900.0
POLL_INTERVAL = 3.0
TERMINAL_STATUSES = frozenset({"success", "failed", "canceled", "skipped"})
RUNNER_TAG = "qg-execution"
EXECUTION_IMAGE = "python:3.12-slim"
PROJECT_PREFIX = "qg-pilot"
EVIDENCE_PREFIX = "pilot-evidence"
RESULT_PATH = ".qg/results/mr/verify.json"
TRACE_TAIL_LINES = 25
EVIDENCE_LIMIT = 64 * 1024
TEXT_LIMIT = 2000

# Execution jobs install from the laboratory wheelhouse only: a pilot run must not be able
# to load a different same-version runtime from the public index.
OFFLINE_INDEX = {
    "PIP_NO_INDEX": "true",
    "PIP_FIND_LINKS": "http://wheelhouse:8080",
    "PIP_TRUSTED_HOST": "wheelhouse",
}

# The pilot keeps a hand-maintained root pipeline and contributes jobs-only output, which
# is the integration shape the research plan asks to qualify on an obsolete CE patch.
ROOT_PIPELINE = """
---
stages:
  - test

workflow:
  rules:
    - if: '$CI_PIPELINE_SOURCE == "merge_request_event"'
    - if: '$CI_COMMIT_BRANCH'

variables:
  PILOT_ROOT_DEFAULT: "root-only"

include:
  - local: .qg/gitlab-ci.yml
"""

BASELINE_FILES = {
    "pilot_app.py": (
        '"""Disposable pilot application."""\n\n\ndef answer() -> int:\n    return 42\n'
    ),
    "tests/test_pilot_app.py": (
        '"""Disposable pilot tests."""\nfrom pilot_app import answer\n\n\n'
        "def test_answer() -> None:\n    assert answer() == 42\n"
    ),
}

SUCCESS_SCRIPT = (
    "import os\n"
    "import sys\n"
    "\n"
    'assert "QG_GITLAB_TOKEN" not in os.environ, "write credential reached a check job"\n'
    'print("pilot check executed")\n'
    "sys.exit(0)\n"
)

QUALITY_FAILURE_SCRIPT = (
    "import pathlib\n"
    "import sys\n"
    "\n"
    "_REPORT = (\n"
    '    "<testsuite tests=\\"1\\" failures=\\"1\\">"\n'
    '    "<testcase name=\\"pilot\\" classname=\\"qg\\" file=\\"tests/pilot_app.py\\">"\n'
    '    "<failure message=\\"recorded failure\\">details</failure>"\n'
    '    "</testcase></testsuite>"\n'
    ")\n"
    'pathlib.Path("report.xml").write_text(_REPORT)\n'
    "sys.exit(1)\n"
)

CANCEL_SCRIPT = "import time\n\ntime.sleep(600)\n"


def expected_images(pinned: GitLabRelease) -> dict[str, str]:
    """
    Name the immutable images one recorded pair should have been started from.

    Only the pair the laboratory already ships has recorded digests. Reporting a tag for
    every other pair rather than failing keeps the run usable while still refusing to
    invent a digest, which is the rule the rest of the laboratory follows.
    """
    images: dict[str, str] = {}
    for label, resolve in (("ce", ce_image), ("runner", runner_image)):
        try:
            images[label] = resolve(pinned, {})
        except ValueError:
            images[label] = "digest not recorded; resolve it for the upstream tag"
    return images


class PilotError(RuntimeError):
    """Explain a pilot step that cannot be completed without inventing something."""


class LintRefusedError(PilotError):
    """
    Report a merged configuration the instance itself declined to run.

    A separate type exists because this refusal is not local to one scenario: the generated
    configuration is the same for every scenario and for the push flow, so the instance has
    declined the pilot's own output rather than failing one execution.
    """


class Redactor:
    """
    Reduce anything read back from an instance into something safe to inspect and store.

    One entry point is deliberate: payloads are sanitized *before* the pilot reads a
    decision out of them, so a secret can never influence a result on its way to being
    redacted. Registered values are dropped byte for byte, which catches a laboratory token
    that carries no recognisable shape, while the pattern pass catches credentials that
    arrive inside a longer message.
    """

    def __init__(self, values: Iterable[str] = ()) -> None:
        """Register the exact secret values that must never appear in evidence."""
        self.registered: list[str] = [value for value in values if value]

    def register(self, value: str) -> str:
        """Record one more secret and return a placeholder, never the value itself."""
        if value and value not in self.registered:
            self.registered.append(value)
        return REDACTION

    def payload(self, value: JsonValue) -> JsonValue:
        """Return one JSON-ish value with every credential removed."""
        if isinstance(value, dict):
            sanitized: dict[str, JsonValue] = {}
            for key, item in value.items():
                if _is_secret_key(str(key)):
                    sanitized[_name(key)] = REDACTION
                else:
                    sanitized[str(key)] = self.payload(item)
            return sanitized
        if isinstance(value, (list, tuple)):
            return [self.payload(item) for item in value]
        if value is None or isinstance(value, (bool, int, float)):
            return value
        return self.text(str(value))

    def text(self, value: str) -> str:
        """Redact registered values, bearer tokens, assignments and URI credentials."""
        for secret in self.registered:
            value = value.replace(secret, REDACTION)
        value = _AUTHORITY.sub(lambda match: f"{match['scheme']}<host>", value)
        value = _BEARER.sub(lambda match: f"{match['name']}{REDACTION}", value)
        value = _ASSIGNMENT.sub(lambda match: f"{match['name']}={REDACTION}", value)
        value = _ANSI.sub("", value)
        value = _TRACEBACK.sub("Traceback (elided)", value)
        return value if len(value) <= TEXT_LIMIT else f"{value[:TEXT_LIMIT]}…[truncated]"


REDACTION = "[redacted]"
_SECRET_WORDS = ("token", "secret", "password", "passwd", "credential", "apikey", "api_key")
# A field *name* only has to be able to carry a credential for its value to be withheld. The
# names below are matched on the assumption that anything else sharing the word is a
# description of a credential, never a credential, which is the one case where keeping the
# name preserves a property the evidence has to report.
_CREDENTIAL_WORDS = ("credential", "apikey", "api_key")
# A derived assertion about a credential is a fact about its absence, and an absence cannot
# hold a secret, so these names keep their values.
_ABSENCE_MARKERS = ("absent", "present", "registered", "count")
_REDACTED_KEYS = frozenset(
    {
        "token",
        "private_token",
        "runner_token",
        "job_token",
        "ci_job_token",
        "access_token",
        "registry_token",
        "trigger_token",
        "personal_access_token",
        "authorization",
        "csrf_token",
        "script",
    }
)
_AUTHORITY = re.compile(r"(?P<scheme>[a-zA-Z][a-zA-Z0-9+.-]*://)[^/@\s]+@")
_BEARER = re.compile(r"(?i)(?P<name>bearer\s+)[^,\s\"']+")
_ASSIGNMENT = re.compile(
    r"(?i)(?P<name>[a-zA-Z0-_]*(?:token|secret|password|passwd|api_?key)[a-zA-Z0-_]*)"
    r"\s*[=:]\s*(?P<value>[^\s,;\"']+)"
)
_ANSI = re.compile(r"\x1b\[[0-;]*[a-zA-Z]")
_TRACEBACK = re.compile(r"(?s)Traceback \(most recent call last\).*?(\n\W.*)*")


def _is_secret_key(key: str) -> bool:
    """
    Report whether one response field can carry a credential or a repository script.

    A name that merely *talks* about a credential is the exception: ``write_credential_absent``
    is a boolean the pilot derives and a reviewer must be able to read, and replacing its value
    would turn a proven property into an unexplained one. Only the words that name the secret
    itself keep a field wholly withheld.
    """
    lowered = key.lower()
    if lowered in _REDACTED_KEYS:
        return True
    if any(word in lowered for word in _CREDENTIAL_WORDS):
        # Checked before the generic pass, because an absence marker in the same name is
        # what turns a credential field into a derived fact about one.
        return not any(word in lowered for word in _ABSENCE_MARKERS)
    return any(word in lowered for word in _SECRET_WORDS)


def _name(key: str) -> str:
    """
    Keep a redacted field's identity without ever carrying its value.

    The field *name* is kept so the evidence still explains what was withheld, and the
    original value is dropped at this point rather than sanitized, because a field that can
    hold a credential must not have its contents inspected for a subsequence match.
    """
    return f"{key}{REDACTION}"


def trace_summary(trace: str) -> dict[str, JsonValue]:
    """
    Summarize one job trace without turning the evidence file into a log bundle.

    Only the tail is kept, because the facts a pilot run qualifies for — the installed
    runtime's own verdict and the credential assertion — are the last things a script wrote.
    """
    lines = [line.rstrip() for line in trace.splitlines() if line.strip()]
    return {
        "lines": len(lines),
        "tail": lines[-TRACE_TAIL_LINES:],
        "truncated": len(lines) > TRACE_TAIL_LINES,
    }


def declaration(script: str, *, junit: bool = False) -> str:
    """
    Build one execution-only pilot declaration for the local laboratory.

    Two properties are load-bearing rather than stylistic. ``presentation: none`` on an
    explicitly declared MR flow is what keeps trusted publication off: on the pilot pair the
    acknowledgement gate cannot be satisfied, so a ``gitlab-mr`` flow would emit a publisher
    admission job that can only ever time out. And because no flow asks for publication, no
    ``publisher-user-id`` is required or declared, which is exactly the configuration the
    research plan prescribes — a consumer project with no bot identity in it at all.
    :func:`generated_files` re-checks both by refusing an emitted admission job.
    """
    node: dict[str, JsonValue] = {"title": "Pilot verification", "run": script}
    if junit:
        node["results"] = {"junit": "report.xml"}
    value: dict[str, JsonValue] = {
        "version": 0,
        "provider": {
            "name": "gitlab",
            "configuration": {
                "default-branch": "main",
                "server-url": SERVER,
                "runtime-version": RUNTIME_VERSION,
                "ci-mode": "include",
                "ci-path": ".qg/gitlab-ci.yml",
                "stage": "test",
                "runner-tags": [RUNNER_TAG],
                "image": EXECUTION_IMAGE,
            },
        },
        "profiles": {"default": {"container": EXECUTION_IMAGE, "timeout-minutes": 10}},
        "administration": {"roles": ["maintain", "admin"]},
        "operations": {"verify": {"run": script}},
        "flows": {
            "mr": {
                "trigger": "pull-request",
                "presentation": "none",
                "nodes": {"verify": {}},
            },
        },
    }
    return yaml.safe_dump(value, sort_keys=False)


def generated_files(source: str) -> dict[str, str]:
    """
    Compile one declaration into the files a pilot project must carry.

    The root pipeline is hand-maintained in the pilot fixture rather than generated, so it
    is added here, and the generated include is what that root includes. A publisher
    admission job in the output would mean the declaration asked for publication on a pair
    that cannot acknowledge it — the one configuration error this harness must never send.
    """
    files = {str(item.path): item.content for item in compile_graph(Graph.from_yaml(source)).files}
    if ".qg/gitlab-ci.yml" not in files:
        message = "the pilot declaration generated no jobs-only include"
        raise PilotError(message)
    if any("qg-internal:admission" in content for content in files.values()):
        message = "the pilot declaration generated publisher admission; presentation must be none"
        raise PilotError(message)
    return {**files, ".gitlab-ci.yml": ROOT_PIPELINE}


def lint_target(files: Mapping[str, str]) -> str:
    """Return the root CI document whose include the instance must resolve."""
    content = files.get(".gitlab-ci.yml")
    if content is None:
        message = "the pilot project has no root CI file to lint"
        raise PilotError(message)
    return content


def pilot_job(files: Mapping[str, str], flow: str = "mr") -> str:
    """
    Name the check job the generated include must contribute for one flow.

    The include is written as an explicit YAML document, so it is read with ``safe_load_all``
    and the mapping documents are merged. Reading it with ``safe_load`` would return the
    document node rather than the jobs and would report a job the include really does
    contribute as missing, which is the difference between a pilot that starts and one that
    stops here.
    """
    workflow: dict[str, Any] = {}
    for document in yaml.safe_load_all(files.get(".qg/gitlab-ci.yml", "")):
        if isinstance(document, dict):
            workflow.update(cast("dict[str, Any]", document))
    name = f"qg:{flow}:verify"
    if name not in workflow:
        message = f"the generated include contributes no {name} job"
        raise PilotError(message)
    return name


@dataclass(frozen=True)
class Scenario:
    """One execution outcome the pilot must observe on the pinned pair."""

    name: str
    script: str
    expected: str
    junit: bool = False
    retry: bool = False
    cancel: bool = False
    running: str = "running"
    pipeline: int = 0
    job: str = ""


SCENARIOS: tuple[Scenario, ...] = (
    Scenario("success", SUCCESS_SCRIPT, "success"),
    Scenario("quality-failure", QUALITY_FAILURE_SCRIPT, "failed", junit=True, retry=True),
    Scenario("cancellation", CANCEL_SCRIPT, "canceled", cancel=True),
)


class PilotClient:
    """
    Drive one disposable pilot project through a real local GitLab CE instance.

    The client owns one origin and one credential read from a file. Repository writes, not
    the administrator credential, drive the pipelines the pilot measures, so a qualified
    result reflects what a developer's merge request actually does. Every method returns
    sanitized data, including the calls whose responses *are* credentials.
    """

    def __init__(
        self,
        server: str = SERVER,
        token_file: Path | str = DEFAULT_TOKEN_FILE,
        redactor: Redactor | None = None,
        timeout: float = 120.0,
    ) -> None:
        """Bind one laboratory API origin to one file-held credential."""
        self.server = server
        self.token_file = Path(token_file)
        self.redactor = redactor if redactor is not None else Redactor()
        self._token: str | None = None
        self._projects: list[int] = []
        self.client = httpx.Client(
            base_url=f"{server}/api/v4",
            timeout=timeout,
            trust_env=False,
            follow_redirects=False,
        )

    def __enter__(self) -> Self:
        """Return the transport owned by this pilot run."""
        return self

    def __exit__(
        self,
        _exc_type: type[BaseException] | None,
        _exc_value: BaseException | None,
        _traceback: TracebackType | None,
    ) -> None:
        """Close the transport and forget the credential."""
        self.client.close()
        self._token = None

    @property
    def token(self) -> str:
        """
        Read the operator credential from its file once, without echoing it anywhere.

        The path comes from ``--token-file`` and the secret itself is never an argument, so
        it cannot appear in a process list, a shell history entry or captured output.
        """
        if self._token is None:
            path = self.token_file
            if not path.is_file():
                message = f"no pilot credential at {path}; pass --token-file explicitly"
                raise PilotError(message)
            value = path.read_text().strip()
            if not value:
                message = f"the pilot credential file {path} is empty"
                raise PilotError(message)
            self._token = self.redactor.register(value)
        return self._token

    def request(
        self,
        method: str,
        path: str,
        data: Mapping[str, Any] | None = None,
        *,
        expected: tuple[int, ...] = (200, 201, 202, 204),
    ) -> JsonValue:
        """
        Perform one authenticated call and return its sanitized payload.

        A rejected call names the path and the status, never a response body: the bodies of
        GitLab error responses echo submitted values, and a submitted value here can be a
        registration token.
        """
        response = self.client.request(
            method,
            path,
            json=dict(data) if data else None,
            headers={"PRIVATE-TOKEN": self.token},
        )
        if response.status_code not in expected:
            message = f"{method} {path.split('?', 1)[0]} returned HTTP {response.status_code}"
            raise PilotError(message)
        if not response.content:
            return None
        return self.redactor.payload(response.json())

    def get(self, path: str) -> JsonValue:
        """Perform one authenticated read."""
        return self.request("GET", path)

    def wait_pipeline(self, project: int, pipeline: int, timeout: float) -> dict[str, Any]:
        """
        Wait for one pipeline to reach a terminal state on its own.

        No status is ever imposed here: the pilot qualifies native GitLab outcomes, so the
        only acceptable terminal state is the one the instance chose.
        """
        self.pipeline(project, pipeline)
        return cast(
            "dict[str, Any]",
            _watch(
                lambda: self.pipeline(project, pipeline),
                lambda item: str(item.get("status")) in TERMINAL_STATUSES,
                timeout,
                f"pipeline {pipeline} did not reach a terminal status",
            ),
        )

    def list(self, path: str) -> list[dict[str, Any]]:
        """Perform one authenticated read that must return an array of objects."""
        value = self.get(path)
        if not isinstance(value, list):
            message = f"{path.split('?', 1)[0]} returned no array"
            raise PilotError(message)
        return [cast("dict[str, Any]", item) for item in value if isinstance(item, dict)]

    def instance_version(self) -> dict[str, Any]:
        """Ask the running instance which CE release it is, using no credential at all."""
        response = self.client.get("/version")
        if response.status_code not in (200, 401, 403):
            message = f"the instance did not answer /version (HTTP {response.status_code})"
            raise PilotError(message)
        if response.status_code != 200:
            return {"version": "unavailable", "enterprise": False}
        return cast("dict[str, Any]", self.redactor.payload(response.json()))

    def project_version(self) -> str:
        """Read the CE version the instance reports for itself."""
        version = self.instance_version().get("version")
        return version if isinstance(version, str) else "unknown"

    def require_pilot_pair(self, pinned: GitLabRelease) -> dict[str, JsonValue]:
        """
        Refuse to record evidence from a GitLab that is not the pinned pilot pair.

        The version matrix is only worth anything if the instance that produced a result is
        the instance the pin named, so a mismatch stops the run rather than becoming a row.
        The immutable image references the pin resolved are reported alongside, so an
        operator can see which build was expected as well as which version answered.
        """
        observed = self.project_version()
        return {
            "expected_ce_version": str(pinned.ce_version),
            "expected_runner_version": str(pinned.runner_version),
            "expected_ce_images": expected_images(pinned),
            "observed_version": observed,
            "matches_pin": observed == str(pinned.ce_version),
        }

    def create_project(self, name: str) -> dict[str, Any]:
        """
        Create one disposable private pilot project.

        Private visibility is deliberate: the pilot pair's whole qualification is about
        what a job token can and cannot read on a private project, and a public project
        would silently change the permission the run is measuring.
        """
        created = self.request(
            "POST",
            "/projects",
            {
                "name": name,
                "path": name,
                "visibility": "private",
                "initialize_with_readme": True,
                "default_branch": "main",
            },
            expected=(201, 200),
        )
        project = _identity(created, "created project")
        self._projects.append(project)
        return {"id": project, "path": name}

    def delete_projects(self) -> list[int]:
        """Schedule deletion of every project this run created."""
        deleted: list[int] = []
        for project in self._projects:
            try:
                self.request("DELETE", f"/projects/{project}", expected=(202, 204, 404))
            except (PilotError, httpx.HTTPError):
                continue
            deleted.append(project)
        return deleted

    def set_variables(self, project: int, values: Mapping[str, str]) -> list[str]:
        """
        Set the offline package index the installed runtime must come from.

        Existing keys are updated rather than re-posted, because a rerun against a project
        that survived a previous attempt must not fail on a duplicate key.
        """
        existing = {
            str(item.get("key"))
            for item in self.list(f"/projects/{project}/variables")
            if item.get("key")
        }
        applied: list[str] = []
        for key, value in values.items():
            endpoint = f"/projects/{project}/variables/{key}"
            body = {"key": key, "value": value, "protected": False, "masked": False}
            if key in existing:
                self.request("PUT", endpoint, body, expected=(200, 204))
            else:
                self.request("POST", f"/projects/{project}/variables", body, expected=(201, 200))
            applied.append(key)
        return applied

    def runner_bindings(self) -> list[dict[str, Any]]:
        """
        Report which registered runners can accept the pilot's execution tag.

        A check job that no runner accepts stays pending forever, which looks identical to
        a slow pipeline. Reading the registration list first turns that into a named missing
        prerequisite, and only tag and trust metadata are kept — never a runner token.
        """
        try:
            runners = self.list("/runners?per_page=100")
        except (PilotError, httpx.HTTPError):
            return []
        bindings: list[dict[str, Any]] = []
        for runner in runners:
            tags = runner.get("tag_list")
            tags = tags if isinstance(tags, list) else []
            online = runner.get("online")
            bindings.append(
                {
                    "id": runner.get("id"),
                    "description": self.redactor.text(str(runner.get("description", ""))),
                    "tags": [self.redactor.text(str(tag)) for tag in tags],
                    "online": online if isinstance(online, bool) else None,
                    "protected": runner.get("protected") is True,
                    "accepts_pilot_tag": RUNNER_TAG in [str(tag) for tag in tags],
                }
            )
        return bindings

    def require_runner_tag(self) -> dict[str, Any]:
        """Fail before creating any pipeline when nothing can run the declared tag."""
        bindings = self.runner_bindings()
        accepting = [item for item in bindings if item["accepts_pilot_tag"]]
        if not accepting:
            message = f"no registered runner accepts the {RUNNER_TAG!r} tag the pilot declares"
            raise PilotError(message)
        return {
            "required_tag": RUNNER_TAG,
            "registered": len(bindings),
            "accepting": len(accepting),
            "online": sum(1 for item in accepting if item["online"] is True),
            "runners": accepting,
        }

    def commit(self, project: int, branch: str, files: Mapping[str, str], message: str) -> str:
        """Create one commit through the commits API, creating or updating each path."""
        tree = self.list(
            f"/projects/{project}/repository/tree?ref={branch}&recursive=true&per_page=100"
        )
        paths = {
            str(item.get("path"))
            for item in tree
            if isinstance(item.get("path"), str) and item.get("type") == "blob"
        }
        actions = [
            {
                "action": "update" if path in paths else "create",
                "file_path": path,
                "content": content,
            }
            for path, content in files.items()
        ]
        commit = self.request(
            "POST",
            f"/projects/{project}/repository/commits",
            {"branch": branch, "commit_message": message, "actions": actions},
            expected=(200, 201),
        )
        sha = commit.get("id") if isinstance(commit, dict) else None
        if not isinstance(sha, str) or not sha:
            message = f"the instance returned no commit identity on {branch}"
            raise PilotError(message)
        return sha

    def branch(self, project: int, name: str, ref: str) -> None:
        """Create one branch from an existing ref."""
        self.request(
            "POST",
            f"/projects/{project}/repository/branches",
            {"branch": name, "ref": ref},
            expected=(201, 200, 400),
        )

    def merge_request(self, project: int, source: str, title: str) -> int:
        """Open one merge request against the default branch and return its internal ID."""
        created = self.request(
            "POST",
            f"/projects/{project}/merge_requests",
            {"source_branch": source, "target_branch": "main", "title": title},
            expected=(201, 200),
        )
        return _identity(created, "merge request")

    def merge_request_pipelines(self, project: int) -> list[dict[str, Any]]:
        """List the pipelines the instance started for merge requests."""
        return self.list(f"/projects/{project}/pipelines?source=merge_request_event&per_page=100")

    def branch_pipelines(self, project: int) -> list[dict[str, Any]]:
        """List the pipelines the instance started for branch pushes."""
        return self.list(f"/projects/{project}/pipelines?source=push&per_page=100")

    def lint(self, project: int, content: str) -> dict[str, Any]:
        """
        Lint one document with the instance's own CI Lint endpoint.

        16.11 exposes ``POST /projects/:id/ci/lint``, which resolves ``include`` against the
        project, so this is the merged configuration the server would really run rather than
        the file that was written locally. The response is reported as a verdict plus the job
        names it produced, because those are the two facts the pilot gate needs.
        """
        payload = self.request(
            "POST",
            f"/projects/{project}/ci/lint",
            {"content": content},
            expected=(200, 201, 400),
        )
        if not isinstance(payload, dict):
            message = "CI Lint returned no verdict"
            raise PilotError(message)
        merged = payload.get("merged_yaml")
        jobs = payload.get("merged_jobs")
        names = (
            sorted(str(job.get("name")) for job in jobs if isinstance(job, dict))
            if isinstance(jobs, list)
            else []
        )
        return {
            "endpoint": "/projects/:id/ci/lint",
            "status": "valid" if payload.get("valid") is True else "invalid",
            "errors": [self.redactor.text(str(item)) for item in payload.get("errors", [])],
            "warning_count": len(payload.get("warning_messages", []) or []),
            "resolved_include": isinstance(merged, str) and ".qg/gitlab-ci.yml" not in merged,
            "jobs": names,
        }

    def pipeline(self, project: int, pipeline: int) -> dict[str, Any]:
        """Read one pipeline."""
        value = self.get(f"/projects/{project}/pipelines/{pipeline}")
        if not isinstance(value, dict):
            message = f"pipeline {pipeline} was not readable"
            raise PilotError(message)
        return value

    def jobs(self, project: int, pipeline: int) -> list[dict[str, Any]]:
        """List one pipeline's jobs, including the predecessors a retry left behind."""
        return self.list(
            f"/projects/{project}/pipelines/{pipeline}/jobs?include_retried=true&per_page=100"
        )

    def job(self, project: int, job: int) -> dict[str, Any]:
        """Read one job."""
        value = self.get(f"/projects/{project}/jobs/{job}")
        if not isinstance(value, dict):
            message = f"job {job} was not readable"
            raise PilotError(message)
        return value

    def trace(self, project: int, job: int) -> str:
        """Read one job trace as sanitized text."""
        response = self.client.request(
            "GET", f"/projects/{project}/jobs/{job}/trace", headers={"PRIVATE-TOKEN": self.token}
        )
        if response.status_code not in (200, 201):
            message = f"job {job} trace returned HTTP {response.status_code}"
            raise PilotError(message)
        return self.redactor.text(response.text)

    def artifact(self, project: int, job: int, path: str) -> dict[str, Any]:
        """Download one artifact file and return its sanitized content, if it exists."""
        response = self.client.request(
            "GET",
            f"/projects/{project}/jobs/{job}/artifacts/{path}",
            headers={"PRIVATE-TOKEN": self.token},
        )
        if response.status_code != 200:
            return {"path": path, "present": False, "status": response.status_code}
        try:
            payload = json.loads(response.content)
        except ValueError:
            return {"path": path, "present": True, "decoded": False}
        return {"path": path, "present": True, "decoded": True, "result": payload}

    def retry_job(self, project: int, job: int) -> dict[str, Any]:
        """Retry one job natively and return the replacement job."""
        retried = self.request("POST", f"/projects/{project}/jobs/{job}/retry", expected=(201, 200))
        if not isinstance(retried, dict):
            message = f"retrying job {job} returned no job"
            raise PilotError(message)
        return retried

    def cancel_pipeline(self, project: int, pipeline: int) -> None:
        """Cancel one running pipeline natively."""
        self.request(
            "POST", f"/projects/{project}/pipelines/{pipeline}/cancel", expected=(200, 201)
        )

    def waiting_for_runner(self, project: int, pipeline: int, timeout: float) -> bool:
        """
        Report whether one pipeline never left the queue.

        A job that no runner accepts stays ``created`` forever, which otherwise looks exactly
        like a slow pipeline. Only an all-created pipeline counts: a job that started, or
        already reached an outcome, proves a runner picked it up.
        """
        deadline = time.monotonic() + timeout
        while time.monotonic() < deadline:
            statuses = [str(job.get("status")) for job in self.jobs(project, pipeline)]
            if statuses and all(status == "created" for status in statuses):
                return True
            if any(status != "pending" for status in statuses):
                return False
            time.sleep(POLL_INTERVAL)
        return True


def _identity(value: JsonValue, label: str) -> int:
    """Require an identity the instance actually generated."""
    number = value.get("id") if isinstance(value, dict) else None
    if not isinstance(number, int) or isinstance(number, bool):
        message = f"the instance returned no integer identity for the {label}"
        raise PilotError(message)
    return number


def _watch(
    poll: Callable[[], dict[str, Any] | None],
    accept: Callable[[dict[str, Any]], bool],
    timeout: float,
    describe: str,
) -> dict[str, Any]:
    """Poll one observer until it satisfies a condition or the deadline passes."""
    deadline = time.monotonic() + timeout
    last: dict[str, Any] | None = None
    while time.monotonic() < deadline:
        last = poll()
        if last is not None and accept(last):
            return last
        time.sleep(POLL_INTERVAL)
    message = f"{describe} did not happen within {timeout:.0f} seconds (last={last})"
    raise PilotError(message)


def _head_pipeline(
    client: PilotClient, project: int, merge_request: int, sha: str
) -> dict[str, Any] | None:
    """Return the MR's head pipeline once it carries this exact commit."""
    value = client.get(f"/projects/{project}/merge_requests/{merge_request}")
    if not isinstance(value, dict):
        return None
    head = value.get("head_pipeline")
    if isinstance(head, dict) and head.get("sha") == sha:
        return cast("dict[str, Any]", head)
    return None


def _job_named(jobs: list[dict[str, Any]], name: str) -> dict[str, Any] | None:
    """Return the newest job with one compiler-owned name."""
    matches = [job for job in jobs if job.get("name") == name]
    return matches[-1] if matches else None


def _attempt_ids(jobs: list[dict[str, Any]], name: str) -> list[int]:
    """List every job identity a name has had, oldest first, which is how a retry is seen."""
    return [
        int(str(job["id"]))
        for job in sorted(jobs, key=lambda item: int(str(item.get("id", 0))))
        if job.get("name") == name and str(job.get("id", "")).isdigit()
    ]


def observe_execution(
    client: PilotClient,
    project: int,
    *,
    timeout: float,
    plan: Scenario,
) -> dict[str, Any]:
    """
    Follow one real pipeline to the outcome the scenario asked for.

    The pipeline identity, the job name, the retry flag, the cancellation flag and the status
    that means a job is executing all travel together in the scenario they belong to, so the
    observation cannot be asked to do something the recorded run never requested.

    A cancellation is issued from outside, because the pilot qualifies GitLab's native
    cancel path rather than a script exiting with a chosen status. A retry is likewise a
    native retry of the *same* job, so the evidence shows a new job identity inside the same
    pipeline, which is the property the runtime's per-job acknowledgement depends upon.
    """
    pipeline, job_name = plan.pipeline, plan.job
    cancel, retry, running = plan.cancel, plan.retry, plan.running
    if client.waiting_for_runner(project, pipeline, min(timeout, 300.0)):
        message = (
            f"pipeline {pipeline} scheduled no job; the {RUNNER_TAG!r} runner did not pick it up"
        )
        raise PilotError(message)
    if cancel:
        _watch(
            lambda: client.pipeline(project, pipeline),
            lambda item: str(item.get("status")) == running,
            timeout,
            f"pipeline {pipeline} never reached the {running!r} status",
        )
        client.cancel_pipeline(project, pipeline)
    terminal = client.wait_pipeline(project, pipeline, timeout)
    jobs = client.jobs(project, pipeline)
    job = _job_named(jobs, job_name)
    if job is None:
        message = f"pipeline {pipeline} ran no {job_name} job"
        raise PilotError(message)
    attempts = _attempt_ids(jobs, job_name)
    retried: dict[str, Any] | None = None
    if retry and str(job.get("status")) in {"failed", "success"}:
        replacement = client.retry_job(project, int(str(job["id"])))
        retried = _watch(
            lambda: next(
                (
                    item
                    for item in client.jobs(project, pipeline)
                    if item.get("id") == replacement.get("id")
                    and str(item.get("status")) in TERMINAL_STATUSES
                ),
                None,
            ),
            lambda item: item is not None,
            timeout,
            f"retried job {replacement.get('id')} did not finish",
        )
        terminal = client.pipeline(project, pipeline)
    trace = client.trace(project, int(str(job["id"])))
    artifact = client.artifact(project, int(str(job["id"])), RESULT_PATH)
    return {
        "pipeline": {
            "id": terminal.get("id"),
            "status": terminal.get("status"),
            "sha": terminal.get("sha"),
            "source": terminal.get("source"),
            "ref": terminal.get("ref"),
        },
        "job": {
            "id": job.get("id"),
            "name": job.get("name"),
            "status": job.get("status"),
            "stage": job.get("stage"),
            "failure_reason": job.get("failure_reason"),
            "tag_list": [str(tag) for tag in job.get("tag_list", []) or []],
            "runner": _runner_description(job),
            "artifacts_expire_in": job.get("artifacts_expire_in"),
        },
        "attempts": attempts,
        "retry": (
            None if retried is None else {"id": retried.get("id"), "status": retried.get("status")}
        ),
        "trace": trace_summary(trace),
        "artifact": artifact,
    }


def _runner_description(job: dict[str, Any]) -> dict[str, Any]:
    """Report the runner that executed a job, without its credentials or endpoint."""
    runner = job.get("runner")
    if not isinstance(runner, dict):
        return {"described": False}
    return {
        "described": True,
        "id": runner.get("id"),
        "description": runner.get("description"),
        "online": runner.get("online"),
        "tags": [str(tag) for tag in runner.get("tags", []) or []],
        "runner_type": runner.get("runner_type"),
    }


def execution_evidence(job: dict[str, Any], observation: dict[str, Any]) -> dict[str, Any]:
    """
    Decide what one real execution proves, from the trace and artifact it left behind.

    These are the assertions that make an execution-only pass mean something on the pilot
    pair: the runtime was installed from the offline index at the pinned version, the
    publication write credential was absent, the native job status and the admitted result
    agree, and a declared report adapter's finding survived into that result. The trace and
    the artifact are read off the observation, because that is where the summary lives: the
    job record alone carries neither, and asking the job for them would silently report every
    one of these properties as unproven.
    """
    trace = observation.get("trace") if isinstance(observation.get("trace"), dict) else {}
    tail = "\n".join(str(line) for line in trace.get("tail", []) or [])
    artifact = observation.get("artifact")
    artifact = artifact if isinstance(artifact, dict) else {}
    result = artifact.get("result")
    result = result if isinstance(result, dict) else {}
    return {
        "native_status": job.get("status"),
        "installed_pinned_runtime": f"quality-graph-gitlab=={RUNTIME_VERSION}" in tail,
        "installed_from_offline_index": "wheelhouse" in tail or "PIP_NO_INDEX" in tail,
        "write_credential_absent": "QG_GITLAB_TOKEN" in tail and "AssertionError" not in tail,
        "result_artifact_present": artifact.get("present") is True,
        "result_status": result.get("status"),
        "result_findings": len(result.get("findings", []) or []) if result.get("findings") else 0,
        "graph_digest_bound": bool(result.get("graph_digest") or result.get("graphDigest")),
    }


def expected_trace_lines(job: dict[str, Any]) -> list[str]:
    """Expose the trace tail one observation summarized, for a downstream assertion."""
    summary = job.get("trace")
    tail = summary.get("tail") if isinstance(summary, dict) else None
    return [str(line) for line in tail] if isinstance(tail, list) else []


def scenario_result(
    name: str, expected: str, observation: dict[str, Any], error: str | None = None
) -> dict[str, Any]:
    """Classify one scenario without ever presenting an observed failure as a pass."""
    pipeline = observation.get("pipeline") if isinstance(observation.get("pipeline"), dict) else {}
    job = observation.get("job") if isinstance(observation.get("job"), dict) else {}
    observed = str(job.get("status", "unknown"))
    attempts = observation.get("attempts")
    retries = len(attempts) - 1 if isinstance(attempts, list) and attempts else 0
    return {
        "scenario": name,
        "expected_status": expected,
        "observed_status": observed,
        "passed": error is None and observed == expected,
        "error": error,
        "pipeline_id": pipeline.get("id"),
        "job_id": job.get("id"),
        "runner_tags": job.get("tag_list"),
        "retries_observed": retries,
        "retry": observation.get("retry"),
        "execution": execution_evidence(cast("dict[str, Any]", job), observation),
        "observation": observation,
    }


def publisher_preflight(pinned: GitLabRelease) -> dict[str, JsonValue]:
    """
    Record the trusted-publication verdict as refused, with the reason that produced it.

    This is not an untested gap: the research plan and the version matrix both say the
    private-project merge-request and note reads that the acknowledgement gate performs are
    undocumented for a job token on this pair, so publication must not be enabled and the
    preflight must not report PASS. Reporting the same verdict constant the probe gate uses
    keeps the two records comparable, and it is derived from the recorded release rather
    than from a status the run could not have observed.
    """
    return {
        "verdict": BLOCKED,
        "documented_job_token_reads": list(pinned.job_token_reads),
        "published_reads_documented": pinned.published_job_token_reads,
        "declaration_presentation": "none",
        "publisher_admission_jobs_generated": False,
        "reason": (
            "The pilot pair documents neither the private-project merge-request read nor the "
            "paginated note read the acknowledgement gate performs with CI_JOB_TOKEN, so no "
            "publisher trigger, webhook or write credential was configured and no publication "
            "behaviour is claimed on this release."
        ),
        "remediation": (
            "Qualify publication on a release that documents both reads, per "
            "docs/plans/136-gitlab-research.md; do not enable it on this pair."
        ),
    }


def run(arguments: argparse.Namespace) -> dict[str, Any]:
    """
    Execute one full pilot pass and return its sanitized evidence document.

    The run is deliberately sequential and single-project: the pilot pair's runner is a
    shared local resource, and interleaving scenarios would make a retry or a cancellation
    ambiguous. Every failure is captured into the evidence document rather than lost, so an
    operator sees which step refused rather than a stack trace.
    """
    pinned = release(arguments.version)
    redactor = Redactor()
    document: dict[str, Any] = {
        "schema": "quality-graph.gitlab-pilot-execution.v1",
        "generated_at": datetime.now(UTC).isoformat(timespec="seconds"),
        "profile": "execution-only",
        "pinned": {
            "series": pinned.series,
            "ce_version": pinned.ce_version,
            "runner_version": pinned.runner_version,
            "note": pinned.note,
        },
        "instance": {"host_origin": arguments.server, "internal_origin": INTERNAL_SERVER},
        "scenarios": [],
        "verdict": "incomplete",
    }
    project_name = f"{PROJECT_PREFIX}-{pinned.series}-{secrets.token_hex(3)}"
    with PilotClient(arguments.server, arguments.token_file, redactor) as client:
        try:
            document["instance"]["pin_check"] = client.require_pilot_pair(pinned)
            document["runner"] = client.require_runner_tag()
            document["project"] = client.create_project(project_name)
            project = int(document["project"]["id"])
            document["offline_index"] = {
                "keys": client.set_variables(project, OFFLINE_INDEX),
                "source": "laboratory wheelhouse",
            }
            baseline = client.commit(project, "main", BASELINE_FILES, "pilot baseline")
            document["baseline_commit"] = baseline
            results, fatal = _run_scenarios(client, project, arguments, redactor)
            document["scenarios"].extend(results)
            if fatal is None:
                document["push_pipeline"] = _run_push_pipeline(
                    client, project, redactor, timeout=arguments.timeout
                )
            else:
                document["failure"] = fatal
            document["publisher_preflight"] = publisher_preflight(pinned)
            document["cleanup"] = _cleanup(client, arguments)
        except (PilotError, httpx.HTTPError) as error:
            detail = redactor.text(str(error))
            document["failure"] = {"type": type(error).__name__, "detail": detail}
            document["cleanup"] = _cleanup(client, arguments)
    document["verdict"] = verdict(document)
    return redactor.payload(document)


def _cleanup(client: PilotClient, arguments: argparse.Namespace) -> dict[str, Any]:
    """Delete the disposable project unless the operator asked to inspect it afterwards."""
    if arguments.keep_project:
        return {"deleted_projects": [], "kept_for_inspection": True}
    return {"deleted_projects": client.delete_projects(), "kept_for_inspection": False}


def prerequisites(arguments: argparse.Namespace) -> dict[str, Any]:
    """
    Record the local prerequisites a pilot pass needs, without starting anything.

    Rendering the definition needs image digests, which only the operator can resolve for
    the upstream tags, so nothing here invents one: the references the pin names are
    reported so the ``--digest`` arguments can be copied, and creating a container,
    publishing wheels or registering a runner stays entirely with the operator. The evidence
    records those steps as outstanding instead of pretending they happened.
    """
    pinned = release(arguments.version)
    return {
        "definition": f"gitlab-{pinned.ce_version}",
        "expected_images": expected_images(pinned),
        "runner_tag": RUNNER_TAG,
        "outstanding": [
            "start the rendered laboratory definition",
            "publish the candidate wheels into the laboratory wheelhouse",
            f"register a runner carrying the {RUNNER_TAG} tag",
        ],
    }


def _run_scenarios(
    client: PilotClient,
    project: int,
    arguments: argparse.Namespace,
    redactor: Redactor,
) -> tuple[list[dict[str, Any]], dict[str, str] | None]:
    """
    Run every execution scenario on its own merge request, in declaration order.

    A scenario that cannot be driven at all is recorded against its own name and the run
    continues, so the evidence says which of the three the instance refused rather than
    stopping at the first. Two refusals are different, and both stop the run:

    * a credential the instance rejected, because nothing further can be observed;
    * a CI Lint refusal, because the *same* generated configuration is what every remaining
      scenario and the push flow would submit, so a rejected configuration is a verdict about
      the pilot, not about one scenario. Continuing would spend three more pipelines and then
      report executions that the instance had already declined to run.
    """
    results: list[dict[str, Any]] = []
    for scenario in SCENARIOS:
        try:
            results.append(_run_scenario(client, project, scenario, arguments))
        except LintRefusedError as error:
            results.append(_failed_scenario(scenario, redactor, error))
            return results, _failure(redactor, error)
        except httpx.HTTPStatusError as error:
            if error.response.status_code not in {401, 403}:
                results.append(_failed_scenario(scenario, redactor, error))
                continue
            return results, _failure(redactor, error)
        except (PilotError, httpx.HTTPError, ValueError) as error:
            results.append(_failed_scenario(scenario, redactor, error))
    return results, None


def _failed_scenario(scenario: Scenario, redactor: Redactor, error: Exception) -> dict[str, Any]:
    """Record one scenario the instance could not be driven through, with its reason."""
    return {
        "scenario": scenario.name,
        "expected_status": scenario.expected,
        "observed_status": "not observed",
        "passed": False,
        "error": redactor.text(str(error)),
    }


def _failure(redactor: Redactor, error: Exception) -> dict[str, str]:
    """Name a fatal step by its type and sanitized message, never by a secret."""
    return {"type": type(error).__name__, "detail": redactor.text(str(error))}


def _run_scenario(
    client: PilotClient, project: int, scenario: Scenario, arguments: argparse.Namespace
) -> dict[str, Any]:
    """Drive one scenario: generate, commit, open a merge request, gate on CI Lint, observe."""
    source = declaration(scenario.script, junit=scenario.junit)
    files = generated_files(source)
    job_name = pilot_job(files)
    branch = f"qg-pilot-{scenario.name}-{secrets.token_hex(3)}"
    client.branch(project, branch, "main")
    sha = client.commit(
        project,
        branch,
        {"qg.yaml": source, **files},
        f"pilot scenario {scenario.name}",
    )
    merge_request = client.merge_request(project, branch, f"Quality Graph pilot {scenario.name}")
    head = _watch(
        lambda: _head_pipeline(client, project, merge_request, sha),
        lambda item: item is not None,
        arguments.timeout,
        f"merge request {merge_request} never carried commit {sha[:8]}",
    )
    pipeline = int(str(head["id"]))
    # CI Lint is the gate between "the instance accepted the commit" and "the instance will
    # run this graph", so it is asked after the merge request exists but before anything is
    # waited for, retried or cancelled. A refused configuration therefore cannot leave a
    # pipeline claim, a retry claim or a cancellation claim behind it.
    lint = client.lint(project, lint_target(files))
    if lint["status"] != "valid":
        message = f"CI Lint refused the merged configuration: {lint['errors']}"
        raise LintRefusedError(message)
    observation = observe_execution(
        client,
        project,
        timeout=arguments.timeout,
        plan=replace(
            scenario,
            running=arguments.running_status,
            pipeline=pipeline,
            job=job_name,
        ),
    )
    result = scenario_result(scenario.name, scenario.expected, observation)
    result["merge_request"] = merge_request
    result["branch"] = branch
    result["head_sha"] = sha
    result["ci_lint"] = lint
    return result


def _run_push_pipeline(
    client: PilotClient, project: int, redactor: Redactor, *, timeout: float
) -> dict[str, Any]:
    """
    Prove the branch flow starts from an ordinary push, not only from a merge request.

    The pilot plan requires the jobs-only include to be authorized for both events by the
    root file itself; an MR-only pass would leave the push rule unexercised.
    """
    try:
        files = generated_files(declaration(SUCCESS_SCRIPT))
        branch = f"qg-pilot-push-{secrets.token_hex(3)}"
        client.branch(project, branch, "main")
        # Every scenario branch also carries a push pipeline, because the root file authorizes
        # ordinary branch pipelines; the new commit's identity is the only selector that can
        # tell this run's push pipeline from any of those.
        sha = client.commit(
            project, branch, {"qg.yaml": declaration(SUCCESS_SCRIPT), **files}, "pilot push flow"
        )
        created = _watch(
            lambda: next(
                (item for item in client.branch_pipelines(project) if item.get("sha") == sha), None
            ),
            lambda item: item is not None,
            min(120.0, timeout),
            "no branch pipeline appeared for the push flow",
        )
        pipeline = client.wait_pipeline(project, int(str(created["id"])), timeout=timeout)
        jobs = client.jobs(project, int(str(created["id"])))
        job = _job_named(jobs, "qg:push:verify")
        return {
            "started": True,
            "pipeline_id": pipeline.get("id"),
            "status": pipeline.get("status"),
            "job_status": None if job is None else job.get("status"),
            "source": pipeline.get("source"),
        }
    except (PilotError, httpx.HTTPError, ValueError) as error:
        return {"started": False, "error": redactor.text(str(error))}


def verdict(document: dict[str, Any]) -> str:
    """
    Report the pass/fail state of one pilot document.

    A pass requires the instance to have matched the pin, every scenario to have produced
    its expected native status from a real job on the declared tag, the retry and
    cancellation to have been observed natively, and the publisher preflight to have been
    recorded as refused. Anything else is ``incomplete``, so a partially observed run can
    never be filed as a qualification.
    """
    if document.get("failure"):
        return "failed"
    instance = document.get("instance")
    pin = instance.get("pin_check") if isinstance(instance, dict) else None
    if not isinstance(pin, dict) or pin.get("matches_pin") is not True:
        return "failed"
    scenarios = document.get("scenarios")
    if not isinstance(scenarios, list) or len(scenarios) != len(SCENARIOS):
        return "incomplete"
    if not all(_scenario_passed(item) for item in scenarios):
        return "failed"
    preflight = document.get("publisher_preflight")
    if not isinstance(preflight, dict) or preflight.get("verdict") != BLOCKED:
        return "failed"
    return "passed"


def _scenario_passed(item: JsonValue) -> bool:
    """Require a scenario to have passed, and a retry scenario to have retried."""
    if not isinstance(item, dict) or item.get("passed") is not True:
        return False
    if item.get("expected_status") != "failed":
        return True
    return isinstance(item.get("retries_observed"), int) and item["retries_observed"] >= 1


def write_evidence(document: dict[str, Any], directory: Path, pinned: str) -> Path:
    """
    Persist one sanitized evidence document with private permissions.

    The size bound is a security control rather than tidiness: an unbounded document would
    otherwise be the one path by which a large captured payload — a trace, an artifact, an
    error message — could reach disk with a credential still inside it.
    """
    encoded = json.dumps(document, indent=2, sort_keys=True, default=str)
    if len(encoded.encode()) > EVIDENCE_LIMIT:
        message = f"pilot evidence exceeded {EVIDENCE_LIMIT} bytes; refusing to persist it"
        raise PilotError(message)
    destination = directory / f"{EVIDENCE_PREFIX}-{pinned}.json"
    destination.parent.mkdir(parents=True, exist_ok=True, mode=0o700)
    descriptor = os.open(destination, os.O_WRONLY | os.O_CREAT | os.O_TRUNC, 0o600)
    with os.fdopen(descriptor, "w") as handle:
        handle.write(encoded + "\n")
    return destination


def build_parser() -> argparse.ArgumentParser:
    """Expose the pilot run and the only secret it can read, which is a path."""
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument(
        "--token-file",
        type=Path,
        default=DEFAULT_TOKEN_FILE,
        help="file holding the local instance credential (never a secret on the command line)",
    )
    parser.add_argument("--server", default=SERVER, help="host loopback origin of the laboratory")
    parser.add_argument(
        "--version",
        default=PILOT_SERIES,
        help="recorded CE series to qualify, defaulting to the execution-only pilot pair",
    )
    parser.add_argument(
        "--timeout",
        type=float,
        default=DEFAULT_TIMEOUT,
        help="seconds to wait for one real pipeline to reach its outcome",
    )
    parser.add_argument(
        "--evidence-dir",
        type=Path,
        default=STATE,
        help="ignored laboratory state directory to write sanitized evidence into",
    )
    parser.add_argument(
        "--keep-project",
        action="store_true",
        help="leave the disposable project in place for debugging instead of deleting it",
    )
    parser.add_argument(
        "--show-prerequisites",
        action="store_true",
        help="render the pinned definition and report what still has to be started locally",
    )
    parser.add_argument(
        "--running-status",
        default="running",
        help="native pipeline status that means a job is executing",
    )
    return parser


def main(argv: Sequence[str] | None = None) -> int:
    """
    Run the pilot and report a verdict.

    The document printed to stdout is the sanitized evidence itself: it has already passed
    through the redactor, so nothing is withheld at the printing step that was not withheld
    earlier, and an operator sees exactly what was recorded.
    """
    arguments = build_parser().parse_args(argv)
    pinned = release(arguments.version)
    if pinned.series != PILOT_SERIES:
        sys.stderr.write(
            f"{pinned.ce_version} is not the execution-only pilot pair; "
            f"use --version {PILOT_SERIES} or the end-to-end scenario suite\n"
        )
        return 2
    if arguments.show_prerequisites:
        sys.stdout.write(json.dumps(prerequisites(arguments), indent=2, sort_keys=True) + "\n")
        return 0
    document = run(arguments)
    encoded = json.dumps(document, indent=2, sort_keys=True, default=str)
    sys.stdout.write(encoded + "\n")
    if len(encoded.encode()) <= EVIDENCE_LIMIT:
        write_evidence(document, arguments.evidence_dir, pinned.ce_version)
    return 0 if document.get("verdict") == "passed" else 1


if __name__ == "__main__":
    sys.exit(main())
