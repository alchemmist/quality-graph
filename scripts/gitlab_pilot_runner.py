"""
Automated setup for the isolated real Docker runner pilot pair.

The pilot series (issue 136) studies CE 16.11.10 with Runner 16.11.4 on the
dedicated Colima context ``colima-qg-gitlab``. Containers address the instance as
``http://gitlab:8929`` through the private lab network, and the host loopback API
port is derived from the series so a pilot laboratory cannot collide with a
running qualified laboratory.

Two isolation rules distinguish this setup from ``scripts.gitlab_lab``, which this
module never edits:

- **No Docker socket in jobs.** The runner services carry no
  ``/var/run/docker.sock`` mount. Job containers are created through one
  TLS-only Docker-in-Docker service that lives on the private lab network and
  publishes no port, so no job can reach the Colima host daemon.
- **DinD TLS for the private trusted fixture only.** The service daemon is
  reachable only from inside the lab network, requires client-certificate
  authentication, and the runner that uses it is registered for the pilot
  project alone; every other project keeps using the qualified laboratory.

The candidate wheelhouse is built from the current working tree rather than an
already released package, so pilot evidence always describes the code under
review.

Importing this module and parsing arguments perform no I/O: nothing starts a
container, contacts a registry or reads a credential until an operation is
dispatched.
"""

from __future__ import annotations

import argparse
import json
import os
import platform
import shutil
import sys
import tomllib
from functools import partial
from pathlib import Path
from typing import TYPE_CHECKING

import anyio
import yaml

if __package__ in ("", None):  # pragma: no cover - exercised by the pilot workflow
    # The pilot setup is invoked as ``python scripts/gitlab_pilot_runner.py`` from a
    # checkout, so make the sibling laboratory modules reachable by default.
    sys.path.insert(0, str(Path(__file__).resolve().parents[1]))
if TYPE_CHECKING:
    from collections.abc import Callable, Mapping, Sequence

import scripts.gitlab_lab as lab
from scripts.gitlab_compose import (
    LAB_COMPOSE,
    RUNNER_SERVICES,
    compose_command,
    images_of,
    load_document,
    rendered_document,
)
from scripts.gitlab_versions import (
    CE_REPOSITORY,
    PILOT_SERIES,
    RUNNER_REPOSITORY,
    GitLabRelease,
    release,
)

ROOT = Path(__file__).resolve().parents[1]
STATE = lab.STATE
PILOT = STATE / "pilot"
PIN = PILOT / "pin.json"
DEFINITION = PILOT / "gitlab-pilot.yml"
WHEELHOUSE = PILOT / "wheelhouse"
RUNNER_CONFIG = PILOT / "runner-config.toml"
DIND_SERVICE = "pilot-dind"
DIND_IMAGE = "docker:27.5.1-dind"
CERTIFICATES = "pilot-dind-certificates"
DIND_STORAGE = "pilot-dind-storage"
DIND_TLS_PORT = 2376
WHEEL_PACKAGES = ("core", "gitlab", "cli")
REQUIRED_DIND_ENVIRONMENT = {"DOCKER_TLS_CERTDIR": "/certs"}


class PilotRenderError(ValueError):
    """Explain why a pilot definition cannot be rendered safely."""


def run(arguments: Sequence[str]) -> bytes:
    """Execute one argv command from the repository root."""
    result = anyio.run(partial(anyio.run_process, arguments, cwd=ROOT))
    return result.stdout


def compose(*arguments: str) -> bytes:
    """Address the rendered pilot definition on the dedicated Docker context."""
    binary = shutil.which("docker-compose")
    if binary is None:
        message = "docker-compose is required for the GitLab pilot laboratory"
        raise RuntimeError(message)
    # Re-verify the rendered file offline before anything addresses Docker, so
    # a definition edited since the pin cannot smuggle a host socket or a
    # published port into a running laboratory.
    verify_document(load_document(active_definition()))
    return run(compose_command(binary, lab.docker_context(), active_definition(), *arguments))


def pilot_release(requested: str | None) -> GitLabRelease:
    """Resolve the requested pilot pair, refusing anything outside the pilot series."""
    pinned = release(requested or PILOT_SERIES)
    if pinned.series != PILOT_SERIES:
        message = (
            f"{pinned.ce_version} belongs to the {pinned.series} series; the pilot setup "
            f"is confined to the recorded pilot series {PILOT_SERIES} (CE 16.11.10, "
            f"Runner 16.11.4)"
        )
        raise PilotRenderError(message)
    return pinned


def pin(
    requested: str | None,
    digests: Mapping[str, str],
    *,
    port: int | None = None,
) -> GitLabRelease:
    """
    Render the pilot definition and remember it as the active pilot pin.

    The pilot pins one recorded pair; its digests are resolved by the operator, so
    pinning fails closed before any container is addressed. The rendered definition
    is written to the ignored pilot state directory; the checked-in laboratory
    definition and ``scripts.gitlab_lab`` are never touched.
    """
    pinned = pilot_release(requested)
    resolved = lab.resolve_port(pinned, port)
    document = pilot_document(pinned, digests, resolved)
    PILOT.mkdir(mode=0o700, parents=True, exist_ok=True)
    # Private from the first byte on disk, without a world-readable window.
    with os.fdopen(
        os.open(DEFINITION, os.O_WRONLY | os.O_CREAT | os.O_TRUNC, 0o600), "w"
    ) as output:
        output.write(yaml.safe_dump(document, sort_keys=False, width=100))
    DEFINITION.chmod(0o600)
    lab.write_state(
        PIN,
        {
            "series": pinned.series,
            "ce_version": pinned.ce_version,
            "runner_version": pinned.runner_version,
            "definition": str(DEFINITION),
            "port": resolved,
            "internal_server": lab.INTERNAL_SERVER,
            "images": sorted(images_of(document)),
        },
    )
    return pinned


def active_pin() -> dict[str, object]:
    """Report which pilot pair the laboratory is currently pinned to."""
    if not PIN.is_file():
        return {}
    recorded = json.loads(PIN.read_text())
    return recorded if isinstance(recorded, dict) else {}


def active_definition() -> Path:
    """Return the rendered definition that pilot container operations address."""
    recorded = active_pin().get("definition")
    if isinstance(recorded, str) and Path(recorded).is_file():
        return Path(recorded)
    message = "pin the pilot laboratory first so operations address one rendered definition"
    raise PilotRenderError(message)


def active_server() -> str:
    """Report the host API origin of the pinned pilot laboratory."""
    port = active_pin().get("port")
    if not isinstance(port, int) or isinstance(port, bool):
        message = "the active pilot pin records no host port"
        raise PilotRenderError(message)
    return f"http://127.0.0.1:{port}"


def pilot_document(
    pinned: GitLabRelease,
    digests: Mapping[str, str],
    port: int | None = None,
) -> dict[str, object]:
    """
    Render the pilot Compose document from the laboratory template.

    ``rendered_document`` already rebinds the host port, pins the CE and Runner
    images to the operator-resolved digests and refuses mutable tags and builds.
    The pilot additionally removes every Docker socket binding, then adds the one
    TLS-only Docker-in-Docker service that job containers are created through.
    """
    rendered = rendered_document(load_document(LAB_COMPOSE), pinned, digests, port=port)
    remove_host_sockets(rendered)
    add_dind(rendered)
    verify_document(rendered)
    return rendered


def _services(document: dict[str, object]) -> dict[str, object]:
    services = document.get("services")
    if not isinstance(services, dict):
        message = "the pilot Compose document has no services mapping"
        raise PilotRenderError(message)
    return services


def remove_host_sockets(document: dict[str, object]) -> None:
    """
    Strip the host Docker socket from every runner service.

    The qualified laboratory mounts the Colima socket into its runner services.
    The pilot must not: a 16.11 Runner is out of security support, so a job that
    can reach the host daemon can reach everything the daemon can. The mount is
    replaced by nothing; job containers are created through the pilot DinD service.
    """
    for name in RUNNER_SERVICES:
        service = _services(document).get(name)
        if not isinstance(service, dict):
            message = f"the pilot Compose document has no {name} service"
            raise PilotRenderError(message)
        volumes = service.get("volumes")
        if not isinstance(volumes, list):
            message = f"the {name} service must declare volumes"
            raise PilotRenderError(message)
        kept = [item for item in volumes if "docker.sock" not in str(item)]
        if kept == volumes:
            message = f"the {name} service binds no host Docker socket to remove"
            raise PilotRenderError(message)
        service["volumes"] = [*kept, f"{CERTIFICATES}:/certs:ro"]


def add_dind(document: dict[str, object]) -> None:
    """
    Add the one TLS-only Docker-in-Docker service that pilot jobs may use.

    The daemon is privileged, generates its own certificate authority and
    client certificates under ``/certs`` on first start, and listens only on
    ``tcp://0.0.0.0:2376`` with client verification enforced. It publishes no host
    port, so it is reachable only from inside the private lab network, and its
    certificates volume is shared read-only with the runner services so their
    Docker client can authenticate. It exists for the private trusted fixture's
    browser check: no other declaration in this repository names it.
    """
    services = _services(document)
    if DIND_SERVICE in services:
        message = "the pilot Compose document already defines a Docker-in-Docker service"
        raise PilotRenderError(message)
    services[DIND_SERVICE] = {
        "image": DIND_IMAGE,
        "privileged": True,
        "hostname": DIND_SERVICE,
        "environment": dict(REQUIRED_DIND_ENVIRONMENT),
        "volumes": [f"{CERTIFICATES}:/certs", f"{DIND_STORAGE}:/var/lib/docker"],
        "networks": ["lab"],
    }
    volumes = document.get("volumes")
    if not isinstance(volumes, dict):
        message = "the pilot Compose document has no top-level volumes mapping"
        raise PilotRenderError(message)
    volumes.setdefault(CERTIFICATES)
    volumes.setdefault(DIND_STORAGE)


def verify_document(document: Mapping[str, object]) -> None:
    """
    Fail closed over every isolation rule the pilot definition must satisfy.

    This runs entirely offline over the rendered mapping; `pin` calls it, and the
    CLI exposes it as `verify` so an operator can re-check a rendered file without
    addressing Docker.
    """
    text = yaml.safe_dump(dict(document), sort_keys=False)
    if "docker.sock" in text:
        message = "the pilot definition must not reference the host Docker socket"
        raise PilotRenderError(message)
    services = document.get("services")
    if not isinstance(services, dict):
        message = "the pilot Compose document has no services mapping"
        raise PilotRenderError(message)
    dind = services.get(DIND_SERVICE)
    if not isinstance(dind, dict):
        message = f"the pilot Compose document has no {DIND_SERVICE} service"
        raise PilotRenderError(message)
    if dind.get("image") != DIND_IMAGE or dind.get("privileged") is not True:
        message = f"{DIND_SERVICE} must run {DIND_IMAGE} privileged"
        raise PilotRenderError(message)
    environment = dind.get("environment")
    if not isinstance(environment, dict) or any(
        environment.get(key) != value for key, value in REQUIRED_DIND_ENVIRONMENT.items()
    ):
        message = f"{DIND_SERVICE} must require Docker TLS certificates"
        raise PilotRenderError(message)
    for binding in dind.get("ports", []):
        message = f"{DIND_SERVICE} must publish no host port; found {binding}"
        raise PilotRenderError(message)
    if "lab" not in dind.get("networks", []):
        message = f"{DIND_SERVICE} must live on the private lab network alone"
        raise PilotRenderError(message)
    for name in RUNNER_SERVICES:
        _verify_runner_service(services, name)
    _verify_pinned_images(document)


def _verify_runner_service(services: Mapping[str, object], name: str) -> None:
    """Keep every runner service offline, TLS-authenticated and unpublished."""
    service = services.get(name)
    if not isinstance(service, dict):
        message = f"the pilot Compose document has no {name} service"
        raise PilotRenderError(message)
    if service.get("ports"):
        message = f"the {name} service must publish no host port"
        raise PilotRenderError(message)
    if not any(str(item) == f"{CERTIFICATES}:/certs:ro" for item in service.get("volumes", ())):
        message = f"the {name} service must mount the DinD certificates read-only"
        raise PilotRenderError(message)


def _verify_pinned_images(document: Mapping[str, object]) -> None:
    """Require the laboratory images to stay pinned to immutable digests."""
    for image in images_of(document):
        repository, separator, reference = image.partition("@")
        if repository in (CE_REPOSITORY, RUNNER_REPOSITORY) and (
            not separator
            or not reference.startswith("sha256:")
            or len(reference) != len("sha256:" + "a" * 64)
        ):
            message = f"{image} is not pinned to an immutable sha256 digest"
            raise PilotRenderError(message)


def runner_config(token: str, name: str) -> str:
    """
    Render the isolated pilot runner configuration for one registration token.

    The executor creates job containers through the pilot DinD daemon over
    authenticated TLS, never through a host socket. ``network_mode = "host"``
    here names the DinD container's own network namespace, not the Colima host:
    sharing it keeps GitLab and wheelhouse name resolution working while staying
    inside the isolated daemon, and ``concurrent = 1`` keeps shared loopback
    ports collision-free. One concurrent executor is the point: the pilot
    measures real execution on one pinned pair, not throughput.

    Only the explicitly selected DinD service requires privilege. The build
    container communicates over TLS and never needs privilege itself.
    """
    if not token:
        message = "a runner registration token is required to render the pilot runner config"
        raise PilotRenderError(message)
    return "\n".join(
        (
            "concurrent = 1",
            "check_interval = 1",
            "[[runners]]",
            f"name = {json.dumps(name)}",
            f"url = {json.dumps(lab.INTERNAL_SERVER)}",
            f"token = {json.dumps(token)}",
            'executor = "docker"',
            "[runners.docker]",
            "privileged = false",
            "services_privileged = true",
            f'allowed_privileged_services = ["{DIND_IMAGE}", "docker.io/library/{DIND_IMAGE}"]',
            'volumes = ["/certs/client"]',
            'image = "python:3.12-slim"',
            f'host = "tcp://{DIND_SERVICE}:{DIND_TLS_PORT}"',
            # The generated server certificate carries the DinD service hostname,
            # which the first live pilot run must confirm before wider use.
            f"tls_server_name = {json.dumps(DIND_SERVICE)}",
            'tls_ca_file = "/certs/client/ca.pem"',
            'tls_cert_file = "/certs/client/cert.pem"',
            'tls_key_file = "/certs/client/key.pem"',
            'network_mode = "host"',
            'pull_policy = "if-not-present"',
            "",
        )
    )


def write_runner_config(token: str, name: str) -> Path:
    """Persist the rendered runner configuration privately inside pilot state."""
    configuration = runner_config(token, name)
    PILOT.mkdir(mode=0o700, parents=True, exist_ok=True)
    with os.fdopen(
        os.open(RUNNER_CONFIG, os.O_WRONLY | os.O_CREAT | os.O_TRUNC, 0o600), "w"
    ) as output:
        output.write(configuration + "\n")
    return RUNNER_CONFIG


def wheels() -> Path:
    """
    Publish a wheelhouse built from the current working tree into the pilot.

    The candidate wheels come from the working tree, not from a published
    release: pilot evidence describes the code under review. Each package must
    resolve to exactly one wheel; a missing or ambiguous build is fixed by
    rebuilding, never by guessing. Linux dependency wheels are downloaded for
    the lab architecture, then the wheelhouse service is started from the
    rendered pilot definition so jobs install offline with ``PIP_NO_INDEX``.
    """
    WHEELHOUSE.mkdir(mode=0o700, parents=True, exist_ok=True)
    for package in WHEEL_PACKAGES:
        candidates = _working_tree_wheels(package)
        for candidate in candidates:
            shutil.copyfile(candidate, WHEELHOUSE / candidate.name)
    architecture = "aarch64" if platform.machine() in {"arm64", "aarch64"} else "x86_64"
    run(
        (
            sys.executable,
            "-m",
            "pip",
            "download",
            "--dest",
            str(WHEELHOUSE),
            "--only-binary=:all:",
            "--platform",
            f"manylinux2014_{architecture}",
            "--python-version",
            "312",
            "--implementation",
            "cp",
            "--abi",
            "cp312",
            *_linux_dependencies(),
        )
    )
    compose("--profile", "runners", "up", "-d", "wheelhouse")
    return WHEELHOUSE


def _working_tree_wheels(package: str) -> tuple[Path, ...]:
    """
    Resolve exactly one candidate wheel per package, building first when absent.

    ``uv build --all-packages`` rebuilds from the working tree into ``dist/``; the
    result is then re-checked, so an ambiguous or failed build still fails closed.
    """
    candidates = tuple((ROOT / "dist").glob(f"quality_graph_{package}-*-py3-none-any.whl"))
    if len(candidates) != 1:
        run(("uv", "build", "--all-packages"))
        candidates = tuple((ROOT / "dist").glob(f"quality_graph_{package}-*-py3-none-any.whl"))
    if len(candidates) != 1:
        message = f"the working tree must build exactly one {package} wheel for the pilot"
        raise PilotRenderError(message)
    return candidates


def _linux_dependencies() -> tuple[str, ...]:
    """Collect the non-local runtime dependencies of the packages jobs install."""
    dependencies: list[str] = []
    for package in ("core", "gitlab"):
        config = tomllib.loads((ROOT / "packages" / package / "pyproject.toml").read_text())
        dependencies.extend(
            item
            for item in config["project"]["dependencies"]
            if not item.startswith("quality-graph-")
        )
    return tuple(dependencies)


def build_parser() -> argparse.ArgumentParser:
    """Expose the pilot operations and the pair they are confined to."""
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument(
        "operation",
        choices=("pin", "up", "wheels", "config", "verify", "status", "logs", "down"),
    )
    parser.add_argument(
        "--version",
        help="recorded pilot CE patch, defaulting to the recorded pilot series 16.11",
    )
    parser.add_argument(
        "--digest",
        action="append",
        default=[],
        metavar="REPOSITORY=SHA256",
        help=(
            "operator-resolved image digest, one each for gitlab/gitlab-ce and "
            "gitlab/gitlab-runner; nothing here invents one"
        ),
    )
    parser.add_argument("--port", type=int, help="host loopback API port for the pilot")
    parser.add_argument(
        "--token-file",
        type=Path,
        help="file holding the pilot runner registration token; pilot state is used by default",
    )
    return parser


def main(argv: Sequence[str] | None = None) -> int:
    """Run one explicit pilot operation and report its outcome."""
    arguments = build_parser().parse_args(argv)
    operations: dict[str, Callable[[], int]] = {
        "pin": lambda: _operation_pin(arguments),
        "up": lambda: _operation_up(arguments),
        "wheels": _run_wheels,
        "config": lambda: _operation_config(arguments),
        "verify": _run_verify,
        "status": lambda: _containers(("ps", "--all")),
        "logs": lambda: _containers(("logs", "--tail", "100", "gitlab")),
        "down": lambda: _containers(("--profile", "runners", "down")),
    }
    return operations[arguments.operation]()


def _operation_pin(arguments: argparse.Namespace) -> int:
    """Render and report the pilot pair without starting a container."""
    pinned = pin(arguments.version, digests(arguments.digest), port=arguments.port)
    sys.stdout.write(
        json.dumps(
            {
                "series": pinned.series,
                "ce_version": pinned.ce_version,
                "runner_version": pinned.runner_version,
                "definition": str(DEFINITION),
                "port": active_pin().get("port"),
                "server": active_server(),
                "internal_server": lab.INTERNAL_SERVER,
            },
            indent=2,
            sort_keys=True,
        )
        + "\n"
    )
    return 0


def _operation_up(arguments: argparse.Namespace) -> int:
    """Start exactly the pinned pilot pair, pinning first when nothing is pinned."""
    lab.prepare()
    if not PIN.is_file():
        pin(arguments.version, digests(arguments.digest), port=arguments.port)
    sys.stdout.write(f"Pilot definition: {active_definition()}\n")
    sys.stdout.flush()
    sys.stdout.write(
        compose(
            "--profile",
            "runners",
            "up",
            "-d",
            "--wait",
            "--wait-timeout",
            "900",
            "gitlab",
            DIND_SERVICE,
        ).decode()
    )
    return 0


def _operation_config(arguments: argparse.Namespace) -> int:
    """
    Render the isolated runner configuration from one registration token.

    The token is read from a file the operator captured during pilot project
    setup. It is never printed; the rendered configuration is written to private
    pilot state and must then be installed into the runner container, which the
    live pilot workflow does as soon as a laboratory accepts container commands.
    """
    source = arguments.token_file or (PILOT / "runner-token")
    if not source.is_file():
        message = (
            f"no runner registration token at {source}; capture one from the pilot "
            "project before rendering the runner configuration"
        )
        raise PilotRenderError(message)
    permissions = source.stat().st_mode & 0o777
    if permissions & 0o077:
        message = (
            f"{source} is readable by group or others ({oct(permissions)}); restrict it "
            "with chmod 600 before the pilot consumes the registration token"
        )
        raise PilotRenderError(message)
    token = source.read_text().strip()
    destination = write_runner_config(token, "qg-pilot-runner")
    sys.stdout.write(f"Runner configuration: {destination}\n")
    sys.stdout.write(
        "Install it into the execution-runner container with docker-compose --context "
        f"{lab.docker_context()} cp, then restart the service.\n"
    )
    return 0


def _run_wheels() -> int:
    """Build and publish the working-tree wheelhouse into the pilot laboratory."""
    sys.stdout.write(f"Wheelhouse: {wheels()}\n")
    return 0


def _run_verify() -> int:
    """Re-check the rendered pilot definition offline; nothing else is addressed."""
    verify_document(load_document(active_definition()))
    pinned = active_pin()
    sys.stdout.write(
        json.dumps(
            {
                "verified": True,
                "series": pinned.get("series"),
                "ce_version": pinned.get("ce_version"),
                "runner_version": pinned.get("runner_version"),
                "host_sockets": 0,
                "dind": DIND_IMAGE,
            },
            indent=2,
            sort_keys=True,
        )
        + "\n"
    )
    return 0


def _containers(arguments: tuple[str, ...]) -> int:
    """Echo one read-only container command against the pinned pilot definition."""
    sys.stdout.write(compose(*arguments).decode())
    return 0


def digests(entries: Sequence[str]) -> dict[str, str]:
    """
    Parse operator-supplied ``repository=digest`` pairs without inventing anything.

    Only the two pilot repositories are accepted, mirroring the qualified
    laboratory, so a typo cannot direct the pilot at an unrelated image.
    """
    resolved: dict[str, str] = {}
    for entry in entries:
        repository, separator, digest = entry.partition("=")
        if not separator or repository not in (CE_REPOSITORY, RUNNER_REPOSITORY):
            message = (
                f"--digest must be {CE_REPOSITORY}=<sha256:...> or {RUNNER_REPOSITORY}=<sha256:...>"
            )
            raise PilotRenderError(message)
        resolved[repository] = digest.strip()
    return resolved


if __name__ == "__main__":
    sys.exit(main())
