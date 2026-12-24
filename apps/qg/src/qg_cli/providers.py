"""Discover installed hosting providers and preflights through package metadata."""

from __future__ import annotations

from importlib.metadata import entry_points, version
from typing import TYPE_CHECKING, cast

from quality_graph_core.provider import Provider

if TYPE_CHECKING:
    from collections.abc import Callable, Sequence

    Doctor = Callable[[Sequence[str]], int]

PROVIDER_GROUP = "qg.providers"
DOCTOR_GROUP = "qg.doctors"
CLI_VERSION = version("quality-graph-cli")


class ProviderNotInstalledError(ValueError):
    """Report a provider requested by configuration but absent from the environment."""


def load_provider(name: str) -> Provider:
    """Load one installed provider by its stable configuration name."""
    matches = tuple(entry_points(group=PROVIDER_GROUP, name=name))
    if not matches:
        message = (
            f"Provider '{name}' is not installed. "
            f"Install it with: uv tool install quality-graph-cli=={CLI_VERSION} "
            f"--with quality-graph-{name}=={CLI_VERSION}"
        )
        raise ProviderNotInstalledError(message)
    if len(matches) != 1:
        message = f"Provider '{name}' has multiple installed implementations"
        raise RuntimeError(message)
    loaded = matches[0].load()
    if not isinstance(loaded, Provider):
        message = f"Provider '{name}' does not satisfy the Quality Graph provider interface"
        raise TypeError(message)
    return loaded


def load_doctor(name: str) -> Doctor:
    """Load one installed provider preflight by its stable configuration name."""
    matches = tuple(entry_points(group=DOCTOR_GROUP, name=name))
    if not matches:
        message = (
            f"Provider '{name}' does not provide a doctor preflight. "
            f"Install it with: uv tool install quality-graph-cli=={CLI_VERSION} "
            f"--with quality-graph-{name}=={CLI_VERSION}"
        )
        raise ProviderNotInstalledError(message)
    if len(matches) != 1:
        message = f"Provider '{name}' has multiple installed doctor implementations"
        raise RuntimeError(message)
    loaded = matches[0].load()
    if not callable(loaded):
        message = f"Provider '{name}' does not provide a callable doctor preflight"
        raise TypeError(message)
    return cast("Doctor", loaded)
