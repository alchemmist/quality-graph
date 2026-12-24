"""
Offline checks for the isolated GitLab pilot runner setup.

Everything here renders and verifies definitions and configuration locally. No
container is started, no registry is contacted, no digest is invented and no
secret is read. The live workflow (Colima context, DinD TLS daemon, wheelhouse
service) is what these renders describe, not what these tests address.
"""

from __future__ import annotations

import importlib
import json
import tomllib
from pathlib import Path
from typing import TYPE_CHECKING

import pytest
import scripts.gitlab_pilot_runner as pilot
import yaml
from scripts.gitlab_compose import ComposeValue, load_document
from scripts.gitlab_versions import CE_REPOSITORY, RUNNER_REPOSITORY, release

if TYPE_CHECKING:
    from collections.abc import Sequence

ROOT = Path(__file__).resolve().parents[1]
RECORDED_REGISTRATION = "glrt-pilot-registration-token"
DIGESTS = {
    CE_REPOSITORY: f"sha256:{'a' * 64}",
    RUNNER_REPOSITORY: f"sha256:{'b' * 64}",
}


@pytest.fixture
def pilot_state(tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> dict[str, Path]:
    """Redirect every pilot state path into a temporary private directory."""
    redirected = {
        "PILOT": tmp_path / "pilot",
        "PIN": tmp_path / "pilot" / "pin.json",
        "DEFINITION": tmp_path / "pilot" / "gitlab-pilot.yml",
        "WHEELHOUSE": tmp_path / "pilot" / "wheelhouse",
        "RUNNER_CONFIG": tmp_path / "pilot" / "runner-config.toml",
    }
    for name, path in redirected.items():
        monkeypatch.setattr(pilot, name, path)
    return redirected


def gitignore_covers(name: str) -> bool:
    """Report whether the laboratory rules ignore the whole state directory."""
    ignored = (ROOT / "tests" / "gitlab" / ".gitignore").read_text()
    return name in ignored or ".state/" in ignored


def document() -> dict[str, ComposeValue]:
    """Render the pilot Compose document the way ``pin`` does."""
    return pilot.pilot_document(release("16.11"), DIGESTS)


def test_pilot_setup_is_confined_to_the_recorded_pilot_series() -> None:
    """Only CE 16.11.10 with Runner 16.11.4 can be pinned as the pilot pair."""
    with pytest.raises(pilot.PilotRenderError, match="confined to the recorded pilot series"):
        pilot.pilot_release("18.4")
    pinned = pilot.pilot_release("16.11")
    assert pinned.ce_version == "16.11.10"
    assert pinned.runner_version == "16.11.4"
    assert pinned == pilot.pilot_release(None)


def test_rendered_definition_pins_the_operator_digests(pilot_state: dict[str, Path]) -> None:
    """The pilot renders the recorded 16.11 pair only against supplied digests."""
    pinned = pilot.pin("16.11", DIGESTS)
    assert pinned.ce_version == "16.11.10"
    recorded = pilot.active_pin()
    assert recorded["ce_version"] == "16.11.10"
    assert recorded["runner_version"] == "16.11.4"
    # The port is derived from the series, so a pilot cannot collide with a
    # running qualified laboratory on the documented port.
    assert recorded["port"] == 8929 + 16 * 100 + 11
    assert recorded["internal_server"] == "http://gitlab:8929"
    assert pilot.active_server() == f"http://127.0.0.1:{recorded['port']}"
    assert pilot.active_definition() == pilot_state["DEFINITION"]


def test_a_missing_digest_fails_closed_before_any_container_is_addressed() -> None:
    """No recorded 16.11 digest exists, so nothing renders without an operator one."""
    with pytest.raises(ValueError, match="no image digest recorded"):
        pilot.pilot_document(release("16.11"), {})


def test_no_host_docker_socket_survives_in_the_pilot_definition() -> None:
    """The runner services lose the socket mount that the qualified lab carries."""
    template = load_document(pilot.lab.LAB_COMPOSE)
    for name in ("execution-runner", "publisher-runner"):
        assert any("docker.sock" in str(item) for item in template["services"][name]["volumes"])
    rendered = document()
    text = yaml.safe_dump(rendered, sort_keys=False)
    assert "docker.sock" not in text
    for name in ("execution-runner", "publisher-runner"):
        volumes = rendered["services"][name]["volumes"]
        assert volumes[-1] == f"{pilot.CERTIFICATES}:/certs:ro"


def test_a_definition_without_a_socket_mount_is_rejected_as_already_safe() -> None:
    """The socket removal is a fail-closed edit, not a silent no-op."""
    rendered = document()
    with pytest.raises(pilot.PilotRenderError, match="binds no host Docker socket"):
        pilot.remove_host_sockets(rendered)


def test_dind_service_is_tls_only_private_and_unpublished() -> None:
    """One privileged DinD daemon on the lab network, no host port, TLS required."""
    dind = document()["services"]["pilot-dind"]
    assert dind["image"] == "docker:27.5.1-dind"
    assert dind["privileged"] is True
    assert dind["environment"] == {"DOCKER_TLS_CERTDIR": "/certs"}
    assert "ports" not in dind
    assert dind["networks"] == ["lab"]
    assert dind["volumes"] == [
        f"{pilot.CERTIFICATES}:/certs",
        f"{pilot.DIND_STORAGE}:/var/lib/docker",
    ]


def test_dind_cannot_be_added_twice_or_reach_the_host() -> None:
    """Adding a second daemon or publishing a port fails the offline verification."""
    duplicate = document()
    with pytest.raises(pilot.PilotRenderError, match="already defines"):
        pilot.add_dind(duplicate)
    exposed = document()
    exposed["services"]["pilot-dind"]["ports"] = ["127.0.0.1:2376:2376"]
    with pytest.raises(pilot.PilotRenderError, match="publish no host port"):
        pilot.verify_document(exposed)


def test_verification_rejects_a_dind_without_tls_or_privilege() -> None:
    """A downgraded daemon config is refused before anything is addressed."""
    unprivileged = document()
    unprivileged["services"]["pilot-dind"]["privileged"] = False
    with pytest.raises(pilot.PilotRenderError, match="privileged"):
        pilot.verify_document(unprivileged)
    unverified = document()
    unverified["services"]["pilot-dind"]["environment"]["DOCKER_TLS_CERTDIR"] = ""
    with pytest.raises(pilot.PilotRenderError, match="TLS certificates"):
        pilot.verify_document(unverified)


def test_runner_configuration_reaches_only_the_isolated_tls_daemon() -> None:
    """The pilot runner config names the DinD TLS endpoint, never a socket."""
    configuration = pilot.runner_config("glrt-pilot-registration-token", "qg-pilot-runner")
    assert "[[runners]]" in configuration
    assert 'url = "http://gitlab:8929"' in configuration
    assert f'host = "tcp://{pilot.DIND_SERVICE}:2376"' in configuration
    assert 'tls_cert_file = "/certs/client/cert.pem"' in configuration
    assert 'tls_ca_file = "/certs/client/ca.pem"' in configuration
    assert 'tls_key_file = "/certs/client/key.pem"' in configuration
    # The job containers share the isolated daemon's own network namespace, so
    # name resolution stays inside the pilot; no statement names the Colima host.
    assert "docker.sock" not in configuration
    assert "var/run" not in configuration
    assert "concurrent = 1" in configuration


def test_runner_privilege_is_set_where_runner_16_11_reads_it() -> None:
    """The 16.11 Runner only honours ``privileged`` inside ``[runners.docker]``."""
    configuration = pilot.runner_config("glrt-pilot-registration-token", "qg-pilot-runner")
    parsed = tomllib.loads(configuration)
    (runner,) = parsed["runners"]
    docker_options = runner["docker"]
    # ``privileged`` on the runner itself is silently ignored by the 16.11
    # Runner, leaving jobs unprivileged against the DinD daemon.
    assert "privileged" not in runner
    assert docker_options["privileged"] is False
    assert docker_options["services_privileged"] is True
    assert docker_options["allowed_privileged_services"] == [
        pilot.DIND_IMAGE,
        f"docker.io/library/{pilot.DIND_IMAGE}",
    ]
    assert docker_options["host"] == f"tcp://{pilot.DIND_SERVICE}:2376"
    assert docker_options["network_mode"] == "host"
    assert docker_options["pull_policy"] == "if-not-present"
    assert runner["url"] == "http://gitlab:8929"
    assert runner["token"] == RECORDED_REGISTRATION
    assert parsed["concurrent"] == 1


def test_runner_configuration_requires_a_real_token_and_stays_private(
    pilot_state: dict[str, Path],
) -> None:
    """The config fails closed without a token and lands with private permissions."""
    pilot.pin("16.11", DIGESTS)
    with pytest.raises(pilot.PilotRenderError, match="registration token"):
        pilot.runner_config("", "qg-pilot-runner")
    written = pilot.write_runner_config("glrt-pilot-registration-token", "qg-pilot-runner")
    assert written == pilot_state["RUNNER_CONFIG"]
    text = written.read_text()
    assert "glrt-pilot-registration-token" in text
    mode = written.stat().st_mode & 0o777
    owner_only = 0o600
    assert mode == owner_only, oct(mode)
    assert pilot_state["PIN"].stat().st_mode & 0o777 == owner_only
    assert pilot_state["DEFINITION"].stat().st_mode & 0o777 == owner_only


@pytest.mark.usefixtures("pilot_state")
def test_verify_operation_rechecks_a_rendered_definition_offline(
    capsys: pytest.CaptureFixture[str],
) -> None:
    """`verify` re-validates the pinned file without addressing Docker."""
    pilot.pin("16.11", DIGESTS)
    assert pilot.main(["verify"]) == 0
    recorded = json.loads(capsys.readouterr().out)
    assert recorded["host_sockets"] == 0
    assert recorded["ce_version"] == "16.11.10"
    assert recorded["series"] == "16.11"


def test_operations_before_a_pin_name_the_missing_step() -> None:
    """Container operations fail closed when nothing has been pinned."""
    with pytest.raises(pilot.PilotRenderError, match="pin the pilot laboratory first"):
        pilot.active_definition()


def test_digest_pairs_outside_the_pilot_repositories_are_refused() -> None:
    """A typo cannot direct the pilot at an unrelated image repository."""
    with pytest.raises(pilot.PilotRenderError, match="--digest must be"):
        pilot.digests(("docker=sha256:" + "c" * 64,))
    assert (
        pilot.digests(
            (f"{CE_REPOSITORY}=sha256:{'a' * 64}", f"{RUNNER_REPOSITORY}=sha256:{'b' * 64}")
        )
        == DIGESTS
    )


def test_runner_service_without_published_ports_or_shared_certificates_is_rejected() -> None:
    """Runner services must reach the daemon only through the shared TLS certs."""
    published = document()
    published["services"]["execution-runner"]["ports"] = ["127.0.0.1:2376:2376"]
    with pytest.raises(pilot.PilotRenderError, match="publish no host port"):
        pilot.verify_document(published)
    uncertified = document()
    uncertain = uncertified["services"]["publisher-runner"]
    uncertain["volumes"] = [
        str(item) for item in uncertain["volumes"] if "pilot-dind" not in str(item)
    ]
    with pytest.raises(pilot.PilotRenderError, match="certificates read-only"):
        pilot.verify_document(uncertified)


@pytest.mark.usefixtures("pilot_state")
def test_container_operations_reverify_the_definition_and_fail_closed(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    """A definition edited after the pin never reaches Docker unverified."""
    pilot.pin("16.11", DIGESTS)
    monkeypatch.setattr(pilot, "run", lambda *_: pytest.fail("Docker was addressed"))
    monkeypatch.setattr(pilot.shutil, "which", lambda _: "docker-compose")
    tampered = pilot.active_definition()
    recorded = yaml.safe_load(tampered.read_text())
    recorded["services"]["execution-runner"]["volumes"].append(
        "/var/run/docker.sock:/var/run/docker.sock"
    )
    tampered.write_text(yaml.safe_dump(recorded))
    with pytest.raises(pilot.PilotRenderError, match="host Docker socket"):
        pilot.main(["status"])


def _private_token_file(state: dict[str, Path], permissions: int) -> Path:
    token_file = state["PILOT"] / "runner-token"
    token_file.parent.mkdir(parents=True, exist_ok=True)
    token_file.write_text("glrt-pilot-registration-token\n")
    token_file.chmod(permissions)
    return token_file


def test_config_operation_hydrates_from_a_private_token_file(
    pilot_state: dict[str, Path], capsys: pytest.CaptureFixture[str]
) -> None:
    """`config` reads one private token file and writes one private config."""
    source = _private_token_file(pilot_state, 0o600)
    assert pilot.main(["config", "--token-file", str(source)]) == 0
    written = (pilot_state["RUNNER_CONFIG"]).read_text()
    assert "glrt-pilot-registration-token" in written
    recorded = capsys.readouterr().out
    assert "glrt-pilot-registration-token" not in recorded
    assert "Runner configuration:" in recorded


def test_config_operation_fails_closed_over_missing_or_shared_token_files(
    pilot_state: dict[str, Path],
) -> None:
    """No silent traceback and no copy of a group-readable registration token."""
    with pytest.raises(pilot.PilotRenderError, match="registration token"):
        pilot.main(["config"])
    loose = _private_token_file(pilot_state, 0o644)
    with pytest.raises(pilot.PilotRenderError, match="readable by group or others"):
        pilot.main(["config", "--token-file", str(loose)])
    assert not pilot_state["RUNNER_CONFIG"].exists()


def test_pilot_pin_state_stays_inside_the_ignored_laboratory_directory(
    pilot_state: dict[str, Path],
) -> None:
    """Everything the pilot writes lives under the ignored lab state directory."""
    pinned = pilot.pin("16.11", DIGESTS, port=8931)
    assert pinned.runner_version == "16.11.4"
    assert pilot.active_pin()["port"] == 8931
    written = {path.parent for path in pilot_state.values() if path.is_file()}
    assert written == {pilot_state["PILOT"]}


def test_default_pilot_state_lives_inside_the_ignored_lab_state_directory() -> None:
    """The unpatched pilot paths cannot escape the ignored laboratory state tree."""
    fresh = importlib.reload(pilot)
    try:
        assert fresh.STATE == ROOT / "tests" / "gitlab" / ".state"
        assert fresh.PILOT == fresh.STATE / "pilot"
        assert fresh.PIN == fresh.PILOT / "pin.json"
        assert fresh.DEFINITION == fresh.PILOT / "gitlab-pilot.yml"
        assert fresh.WHEELHOUSE == fresh.PILOT / "wheelhouse"
        assert fresh.RUNNER_CONFIG == fresh.PILOT / "runner-config.toml"
        assert gitignore_covers(fresh.STATE.name)
    finally:
        importlib.reload(pilot)


def test_pilot_wheels_downloads_the_target_only_requirements(
    tmp_path: Path, pilot_state: dict[str, Path], monkeypatch: pytest.MonkeyPatch
) -> None:
    """The pilot pip download carries the target-only wheelhouse requirements."""
    wheel = tmp_path / "candidate.whl"
    wheel.touch()
    monkeypatch.setattr(pilot, "_working_tree_wheels", lambda _package: (wheel,))
    downloads: list[list[str]] = []

    def record(arguments: Sequence[str], _data: bytes | None = None) -> bytes:
        downloads.append(list(arguments))
        return b""

    def ignore(*_arguments: str) -> bytes:
        return b""

    monkeypatch.setattr(pilot, "run", record)
    monkeypatch.setattr(pilot, "compose", ignore)
    pilot.wheels()
    assert len(downloads) == 1
    (download,) = downloads
    assert "typing_extensions>=4.16" in download
    assert (pilot_state["WHEELHOUSE"] / "candidate.whl").is_file()
