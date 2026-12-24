from __future__ import annotations

import dataclasses
from typing import TYPE_CHECKING

import httpx
import pytest
import yaml

from qg_gitlab import doctor
from qg_gitlab.api import HttpGitLab
from qg_gitlab.compiler import compile_graph, configuration, starter
from quality_graph_core.graph import Graph

if TYPE_CHECKING:
    from collections.abc import Callable, Mapping
    from pathlib import Path

    from quality_graph_core.result import JsonValue

SERVER = "https://gitlab.example.test"
OPERATOR_ENV = "QG_GITLAB_DOCTOR_TOKEN"
PATH = "/api/v4"
CONSUMER = 123
SERVICE = 456
PUBLISHER = 42
SHA = "a" * 40
ATTESTATIONS = ("--attest-runner-isolation", "--attest-secret-controls")
CREDENTIAL = "secret-operator-token"
CONSUMER_PROJECT: dict[str, JsonValue] = {
    "id": CONSUMER,
    "path_with_namespace": "group/consumer",
    "default_branch": "main",
    "only_allow_merge_if_pipeline_succeeds": True,
    "allow_merge_on_skipped_pipeline": False,
}
SERVICE_PROJECT: dict[str, JsonValue] = {
    "id": SERVICE,
    "path_with_namespace": "group/quality-publisher",
    "default_branch": "main",
    "shared_runners_enabled": False,
    "ci_pipeline_variables_minimum_override_role": "no_one_allowed",
}
PROTECTED_BRANCH: dict[str, JsonValue] = {
    "name": "main",
    "protected": True,
    "commit": {"id": SHA},
}
PROTECTION: dict[str, JsonValue] = {
    "name": "main",
    "allow_force_push": False,
    "developers_can_push": False,
    "developers_can_merge": False,
    "push_access_levels": [{"access_level": 40, "access_level_description": "Maintainers"}],
    "merge_access_levels": [{"access_level": 40, "access_level_description": "Maintainers"}],
}


def declaration(overrides: Mapping[str, JsonValue] | None = None) -> str:
    """Build one compilable publisher declaration with the given configuration."""
    source = yaml.safe_load(starter("main"))
    configuration = source["provider"]["configuration"]
    configuration["publisher-user-id"] = PUBLISHER
    configuration["server-url"] = SERVER
    configuration.update(overrides or {})
    return yaml.safe_dump(source, sort_keys=False)


def generated_files(text: str) -> dict[str, str]:
    """Compile one declaration for scenario payloads and drift tampering."""
    project = compile_graph(Graph.from_yaml(text))
    return {str(item.path): item.content for item in project.files}


class Scenario:
    """Serve one deterministic read-only GitLab deployment to the doctor."""

    def __init__(
        self,
        text: str,
        *,
        overrides: Mapping[str, JsonValue] | None = None,
        failures: Mapping[str, int] | None = None,
    ) -> None:
        """Route every doctor read to the compiled declaration it should serve."""
        self.files = generated_files(text)
        routes: dict[str, JsonValue] = {
            f"{PATH}/version": {"version": "18.4.2-ee"},
            f"{PATH}/user": {"id": 7, "username": "operator"},
            f"{PATH}/users/{PUBLISHER}": {
                "id": PUBLISHER,
                "username": "qg-publisher",
                "state": "active",
            },
            f"{PATH}/projects/{CONSUMER}": CONSUMER_PROJECT,
            f"{PATH}/projects/{SERVICE}": SERVICE_PROJECT,
            f"{PATH}/projects/{CONSUMER}/members/all/{PUBLISHER}": {
                "id": PUBLISHER,
                "access_level": 40,
            },
            f"{PATH}/projects/{SERVICE}/members/all/{PUBLISHER}": {
                "id": PUBLISHER,
                "access_level": 40,
            },
            f"{PATH}/projects/{CONSUMER}/repository/branches/main": PROTECTED_BRANCH,
            f"{PATH}/projects/{SERVICE}/repository/branches/main": PROTECTED_BRANCH,
            f"{PATH}/projects/{CONSUMER}/protected_branches/main": PROTECTION,
            f"{PATH}/projects/{SERVICE}/protected_branches/main": PROTECTION,
            f"{PATH}/projects/{CONSUMER}/runners": [{"id": 9, "active": True}],
            f"{PATH}/projects/{CONSUMER}/repository/files/qg.yaml/raw": text,
            f"{PATH}/projects/{CONSUMER}/repository/files/.gitlab-ci.yml/raw": self.files.get(
                ".gitlab-ci.yml", "include:\n  - local: .qg/gitlab-ci.yml"
            ),
            f"{PATH}/projects/{CONSUMER}/repository/files/.qg/gitlab.json/raw": self.files[
                ".qg/gitlab.json"
            ],
            f"{PATH}/projects/{SERVICE}/repository/files/.gitlab-ci.yml/raw": self.files[
                ".qg/gitlab-publisher.yml"
            ],
        }
        routes.update(overrides or {})
        self.routes = routes
        self.failures = dict(failures or {})
        self.requests: list[tuple[str, str, str]] = []
        self.credentials: set[str | None] = set()
        self.hosts: set[str] = set()

    def transport(self) -> httpx.MockTransport:
        """Return the production transport the doctor is exercised through."""
        return httpx.MockTransport(self._respond)

    def _respond(self, request: httpx.Request) -> httpx.Response:
        host = request.url.host or ""
        path = request.url.path
        self.requests.append((request.method, host, path))
        self.credentials.add(request.headers.get("PRIVATE-TOKEN"))
        self.hosts.add(host)
        status = self.failures.get(path)
        if status is not None:
            return httpx.Response(status, json={"message": "configured failure"})
        payload = self.routes.get(path)
        if payload is None:
            return httpx.Response(404, json={"message": f"unknown route {path}"})
        if isinstance(payload, str):
            return httpx.Response(200, content=payload.encode())
        return httpx.Response(200, json=payload)


def _deny(_request: httpx.Request) -> httpx.Response:
    """Refuse any unexpected network access from an early report."""
    return httpx.Response(500, json={"message": "unexpected network access"})


@pytest.fixture
def run(
    monkeypatch: pytest.MonkeyPatch,
    capsys: pytest.CaptureFixture[str],
    tmp_path: Path,
) -> Callable[..., tuple[int, str]]:
    """Run the doctor against one scenario and return its exit code with the report."""

    def _run(
        text: str,
        scenario: Scenario | None = None,
        *,
        arguments: tuple[str, ...] = (),
        credential: str = CREDENTIAL,
    ) -> tuple[int, str]:
        (tmp_path / "qg.yaml").write_text(text)
        monkeypatch.setenv("QG_GITLAB_DOCTOR_TOKEN", credential)
        transport = scenario.transport() if scenario is not None else httpx.MockTransport(_deny)
        code = doctor.main(
            [
                "--root",
                str(tmp_path),
                "--consumer-project",
                str(CONSUMER),
                "--service-project",
                str(SERVICE),
                *arguments,
            ],
            transport=transport,
        )
        return code, capsys.readouterr().out

    return _run


def test_doctor_passes_a_healthy_publisher_deployment(run: Callable[..., tuple[int, str]]) -> None:
    text = declaration()
    scenario = Scenario(text)

    code, report = run(text, scenario, arguments=ATTESTATIONS)

    assert code == 0
    assert "publication result: 0 blocked, 0 unknown" in report
    assert "server URL        https://gitlab.example.test" in report
    assert "server version    18.4.2-ee" in report
    assert "publisher bot     42 (qg-publisher)" in report
    assert "PASS     api-origin" in report
    assert "PASS     server-version" in report
    assert "PASS     operator" in report
    assert "PASS     bot-access-consumer" in report
    assert "PASS     bot-access-service" in report
    assert "PASS     consumer-merge-checks" in report
    assert "PASS     consumer-default-branch" in report
    assert "PASS     service-variables-override" in report
    assert "PASS     service-shared-runners" in report
    assert "PASS     consumer-branch-protection" in report
    assert "PASS     consumer-declaration-deployed" in report
    assert "PASS     consumer-ci-deployed" in report
    assert "PASS     consumer-manifest-deployed" in report
    assert "PASS     service-publisher-deployed" in report
    assert "PASS     publisher-content" in report
    assert "PASS     publisher-runner-isolation" in report
    assert "PASS     publisher-secret-controls" in report
    assert "PASS     consumer-runners" in report
    assert "execution-only diagnostics (never gate publication):" in report


def test_doctor_issues_only_read_requests(run: Callable[..., tuple[int, str]]) -> None:
    text = declaration()
    scenario = Scenario(text)

    run(text, scenario, arguments=ATTESTATIONS)

    assert scenario.requests
    assert {method for method, _host, _path in scenario.requests} == {"GET"}
    for _method, _host, path in scenario.requests:
        assert "variables" not in path
        assert "hooks" not in path
        assert "trigger" not in path


def test_doctor_never_prints_the_operator_token(run: Callable[..., tuple[int, str]]) -> None:
    text = declaration()
    scenario = Scenario(text, failures={f"{PATH}/user": 401})

    code, report = run(text, scenario)

    assert code == 1
    assert "secret-operator-token" not in report
    assert "operator" in report
    assert "HTTP 401" in report


def test_doctor_fails_closed_without_an_operator_token(run: Callable[..., tuple[int, str]]) -> None:
    text = declaration()
    scenario = Scenario(text)

    code, report = run(text, scenario, credential="")

    assert code == 1
    assert "operator-token" in report
    assert "no token is set in QG_GITLAB_DOCTOR_TOKEN" in report
    assert "BLOCKED" in report
    assert scenario.requests == []


def test_doctor_rejects_plaintext_server_urls_before_any_request(
    run: Callable[..., tuple[int, str]],
) -> None:
    text = declaration({"server-url": "http://gitlab.example.test"})
    scenario = Scenario(text)

    code, report = run(text, scenario)

    assert code == 1
    assert "api-origin" in report
    assert "does not use HTTPS or a loopback host" in report
    assert scenario.requests == []


def test_doctor_ignores_the_insecure_http_environment_escape(
    run: Callable[..., tuple[int, str]],
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    text = declaration({"server-url": "http://gitlab.example.test"})
    monkeypatch.setenv("QG_GITLAB_INSECURE_HTTP_HOST", "gitlab.example.test")

    code, report = run(text, None)

    assert code == 1
    assert "api-origin" in report
    assert "QG_GITLAB_INSECURE_HTTP_HOST" in report


def test_doctor_allows_a_loopback_laboratory_origin(run: Callable[..., tuple[int, str]]) -> None:
    text = declaration({"server-url": "http://localhost:8080"})
    scenario = Scenario(text)

    code, report = run(text, scenario, arguments=ATTESTATIONS)

    assert code == 0
    assert "server URL        http://localhost:8080" in report


def test_doctor_blocks_a_service_project_that_is_the_consumer(
    run: Callable[..., tuple[int, str]],
) -> None:
    text = declaration()
    scenario = Scenario(text)

    code, report = run(
        text, scenario, arguments=(*ATTESTATIONS, "--service-project", str(CONSUMER))
    )

    assert code == 1
    assert "projects-distinct" in report
    assert "the consumer and service projects are identical" in report


@pytest.mark.parametrize(
    ("version", "detail"),
    [("16.11.10-ee", "predates 18.4.0"), ("18.4.0-ee", "initial .0 release")],
)
def test_doctor_qualifies_the_server_release(
    run: Callable[..., tuple[int, str]], version: str, detail: str
) -> None:
    text = declaration()
    scenario = Scenario(text, overrides={f"{PATH}/version": {"version": version}})

    code, report = run(text, scenario, arguments=ATTESTATIONS)

    assert code == 1
    assert "server-version" in report
    assert detail in report


def test_doctor_blocks_weak_merge_policy(run: Callable[..., tuple[int, str]]) -> None:
    text = declaration()
    scenario = Scenario(
        text,
        overrides={
            f"{PATH}/projects/{CONSUMER}": {
                **CONSUMER_PROJECT,
                "only_allow_merge_if_pipeline_succeeds": False,
                "allow_merge_on_skipped_pipeline": True,
            }
        },
    )

    code, report = run(text, scenario, arguments=ATTESTATIONS)

    assert code == 1
    assert "consumer-merge-checks" in report
    assert "merging does not require a successful pipeline" in report
    assert "skipped pipelines may satisfy the merge check" in report


def test_doctor_blocks_a_mismatched_default_branch(run: Callable[..., tuple[int, str]]) -> None:
    text = declaration()
    scenario = Scenario(
        text,
        overrides={f"{PATH}/projects/{CONSUMER}": {**CONSUMER_PROJECT, "default_branch": "trunk"}},
    )

    code, report = run(text, scenario, arguments=ATTESTATIONS)

    assert code == 1
    assert "consumer-default-branch" in report
    assert "the project default branch is trunk" in report


def test_doctor_blocks_pipeline_variable_overrides(run: Callable[..., tuple[int, str]]) -> None:
    text = declaration()
    scenario = Scenario(
        text,
        overrides={
            f"{PATH}/projects/{SERVICE}": {
                **SERVICE_PROJECT,
                "ci_pipeline_variables_minimum_override_role": "maintainer",
            }
        },
    )

    code, report = run(text, scenario, arguments=ATTESTATIONS)

    assert code == 1
    assert "service-variables-override" in report
    assert "the minimum override role is maintainer" in report


def test_doctor_blocks_shared_runners_on_the_service_project(
    run: Callable[..., tuple[int, str]],
) -> None:
    text = declaration()
    scenario = Scenario(
        text,
        overrides={
            f"{PATH}/projects/{SERVICE}": {**SERVICE_PROJECT, "shared_runners_enabled": True}
        },
    )

    code, report = run(text, scenario, arguments=ATTESTATIONS)

    assert code == 1
    assert "service-shared-runners" in report
    assert "shared runners are enabled" in report


@pytest.mark.parametrize(
    ("protection", "detail"),
    [
        ({**PROTECTION, "developers_can_push": True}, "developer push or merge access is enabled"),
        (
            {**PROTECTION, "developers_can_merge": True, "allow_force_push": None},
            "the force-push setting was not reported; developer push or merge access is enabled",
        ),
        (
            {
                **PROTECTION,
                "push_access_levels": [
                    {"access_level": 30, "access_level_description": "Developers"}
                ],
            },
            "push_access_levels includes Developers below Maintainer",
        ),
        (
            {**PROTECTION, "merge_access_levels": "maintainers"},
            "merge_access_levels was not reported",
        ),
        (
            {**PROTECTION, "push_access_levels": ["maintainers"]},
            "push_access_levels reported an unusable rule",
        ),
        (
            {
                **PROTECTION,
                "push_access_levels": [
                    {"access_level": "40", "access_level_description": "Maintainers"}
                ],
            },
            "push_access_levels reported Maintainers without a usable level",
        ),
        ({**PROTECTION, "allow_force_push": True}, "force push is not blocked for direct pushers"),
        (
            {**PROTECTION, "allow_force_push": "no"},
            "the force-push setting is not a boolean",
        ),
    ],
)
def test_doctor_blocks_unprotected_policy_branches(
    run: Callable[..., tuple[int, str]], protection: dict[str, JsonValue], detail: str
) -> None:
    text = declaration()
    scenario = Scenario(
        text,
        overrides={
            f"{PATH}/projects/{CONSUMER}/protected_branches/main": protection,
        },
    )

    code, report = run(text, scenario, arguments=ATTESTATIONS)

    assert code == 1
    assert "consumer-branch-protection" in report
    assert detail in report


def test_doctor_blocks_a_branch_the_repository_document_reports_unprotected(
    run: Callable[..., tuple[int, str]],
) -> None:
    text = declaration()
    scenario = Scenario(
        text,
        overrides={
            f"{PATH}/projects/{CONSUMER}/repository/branches/main": {
                **PROTECTED_BRANCH,
                "protected": False,
            },
        },
    )

    code, report = run(text, scenario, arguments=ATTESTATIONS)

    assert code == 1
    assert "branch main is not protected" in report


def test_doctor_blocks_a_branch_without_a_protection_document(
    run: Callable[..., tuple[int, str]],
) -> None:
    text = declaration()
    scenario = Scenario(
        text,
        failures={f"{PATH}/projects/{CONSUMER}/protected_branches/main": 404},
    )

    code, report = run(text, scenario, arguments=ATTESTATIONS)

    assert code == 1
    assert "branch main is not protected" in report
    assert scenario.requests
    assert not any(
        f"/projects/{CONSUMER}/repository/files/" in path
        for _method, _host, path in scenario.requests
    )


def test_doctor_allows_no_access_protection_rules(
    run: Callable[..., tuple[int, str]],
) -> None:
    text = declaration()
    scenario = Scenario(
        text,
        overrides={
            f"{PATH}/projects/{CONSUMER}/protected_branches/main": {
                **PROTECTION,
                "push_access_levels": [{"access_level": 0, "access_level_description": "No one"}],
            },
        },
    )

    code, report = run(text, scenario, arguments=ATTESTATIONS)

    assert code == 0
    assert "PASS     consumer-branch-protection" in report


def test_doctor_blocks_deployed_ci_drift(run: Callable[..., tuple[int, str]]) -> None:
    text = declaration()
    tampered = generated_files(text)[".gitlab-ci.yml"] + "tampered: true\n"
    scenario = Scenario(
        text,
        overrides={f"{PATH}/projects/{CONSUMER}/repository/files/.gitlab-ci.yml/raw": tampered},
    )

    code, report = run(text, scenario, arguments=ATTESTATIONS)

    assert code == 1
    assert "consumer-ci-deployed" in report
    assert "does not match the generated file" in report


def test_doctor_blocks_deployed_declaration_drift(run: Callable[..., tuple[int, str]]) -> None:
    text = declaration()
    drifted = yaml.safe_load(text)
    drifted["nodes"]["quality"]["run"] = "make tampered"
    scenario = Scenario(
        text,
        overrides={
            f"{PATH}/projects/{CONSUMER}/repository/files/qg.yaml/raw": yaml.safe_dump(drifted)
        },
    )

    code, report = run(text, scenario, arguments=ATTESTATIONS)

    assert code == 1
    assert "consumer-declaration-deployed" in report
    assert "differs from the trusted local declaration" in report


def test_doctor_blocks_when_the_deployed_manifest_is_missing(
    run: Callable[..., tuple[int, str]],
) -> None:
    text = declaration()
    scenario = Scenario(
        text,
        failures={f"{PATH}/projects/{CONSUMER}/repository/files/.qg/gitlab.json/raw": 404},
    )

    code, report = run(text, scenario, arguments=ATTESTATIONS)

    assert code == 1
    assert "consumer-manifest-deployed" in report
    assert "could not be read" in report


def test_doctor_blocks_a_tampered_publisher_pipeline(run: Callable[..., tuple[int, str]]) -> None:
    text = declaration()
    tampered = (
        generated_files(text)[".qg/gitlab-publisher.yml"]
        .replace("    GIT_STRATEGY: none\n", "")
        .replace("  script:\n", "  cache: {}\n  script:\n")
    )
    scenario = Scenario(
        text,
        overrides={f"{PATH}/projects/{SERVICE}/repository/files/.gitlab-ci.yml/raw": tampered},
    )

    code, report = run(text, scenario, arguments=ATTESTATIONS)

    assert code == 1
    assert "service-publisher-deployed" in report
    assert "does not match the generated publisher" in report
    assert "publisher-content" in report
    assert "a cache is configured" in report
    assert "repository checkout is not disabled" in report


def test_doctor_blocks_an_unpinned_publisher_image(run: Callable[..., tuple[int, str]]) -> None:
    text = declaration()
    tampered = generated_files(text)[".qg/gitlab-publisher.yml"].replace(
        "  image: python:3.12-slim", "  image: registry.example.test/quality-graph-publisher"
    )
    scenario = Scenario(
        text,
        overrides={f"{PATH}/projects/{SERVICE}/repository/files/.gitlab-ci.yml/raw": tampered},
    )

    code, report = run(text, scenario, arguments=ATTESTATIONS)

    assert code == 1
    assert "publisher-content" in report
    assert "the image is not pinned to a tag or digest" in report


def test_doctor_blocks_the_publisher_below_maintainer(run: Callable[..., tuple[int, str]]) -> None:
    text = declaration()
    scenario = Scenario(
        text,
        overrides={
            f"{PATH}/projects/{CONSUMER}/members/all/{PUBLISHER}": {
                "id": PUBLISHER,
                "access_level": 20,
            }
        },
    )

    code, report = run(text, scenario, arguments=ATTESTATIONS)

    assert code == 1
    assert "bot-access-consumer" in report
    assert "effective access level 20 is below Maintainer" in report


def test_doctor_blocks_a_publisher_without_access(run: Callable[..., tuple[int, str]]) -> None:
    text = declaration()
    scenario = Scenario(
        text,
        failures={f"{PATH}/projects/{SERVICE}/members/all/{PUBLISHER}": 404},
    )

    code, report = run(text, scenario, arguments=ATTESTATIONS)

    assert code == 1
    assert "bot-access-service" in report
    assert "no effective access to project" in report


def test_doctor_blocks_an_inactive_publisher_account(run: Callable[..., tuple[int, str]]) -> None:
    text = declaration()
    scenario = Scenario(
        text,
        overrides={
            f"{PATH}/users/{PUBLISHER}": {
                "id": PUBLISHER,
                "username": "qg-publisher",
                "state": "deactivated",
            }
        },
    )

    code, report = run(text, scenario, arguments=ATTESTATIONS)

    assert code == 1
    assert "publisher-user" in report
    assert "the publisher account is deactivated" in report


def test_doctor_blocks_dependent_checks_when_a_project_cannot_be_read(
    run: Callable[..., tuple[int, str]],
) -> None:
    text = declaration()
    scenario = Scenario(text, failures={f"{PATH}/projects/{CONSUMER}": 403})

    code, report = run(text, scenario, arguments=ATTESTATIONS)

    assert code == 1
    assert "consumer-project" in report
    assert "HTTP 403" in report
    assert "could not be verified because consumer-project did not pass" in report


def test_doctor_fails_closed_on_unattested_operator_controls(
    run: Callable[..., tuple[int, str]],
) -> None:
    text = declaration()

    code, report = run(text, Scenario(text))

    assert code == 2
    assert "publication result: 0 blocked, 2 unknown" in report
    assert "publisher-runner-isolation" in report
    assert "publisher-secret-controls" in report
    assert "not attested by the operator" in report
    assert "--attest-runner-isolation" in report


def test_doctor_keeps_execution_diagnostics_out_of_the_publication_gate(
    run: Callable[..., tuple[int, str]],
) -> None:
    text = declaration()
    scenario = Scenario(
        text,
        overrides={f"{PATH}/projects/{CONSUMER}/runners": []},
    )

    code, report = run(text, scenario, arguments=ATTESTATIONS)

    assert code == 0
    assert "consumer-runners" in report
    assert "no runner is enabled for the consumer project" in report
    assert "publication result: 0 blocked, 0 unknown" in report


def test_doctor_requires_a_declared_publisher_account(run: Callable[..., tuple[int, str]]) -> None:
    source = yaml.safe_load(declaration())
    del source["provider"]["configuration"]["publisher-user-id"]

    code, report = run(yaml.safe_dump(source), Scenario(declaration()))

    assert code == 1
    assert "declaration-publisher" in report
    assert "does not declare publisher-user-id" in report


def test_doctor_requires_an_mr_publication_flow(run: Callable[..., tuple[int, str]]) -> None:
    source = yaml.safe_load(declaration())
    operations = source.pop("nodes")
    source["operations"] = operations
    source["flows"] = {
        "review": {
            "trigger": "pull-request",
            "presentation": "none",
            "nodes": {"verify": {"operation": "quality"}},
        }
    }

    code, report = run(yaml.safe_dump(source), Scenario(declaration()))

    assert code == 1
    assert "declaration-publication" in report
    assert "no merge-request flow declares gitlab-mr presentation" in report


def test_doctor_reports_an_unreadable_declaration(run: Callable[..., tuple[int, str]]) -> None:
    code, report = run("", None)

    assert code == 1
    assert "declaration" in report
    assert "BLOCKED" in report


def test_doctor_never_sends_the_operator_token_to_an_untrusted_api_origin(
    run: Callable[..., tuple[int, str]],
) -> None:
    text = declaration()
    scenario = Scenario(text)

    code, report = run(
        text,
        scenario,
        arguments=("--api-url", "https://api.other.test/api/v4", *ATTESTATIONS),
    )

    assert code == 1
    assert "api-origin" in report
    assert "https://api.other.test" in report
    assert "not the declared instance host gitlab.example.test" in report
    assert scenario.requests == []


@pytest.mark.parametrize(
    "override",
    [
        SERVER,
        f"{SERVER}/api/v4",
        f"{SERVER}:443/api/v4",
        f"{SERVER}/API/v4",
        "https://operator:secret@gitlab.example.test/api/v4",
        "https://GitLab.Example.TEST./api/v4",
    ],
)
def test_doctor_honors_an_explicit_override_of_the_declared_origin(
    run: Callable[..., tuple[int, str]], override: str
) -> None:
    text = declaration()
    scenario = Scenario(text)

    _code, report = run(text, scenario, arguments=("--api-url", override, *ATTESTATIONS))

    assert "PASS     api-origin" in report
    assert "API URL" in report
    assert "operator:secret@" not in report
    assert scenario.hosts <= {"gitlab.example.test"}
    assert scenario.credentials <= {CREDENTIAL}
    assert CREDENTIAL not in report


def test_doctor_sends_the_operator_token_to_one_declared_origin_only(
    run: Callable[..., tuple[int, str]],
) -> None:
    text = declaration({"api-url": "https://api.gitlab.example.test/api/v4"})
    scenario = Scenario(text)

    code, _report = run(text, scenario, arguments=ATTESTATIONS)

    assert code == 0
    assert {host for _method, host, _path in scenario.requests} == {"api.gitlab.example.test"}


def test_doctor_never_prints_the_override_credentials(
    run: Callable[..., tuple[int, str]],
) -> None:
    text = declaration()
    scenario = Scenario(text, failures={f"{PATH}/user": 401})

    _code, report = run(
        text,
        scenario,
        arguments=("--api-url", f"{SERVER}/prefix/api/v4"),
    )

    assert "secret-operator-token" not in report
    assert "operator:secret@" not in report
    assert "API URL           https://gitlab.example.test/prefix/api/v4" in report


def test_doctor_never_prints_a_url_credential_it_stripped(
    run: Callable[..., tuple[int, str]],
) -> None:
    text = declaration()
    scenario = Scenario(text)

    _code, report = run(
        text,
        scenario,
        arguments=("--api-url", "https://operator:secret@gitlab.example.test/api/v4"),
    )

    assert "PASS     api-origin" in report
    assert "operator:secret@" not in report
    assert "API URL           https://gitlab.example.test/api/v4" in report
    assert scenario.hosts == {"gitlab.example.test"}


def test_doctor_reads_consumer_files_only_at_a_full_commit_sha(
    run: Callable[..., tuple[int, str]],
) -> None:
    text = declaration()
    scenario = Scenario(
        text,
        overrides={
            f"{PATH}/projects/{CONSUMER}/repository/branches/main": {
                **PROTECTED_BRANCH,
                "commit": {"id": "deadbeef"},
            }
        },
    )

    code, report = run(text, scenario, arguments=ATTESTATIONS)

    assert code == 1
    assert "consumer-branch-protection" in report
    assert "deadbeef is not a full commit SHA" in report
    assert "consumer-declaration-deployed" in report
    assert "consumer-ci-deployed" in report
    for _method, _host, path in scenario.requests:
        assert "/projects/123/repository/files/" not in path
    assert "/projects/123/repository/branches/main" in str(scenario.requests)


def test_doctor_blocks_a_declared_ci_path_the_pipeline_cannot_load(
    run: Callable[..., tuple[int, str]],
) -> None:
    text = declaration({"ci-mode": "include", "ci-path": ".qg/gitlab-ci.yml"})
    # The scenario serves generated payloads under the root CI path, because a declaration that
    # generates a non-root path produces no root file for the pipeline to run.
    scenario = Scenario(declaration(), overrides={})
    scenario.routes[f"{PATH}/projects/{CONSUMER}/repository/files/qg.yaml/raw"] = text

    code, report = run(text, scenario, arguments=ATTESTATIONS)

    assert code == 1
    assert "consumer-ci-deployed" in report
    assert "overlapping qg: jobs" in report
    assert "service-publisher-deployed" in report
    for _method, _host, path in scenario.requests:
        assert "qg%2Fgitlab-ci.yml" not in path
        assert ".qg/gitlab-ci.yml/raw" not in path


@pytest.mark.parametrize(
    ("secret", "secret_value"),
    [
        ("QG_GITLAB_DOCTOR_ATTEST", "runner-isolation"),
        ("QG_GITLAB_DOCTOR_ATTEST", "secret-controls"),
    ],
)
def test_doctor_never_takes_an_environment_variable_as_an_attestation(
    run: Callable[..., tuple[int, str]],
    monkeypatch: pytest.MonkeyPatch,
    secret: str,
    secret_value: str,
) -> None:
    monkeypatch.setenv(secret, secret_value)
    text = declaration()

    code, report = run(text, Scenario(text))

    assert code == 2
    assert "publication result: 0 blocked, 2 unknown" in report
    assert secret_value in report


def test_doctor_uses_the_declared_api_url(run: Callable[..., tuple[int, str]]) -> None:
    text = declaration({"api-url": "https://api.gitlab.example.test/api/v4"})

    code, report = run(text, Scenario(text), arguments=ATTESTATIONS)

    assert code == 0
    assert "API URL           https://api.gitlab.example.test/api/v4" in report


def test_doctor_reads_the_token_from_the_named_environment_variable(
    run: Callable[..., tuple[int, str]],
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    monkeypatch.setenv("OPERATOR_TOKEN", "named-environment-token")
    text = declaration()

    code, report = run(
        text, Scenario(text), arguments=("--token-env", "OPERATOR_TOKEN", *ATTESTATIONS)
    )

    assert code == 0
    assert "publication result: 0 blocked, 0 unknown" in report


def test_doctor_requires_both_project_numbers() -> None:
    with pytest.raises(SystemExit):
        doctor.main(["--consumer-project", str(CONSUMER)])


def test_doctor_checks_include_at_protected_revision(run: Callable[..., tuple[int, str]]) -> None:
    text = declaration({"ci-mode": "include"})
    scenario = Scenario(text)
    scenario.routes[f"{PATH}/projects/{CONSUMER}/repository/files/.qg/gitlab-ci.yml/raw"] = (
        scenario.files[".qg/gitlab-ci.yml"]
    )
    code, report = run(text, scenario, arguments=ATTESTATIONS)
    assert code == 0, report


def test_doctor_blocks_a_release_it_cannot_recognize(
    run: Callable[..., tuple[int, str]],
) -> None:
    text = declaration()
    scenario = Scenario(text, overrides={f"{PATH}/version": {"version": "nightly-build"}})

    code, report = run(text, scenario, arguments=ATTESTATIONS)

    assert code == 1
    assert "server-version" in report
    assert "nightly-build is not a recognizable release" in report
    assert "Report the exact server version" in report


def test_doctor_blocks_a_publisher_account_the_server_misidentifies(
    run: Callable[..., tuple[int, str]],
) -> None:
    text = declaration()
    scenario = Scenario(
        text,
        overrides={
            f"{PATH}/users/{PUBLISHER}": {
                "id": 999,
                "username": "qg-publisher",
                "state": "active",
            }
        },
    )

    code, report = run(text, scenario, arguments=ATTESTATIONS)

    assert code == 1
    assert "publisher-user" in report
    assert "GitLab returned user 999 for 42" in report


def test_doctor_blocks_a_project_the_server_misidentifies(
    run: Callable[..., tuple[int, str]],
) -> None:
    text = declaration()
    scenario = Scenario(text, overrides={f"{PATH}/projects/{CONSUMER}": {"id": 999}})

    code, report = run(text, scenario, arguments=ATTESTATIONS)

    assert code == 1
    assert "consumer-project" in report
    assert "GitLab returned project 999 for 123" in report


def test_doctor_blocks_a_membership_read_that_neither_allows_nor_denies(
    run: Callable[..., tuple[int, str]],
) -> None:
    text = declaration()
    scenario = Scenario(text, failures={f"{PATH}/projects/{CONSUMER}/members/all/{PUBLISHER}": 500})

    code, report = run(text, scenario, arguments=ATTESTATIONS)

    assert code == 1
    assert "bot-access-consumer" in report
    assert "HTTP 500" in report


def test_doctor_blocks_a_membership_document_that_is_not_usable(
    run: Callable[..., tuple[int, str]],
) -> None:
    text = declaration()
    scenario = Scenario(
        text,
        overrides={f"{PATH}/projects/{SERVICE}/members/all/{PUBLISHER}": ["membership"]},
    )

    code, report = run(text, scenario, arguments=ATTESTATIONS)

    assert code == 1
    assert "bot-access-service" in report
    assert "Rerun with a trusted operator token" in report


def test_doctor_blocks_merge_settings_the_server_did_not_report(
    run: Callable[..., tuple[int, str]],
) -> None:
    text = declaration()
    scenario = Scenario(
        text,
        overrides={
            f"{PATH}/projects/{CONSUMER}": {
                "id": CONSUMER,
                "path_with_namespace": "group/consumer",
                "default_branch": "main",
            }
        },
    )

    code, report = run(text, scenario, arguments=ATTESTATIONS)

    assert code == 1
    assert "consumer-merge-checks" in report
    assert "the pipeline requirement was not reported" in report
    assert "the skipped-pipeline setting was not reported" in report


def test_doctor_blocks_a_protection_document_that_is_not_usable(
    run: Callable[..., tuple[int, str]],
) -> None:
    text = declaration()
    scenario = Scenario(
        text,
        overrides={f"{PATH}/projects/{SERVICE}/protected_branches/main": "not-a-document"},
    )

    code, report = run(text, scenario, arguments=ATTESTATIONS)

    assert code == 1
    assert "service-branch-protection" in report
    assert "Rerun with a trusted operator token" in report


def test_doctor_blocks_a_declaration_the_server_would_not_serve(
    run: Callable[..., tuple[int, str]],
) -> None:
    text = declaration()
    scenario = Scenario(
        text, failures={f"{PATH}/projects/{CONSUMER}/repository/files/qg.yaml/raw": 500}
    )

    code, report = run(text, scenario, arguments=ATTESTATIONS)

    assert code == 1
    assert "consumer-declaration-deployed" in report
    assert "qg.yaml could not be read: GitLab API returned HTTP 500" in report


def test_doctor_blocks_a_service_pipeline_the_server_would_not_serve(
    run: Callable[..., tuple[int, str]],
) -> None:
    text = declaration()
    scenario = Scenario(
        text, failures={f"{PATH}/projects/{SERVICE}/repository/files/.gitlab-ci.yml/raw": 500}
    )

    code, report = run(text, scenario, arguments=ATTESTATIONS)

    assert code == 1
    assert "service-publisher-deployed" in report
    assert ".gitlab-ci.yml could not be read: GitLab API returned HTTP 500" in report


def test_doctor_blocks_a_deployed_publisher_the_server_cannot_parse(
    run: Callable[..., tuple[int, str]],
) -> None:
    text = declaration()
    scenario = Scenario(
        text,
        overrides={
            f"{PATH}/projects/{SERVICE}/repository/files/.gitlab-ci.yml/raw": "publish: [unclosed"
        },
    )

    code, report = run(text, scenario, arguments=ATTESTATIONS)

    assert code == 1
    assert "publisher-content" in report
    assert "the deployed publisher CI is not valid YAML" in report


def _preflight(text: str, tmp_path: Path, *, drop: tuple[str, ...] = ()) -> doctor.Report:
    """Run one preflight against a scenario with selectively withheld compiler output."""
    scenario = Scenario(text)
    graph = Graph.from_yaml(text)
    project = compile_graph(graph)
    files = tuple(
        dataclasses.replace(
            item,
            content=item.content.removeprefix(doctor.GENERATED_HEADER)
            if str(item.path) == ".gitlab-ci.yml"
            else item.content,
        )
        for item in project.files
        if str(item.path) not in drop
    )
    plan = doctor.Plan(
        graph,
        configuration(graph),
        dataclasses.replace(project, files=files),
        PUBLISHER,
    )
    options = doctor.Options(
        root=tmp_path,
        consumer_project=CONSUMER,
        service_project=SERVICE,
        token_environment=OPERATOR_ENV,
        api_url=None,
        attestations=frozenset(doctor.ALL_ATTESTATIONS),
    )
    with HttpGitLab(SERVER, CREDENTIAL, transport=scenario.transport()) as api:
        return doctor.Preflight(api, plan, options).report()


def test_preflight_blocks_generated_outputs_the_compiler_did_not_provide(
    tmp_path: Path,
) -> None:
    report = _preflight(
        declaration(),
        tmp_path,
        drop=(".gitlab-ci.yml", ".qg/gitlab-publisher.yml"),
    )
    details = {check.capability: check.detail for check in report.checks}

    assert details["consumer-ci-deployed"] == "the compiler did not generate .gitlab-ci.yml"
    assert (
        details["service-publisher-deployed"]
        == "the compiler did not generate .qg/gitlab-publisher.yml"
    )


def test_preflight_blocks_a_generated_pipeline_without_the_overwrite_marker(
    tmp_path: Path,
) -> None:
    report = _preflight(declaration(), tmp_path)
    detail = {check.capability: check.detail for check in report.checks}["consumer-ci-deployed"]

    assert detail == (
        "the generated .gitlab-ci.yml does not carry the Quality Graph overwrite marker"
    )
