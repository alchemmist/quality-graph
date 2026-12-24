"""Verify the jobs-only include mode and typed GitLab services."""

from __future__ import annotations

from typing import TYPE_CHECKING

import pytest
import yaml

from qg_cli.project import Project
from qg_github.compiler import compile_graph as compile_github
from qg_gitlab import compiler
from qg_gitlab.compiler import RUNTIME_VERSION, compile_graph, graph_digest, starter
from quality_graph_core.graph import Graph

if TYPE_CHECKING:
    from pathlib import Path

    from quality_graph_core.result import JsonValue

INSTALL = (
    f"python -m pip install --disable-pip-version-check quality-graph-gitlab=={RUNTIME_VERSION}"
)
DOCKER_CLIENT = {
    "DOCKER_HOST": "tcp://docker:2376",
    "DOCKER_TLS_CERTDIR": "/certs",
    "DOCKER_CERT_PATH": "/certs/client",
    "DOCKER_TLS_VERIFY": "1",
}


def include_source(**configuration: JsonValue) -> dict[str, JsonValue]:
    source = yaml.safe_load(starter("main"))
    provider = source["provider"]["configuration"]
    assert isinstance(provider, dict)
    provider["publisher-user-id"] = 42
    provider.update({key.replace("_", "-"): value for key, value in configuration.items()})
    return source


def declaration(source: dict[str, JsonValue]) -> str:
    """Dump a declaration while preserving declaration order."""
    return yaml.safe_dump(source, sort_keys=False)


def compile_workflow(source: dict[str, JsonValue]) -> dict[str, JsonValue]:
    generated = compile_graph(Graph.from_yaml(declaration(source)))
    workflow = yaml.safe_load(generated.files[0].content)
    assert isinstance(workflow, dict)
    return workflow


def test_include_mode_emits_only_explicitly_configured_jobs() -> None:
    workflow = compile_workflow(include_source(ci_mode="include"))
    assert set(workflow) == {"qg:mr:quality", "qg:push:quality", "qg-internal:admission:mr"}
    for job in workflow.values():
        assert job["stage"] == "test"
        assert job["inherit"] == {"default": False, "variables": False}
        assert job["image"] == "python:3.12-slim"
        assert job["tags"] == ["qg-execution"]
        assert job["before_script"] == [INSTALL]
        assert job["rules"][0]["if"].startswith('$CI_PIPELINE_SOURCE == "')
    job = workflow["qg:mr:quality"]
    assert "needs" not in job
    assert job["script"] == ["qg-gitlab execute --flow mr --node quality"]
    assert job["artifacts"] == {
        "when": "always",
        "paths": [".qg/results/mr/quality.json"],
        "expire_in": "7 days",
    }
    assert job["allow_failure"] == {"exit_codes": [10]}
    assert job["interruptible"] is True
    admission = workflow["qg-internal:admission:mr"]
    assert admission["needs"] == []
    assert admission["script"] == ["qg-gitlab gate --flow mr"]
    assert admission["timeout"] == "5 minutes"


def test_include_mode_generation_is_deterministic_and_distinct() -> None:
    graph = Graph.from_yaml(declaration(include_source(ci_mode="include")))
    generated = compile_graph(graph)
    assert generated == compile_graph(graph)
    standalone = yaml.safe_load(
        compile_graph(Graph.from_yaml(declaration(include_source()))).files[0].content
    )
    assert isinstance(standalone, dict)
    workflow = yaml.safe_load(generated.files[0].content)
    assert set(standalone) - set(workflow) == {"workflow", "stages", "default"}
    assert workflow["qg:mr:quality"]["stage"] == "test"
    assert standalone["qg:mr:quality"]["stage"] == "quality"
    assert graph_digest(Graph.from_yaml(declaration(include_source()))) != graph_digest(graph)


def test_include_mode_uses_the_declared_existing_stage_and_ci_path() -> None:
    generated = compile_graph(
        Graph.from_yaml(declaration(include_source(ci_mode="include", stage="verify")))
    )
    assert str(generated.files[0].path) == ".qg/gitlab-ci.yml"
    workflow = yaml.safe_load(generated.files[0].content)
    assert isinstance(workflow, dict)
    assert {job["stage"] for job in workflow.values()} == {"verify"}


@pytest.mark.parametrize("stage", ["", "bad stage", "-leading", "a:b", 7, None])
def test_include_mode_rejects_invalid_stage_names(stage: JsonValue) -> None:
    source = include_source(ci_mode="include")
    source["provider"]["configuration"]["stage"] = stage
    with pytest.raises(ValueError, match="GitLab stage"):
        compile_graph(Graph.from_yaml(declaration(source)))


@pytest.mark.parametrize("mode", ["included", "jobs", 1, None])
def test_include_mode_rejects_unknown_ci_modes(mode: JsonValue) -> None:
    source = include_source(ci_mode=mode)
    with pytest.raises(ValueError, match="ci-mode must be standalone or include"):
        compile_graph(Graph.from_yaml(declaration(source)))


def test_stage_configuration_requires_include_mode() -> None:
    source = include_source(stage="test")
    with pytest.raises(ValueError, match="only configurable with ci-mode include"):
        compile_graph(Graph.from_yaml(declaration(source)))


def test_include_mode_requires_a_distinct_generated_ci_path() -> None:
    source = include_source(ci_mode="include", ci_path=".gitlab-ci.yml")
    with pytest.raises(ValueError, match=r"requires ci-path \.qg/gitlab-ci\.yml"):
        compile_graph(Graph.from_yaml(declaration(source)))


def test_include_mode_keeps_declared_needs_and_waits_for_earlier_stages() -> None:
    source = include_source(ci_mode="include")
    source["nodes"] = {
        "lint": {"run": "make lint"},
        "test": {"run": "make test", "needs": ["lint"]},
    }
    workflow = compile_workflow(source)
    assert workflow["qg:mr:test"]["needs"] == ["qg:mr:lint"]
    assert workflow["qg:push:test"]["needs"] == ["qg:push:lint"]
    assert "needs" not in workflow["qg:mr:lint"]
    assert "needs" not in workflow["qg:push:lint"]
    assert workflow["qg-internal:admission:mr"]["needs"] == []


def test_include_mode_declares_job_variables_explicitly() -> None:
    source = include_source(ci_mode="include")
    source["profiles"]["default"]["env"] = {"BASE": "profile", "VALUE": "profile"}
    source["profiles"]["default"]["timeout-minutes"] = 9
    source["profiles"]["default"]["container"] = "example.test/qg-runner:1.0"
    source["nodes"]["quality"]["env"] = {"VALUE": "node"}
    workflow = compile_workflow(source)
    job = workflow["qg:mr:quality"]
    assert job["variables"] == {"BASE": "profile", "VALUE": "node"}
    assert job["timeout"] == "9 minutes"
    assert job["image"] == "example.test/qg-runner:1.0"
    assert workflow["qg-internal:admission:mr"]["image"] == "python:3.12-slim"


def test_include_mode_generation_preserves_the_root_pipeline(tmp_path: Path) -> None:
    Project.initialize_provider(tmp_path, "gitlab")
    starter_declaration = yaml.safe_load((tmp_path / "qg.yaml").read_text())
    provider = starter_declaration["provider"]["configuration"]
    assert isinstance(provider, dict)
    provider.update({"publisher-user-id": 42, "ci-mode": "include"})
    (tmp_path / "qg.yaml").write_text(yaml.safe_dump(starter_declaration))
    root = tmp_path / ".gitlab-ci.yml"
    root.write_text("include:\n  - local: .qg/gitlab-ci.yml\n\nstages: [build, test]\n")
    project = Project.open(tmp_path)
    project.generate()
    assert project.validate().current
    assert root.read_text() == "include:\n  - local: .qg/gitlab-ci.yml\n\nstages: [build, test]\n"
    generated = yaml.safe_load((tmp_path / ".qg/gitlab-ci.yml").read_text())
    assert isinstance(generated, dict)
    assert set(generated) == {"qg:mr:quality", "qg:push:quality", "qg-internal:admission:mr"}
    assert (tmp_path / ".qg/gitlab.json").exists()
    assert (tmp_path / ".qg/gitlab-publisher.yml").exists()


def test_standalone_mode_keeps_its_scaffold_and_still_emits_services() -> None:
    source = include_source()
    source["profiles"]["default"]["services"] = {"redis": {"image": "redis:7"}}
    workflow = compile_workflow(source)
    assert workflow["workflow"]["auto_cancel"] == {"on_new_commit": "interruptible"}
    assert workflow["stages"] == ["quality"]
    assert workflow["default"]["before_script"] == [INSTALL]
    assert workflow["qg:mr:quality"]["services"] == [{"name": "redis:7", "alias": "redis"}]
    assert workflow["qg:mr:quality"]["stage"] == "quality"


def test_typed_services_map_to_validated_gitlab_entries() -> None:
    source = include_source(ci_mode="include")
    source["profiles"]["default"]["services"] = {
        "redis": {"image": "redis:7", "command": ["--port", "6380"]},
        "primary": {"image": "postgres:17", "alias": "database"},
    }
    workflow = compile_workflow(source)
    assert workflow["qg:mr:quality"]["services"] == [
        {"name": "redis:7", "alias": "redis", "command": ["--port", "6380"]},
        {"name": "postgres:17", "alias": "database"},
    ]
    assert workflow["qg:push:quality"]["services"] == workflow["qg:mr:quality"]["services"]


def test_typed_services_never_reach_the_gate_or_the_publisher() -> None:
    source = include_source(ci_mode="include")
    source["profiles"]["default"]["services"] = {"docker": {"image": "docker:28.1.1-dind"}}
    generated = compile_graph(Graph.from_yaml(declaration(source)))
    workflow = yaml.safe_load(generated.files[0].content)
    assert isinstance(workflow, dict)
    admission = workflow["qg-internal:admission:mr"]
    assert "services" not in admission
    assert "variables" not in admission
    publisher = yaml.safe_load(generated.files[2].content)
    assert isinstance(publisher, dict)
    assert "services" not in publisher["publish"]
    assert publisher["publish"]["variables"] == {"GIT_STRATEGY": "none"}


def test_docker_service_pairs_isolated_tls_client_variables() -> None:
    source = include_source(ci_mode="include")
    source["profiles"]["default"]["services"] = {"docker": {"image": "docker:28.1.1-dind"}}
    workflow = compile_workflow(source)
    job = workflow["qg:mr:quality"]
    assert job["services"] == [{"name": "docker:28.1.1-dind", "alias": "docker"}]
    assert job["variables"] == DOCKER_CLIENT
    assert job["allow_failure"] == {"exit_codes": [10]}


def test_docker_pairing_follows_the_image_hostname() -> None:
    source = include_source()
    source["profiles"]["default"]["services"] = {
        "dind": {"image": "registry.example.test/docker:28.1.1-dind"}
    }
    workflow = compile_workflow(source)
    job = workflow["qg:mr:quality"]
    services = [{"name": "registry.example.test/docker:28.1.1-dind", "alias": "dind"}]
    assert job["services"] == services
    assert job["variables"] == DOCKER_CLIENT


def test_declared_environment_overrides_the_docker_client_defaults() -> None:
    source = include_source(ci_mode="include")
    source["profiles"]["default"]["services"] = {"docker": {"image": "docker:28.1.1-dind"}}
    source["profiles"]["default"]["env"] = {
        "DOCKER_HOST": "tcp://docker:2376",
        "DOCKER_TLS_VERIFY": "0",
    }
    source["nodes"]["quality"]["env"] = {"DOCKER_HOST": "tcp://custom-docker:2376"}
    workflow = compile_workflow(source)
    variables = workflow["qg:mr:quality"]["variables"]
    assert variables["DOCKER_HOST"] == "tcp://custom-docker:2376"
    assert variables["DOCKER_TLS_VERIFY"] == "0"
    assert variables["DOCKER_CERT_PATH"] == "/certs/client"


def test_services_survive_profile_inheritance() -> None:
    source = include_source(ci_mode="include")
    source["profiles"]["default"]["services"] = {"redis": {"image": "redis:7"}}
    source["profiles"]["checks"] = {
        "extends": "default",
        "services": {"docker": {"image": "docker:28.1.1-dind"}},
    }
    source["nodes"]["quality"]["profile"] = "checks"
    workflow = compile_workflow(source)
    job = workflow["qg:mr:quality"]
    assert job["services"] == [
        {"name": "redis:7", "alias": "redis"},
        {"name": "docker:28.1.1-dind", "alias": "docker"},
    ]
    assert job["variables"] == DOCKER_CLIENT


@pytest.mark.parametrize(
    "services",
    [
        {"db": "postgres:17"},
        {"db": ["postgres:17"]},
        {"db": {}},
        {"db": {"image": ""}},
        {"db": {"image": "$CI_REGISTRY/postgres:17"}},
        {"db": {"image": "postgres 17"}},
        {"db": {"image": "postgres:17", "port": 5432}},
        {"db": {"image": "postgres:17", "alias": ""}},
        {"db": {"image": "postgres:17", "alias": "bad alias"}},
        {"bad key": {"image": "redis:7"}},
        {"db": {"image": "postgres:17", "command": "sleep"}},
        {"db": {"image": "postgres:17", "command": []}},
        {"db": {"image": "postgres:17", "command": [""]}},
        {"db": {"image": "postgres:17", "command": [1]}},
        {"db": {"image": "postgres:17", "command": ["--mtu=1400", "$SIZE"]}},
    ],
)
def test_typed_services_reject_unknown_fields_and_malformed_values(
    services: dict[str, JsonValue],
) -> None:
    source = include_source(ci_mode="include")
    source["profiles"]["default"]["services"] = services
    with pytest.raises(ValueError, match="GitLab service"):
        compile_graph(Graph.from_yaml(declaration(source)))


@pytest.mark.parametrize(
    "services",
    [
        {
            "primary": {"image": "postgres:17", "alias": "database"},
            "replica": {"image": "postgres:17", "alias": "database"},
        },
        {"cache": {"image": "redis:7"}, "store": {"image": "redis:7"}},
        {"docker": {"image": "docker:28.1.1-dind"}, "dind": {"image": "docker:28.1.2-dind"}},
    ],
)
def test_typed_services_reject_duplicate_aliases(services: dict[str, JsonValue]) -> None:
    source = include_source(ci_mode="include")
    source["profiles"]["default"]["services"] = services
    with pytest.raises(ValueError, match="GitLab service alias"):
        compile_graph(Graph.from_yaml(declaration(source)))


def test_services_change_the_graph_digest() -> None:
    plain = Graph.from_yaml(declaration(include_source()))
    source = include_source()
    source["profiles"]["default"]["services"] = {"redis": {"image": "redis:7"}}
    assert graph_digest(plain) != graph_digest(Graph.from_yaml(declaration(source)))


def test_generated_job_names_must_stay_unique(monkeypatch: pytest.MonkeyPatch) -> None:
    graph = Graph.from_yaml(declaration(include_source()))
    monkeypatch.setattr(compiler, "job_name", lambda *_: "qg:collide")
    with pytest.raises(ValueError, match="is not unique in the merged configuration"):
        compile_graph(graph)


def test_admission_names_must_stay_unique(monkeypatch: pytest.MonkeyPatch) -> None:
    graph = Graph.from_yaml(declaration(include_source()))
    monkeypatch.setattr(compiler, "admission_job_name", lambda _flow_id: "qg:mr:quality")
    with pytest.raises(ValueError, match="is not unique in the merged configuration"):
        compile_graph(graph)


def test_github_service_declarations_remain_unchanged() -> None:
    source = include_source()
    source["profiles"]["default"]["services"] = {
        "redis": {"image": "redis:7", "command": ["--port", "6380"]}
    }
    source["provider"] = {
        "name": "github",
        "configuration": {
            "default-branch": "main",
            "runtime": {"action": "owner/runtime@" + "a" * 40},
        },
    }
    generated = compile_github(Graph.from_yaml(declaration(source)))
    execution = yaml.safe_load(
        next(
            file.content for file in generated.files if str(file.path).endswith("quality-graph.yml")
        )
    )
    assert isinstance(execution, dict)
    assert execution["jobs"]["quality"]["services"] == {
        "redis": {"image": "redis:7", "command": ["--port", "6380"]}
    }
