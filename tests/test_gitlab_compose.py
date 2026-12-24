"""Offline rendering of the laboratory Compose definition for one pinned release pair."""

from pathlib import Path
from typing import cast

import pytest
import yaml
from scripts.gitlab_compose import (
    LAB_COMPOSE,
    RenderError,
    _verify,
    compose_command,
    images_of,
    load_document,
    render,
    rendered_document,
)
from scripts.gitlab_versions import CE_REPOSITORY, RUNNER_REPOSITORY, release

CE_DIGEST = "sha256:" + "a1" * 32
RUNNER_DIGEST = "sha256:" + "b2" * 32
DIGESTS = {CE_REPOSITORY: CE_DIGEST, RUNNER_REPOSITORY: RUNNER_DIGEST}


def test_the_checked_in_template_carries_the_pair_the_laboratory_is_qualified_on() -> None:
    document = load_document(LAB_COMPOSE)
    pinned = release("19.3")

    assert f"{CE_REPOSITORY}@{pinned.lab_ce_digest}" in images_of(document)


def test_a_rendered_definition_never_rewrites_the_checked_in_template(tmp_path: Path) -> None:
    original = LAB_COMPOSE.read_text()
    destination = tmp_path / "definitions" / "gitlab-18.4.0.yml"

    render(LAB_COMPOSE, destination, release("18.4"), DIGESTS)

    assert LAB_COMPOSE.read_text() == original
    assert destination.is_file()


def test_a_rendered_definition_addresses_every_image_by_digest(tmp_path: Path) -> None:
    destination = tmp_path / "gitlab-18.4.0.yml"

    render(LAB_COMPOSE, destination, release("18.4"), DIGESTS)
    images = images_of(load_document(destination))

    assert f"{CE_REPOSITORY}@{CE_DIGEST}" in images
    assert images.count(f"{RUNNER_REPOSITORY}@{RUNNER_DIGEST}") == 2
    assert all("@" in image or not image.startswith(("gitlab/",)) for image in images)


def test_a_rendered_definition_records_the_pinned_versions_where_an_operator_can_see_them(
    tmp_path: Path,
) -> None:
    destination = tmp_path / "gitlab-19.4.0.yml"

    render(LAB_COMPOSE, destination, release("19.4"), DIGESTS)
    service = load_document(destination)["services"]["gitlab"]
    environment = cast("dict[str, object]", service)["environment"]

    assert environment == {
        **cast("dict[str, object]", environment),
        "QG_LAB_GITLAB_VERSION": "19.4.0",
        "QG_LAB_RUNNER_VERSION": "19.4.0",
    }


def test_rebinding_the_host_port_moves_the_omnibus_listener_and_readiness_check() -> None:
    rendered = rendered_document(load_document(LAB_COMPOSE), release("18.4"), DIGESTS, port=8969)
    service = cast("dict[str, dict[str, object]]", rendered["services"])["gitlab"]

    assert service["ports"] == ["127.0.0.1:8969:8969", "127.0.0.1:2229:22"]
    healthcheck = cast("dict[str, object]", service["healthcheck"])
    assert "http://localhost:8969/-/readiness" in cast("list[object]", healthcheck["test"])
    omnibus = cast("str", cast("dict[str, str]", service["environment"])["GITLAB_OMNIBUS_CONFIG"])
    assert "external_url 'http://gitlab:8969'" in omnibus


def test_rebinding_leaves_the_ssh_mapping_timeouts_and_limits_untouched() -> None:
    template = load_document(LAB_COMPOSE)
    rendered = rendered_document(template, release("18.4"), DIGESTS, port=8969)
    original = cast("dict[str, dict[str, object]]", template["services"])["gitlab"]
    service = cast("dict[str, dict[str, object]]", rendered["services"])["gitlab"]

    assert service["mem_limit"] == original["mem_limit"]
    assert service["shm_size"] == original["shm_size"]
    assert service["volumes"] == original["volumes"]
    assert service["secrets"] == original["secrets"]
    healthcheck = cast("dict[str, object]", service["healthcheck"])
    assert healthcheck["retries"] == 90
    assert healthcheck["start_period"] == "60s"


def test_a_rendered_definition_keeps_the_topology_and_runner_profiles_of_the_template() -> None:
    template = load_document(LAB_COMPOSE)
    rendered = rendered_document(template, release("18.3"), DIGESTS)

    assert set(cast("dict[str, object]", rendered["services"])) == set(
        cast("dict[str, object]", template["services"])
    )
    assert rendered["volumes"] == template["volumes"]
    assert rendered["secrets"] == template["secrets"]


PILOT = release("16.11")


def test_the_pilot_definition_pins_the_amd64_only_ce_image_to_run_under_rosetta() -> None:
    rendered = rendered_document(load_document(LAB_COMPOSE), PILOT, DIGESTS)
    services = cast("dict[str, dict[str, object]]", rendered["services"])

    assert services["gitlab"]["platform"] == "linux/amd64"
    for name in ("execution-runner", "publisher-runner"):
        assert "platform" not in services[name]


def test_a_multi_arch_release_renders_without_a_platform_field() -> None:
    rendered = rendered_document(load_document(LAB_COMPOSE), release("18.4"), DIGESTS)
    services = cast("dict[str, dict[str, object]]", rendered["services"])

    assert "platform" not in services["gitlab"]


def test_the_pilot_platform_survives_a_host_port_rebind() -> None:
    rendered = rendered_document(load_document(LAB_COMPOSE), PILOT, DIGESTS, port=8969)
    service = cast("dict[str, dict[str, object]]", rendered["services"])["gitlab"]

    assert service["platform"] == "linux/amd64"
    assert service["ports"] == ["127.0.0.1:8969:8969", "127.0.0.1:2229:22"]


def test_a_definition_drifting_off_the_pin_platform_is_not_pinned() -> None:
    document = {
        "services": {
            "gitlab": {
                "image": f"{CE_REPOSITORY}@{CE_DIGEST}",
                "platform": "linux/arm64",
            },
            "execution-runner": {"image": f"{RUNNER_REPOSITORY}@{RUNNER_DIGEST}"},
            "publisher-runner": {"image": f"{RUNNER_REPOSITORY}@{RUNNER_DIGEST}"},
        }
    }

    with pytest.raises(RenderError, match="platform is not pinned to"):
        _verify(document, PILOT, DIGESTS)


def test_a_missing_digest_fails_closed_rather_than_falling_back_to_a_tag() -> None:
    with pytest.raises(ValueError, match="no image digest recorded"):
        rendered_document(load_document(LAB_COMPOSE), release("18.3"), {})


def test_a_service_that_builds_an_image_is_rejected_before_it_could_run() -> None:
    document = {
        "services": {
            "gitlab": {"build": "."},
            "execution-runner": {},
            "publisher-runner": {},
        }
    }

    with pytest.raises(RenderError, match="must not build a mutable image"):
        rendered_document(document, release("19.3"), {})


def test_a_hand_edited_definition_still_has_to_load_as_a_compose_mapping(tmp_path: Path) -> None:
    destination = tmp_path / "gitlab-19.3.1.yml"
    render(LAB_COMPOSE, destination, release("19.3"), DIGESTS)

    document = load_document(destination)

    assert set(cast("dict[str, object]", document["services"])) >= {
        "gitlab",
        "execution-runner",
        "publisher-runner",
    }


def test_a_service_pinned_to_a_digest_that_is_not_the_resolved_one_is_rejected() -> None:
    # A rendered file can be hand-edited between rendering and `compose up`, so the resolved
    # pin is re-checked on the document rather than trusted from construction.
    document = {
        "services": {
            "gitlab": {"image": f"{CE_REPOSITORY}@{RUNNER_DIGEST}"},
            "execution-runner": {"image": f"{RUNNER_REPOSITORY}@{RUNNER_DIGEST}"},
            "publisher-runner": {"image": f"{RUNNER_REPOSITORY}@{RUNNER_DIGEST}"},
        }
    }

    with pytest.raises(RenderError, match="gitlab service is not pinned to"):
        _verify(document, release("19.3"), DIGESTS)


def test_a_runner_pinned_to_the_ce_digest_is_rejected_as_a_mixed_definition() -> None:
    document = {
        "services": {
            "gitlab": {"image": f"{CE_REPOSITORY}@{CE_DIGEST}"},
            "execution-runner": {"image": f"{RUNNER_REPOSITORY}@{CE_DIGEST}"},
            "publisher-runner": {"image": f"{RUNNER_REPOSITORY}@{RUNNER_DIGEST}"},
        }
    }

    with pytest.raises(RenderError, match="execution-runner service is not pinned to"):
        _verify(document, release("19.3"), DIGESTS)


def test_a_digest_of_the_wrong_length_is_not_an_immutable_reference() -> None:
    document = {"services": {"gitlab": {"image": f"{CE_REPOSITORY}@sha256:{'a1' * 10}"}}}

    with pytest.raises(RenderError, match="not pinned to an immutable sha256 digest"):
        _verify(document, release("19.3"), DIGESTS)


def test_a_service_that_the_template_must_carry_is_required_rather_than_skipped() -> None:
    with pytest.raises(RenderError, match="no execution-runner service"):
        rendered_document({"services": {"gitlab": {}}}, release("19.3"), DIGESTS)


def test_a_document_without_services_is_rejected_rather_than_rendered_empty() -> None:
    with pytest.raises(RenderError, match="no services mapping"):
        rendered_document({"name": "lab"}, release("19.3"), DIGESTS)


def test_a_file_that_is_not_a_mapping_is_rejected(tmp_path: Path) -> None:
    path = tmp_path / "compose.yml"
    path.write_text("- just\n- a list\n")

    with pytest.raises(RenderError, match="must define a Compose mapping"):
        load_document(path)


def test_a_rendered_definition_still_loads_as_yaml_after_the_round_trip(tmp_path: Path) -> None:
    destination = tmp_path / "gitlab-18.3.0.yml"

    render(LAB_COMPOSE, destination, release("18.3"), DIGESTS)

    assert yaml.safe_load(destination.read_text())["name"] == "qg-gitlab-lab"


def test_a_rendered_definition_is_written_private(tmp_path: Path) -> None:
    destination = tmp_path / "gitlab-18.3.0.yml"

    render(LAB_COMPOSE, destination, release("18.3"), DIGESTS)

    assert destination.stat().st_mode & 0o777 == 0o600


def test_a_container_command_addresses_one_rendered_file_in_one_explicit_context(
    tmp_path: Path,
) -> None:
    path = tmp_path / "gitlab-18.3.0.yml"

    assert compose_command("docker-compose", "colima-qg-gitlab", path, "ps", "--all") == (
        "docker-compose",
        "--context",
        "colima-qg-gitlab",
        "-f",
        str(path),
        "ps",
        "--all",
    )
