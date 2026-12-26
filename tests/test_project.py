from pathlib import Path

import pytest

from qg_cli.project import Project
from qg_github.compiler import EXECUTION_WORKFLOW
from tests.test_flow_compiler import SOURCE

RUNTIME = "alchemmist/quality-graph@" + "a" * 40


def test_project_initializes_generates_and_validates_repository(tmp_path: Path) -> None:
    project = Project.initialize(tmp_path, RUNTIME)

    assert project.graph.nodes[0].id == "quality"
    assert project.validate().current is False
    generated = project.generate()
    assert len(generated.files) == 5
    assert project.validate().current is True

    workflow = tmp_path / EXECUTION_WORKFLOW
    workflow.write_text("stale")
    report = project.validate()
    assert report.current is False
    assert report.problems == (f"stale generated file: {EXECUTION_WORKFLOW}",)


def test_project_initializes_explicit_custom_default_branch(tmp_path: Path) -> None:
    project = Project.initialize(tmp_path, RUNTIME, default_branch="trunk")

    assert project.graph.provider.values["default-branch"] == "trunk"
    assert '    default-branch: "trunk"\n' in (tmp_path / "qg.yaml").read_text()


def test_project_rejects_invalid_default_branch_before_writing(tmp_path: Path) -> None:
    with pytest.raises(ValueError, match="default branch"):
        Project.initialize(tmp_path, RUNTIME, default_branch="feature..invalid")

    assert not (tmp_path / "qg.yaml").exists()


def test_project_reports_every_missing_generated_file(tmp_path: Path) -> None:
    project = Project.initialize(tmp_path, RUNTIME, preset="internal")

    assert project.graph.profiles[0].runner == "self-hosted"
    assert project.validate().problems == (
        "missing generated file: .github/workflows/quality-graph.yml",
        "missing generated file: .github/workflows/quality-graph-push.yml",
        "missing generated file: .github/workflows/quality-graph-publish.yml",
        "missing generated file: .github/workflows/quality-graph-push-check.yml",
        "missing generated file: .quality-graph/manifest.json",
    )


def test_generate_manages_prettier_ignore_without_replacing_user_rules(tmp_path: Path) -> None:
    prettier_ignore = tmp_path / ".prettierignore"
    prettier_ignore.write_text("dist\n")
    project = Project.initialize(tmp_path, RUNTIME)

    project.generate()
    first = prettier_ignore.read_text()
    project.generate()

    assert prettier_ignore.read_text() == first
    assert first == (
        "dist\n\n"
        "# Quality Graph generated files (managed by qg)\n"
        ".github/workflows/quality-graph.yml\n"
        ".github/workflows/quality-graph-push.yml\n"
        ".github/workflows/quality-graph-publish.yml\n"
        ".github/workflows/quality-graph-push-check.yml\n"
        ".quality-graph/manifest.json\n"
        "# End Quality Graph generated files\n"
    )


def test_generate_replaces_its_existing_prettier_block_in_place(tmp_path: Path) -> None:
    prettier_ignore = tmp_path / ".prettierignore"
    prettier_ignore.write_text(
        "before\n"
        "# Quality Graph generated files (managed by qg)\n"
        "obsolete.json\n"
        "# End Quality Graph generated files\n"
        "after\n"
    )

    Project.initialize(tmp_path, RUNTIME).generate()

    assert prettier_ignore.read_text().splitlines() == [
        "before",
        "# Quality Graph generated files (managed by qg)",
        ".github/workflows/quality-graph.yml",
        ".github/workflows/quality-graph-push.yml",
        ".github/workflows/quality-graph-publish.yml",
        ".github/workflows/quality-graph-push-check.yml",
        ".quality-graph/manifest.json",
        "# End Quality Graph generated files",
        "after",
    ]


def test_generate_separates_unterminated_prettier_rules(tmp_path: Path) -> None:
    prettier_ignore = tmp_path / ".prettierignore"
    prettier_ignore.write_text("dist")

    Project.initialize(tmp_path, RUNTIME).generate()

    assert prettier_ignore.read_text().startswith(
        "dist\n\n# Quality Graph generated files (managed by qg)\n"
    )


def test_generate_rejects_malformed_prettier_block_before_writing_artifacts(
    tmp_path: Path,
) -> None:
    (tmp_path / ".prettierignore").write_text("# Quality Graph generated files (managed by qg)\n")
    project = Project.initialize(tmp_path, RUNTIME)

    with pytest.raises(ValueError, match="Malformed Quality Graph block"):
        project.generate()

    assert not (tmp_path / EXECUTION_WORKFLOW).exists()


def test_project_refuses_missing_or_existing_declaration(tmp_path: Path) -> None:
    with pytest.raises(FileNotFoundError, match="does not exist"):
        Project.open(tmp_path)
    Project.initialize(tmp_path, RUNTIME)
    with pytest.raises(FileExistsError, match="Refusing to replace"):
        Project.initialize(tmp_path, RUNTIME)

    replaced = Project.initialize(tmp_path, RUNTIME, force=True)
    assert replaced.graph.provider.values["default-branch"] == "main"
    assert replaced.graph.provider.values["runtime"] == {"action": RUNTIME}


def test_project_rejects_legacy_declaration_with_migration_instruction(tmp_path: Path) -> None:
    legacy = tmp_path / "quality-graph.yml"
    legacy.write_text("version: 0\n")

    with pytest.raises(
        FileNotFoundError,
        match=r"git mv quality-graph\.yml qg\.yaml",
    ):
        Project.open(tmp_path)
    with pytest.raises(FileNotFoundError, match="no longer supported"):
        Project.initialize(tmp_path, RUNTIME, force=True)

    assert not (tmp_path / "qg.yaml").exists()


def test_project_rejects_canonical_and_legacy_declarations(tmp_path: Path) -> None:
    (tmp_path / "qg.yaml").write_text("version: 0\n")
    legacy = tmp_path / "quality-graph.yml"
    legacy.write_text("version: 0\n")

    with pytest.raises(FileExistsError, match=r"remove quality-graph\.yml"):
        Project.open(tmp_path)
    with pytest.raises(FileExistsError, match=r"remove quality-graph\.yml"):
        Project.initialize(tmp_path, RUNTIME, force=True)

    assert legacy.exists()


def test_project_rejects_dangling_legacy_symlink(tmp_path: Path) -> None:
    legacy = tmp_path / "quality-graph.yml"
    legacy.symlink_to(tmp_path / "missing.yml")

    with pytest.raises(FileNotFoundError, match="no longer supported"):
        Project.initialize(tmp_path, RUNTIME, force=True)

    assert legacy.is_symlink()
    assert not (tmp_path / "qg.yaml").exists()


def test_project_does_not_write_when_default_provider_is_missing(
    tmp_path: Path,
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    def missing(_name: str) -> object:
        message = "provider missing"
        raise ValueError(message)

    monkeypatch.setattr("qg_cli.project.load_provider", missing)

    with pytest.raises(ValueError, match="provider missing"):
        Project.initialize(tmp_path, RUNTIME)

    assert not (tmp_path / "qg.yaml").exists()


@pytest.mark.parametrize("flows", [False, True])
@pytest.mark.parametrize("index", [0, 2, 3])
def test_github_preflights_every_output(tmp_path: Path, *, flows: bool, index: int) -> None:
    project = Project.initialize(tmp_path, RUNTIME)
    if flows:
        (tmp_path / "qg.yaml").write_text(SOURCE)
        project = Project.open(tmp_path)
    generated = project.generate()
    first = tmp_path / generated.files[0].path
    first.write_text(first.read_text() + "changed\n")
    conflict = tmp_path / generated.files[index].path
    conflict.write_text("{}" if index == 3 else "name: Handwritten\n")
    before = {path: path.read_bytes() for path in tmp_path.rglob("*") if path.is_file()}
    with pytest.raises(FileExistsError, match="unmanaged"):
        project.generate()
    assert before == {path: path.read_bytes() for path in tmp_path.rglob("*") if path.is_file()}


def test_validate_checks_existing_ignore_block_without_writing(tmp_path: Path) -> None:
    project = Project.initialize(tmp_path, RUNTIME)
    project.generate()
    ignore = tmp_path / ".prettierignore"
    ignore.write_text(ignore.read_text().replace("quality-graph.yml", "old.yml"))
    assert "stale generated block" in project.validate().problems[0]
    ignore.write_text("# Quality Graph generated files (managed by qg)\n")
    assert "Malformed" in project.validate().problems[0]
    assert ignore.read_text() == "# Quality Graph generated files (managed by qg)\n"
    ignore.unlink()
    assert project.validate().current


def test_generation_rejects_non_files_and_invalid_manifest_json(tmp_path: Path) -> None:
    project = Project.initialize(tmp_path, RUNTIME)
    manifest = tmp_path / project.generated_files()[-1]
    manifest.mkdir(parents=True)
    with pytest.raises(FileExistsError, match="regular file"):
        project.generate()
    manifest.rmdir()
    manifest.write_text("manual notes")
    with pytest.raises(FileExistsError, match="unmanaged"):
        project.generate()
    assert manifest.read_text() == "manual notes"
    assert not (tmp_path / EXECUTION_WORKFLOW).exists()


def test_enospc_before_replace_preserves_user_rules(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    project = Project.initialize(tmp_path, RUNTIME)
    ignore = tmp_path / ".prettierignore"
    ignore.write_text("custom-rule\n")
    original = Path.write_text

    def fail(path: Path, data: str) -> int:
        if path.name == ignore.name:
            original(path, "")
            raise OSError(28, "ENOSPC")
        return original(path, data)

    with monkeypatch.context() as patch:
        patch.setattr(Path, "write_text", fail)
        with pytest.raises(OSError, match="ENOSPC"):
            project.generate()
    assert ignore.read_text() == "custom-rule\n"
    project.generate()
    assert ignore.read_text().startswith("custom-rule\n")


def test_retire_managed_push_after_replacing_flow(tmp_path: Path) -> None:
    path = tmp_path / "qg.yaml"
    path.write_text(SOURCE)
    Project.open(tmp_path).generate()
    push = tmp_path / ".github/workflows/quality-graph-push.yml"
    assert push.exists()
    path.write_text(SOURCE.split("  main:")[0])
    Project.open(tmp_path).generate()
    assert not push.exists()
