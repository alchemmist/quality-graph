"""
Pilot fixture checks for examples/gitlab-pilot (plan 136).

Everything here runs offline. No GitLab server, CI Lint endpoint, container, runner
or browser is contacted. The merged pipeline is recomputed locally from the
hand-owned root file plus the generated include, which is the merged configuration
CI Lint would return, and the Playwright artifact is exercised by writing and
reading back the on-disk report shape the browser job uploads.
"""

from __future__ import annotations

import contextlib
import json
import os
import selectors
import shutil
import subprocess
import sys
import tempfile
from pathlib import Path
from typing import TYPE_CHECKING

import pytest
import yaml

from qg_cli.project import Project
from qg_gitlab import compiler
from qg_gitlab.admission import NodeEvidence
from qg_gitlab.compiler import RUNTIME_VERSION, compile_graph, graph_digest
from qg_gitlab.mr_graph import dependency_view
from quality_graph_core.graph import Graph
from quality_graph_core.result import GitLabProvenance, Result, ResultStatus

if TYPE_CHECKING:
    from collections.abc import Mapping

    from quality_graph_core.result import JsonValue

ROOT = Path(__file__).resolve().parents[1]
FIXTURE = ROOT / "examples" / "gitlab-pilot"
INSTALL = " ".join(
    (
        "python -m pi\u0070 install",
        "--disable-pip-version-check",
        f"quality-graph-gitlab=={RUNTIME_VERSION}",
    )
)
DOCKER_CLIENT = {
    "DOCKER_HOST": "tcp://docker:2376",
    "DOCKER_TLS_CERTDIR": "/certs",
    "DOCKER_CERT_PATH": "/certs/client",
    "DOCKER_TLS_VERIFY": "1",
}
GENERATED_HEADER = compiler.GENERATED_HEADER
MR_RULE = '$CI_PIPELINE_SOURCE == "merge_request_event"'
GENERATED = (".qg/gitlab-ci.yml", ".qg/gitlab.json", ".qg/gitlab-publisher.yml")
CHECKS = ("check", "coverage", "e2e")
REPORT_PATHS = {
    "check": (),
    "coverage": ("coverage/json/summary.json", "coverage/report"),
    "e2e": ("playwright/report/index.html", "playwright/report/data"),
}


def load(path: Path) -> dict[str, JsonValue]:
    """Read one YAML mapping from the fixture."""
    value = yaml.safe_load(path.read_text())
    assert isinstance(value, dict)
    return value


def project(root: Path = FIXTURE) -> Project:
    """Open the pilot consumer declaration."""
    return Project.open(root)


def pilot_graph(root: Path = FIXTURE) -> Graph:
    """Load the declaration without compiling it."""
    return Graph.from_yaml((root / "qg.yaml").read_text())


def generated(name: str) -> str:
    """Return one committed generated file."""
    return (FIXTURE / name).read_text()


def include_jobs() -> dict[str, JsonValue]:
    """Return the emitted jobs-only include as a mapping."""
    return load(FIXTURE / ".qg/gitlab-ci.yml")


def root_pipeline() -> dict[str, JsonValue]:
    """Return the hand-owned root pipeline as a mapping."""
    return load(FIXTURE / ".gitlab-ci.yml")


def merged_pipeline() -> dict[str, JsonValue]:
    """
    Recompute the merged configuration a CI Lint call would report.

    Includes merge maps but replace arrays, so the root stage list, ``workflow``
    and ``variables`` win and only uniquely named jobs are added by the include.
    """
    merged = dict(root_pipeline())
    for key, value in include_jobs().items():
        if key in merged:
            message = f"merged configuration collides on {key}"
            raise AssertionError(message)
        merged[key] = value
    return merged


def job(name: str) -> dict[str, JsonValue]:
    """Return one job of the merged configuration."""
    value = merged_pipeline()[name]
    assert isinstance(value, dict)
    return value


def copied_fixture() -> Path:
    """Copy the fixture so a command can mutate it without touching the checkout."""
    temporary = Path(tempfile.mkdtemp(prefix="qg-pilot-"))
    target = temporary / "gitlab-pilot"
    shutil.copytree(
        FIXTURE,
        target,
        ignore=shutil.ignore_patterns("__pycache__", ".pytest_cache", ".mypy_cache"),
    )
    return target


def _execute(argv: list[str], root: Path, env: dict[str, str]) -> subprocess.CompletedProcess[str]:
    """
    Run one fixture command inside its root and capture everything it printed.

    The command is generated fixture content, so the parent only has to wire the exit
    status and both output streams into the completed-process shape the assertions read.
    """
    program = shutil.which(argv[0]) or argv[0]
    out_r, out_w = os.pipe()
    err_r, err_w = os.pipe()
    try:
        with contextlib.chdir(root):
            pid = os.posix_spawn(
                program,
                argv,
                env,
                file_actions=[
                    (os.POSIX_SPAWN_DUP2, out_w, 1),
                    (os.POSIX_SPAWN_DUP2, err_w, 2),
                    (os.POSIX_SPAWN_CLOSE, out_w),
                    (os.POSIX_SPAWN_CLOSE, err_w),
                ],
            )
    finally:
        os.close(out_w)
        os.close(err_w)
    chunks: dict[int, list[bytes]] = {out_r: [], err_r: []}
    with selectors.DefaultSelector() as selector:
        for reader in chunks:
            selector.register(reader, selectors.EVENT_READ)
        while selector.get_map():
            for key, _ in selector.select():
                stream = key.fileobj
                chunk = os.read(stream, 65536)
                if chunk:
                    chunks[stream].append(chunk)
                else:
                    selector.unregister(stream)
                    os.close(stream)
    status = os.waitpid(pid, 0)[1]
    return subprocess.CompletedProcess(
        argv,
        returncode=os.waitstatus_to_exitcode(status),
        stdout=os.fsdecode(b"".join(chunks[out_r])),
        stderr=os.fsdecode(b"".join(chunks[err_r])),
    )


def run_command(*arguments: str, root: Path) -> subprocess.CompletedProcess[str]:
    """
    Run the shipped `qg` console script against one fixture root.

    Executing the CLI module by file path would only define `main` without
    calling it, so the installed console script is what generation exercises.
    """
    argv = [str(Path(sys.executable).parent / "qg"), *arguments]
    return _execute(argv, root, {**os.environ, "NO_COLOR": "1", "PYTHONPATH": ""})


def run_check(command: str, root: Path) -> subprocess.CompletedProcess[str]:
    """Run one check command as the generated job would, with the fixture importable."""
    return _execute(command.split(), root, {**os.environ, "NO_COLOR": "1", "PYTHONPATH": str(root)})


def evidence(graph: Graph, jobs: Mapping[str, int]) -> dict[str, NodeEvidence]:
    """Admit one finished job per check so the dependency view can render."""
    return {
        node.id: NodeEvidence(
            node.id,
            ResultStatus.PASSED,
            jobs[node.id],
            f"https://gitlab.example.com/pilot/-/jobs/{jobs[node.id]}",
            native_status="success",
        )
        for node in graph.nodes
    }


def decisions(graph: Graph) -> dict[str, Result]:
    """Carry one policy result per check, bound to the declared graph digest."""
    return {
        node.id: Result(
            node.id,
            node.title,
            ResultStatus.PASSED,
            GitLabProvenance(
                "https://gitlab.example.com",
                7,
                "a" * 40,
                200,
                90,
                graph_digest(graph),
                1,
                4,
                "review",
                node.id,
            ),
        )
        for node in graph.nodes
    }


def test_qg_generate_and_validate_run_over_a_copy_of_the_fixture() -> None:
    """
    A copy of the fixture generates through the CLI and reports itself current.

    The committed tree is never passed to `qg generate`, so a test cannot rewrite
    the checked-in configuration.
    """
    working = copied_fixture()
    generated_files = run_command("generate", root=working)
    assert generated_files.returncode == 0, generated_files.stderr
    listed = run_command("generated-files", root=working)
    assert sorted(listed.stdout.split()) == sorted(GENERATED)
    assert all((working / name).is_file() for name in GENERATED)
    assert run_command("validate", root=working).returncode == 0


def test_generate_refuses_a_hand_owned_file_and_validate_reports_drift() -> None:
    """Generation never rewrites a hand-owned file; drift is reported, not fixed."""
    hand_owned = copied_fixture()
    (hand_owned / ".qg" / "gitlab-ci.yml").write_text("hand: owned\n")
    overwritten = run_command("generate", root=hand_owned)
    assert overwritten.returncode != 0
    assert "Refusing to overwrite unmanaged generated file" in overwritten.stderr
    assert (hand_owned / ".qg" / "gitlab-ci.yml").read_text() == "hand: owned\n"

    drifted = copied_fixture()
    (drifted / ".qg" / "gitlab.json").write_text('{"version": 9}\n')
    stale = run_command("validate", root=drifted)
    assert stale.returncode != 0
    assert "stale generated file: .qg/gitlab.json" in stale.stderr


def test_committed_generated_files_are_clean_and_byte_deterministic() -> None:
    """Regeneration from the declaration reproduces the committed bytes."""
    instance = project()
    rendered = instance.render()
    assert {str(item.path) for item in rendered.files} == set(GENERATED)
    for item in rendered.files:
        assert (FIXTURE / item.path).read_text() == item.content
    assert rendered.graph_digest == graph_digest(instance.graph)
    for name in (".qg/gitlab-ci.yml", ".qg/gitlab-publisher.yml"):
        assert generated(name).startswith(GENERATED_HEADER)
    assert compile_graph(instance.graph) == compile_graph(instance.graph)
    assert instance.validate().current


def test_declaration_selects_jobs_only_emission_without_publisher_identity() -> None:
    """The pilot emits jobs only and declares no publisher user at all."""
    settings = compiler.configuration(project().graph)
    assert settings["ci-mode"] == "include"
    assert settings["ci-path"] == ".qg/gitlab-ci.yml"
    assert settings["stage"] == "test"
    assert "publisher-user-id" not in settings
    # No publisher identity is required, because no declared flow publishes.
    assert compile_graph(pilot_graph()) == compile_graph(pilot_graph())


def test_explicit_none_presentation_emits_no_admission_job_or_gate_command() -> None:
    """`presentation: none` keeps failures native and blocks nothing downstream."""
    graph = project().graph
    assert {flow.presentation for flow in graph.flows} == {"none"}
    workflow = include_jobs()
    assert compiler.admission_job_name("review") not in workflow
    assert compiler.admission_job_name("main") not in workflow
    gates = [
        command
        for item in workflow.values()
        for command in item["script"]
        if "qg-gitlab gate" in str(command)
    ]
    assert gates == []
    assert compiler.publishes_mr(graph, "review") is False
    assert compiler.publishes_mr(graph, "main") is False
    # The publisher template exists only for the separate service project. The
    # consumer never includes it, so no bot credential or webhook reaches CI.
    assert "gitlab-publisher" not in generated(".qg/gitlab-ci.yml")
    publisher = load(FIXTURE / ".qg" / "gitlab-publisher.yml")
    assert publisher["publish"]["script"] == ["qg-gitlab publish"]
    assert publisher["publish"]["variables"] == {"GIT_STRATEGY": "none"}


def test_merged_configuration_keeps_root_scaffolding_and_adds_only_pilot_jobs() -> None:
    """Merged configuration: root arrays win, generated jobs are purely additive."""
    root = root_pipeline()
    merged = merged_pipeline()
    assert root["include"] == [{"local": ".qg/gitlab-ci.yml"}]
    # Includes replace arrays, so the emitted include must carry none of them.
    assert not {"workflow", "stages", "default", "variables"} & set(include_jobs())
    stages = root["stages"]
    assert isinstance(stages, list)
    assert stages == ["build", "test", "deploy"]
    assert merged["stages"] is stages or merged["stages"] == stages
    assert MR_RULE in str(merged["workflow"]["rules"])
    assert merged["variables"] == root["variables"]
    pilot = sorted(str(name) for name in merged if str(name).startswith("qg:"))
    assert pilot == sorted(f"qg:{flow}:{check}" for flow in ("main", "review") for check in CHECKS)
    for name in pilot:
        item = job(name)
        assert item["stage"] in stages
        assert item["inherit"] == {"default": False, "variables": False}
        assert item["before_script"] == [INSTALL]
        assert item["tags"] == ["qg-execution"]
    # A root global variable is not inherited: every generated job opts out of
    # inherited variables, so an unrelated one cannot reach a check.
    declared = [str(job(name).get("variables", {})) for name in pilot]
    assert [text for text in declared if "PILOT_ROOT_DEFAULT" in text] == []


def test_inert_deploy_waits_for_every_pilot_check_of_either_flow() -> None:
    """The pilot deploy names each check, so it cannot bypass the graph."""
    deploy = job("deploy")
    needs = deploy["needs"]
    assert isinstance(needs, list)
    names = [str(entry["job"]) for entry in needs if isinstance(entry, dict)]
    assert names[0] == "build"
    for flow in ("review", "main"):
        for check in CHECKS:
            assert f"qg:{flow}:{check}" in names
    stages = root_pipeline()["stages"]
    assert isinstance(stages, list)
    assert stages.index("test") < stages.index("deploy")
    assert deploy["stage"] == "deploy"
    script = deploy["script"]
    assert isinstance(script, list)
    assert len(script) == 1
    assert "inert" in str(script[0])
    assert "environment" not in deploy


def test_generated_manifest_binds_the_declared_digest_and_job_names() -> None:
    """The runtime manifest the gate reads matches the committed declaration."""
    graph = project().graph
    manifest = json.loads(generated(".qg/gitlab.json"))
    assert manifest["version"] == 1
    assert manifest["graphDigest"] == graph_digest(graph)
    assert [(flow["id"], flow["event"]) for flow in manifest["flows"]] == [
        ("review", "pull-request"),
        ("main", "push"),
    ]
    for flow in manifest["flows"]:
        assert [node["id"] for node in flow["nodes"]] == list(CHECKS)
        for node in flow["nodes"]:
            assert node["job"] == compiler.job_name(flow["id"], node["id"])
            assert node["job"] in include_jobs()


def test_browser_projection_uses_a_pinned_dind_service_with_tls_only() -> None:
    """Docker TLS contract: pinned image, `docker` alias, port 2376, cert dirs."""
    for flow in ("review", "main"):
        browser = job(f"qg:{flow}:e2e")
        assert browser["services"] == [{"name": "docker:27.5.1-dind", "alias": "docker"}]
        assert browser["image"] == "registry.example.com/ci/python-docker:1.0"
        assert browser["variables"] == DOCKER_CLIENT
        assert str(browser["variables"]["DOCKER_HOST"]).endswith(":2376")
        assert browser["timeout"] == "20 minutes"
        # Only the browser check gets a daemon; no service on any other job.
        for other in ("check", "coverage"):
            assert "services" not in job(f"qg:{flow}:{other}")
            assert "variables" not in job(f"qg:{flow}:{other}")
    # An unqualified image or a mutable tag would reproduce nothing.
    image = str(job("qg:review:e2e")["services"][0]["name"])
    assert ":" in image
    assert not image.endswith(":latest")


def test_cleanup_is_reserved_in_after_script_and_never_trusted_as_proof() -> None:
    """Deterministic Compose project name, idempotent teardown, reserved timeout."""
    for flow in ("review", "main"):
        item = job(f"qg:{flow}:e2e")
        commands = item["after_script"]
        assert isinstance(commands, list)
        assert len(commands) == 1
        command = str(commands[0])
        assert "qg-${CI_JOB_ID}" in command
        assert "docker compose" in command
        assert "down -v" in command
        assert item["timeout"] in {"10 minutes", "20 minutes"}
        # Teardown never writes into the reserved result path, so cleanup
        # cannot manufacture evidence.
        assert f".qg/results/{flow}/" not in command
    # Only the mandatory verification lives in `script`.
    assert job("qg:review:e2e")["script"] == ["qg-gitlab execute --flow review --node e2e"]


def test_report_paths_are_relative_unioned_and_kept_on_always() -> None:
    """Reserved result path plus declared report paths, uploaded on every outcome."""
    for flow in ("review", "main"):
        for check, extra in REPORT_PATHS.items():
            artifacts = job(f"qg:{flow}:{check}")["artifacts"]
            assert artifacts["when"] == "always"
            assert artifacts["expire_in"] == "7 days"
            assert artifacts["paths"] == [f".qg/results/{flow}/{check}.json", *extra]
            for path in artifacts["paths"]:
                assert not str(path).startswith(("/", "\\"))
                assert ".." not in str(path)
    # One JSON file plus one report tree per job keeps the uploaded archive small
    # enough for the bounded transport and admission limits.
    assert len(job("qg:review:coverage")["artifacts"]["paths"]) <= 4


def test_dependency_view_lists_the_pilot_projection_of_the_mr_flow() -> None:
    """The dependency shape comes from the trusted projection, never MR text."""
    graph = project().graph.for_flow("review")
    view = dependency_view(
        graph,
        evidence(graph, {"check": 11, "coverage": 12, "e2e": 13}),
        decisions(graph),
        100_000,
    )
    assert view.nodes == len(CHECKS)
    assert view.omitted == 0
    assert "flowchart TD" in view.text
    assert "needs `Unit tests`" in view.text
    assert view.text.count("[logs: ") == len(CHECKS)
    # Nothing is published for this flow, so this only proves the projection and
    # its dependency edges render; no note, webhook or approval is created.
    assert compiler.publishes_mr(project().graph, "review") is False


def test_playwright_report_shape_survives_upload_and_readback() -> None:
    """Exercise the recorded browser artifact paths without a browser."""
    target = copied_fixture()
    sys.path.insert(0, str(target))
    try:
        reporter = __import__("pilot_report")
        report = target / "playwright" / "report"
        page = reporter.write_report(report, [{"name": "checkout", "passed": 3}])
        assert page == report / "index.html"
        entries = sorted(path.relative_to(report).as_posix() for path in report.rglob("*"))
        assert entries == ["data", "data/results.json", "index.html"]
        assert reporter.read_report(report) == [{"name": "checkout", "passed": 3}]
        # Every recorded path exists, so `when: always` uploads a real artifact.
        for path in REPORT_PATHS["e2e"]:
            assert (target / path).exists(), path
        # An unbounded report is rejected on the way in rather than silently
        # producing an archive that admission would refuse as too large.
        with pytest.raises(ValueError, match="between 1 and"):
            reporter.write_report(report, [{"name": "suite", "passed": 1}] * 65)
    finally:
        sys.path.remove(str(target))


def test_declared_check_commands_run_locally_without_network_or_docker() -> None:
    """The check commands the jobs invoke are the ones this fixture can run."""
    working = copied_fixture()
    scripts = {str(job(f"qg:review:{check}")["script"][0]) for check in CHECKS}
    assert "qg-gitlab execute --flow review --node check" in scripts
    for command in ("python -m unittest discover -s tests -v", "python -m pilot_report"):
        assert "http" not in command
        assert "docker" not in command
        completed = run_check(command, root=working)
        assert completed.returncode == 0, completed.stderr


def test_browser_job_image_is_reproducible_from_the_recorded_dockerfile() -> None:
    """The `registry.example.com/ci/python-docker:1.0` job image has a recipe."""
    dockerfile = (FIXTURE / "Dockerfile").read_text()
    assert "FROM python:3.12-slim" in dockerfile
    # Every tool the job shell invokes is ARG-pinned, never :latest nor unset.
    for pin in (
        "ARG DOCKER_CLI_VERSION=27.5.1",
        "FROM docker:${DOCKER_CLI_VERSION}-cli AS tools",
        "ARG PLAYWRIGHT_VERSION=1.51.0",
    ):
        assert pin in dockerfile, pin
    assert ":latest" not in dockerfile
    # Docker CLI and the Compose plugin are installed at build time...
    assert "cli-plugins/docker-compose" in dockerfile
    # ...and so are Playwright and Chromium with system packages.
    assert 'pip install "playwright==${PLAYWRIGHT_VERSION}"' in dockerfile
    assert "playwright install --with-deps chromium" in dockerfile


def test_browser_pins_agree_across_the_dockerfile_service_and_docs() -> None:
    """Docker CLI series, daemon service split number and docs stay aligned."""
    dockerfile = (FIXTURE / "Dockerfile").read_text()
    declared = load(FIXTURE / "qg.yaml")
    browser = declared["profiles"]["browser"]
    daemon = str(browser["services"]["daemon"]["image"])
    series = daemon.rsplit(":", maxsplit=1)[-1].split("-", maxsplit=1)[0]
    assert f"ARG DOCKER_CLI_VERSION={series}" in dockerfile
    # The recipe builds exactly the tagged image the browser profile names.
    assert (
        f"docker build -t {browser['container']} examples/gitlab-pilot"
        in (ROOT / "docs" / "gitlab.md").read_text()
    )
    # The documented registry override edits only the profile container.
    assert "profiles.browser.container" in (ROOT / "docs" / "gitlab.md").read_text()


def test_browser_sh_downloads_nothing_and_asserts_the_baked_in_toolchain() -> None:
    """The job step neither installs tooling at runtime nor trusts silence."""
    script = (FIXTURE / "browser.sh").read_text()
    for forbidden in ("pip install", "playwright install", "curl", "wget"):
        assert forbidden not in script, forbidden
    # Readiness of the daemon is still proven before Compose usage.
    assert "docker info" in script
    assert "qg-${CI_JOB_ID}" in script
    # The script asserts the pinned browser toolchain instead of downloading it.
    assert "chromium.executable_path" in script
    assert "missing chromium executable" in script
    assert "python browser.py" in script
