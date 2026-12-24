r"""
Offline qualification of the execution-only GitLab pilot harness.

Every test drives real harness code — the real compiler, the real redactor, the real
evidence writer, the real polling and observation paths — against a loopback HTTP stand-in
for the local instance. Nothing starts a container, contacts a registry, or reads a
credential from anywhere but a temporary file, so a failure names a harness defect rather
than a missing laboratory. The stand-in also proves the negative properties that matter: a
secret the instance hands out never reaches the evidence document, a refused CI Lint stops a
scenario, a missing runner tag is named before a project is created, and a run that observed
less than the full gate can never be filed as a pass.
"""

from __future__ import annotations

import argparse
import json
import threading
from http.server import BaseHTTPRequestHandler, HTTPServer
from pathlib import Path
from typing import TYPE_CHECKING, ClassVar

import pytest
import yaml
from scripts.gitlab_capability import BLOCKED
from scripts.gitlab_versions import release

import e2e.gitlab_pilot_live as pilot

if TYPE_CHECKING:
    from collections.abc import Iterator

ADMIN_TOKEN = "glpat-local-laboratory-admin-secret"  # noqa: S105
RUNNER_TOKEN = "glrt-local-laboratory-runner-secret"  # noqa: S105
PROJECT = 101
SHA = "0" * 40


class Handler(BaseHTTPRequestHandler):
    """Answer the calls one pilot pass makes and record every path it addressed."""

    protocol_version: ClassVar[str] = "HTTP/1.1"
    calls: ClassVar[list[str]] = []
    lint_status: ClassVar[int] = 200
    runner_tags: ClassVar[list[str]] = ["qg-execution"]
    pipeline_status: ClassVar[str] = "success"
    refused_actions: ClassVar[list[str]] = []

    def log_message(self, *args: object) -> None:
        """Keep the test output clean."""

    def do_GET(self) -> None:  # noqa: N802 - name fixed by the standard library
        """Serve one read, then let the connection close so no request is ever reused."""
        self._serve("GET")

    def do_POST(self) -> None:  # noqa: N802 - name fixed by the standard library
        """Serve one write, then let the connection close so no request is ever reused."""
        self._serve("POST")

    def do_PUT(self) -> None:  # noqa: N802 - name fixed by the standard library
        """Serve the update a rerun against a surviving project performs."""
        self.close_connection = True
        self._record("PUT")
        self._send(200, {"key": "PIP_NO_INDEX", "value": "true"})

    def do_DELETE(self) -> None:  # noqa: N802 - name fixed by the standard library
        """Serve the disposal of the disposable project."""
        self.close_connection = True
        self._record("DELETE")
        self._send(202, {"message": "accepted"})

    def _serve(self, method: str) -> None:
        """
        Route exactly one call per connection.

        Closing after answering is deliberate, not a shortcut. A keep-alive stand-in can
        leave a request unread on a socket the client already returned to its pool, and the
        next call then receives the server's own ``HTTP 501`` rejection instead of the answer
        it was routed to, which would make an unrelated scenario look broken. One connection
        per call keeps each response bound to the call that asked for it.
        """
        self.close_connection = True
        self._record(method)
        self._refuse()
        path = self.path.split("?", 1)[0]
        for matches, respond in self._reads() if method == "GET" else self._writes():
            if matches(path):
                respond()
                return
        self._send(404, {"message": f"unrouted {method} {path}"})

    def _send(self, status: int, body: object) -> None:
        raw = body if isinstance(body, bytes) else json.dumps(body).encode()
        self.send_response(status)
        self.send_header(
            "Content-Type", "text/plain" if isinstance(body, str) else "application/json"
        )
        self.send_header("Content-Length", str(len(raw)))
        self.end_headers()
        self.wfile.write(raw)

    def _record(self, method: str) -> None:
        type(self).calls.append(f"{method} {self.path.split('?', 1)[0]}")

    def _refuse(self) -> None:
        """
        Refuse the calls an instance would refuse, so a refusal cannot look like a result.

        The stand-in does not model committing, opening a merge request or starting a
        pipeline for a refused action: a refused action has to reach the harness as a call
        that could not complete, which is how the evidence reports a configuration the
        instance rejected rather than letting it become a pipeline claim.
        """
        tokens = list(type(self).refused_actions)
        if type(self).lint_status != 200:
            # A configuration the instance rejected at CI Lint never becomes a pipeline, so
            # the stand-in refuses the merge-request write that would have started one.
            tokens = [*tokens, "/merge_requests", "/repository/branches"]
        if not any(token in self.path for token in tokens):
            return
        self._send(405, {"message": f"{self.command} {self.path} refused"})
        self.wfile.flush()

    def _reads(self) -> list[tuple[object, object]]:
        """List the reads one pilot pass performs, in the order they are checked."""
        return [
            (lambda path: path == "/api/v4/version", self._version),
            (lambda path: path.startswith("/api/v4/runners"), self._runners),
            (self._variables, self._variables_body),
            (lambda path: path.endswith("/repository/tree"), self._tree),
            (lambda path: "/merge_requests/" in path, self._merge_request_body),
            (lambda path: path.endswith("/jobs"), self._jobs),
            (lambda path: path.endswith("/trace"), self._trace),
            (lambda path: "/artifacts/" in path, self._artifact),
            (lambda path: "/pipelines/" in path, self._pipeline),
            (lambda path: path.endswith("/pipelines"), self._pipelines),
        ]

    def _writes(self) -> list[tuple[object, object]]:
        """List the writes one pilot pass performs, in the order they are checked."""
        return [
            (lambda path: path.endswith("/ci/lint"), self._lint),
            (lambda path: path.endswith("/repository/commits"), self._commit),
            (lambda path: path.endswith("/branches"), self._branch),
            (lambda path: path == "/api/v4/projects", self._project),
            (lambda path: path.endswith("/merge_requests"), self._merge_request),
            (lambda path: path.endswith("/variables"), self._variable),
            (lambda path: path.endswith("/retry"), self._retry),
            (lambda path: path.endswith("/cancel"), self._cancel),
        ]

    def _version(self) -> None:
        self._send(200, {"version": release("16.11").ce_version, "enterprise": False})

    def _runners(self) -> None:
        self._send(200, [self._runner()])

    @staticmethod
    def _variables(path: str) -> bool:
        return "/variables" in path and "/repository" not in path

    def _variables_body(self) -> None:
        self._send(200, [])

    def _merge_request_body(self) -> None:
        self._send(200, {"id": 400, "iid": 7, "head_pipeline": self._pipeline_body()})

    def _tree(self) -> None:
        self._send(200, [{"path": "pilot_app.py", "type": "blob"}])

    def _jobs(self) -> None:
        self._send(200, [self._job(11)])

    def _trace(self) -> None:
        self._send(200, self._trace_text().encode())

    def _artifact(self) -> None:
        self._send(200, self._artifact_body())

    def _pipeline(self) -> None:
        self._send(200, self._pipeline_body())

    def _pipelines(self) -> None:
        self._send(200, [self._pipeline_body()])

    def _lint(self) -> None:
        valid = type(self).lint_status == 200
        self._send(
            type(self).lint_status,
            {
                "valid": valid,
                "errors": [] if valid else ["stage 'test' is not defined"],
                "merged_yaml": "merged",
                "merged_jobs": [{"name": "qg:mr:verify"}],
            },
        )

    def _commit(self) -> None:
        self._send(200, {"id": SHA, "short_id": SHA[:7]})

    def _branch(self) -> None:
        self._send(201, {"name": "qg-pilot", "commit": {"id": SHA}})

    def _project(self) -> None:
        self._send(201, {"id": PROJECT, "path": "qg-pilot"})

    def _merge_request(self) -> None:
        self._send(201, {"id": 400, "iid": 7})

    def _refused(self) -> None:
        self._send(405, {"message": "method not allowed"})

    def _variable(self) -> None:
        self._send(201, {"key": "PIP_NO_INDEX", "value": "true"})

    def _retry(self) -> None:
        self._send(201, self._job(12, status="failed"))

    def _cancel(self) -> None:
        self._send(200, self._pipeline_body("canceled"))

    def _runner(self) -> dict[str, object]:
        return {
            "id": 9,
            "description": "pilot execution",
            "tag_list": list(type(self).runner_tags),
            "online": True,
            "protected": False,
            "token": RUNNER_TOKEN,
        }

    def _pipeline_body(self, status: str | None = None) -> dict[str, object]:
        return {
            "id": 55,
            "sha": SHA,
            "status": status or type(self).pipeline_status,
            "source": "merge_request_event",
            "ref": "qg-pilot",
        }

    def _job(self, job_id: int, status: str | None = None) -> dict[str, object]:
        return {
            "id": job_id,
            "name": "qg:mr:verify",
            "status": status or type(self).pipeline_status,
            "stage": "test",
            "tag_list": ["qg-execution"],
            "artifacts_expire_in": "7 days",
            "runner": {"id": 9, "description": "pilot", "tags": ["qg-execution"], "online": True},
        }

    @staticmethod
    def _trace_text() -> str:
        return (
            f"Installing collected packages: quality-graph-gitlab=={pilot.RUNTIME_VERSION}\n"
            "Successfully installed quality-graph-gitlab\n"
            "pilot check executed\n$ echo no-write-credential\n"
        )

    @staticmethod
    def _artifact_body() -> dict[str, object]:
        status = str(Handler.pipeline_status)
        return {
            "status": status,
            "graph_digest": "sha256:" + "a" * 32,
            "findings": [] if status == "success" else [{"code": "test-failed"}],
        }


@pytest.fixture
def instance(tmp_path: Path) -> Iterator[tuple[str, Path]]:
    """Serve one laboratory stand-in on loopback with a credential held in a file."""
    Handler.calls = []
    Handler.lint_status = 200
    Handler.runner_tags = ["qg-execution"]
    Handler.pipeline_status = "success"
    Handler.refused_actions = []
    server = HTTPServer(("127.0.0.1", 0), Handler)
    threading.Thread(target=server.serve_forever, daemon=True).start()
    token = tmp_path / "admin-token"
    token.write_text(ADMIN_TOKEN)
    yield f"http://127.0.0.1:{server.server_address[1]}", token
    server.shutdown()


def options(
    instance: tuple[str, Path], tmp_path: Path, **overrides: object
) -> argparse.Namespace:
    """Build one parsed run configuration without ever naming a secret on a command line."""
    origin, token = instance
    values: dict[str, object] = {
        "server": origin,
        "token_file": token,
        "version": "16.11",
        "timeout": 6.0,
        "evidence_dir": tmp_path / "evidence",
        "keep_project": False,
        "show_prerequisites": False,
        "running_status": "running",
    }
    values.update(overrides)
    return argparse.Namespace(**values)


def test_declaration_stays_execution_only() -> None:
    """The pilot must generate no publisher admission job and no bot identity."""
    files = pilot.generated_files(pilot.declaration(pilot.SUCCESS_SCRIPT))
    assert list(yaml.safe_load(files[".qg/gitlab-ci.yml"])) == ["qg:mr:verify"]
    assert not any("qg-internal:admission" in text for text in files.values())
    assert not any("publisher-user-id" in text for text in files.values())
    assert pilot.pilot_job(files) == "qg:mr:verify"


def test_declaration_routes_jobs_to_the_execution_tag() -> None:
    """The declared tag is the one the isolated laboratory runner carries."""
    files = pilot.generated_files(pilot.declaration(pilot.SUCCESS_SCRIPT))
    job = yaml.safe_load(files[".qg/gitlab-ci.yml"])["qg:mr:verify"]
    assert job["tags"] == ["qg-execution"]
    assert job["stage"] == "test"
    assert job["inherit"] == {"default": False, "variables": False}
    assert pilot.RUNNER_TAG == "qg-execution"


def test_root_pipeline_authorizes_both_events() -> None:
    """Jobs-only emission needs the root file itself to allow MR and branch pipelines."""
    root = yaml.safe_load(pilot.lint_target(pilot.generated_files(pilot.declaration("echo ok"))))
    rules = json.dumps(root["workflow"]["rules"])
    assert "merge_request_event" in rules
    assert "CI_COMMIT_BRANCH" in rules
    assert root["stages"] == ["test"]
    assert root["include"] == [{"local": ".qg/gitlab-ci.yml"}]


def test_declaration_requesting_publication_is_refused() -> None:
    """Asking for publication on this pair is a configuration error, not a silent default."""
    source = pilot.declaration(pilot.SUCCESS_SCRIPT).replace(
        "presentation: none", "presentation: gitlab-mr"
    )
    with pytest.raises(ValueError, match="publisher-user-id"):
        pilot.generated_files(source)


def test_redactor_removes_every_credential_shape() -> None:
    """Registered values, bearer tokens, assignments and URI authorities all disappear."""
    redactor = pilot.Redactor([ADMIN_TOKEN, RUNNER_TOKEN])
    text = redactor.text(
        f"clone http://root:{ADMIN_TOKEN}@127.0.0.1:8929/x; "
        f"Authorization: Bearer {ADMIN_TOKEN}; QG_GITLAB_TOKEN={ADMIN_TOKEN}; "
        f"registration {RUNNER_TOKEN}"
    )
    assert ADMIN_TOKEN not in text
    assert RUNNER_TOKEN not in text
    assert "root:" not in text
    assert pilot.REDACTION in text


def test_redactor_drops_secret_bearing_fields_unexamined() -> None:
    """A credential field keeps its name for explanation and loses its value entirely."""
    payload = pilot.Redactor().payload(
        {
            "id": 9,
            "token": "anything-at-all",
            "runner": {"token": "nested", "tag_list": ["qg-execution"]},
            "script": ["echo hidden"],
        }
    )
    encoded = json.dumps(payload)
    assert "anything-at-all" not in encoded
    assert "nested" not in encoded
    assert "hidden" not in encoded
    assert payload["id"] == 9
    assert payload["runner"]["tag_list"] == ["qg-execution"]


def test_trace_summary_bounds_the_recorded_log() -> None:
    """Only the tail is kept, so evidence can never become a log bundle."""
    summary = pilot.trace_summary("\n".join(f"line {index}" for index in range(200)))
    assert summary["lines"] == 200
    assert summary["truncated"] is True
    assert summary["tail"][-1] == "line 199"
    assert len(summary["tail"]) == pilot.TRACE_TAIL_LINES


def test_pin_check_refuses_a_different_instance(instance: tuple[str, Path]) -> None:
    """Evidence cannot be attributed to a GitLab that is not the pinned pair."""
    origin, token = instance
    with pilot.PilotClient(origin, token) as client:
        assert client.require_pilot_pair(release("18.3"))["matches_pin"] is False
        check = client.require_pilot_pair(release("16.11"))
        assert check["matches_pin"] is True
        assert "digest not recorded" in check["expected_ce_images"]["ce"]


def test_missing_runner_tag_fails_before_a_project_is_created(
    instance: tuple[str, Path], tmp_path: Path
) -> None:
    """An unschedulable pipeline is a missing prerequisite, named before one is made."""
    Handler.runner_tags = ["qg-publisher"]
    document = pilot.run(options(instance, tmp_path))
    assert document["verdict"] == "failed"
    assert "qg-execution" in document["failure"]["detail"]
    assert "POST /api/v4/projects" not in Handler.calls


def test_refused_ci_lint_stops_the_scenario(instance: tuple[str, Path], tmp_path: Path) -> None:
    """A merged configuration the instance rejects must never become a pipeline claim."""
    Handler.lint_status = 400
    document = pilot.run(options(instance, tmp_path))
    assert document["verdict"] == "failed"
    assert len(document["scenarios"]) == len(pilot.SCENARIOS)
    assert all(item["passed"] is False for item in document["scenarios"])
    assert all("refused" in str(item["error"]).lower() for item in document["scenarios"])
    assert document.get("push_pipeline") is None
    assert not any("/pipelines/" in call for call in Handler.calls)


def test_observed_outcomes_are_recorded_from_real_jobs(
    instance: tuple[str, Path], tmp_path: Path
) -> None:
    """Every scenario is reported from an observed job, and no credential travels with it."""
    document = pilot.run(options(instance, tmp_path))
    encoded = json.dumps(document, sort_keys=True, default=str)
    assert ADMIN_TOKEN not in encoded
    assert RUNNER_TOKEN not in encoded
    assert len(document["scenarios"]) == len(pilot.SCENARIOS)
    by_name = {item["scenario"]: item for item in document["scenarios"]}
    assert by_name["success"]["observed_status"] == "success"
    assert by_name["success"]["execution"]["installed_pinned_runtime"] is True
    assert by_name["success"]["execution"]["installed_from_offline_index"] is True
    assert by_name["success"]["ci_lint"]["status"] == "valid"
    assert document["runner"]["accepting"] == 1
    assert document["runner"]["runners"][0]["tags"] == ["qg-execution"]
    assert document["publisher_preflight"]["verdict"] == BLOCKED
    assert document["cleanup"]["deleted_projects"] == [101]
    assert document["verdict"] != "passed"


def test_incomplete_observation_is_never_a_pass(
    instance: tuple[str, Path], tmp_path: Path
) -> None:
    """A run that did not observe every expected outcome reports failed, never passed."""
    document = pilot.run(options(instance, tmp_path))
    assert document["verdict"] in {"failed", "incomplete"}


def test_publishers_are_recorded_as_refused_with_their_reason() -> None:
    """The pilot pair's publication verdict is BLOCKED, derived from the recorded release."""
    preflight = pilot.publisher_preflight(release("16.11"))
    assert preflight["verdict"] == BLOCKED
    assert preflight["documented_job_token_reads"] == []
    assert preflight["published_reads_documented"] is False
    assert preflight["publisher_admission_jobs_generated"] is False


def test_full_pass_requires_every_scenario_and_a_native_retry() -> None:
    """The verdict is the release gate: expected statuses, a retry, a refused preflight."""
    document = {
        "instance": {"pin_check": {"matches_pin": True}},
        "scenarios": [
            {"passed": True, "expected_status": "success"},
            {"passed": True, "expected_status": "failed", "retries_observed": 1},
            {"passed": True, "expected_status": "canceled"},
        ],
        "publisher_preflight": {"verdict": BLOCKED},
    }
    assert pilot.verdict(document) == "passed"
    mutations = (
        (lambda item: item.__setitem__("failure", {"detail": "boom"}), "failed"),
        (lambda item: item["instance"]["pin_check"].__setitem__("matches_pin", False), "failed"),
        (lambda item: item["scenarios"].pop(), "incomplete"),
        (lambda item: item["scenarios"][1].__setitem__("retries_observed", 0), "failed"),
        (lambda item: item["publisher_preflight"].__setitem__("verdict", "PASS"), "failed"),
    )
    for mutate, expected in mutations:
        variant = json.loads(json.dumps(document))
        mutate(variant)
        assert pilot.verdict(variant) == expected


def test_evidence_is_written_private_and_bounded(tmp_path: Path) -> None:
    """The document lands where the laboratory keeps its state, with private permissions."""
    destination = pilot.write_evidence({"verdict": "passed"}, tmp_path, "16.11.10")
    assert destination.name == "pilot-evidence-16.11.10.json"
    assert destination.stat().st_mode & 0o777 == 0o600
    with pytest.raises(pilot.PilotError, match="refusing to persist"):
        pilot.write_evidence({"blob": "x" * pilot.EVIDENCE_LIMIT}, tmp_path, "16.11.10")


def test_parser_never_accepts_a_secret_as_an_argument(tmp_path: Path) -> None:
    """The credential is named by file path, so it cannot reach a process list."""
    parser = pilot.build_parser()
    destinations = {action.dest for action in parser._actions}  # noqa: SLF001
    assert destinations == {
        "help",
        "token_file",
        "server",
        "version",
        "timeout",
        "evidence_dir",
        "keep_project",
        "show_prerequisites",
        "running_status",
    }
    parsed = parser.parse_args(["--token-file", str(tmp_path / "elsewhere")])
    assert parsed.token_file == tmp_path / "elsewhere"
    assert parsed.version == pilot.PILOT_SERIES
    assert parsed.server == pilot.SERVER


def test_run_requires_the_pilot_pair() -> None:
    """Addressing another recorded pair is a usage error, not a laboratory run."""
    assert pilot.main(["--version", "18.3"]) == 2


def test_client_rejects_an_unreadable_credential(tmp_path: Path) -> None:
    """A missing or empty credential names its path and never a value."""
    with pilot.PilotClient(pilot.SERVER, tmp_path / "absent") as client:
        with pytest.raises(pilot.PilotError, match="absent"):
            _ = client.token
    empty = tmp_path / "empty"
    empty.write_text("")
    with pilot.PilotClient(pilot.SERVER, empty) as client:
        with pytest.raises(pilot.PilotError, match="empty"):
            _ = client.token


def test_failure_report_classifies_without_inventing_a_pass() -> None:
    """An observed failure stays a failure; only the expected native status is a pass."""
    observation = {
        "pipeline": {"id": 3, "status": "failed"},
        "job": {"id": 7, "status": "failed", "tag_list": ["qg-execution"]},
        "attempts": [7],
        "retry": None,
        "trace": {"tail": []},
        "artifact": {"present": False},
    }
    assert pilot.scenario_result("quality-failure", "failed", observation)["passed"] is True
    assert pilot.scenario_result("success", "success", observation)["passed"] is False
    assert pilot.scenario_result("success", "success", {}, "boom")["passed"] is False
