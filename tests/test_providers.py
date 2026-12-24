import re
from dataclasses import dataclass
from pathlib import PurePosixPath
from typing import cast

import pytest

from qg_cli.providers import CLI_VERSION, ProviderNotInstalledError, load_doctor, load_provider
from quality_graph_core.graph import Graph
from quality_graph_core.provider import GeneratedFile, GeneratedProject, Provider


@dataclass(frozen=True)
class StubProvider:
    name: str = "stub"

    def generate(self, _graph: Graph) -> GeneratedProject:
        return GeneratedProject("a" * 64, (GeneratedFile(PurePosixPath("generated"), "value"),))


@dataclass(frozen=True)
class StubEntryPoint:
    value: object

    def load(self) -> object:
        return self.value


def installed(*values: object) -> tuple[StubEntryPoint, ...]:
    return tuple(StubEntryPoint(value) for value in values)


def test_provider_discovery_loads_one_structural_implementation(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    expected = StubProvider()
    monkeypatch.setattr("qg_cli.providers.entry_points", lambda **_kwargs: installed(expected))

    provider = load_provider("stub")

    assert provider is expected


def test_provider_discovery_reports_actionable_missing_package(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    monkeypatch.setattr("qg_cli.providers.entry_points", lambda **_kwargs: installed())

    with pytest.raises(
        ProviderNotInstalledError,
        match=re.escape(
            f"uv tool install quality-graph-cli=={CLI_VERSION} "
            f"--with quality-graph-gitlab=={CLI_VERSION}"
        ),
    ):
        load_provider("gitlab")


def test_provider_discovery_rejects_duplicates_and_invalid_implementations(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    monkeypatch.setattr(
        "qg_cli.providers.entry_points",
        lambda **_kwargs: installed(StubProvider(), StubProvider()),
    )
    with pytest.raises(RuntimeError, match="multiple"):
        load_provider("stub")

    monkeypatch.setattr("qg_cli.providers.entry_points", lambda **_kwargs: installed(object()))
    with pytest.raises(TypeError, match="does not satisfy"):
        load_provider("stub")


def test_github_entry_point_is_installed() -> None:
    provider = load_provider("github")

    assert isinstance(provider, Provider)
    assert provider.name == "github"
    assert cast("object", provider).__class__.__module__.startswith("qg_github")


def test_doctor_discovery_loads_one_callable_preflight(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    def stub_doctor(_arguments: list[str]) -> int:
        return 0

    monkeypatch.setattr("qg_cli.providers.entry_points", lambda **_kwargs: installed(stub_doctor))

    assert load_doctor("stub") is stub_doctor


def test_doctor_discovery_reports_actionable_missing_preflight(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    monkeypatch.setattr("qg_cli.providers.entry_points", lambda **_kwargs: installed())

    with pytest.raises(ProviderNotInstalledError, match="does not provide a doctor preflight"):
        load_doctor("gitlab")


def test_doctor_discovery_rejects_duplicates_and_invalid_preflights(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    monkeypatch.setattr(
        "qg_cli.providers.entry_points",
        lambda **_kwargs: installed(lambda _arguments: 0, lambda _arguments: 0),
    )
    with pytest.raises(RuntimeError, match="multiple installed doctor"):
        load_doctor("stub")

    monkeypatch.setattr("qg_cli.providers.entry_points", lambda **_kwargs: installed(object()))
    with pytest.raises(TypeError, match="callable doctor preflight"):
        load_doctor("stub")


def test_gitlab_doctor_entry_point_is_installed() -> None:
    doctor = load_doctor("gitlab")

    assert callable(doctor)
    assert doctor.__module__ == "qg_gitlab.doctor"
