import json
import tomllib
from pathlib import Path

import pytest

from qg_cli import __version__
from qg_cli.cli import main, parser
from qg_github.github import HttpGitHubPort, MemoryGitHubPort
from quality_graph_core.result import JsonValue, Result
from quality_graph_core.schema import result_schema_value
from tests.test_graph import GRAPH
from tests.test_providers import installed

PROVENANCE_ARGUMENTS = [
    "--repository",
    "owner/repository",
    "--pull-request",
    "42",
    "--head-sha",
    "a" * 40,
    "--workflow-run-id",
    "100",
    "--run-attempt",
    "1",
    "--graph-digest",
    "b" * 64,
]


def test_version_is_available_through_package_and_cli(capsys: pytest.CaptureFixture[str]) -> None:
    declared = tomllib.loads(Path("apps/qg/pyproject.toml").read_text())["project"]["version"]

    assert __version__ == declared
    assert parser().prog == "qg"
    assert main([]) == 0
    assert "Quality Graph" in capsys.readouterr().out


def test_result_emit_and_validate_round_trip(tmp_path: Path) -> None:
    output = tmp_path / "result.json"
    arguments = [
        "result",
        "emit",
        "--node-id",
        "lint",
        "--title",
        "Lint",
        "--status",
        "failed",
        "--failure-kind",
        "quality",
        "--summary",
        "Failure",
        "--metric",
        "Findings=1",
        *PROVENANCE_ARGUMENTS,
        "--output",
        str(output),
    ]
    assert main(arguments) == 0
    assert main(["result", "validate", str(output)]) == 0
    result = Result.from_json(output.read_text())
    assert result.node_id == "lint"
    assert result.metrics[0].value == "1"


def test_result_commands_support_standard_streams(
    monkeypatch: pytest.MonkeyPatch,
    capsys: pytest.CaptureFixture[str],
) -> None:
    arguments = [
        "result",
        "emit",
        "--node-id",
        "lint",
        "--title",
        "Lint",
        "--status",
        "passed",
        *PROVENANCE_ARGUMENTS,
    ]
    assert main(arguments) == 0
    emitted = capsys.readouterr().out
    monkeypatch.setattr("sys.stdin.read", lambda: emitted)
    assert main(["result", "validate", "-"]) == 0


def test_result_schema_command_writes_published_schema(
    tmp_path: Path,
    capsys: pytest.CaptureFixture[str],
) -> None:
    output = tmp_path / "schema.json"
    assert main(["result", "schema", "--output", str(output)]) == 0
    assert json.loads(output.read_text()) == result_schema_value()
    assert main(["result", "schema"]) == 0
    assert json.loads(capsys.readouterr().out) == result_schema_value()


def test_required_checks_sync_reports_an_idempotent_plan(
    tmp_path: Path,
    monkeypatch: pytest.MonkeyPatch,
    capsys: pytest.CaptureFixture[str],
) -> None:
    (tmp_path / "qg.yaml").write_text(GRAPH)
    port = MemoryGitHubPort()
    port.enqueue("GET", "/rules/branches/main", [])
    port.enqueue(
        "GET",
        "/branches/main/protection/required_status_checks",
        {"strict": False, "contexts": []},
    )
    monkeypatch.setattr(HttpGitHubPort, "from_environment", lambda: port)

    assert main(["github", "required-checks", "sync", "--root", str(tmp_path)]) == 0

    assert "Required checks plan (classic branch protection, main)" in capsys.readouterr().out
    assert port.requests[-1][0] == "GET"


def test_incomplete_github_command_prints_help(capsys: pytest.CaptureFixture[str]) -> None:
    assert main(["github"]) == 0
    assert "Quality Graph" in capsys.readouterr().out


def test_required_checks_sync_reports_missing_provider_package(
    tmp_path: Path,
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    (tmp_path / "qg.yaml").write_text(GRAPH)
    monkeypatch.setattr(
        "qg_cli.cli.import_module",
        lambda _name: (_ for _ in ()).throw(ModuleNotFoundError("missing GitHub provider")),
    )

    with pytest.raises(SystemExit, match="2"):
        main(["github", "required-checks", "sync", "--root", str(tmp_path)])


def test_required_checks_sync_reports_github_runtime_errors(
    tmp_path: Path,
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    (tmp_path / "qg.yaml").write_text(GRAPH)
    port = MemoryGitHubPort()
    message = "GitHub failed"

    def fail(*_args: JsonValue, **_kwargs: JsonValue) -> JsonValue:
        raise RuntimeError(message)

    monkeypatch.setattr(HttpGitHubPort, "from_environment", lambda: port)
    monkeypatch.setattr(port, "request", fail)

    with pytest.raises(SystemExit, match="2"):
        main(["github", "required-checks", "sync", "--root", str(tmp_path)])


@pytest.mark.parametrize(
    "arguments",
    [
        ["result", "emit", "--metric", "invalid"],
        ["result", "validate", "missing.json"],
    ],
)
def test_result_commands_report_actionable_errors(arguments: list[str]) -> None:
    required = (
        [
            "--node-id",
            "lint",
            "--title",
            "Lint",
            "--status",
            "passed",
            *PROVENANCE_ARGUMENTS,
        ]
        if "emit" in arguments
        else []
    )
    with pytest.raises(SystemExit, match="2"):
        main([*arguments[:2], *required, *arguments[2:]])


def test_result_parent_command_prints_help(capsys: pytest.CaptureFixture[str]) -> None:
    assert main(["result"]) == 0
    assert "Work with native result JSON" in capsys.readouterr().out


def test_project_commands_initialize_generate_and_validate(
    tmp_path: Path,
    capsys: pytest.CaptureFixture[str],
) -> None:
    runtime = "alchemmist/quality-graph@" + "a" * 40

    assert main(["init", "--root", str(tmp_path), "--runtime-action", runtime]) == 0
    assert main(["validate", "--root", str(tmp_path)]) == 1
    assert "missing generated file" in capsys.readouterr().err
    assert main(["generate", "--root", str(tmp_path)]) == 0
    assert main(["validate", "--root", str(tmp_path)]) == 0


def test_init_accepts_explicit_default_branch(tmp_path: Path) -> None:
    runtime = "alchemmist/quality-graph@" + "a" * 40

    assert (
        main(
            [
                "init",
                "--root",
                str(tmp_path),
                "--runtime-action",
                runtime,
                "--default-branch",
                "trunk",
            ]
        )
        == 0
    )
    assert '    default-branch: "trunk"\n' in (tmp_path / "qg.yaml").read_text()


def test_generated_files_command_prints_machine_readable_paths(
    tmp_path: Path,
    capsys: pytest.CaptureFixture[str],
) -> None:
    runtime = "alchemmist/quality-graph@" + "a" * 40
    assert main(["init", "--root", str(tmp_path), "--runtime-action", runtime]) == 0

    assert main(["generated-files", "--root", str(tmp_path)]) == 0

    assert capsys.readouterr().out.splitlines() == [
        ".github/workflows/quality-graph.yml",
        ".github/workflows/quality-graph-push.yml",
        ".github/workflows/quality-graph-publish.yml",
        ".github/workflows/quality-graph-push-check.yml",
        ".quality-graph/manifest.json",
    ]


def test_graph_schema_command_supports_file_and_stdout(
    tmp_path: Path,
    capsys: pytest.CaptureFixture[str],
) -> None:
    output = tmp_path / "graph-schema.json"
    assert main(["schema", "--output", str(output)]) == 0
    assert json.loads(output.read_text())["properties"]["version"] == {"const": 0}
    assert main(["schema"]) == 0
    assert json.loads(capsys.readouterr().out)["properties"]["version"] == {"const": 0}


def test_project_commands_report_invalid_roots(tmp_path: Path) -> None:
    with pytest.raises(SystemExit, match="2"):
        main(["generate", "--root", str(tmp_path)])


def test_doctor_command_forwards_provider_arguments(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    forwarded: list[list[str]] = []

    def stub_doctor(arguments: list[str]) -> int:
        forwarded.append(list(arguments))
        return 0

    monkeypatch.setattr("qg_cli.providers.entry_points", lambda **_kwargs: installed(stub_doctor))

    assert (
        main(
            ["doctor", "--provider", "gitlab", "--consumer-project", "5", "--service-project", "6"]
        )
        == 0
    )

    assert forwarded == [["--consumer-project", "5", "--service-project", "6"]]


def test_doctor_command_requires_a_provider(capsys: pytest.CaptureFixture[str]) -> None:
    with pytest.raises(SystemExit, match="2"):
        main(["doctor"])

    assert "--provider" in capsys.readouterr().err


def test_doctor_command_reports_a_missing_provider_preflight(
    monkeypatch: pytest.MonkeyPatch,
    capsys: pytest.CaptureFixture[str],
) -> None:
    monkeypatch.setattr("qg_cli.providers.entry_points", lambda **_kwargs: installed())

    with pytest.raises(SystemExit, match="2"):
        main(
            ["doctor", "--provider", "gitlab", "--consumer-project", "5", "--service-project", "6"]
        )

    assert "does not provide a doctor preflight" in capsys.readouterr().err


def test_doctor_command_runs_the_installed_gitlab_doctor(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    monkeypatch.setattr("qg_gitlab.doctor.main", lambda _arguments: 3)

    assert (
        main(
            ["doctor", "--provider", "gitlab", "--consumer-project", "5", "--service-project", "6"]
        )
        == 3
    )


def test_doctor_command_does_not_weaken_other_command_parsing(
    capsys: pytest.CaptureFixture[str],
) -> None:
    with pytest.raises(SystemExit, match="2"):
        main(["generate", "--unknown-flag"])

    assert "unrecognized arguments" in capsys.readouterr().err


def test_doctor_command_forwards_help_to_the_provider_parser(
    capsys: pytest.CaptureFixture[str],
) -> None:
    with pytest.raises(SystemExit) as exit_info:
        main(["doctor", "--provider", "gitlab", "--help"])

    assert exit_info.value.code == 0

    out = capsys.readouterr().out
    assert "--consumer-project" in out
    assert "--attest-secret-controls" in out


def test_doctor_help_without_a_provider_stays_generic(
    capsys: pytest.CaptureFixture[str],
) -> None:
    with pytest.raises(SystemExit) as exit_info:
        main(["doctor", "--help"])

    assert exit_info.value.code == 0

    assert "--consumer-project" not in capsys.readouterr().out
