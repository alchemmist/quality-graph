"""
Render the laboratory Compose definition for one pinned GitLab CE and Runner pair.

The checked-in ``tests/gitlab/docker-compose.yml`` carries the pair the laboratory is
currently qualified on. Every other pair in ``scripts/gitlab_versions.py`` is rendered
from that same file so the topology, resource limits, secrets, loopback-only port
bindings and health checks cannot drift between versions. The rendered document is
written to the ignored state directory and used with ``docker-compose -f``; the checked-in
file is never rewritten by a probe run.

Nothing here contacts a registry. Image references must be digest-addressed, and the
digest is supplied by whoever resolved it for the upstream release tag.
"""

from __future__ import annotations

from pathlib import Path
from typing import TYPE_CHECKING, cast

import yaml

from scripts.gitlab_versions import (
    CE_REPOSITORY,
    RUNNER_REPOSITORY,
    GitLabRelease,
    ce_image,
    runner_image,
)

if TYPE_CHECKING:
    from collections.abc import Mapping

type ComposeScalar = str | int | float | bool | None
type ComposeValue = ComposeScalar | list[ComposeValue] | dict[str, ComposeValue]


class RenderError(ValueError):
    """Explain why a Compose document cannot be pinned to a recorded release."""


LAB_COMPOSE = Path("tests/gitlab/docker-compose.yml")
RUNNER_SERVICES = ("execution-runner", "publisher-runner")
GITLAB_API_PORT = 8929
LAB_PREFIXES = (CE_REPOSITORY, RUNNER_REPOSITORY)
DIGEST_LENGTH = len("sha256:") + 64


def load_document(path: Path) -> dict[str, ComposeValue]:
    """Read one Compose mapping without following anchors from another file."""
    value = yaml.safe_load(path.read_text())
    if not isinstance(value, dict):
        message = f"{path} must define a Compose mapping"
        raise RenderError(message)
    return cast("dict[str, ComposeValue]", value)


def rendered_document(
    document: Mapping[str, ComposeValue],
    pinned: GitLabRelease,
    digests: Mapping[str, str],
    *,
    port: int | None = None,
) -> dict[str, ComposeValue]:
    """
    Return a copy of ``document`` whose GitLab images point at one pinned pair.

    ``port`` additionally rebinds the host loopback port, so two laboratories on
    different versions cannot collide on the same address.
    """
    rendered = cast("dict[str, ComposeValue]", yaml.safe_load(yaml.safe_dump(dict(document))))
    services = rendered.get("services")
    if not isinstance(services, dict):
        message = "laboratory Compose document has no services mapping"
        raise RenderError(message)
    gitlab = _service(services, "gitlab")
    gitlab["image"] = ce_image(pinned, dict(digests))
    for name in RUNNER_SERVICES:
        _service(services, name)["image"] = runner_image(pinned, dict(digests))
    if port is not None:
        _rebind(gitlab, port)
    _pin_environment(gitlab, pinned)
    _pin_platform(gitlab, pinned)
    _verify(rendered, pinned, digests)
    return rendered


def render(
    source: Path,
    destination: Path,
    pinned: GitLabRelease,
    digests: Mapping[str, str],
    *,
    port: int | None = None,
) -> Path:
    """Write one versioned laboratory definition and return its path."""
    document = rendered_document(load_document(source), pinned, digests, port=port)
    destination.parent.mkdir(parents=True, exist_ok=True, mode=0o700)
    destination.write_text(
        yaml.safe_dump(document, sort_keys=False, width=100),
    )
    destination.chmod(0o600)
    return destination


def images_of(document: Mapping[str, ComposeValue]) -> tuple[str, ...]:
    """List every container image reference a rendered laboratory will pull."""
    services = document.get("services")
    if not isinstance(services, dict):
        message = "laboratory Compose document has no services mapping"
        raise RenderError(message)
    images: list[str] = []
    for value in services.values():
        if not isinstance(value, dict):
            continue
        image = value.get("image")
        if isinstance(image, str):
            images.append(image)
    return tuple(images)


def _service(services: dict[str, ComposeValue], name: str) -> dict[str, ComposeValue]:
    service = services.get(name)
    if not isinstance(service, dict):
        message = f"laboratory Compose document has no {name} service"
        raise RenderError(message)
    return cast("dict[str, ComposeValue]", service)


def _rebind(service: dict[str, ComposeValue], port: int) -> None:
    """Replace the API loopback binding and readiness URL with the requested host port."""
    bindings = service.get("ports")
    if not isinstance(bindings, list):
        message = "the GitLab service must publish an API port"
        raise RenderError(message)
    updated: list[ComposeValue] = []
    replaced = False
    for binding in bindings:
        text = str(binding)
        if text.endswith(":8929"):
            host = text.split(":", 1)[0]
            updated.append(f"{host}:{port}:8929")
            replaced = True
        else:
            updated.append(text)
    if not replaced:
        message = "the GitLab service must publish container port 8929"
        raise RenderError(message)
    service["ports"] = updated
    _swap_service_port(service, port)
    _swap_alias(service, port)


def _swap_service_port(service: dict[str, ComposeValue], port: int) -> None:
    """Rewrite the readiness URL, which is a list of command arguments."""
    healthcheck = service.get("healthcheck")
    if isinstance(healthcheck, dict) and isinstance(healthcheck.get("test"), list):
        service["healthcheck"] = {
            **healthcheck,
            "test": _swap_port(healthcheck["test"], port),
        }
    environment = service.get("environment")
    if isinstance(environment, dict):
        service["environment"] = {
            key: _swap_port(value, port) if isinstance(value, (list, str)) else value
            for key, value in environment.items()
        }


def _swap_alias(service: dict[str, ComposeValue], port: int) -> None:
    """
    Make the container listen on the same port the host binding uses.

    Omnibus publishes its nginx listener on the port named by ``external_url``, so a
    laboratory that rebinds the host port must also move the listener. The published
    target is always the current laboratory port, so only that exact value is rewritten;
    the SSH mapping, memory limits and timeouts pass through untouched.
    """
    service["environment"] = _swap_setting(service.get("environment"), port)
    bindings = service.get("ports")
    if isinstance(bindings, list):
        service["ports"] = [
            item.replace(f":{GITLAB_API_PORT}", f":{port}") if isinstance(item, str) else item
            for item in bindings
        ]


def _swap_setting(environment: ComposeValue, port: int) -> ComposeValue:
    """Move the Omnibus ``external_url`` listener to the laboratory's own port."""
    if not isinstance(environment, dict):
        return environment
    setting = environment.get("GITLAB_OMNIBUS_CONFIG")
    if not isinstance(setting, str):
        return environment
    moved = setting.replace(f":{GITLAB_API_PORT}", f":{port}")
    return {**environment, "GITLAB_OMNIBUS_CONFIG": moved}


def _swap_port(value: ComposeValue, port: int) -> ComposeValue:
    """Rewrite the laboratory API port inside one health check or configuration value."""
    if isinstance(value, str):
        return value.replace("8929", str(port))
    if isinstance(value, list):
        return [_swap_port(item, port) for item in value]
    return value


def _pin_environment(service: dict[str, ComposeValue], pinned: GitLabRelease) -> None:
    """Record the pinned pair where an operator can see it inside the container."""
    environment = service.get("environment")
    if environment is None:
        environment = {}
    if not isinstance(environment, dict):
        message = "the GitLab service environment must be a mapping"
        raise RenderError(message)
    environment["QG_LAB_GITLAB_VERSION"] = pinned.ce_version
    environment["QG_LAB_RUNNER_VERSION"] = pinned.runner_version
    service["environment"] = environment


def _pin_platform(service: dict[str, ComposeValue], pinned: GitLabRelease) -> None:
    """
    Request the platform a single-architecture CE image was observed on.

    The pilot CE image is amd64-only; on an arm64 host Docker would otherwise refuse
    the image or pick nothing at all. A release that records no platform ships a
    multi-arch image, so the Compose platform field is removed to stay portable.
    """
    if pinned.ce_platform:
        service["platform"] = pinned.ce_platform
    else:
        service.pop("platform", None)


def _verify(
    rendered: Mapping[str, ComposeValue],
    pinned: GitLabRelease,
    digests: Mapping[str, str],
) -> None:
    """Fail closed if the rendered laboratory could run something other than the pin."""
    for image in images_of(rendered):
        repository, separator, reference = image.partition("@")
        if repository not in LAB_PREFIXES:
            continue
        if not separator or not reference.startswith("sha256:") or len(reference) != DIGEST_LENGTH:
            message = f"{image} is not pinned to an immutable sha256 digest"
            raise RenderError(message)
    services = rendered.get("services")
    if isinstance(services, dict):
        for name in ("gitlab", *RUNNER_SERVICES):
            service = _service(cast("dict[str, ComposeValue]", services), name)
            if service.get("build") is not None:
                message = f"the {name} service must not build a mutable image"
                raise RenderError(message)
            expected = (
                ce_image(pinned, digests) if name == "gitlab" else runner_image(pinned, digests)
            )
            if service.get("image") != expected:
                message = f"the {name} service is not pinned to {expected}"
                raise RenderError(message)
            if name == "gitlab" and service.get("platform") != (pinned.ce_platform or None):
                message = (
                    f"the {name} service platform is not pinned to "
                    f"{pinned.ce_platform or 'the host architecture'}"
                )
                raise RenderError(message)


def compose_command(
    binary: str,
    context: str,
    path: Path,
    *arguments: str,
) -> tuple[str, ...]:
    """Address one rendered laboratory file in one explicit Docker context."""
    return (binary, "--context", context, "-f", str(path), *arguments)
