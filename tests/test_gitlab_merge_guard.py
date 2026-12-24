"""Verify the local include-mode merge guard against silent GitLab overrides."""

from __future__ import annotations

from typing import TYPE_CHECKING

import yaml

from qg_cli.project import Project
from qg_gitlab.compiler import starter

if TYPE_CHECKING:
    from pathlib import Path

    from quality_graph_core.result import JsonValue


def include_project(tmp_path: Path, **configuration: JsonValue) -> Project:
    """Open a generated include-mode repository rooted at ``tmp_path``."""
    source = yaml.safe_load(starter("main"))
    values = source["provider"]["configuration"]
    assert isinstance(values, dict)
    values["publisher-user-id"] = 1
    values.update({key.replace("_", "-"): value for key, value in configuration.items()})
    (tmp_path / "qg.yaml").write_text(yaml.safe_dump(source, sort_keys=False))
    project = Project.open(tmp_path)
    project.generate()
    return project


def write_root(tmp_path: Path, document: str) -> None:
    """Place one hand-owned root configuration without further edits."""
    (tmp_path / ".gitlab-ci.yml").write_text(document)


ROOT_WITH_STAGES = """\
stages: [setup, test, alternate]
include: [{local: .qg/gitlab-ci.yml}]
root-setup:
  stage: setup
qg-echo:
  stage: alternate
  needs:
    - qg:push:quality
"""


def test_a_clean_root_file_with_distinct_job_names_validates(tmp_path: Path) -> None:
    project = include_project(tmp_path, ci_mode="include")
    write_root(tmp_path, ROOT_WITH_STAGES)
    assert project.validate().problems == ()


def test_a_root_job_named_like_a_generated_include_job_is_reported(tmp_path: Path) -> None:
    project = include_project(tmp_path, ci_mode="include")
    write_root(tmp_path, ROOT_WITH_STAGES + "qg:push:quality:\n  stage: alternate\n")
    root_text = (tmp_path / ".gitlab-ci.yml").read_text()
    problems = project.validate().problems
    assert problems == (
        "root job 'qg:push:quality' collides with the generated "
        ".qg/gitlab-ci.yml job 'qg:push:quality' and would silently replace it",
    )
    assert (tmp_path / ".gitlab-ci.yml").read_text() == root_text


def test_a_root_stages_list_omitting_the_configured_stage_is_reported(tmp_path: Path) -> None:
    project = include_project(tmp_path, ci_mode="include")
    write_root(tmp_path, "stages: [setup, alternate]\nroot-setup:\n  stage: setup\n")
    assert project.validate().problems == (
        "generated job 'qg-internal:admission:mr' uses stage 'test' that the "
        "root .gitlab-ci.yml stages do not declare",
        "generated job 'qg:mr:quality' uses stage 'test' that the root "
        ".gitlab-ci.yml stages do not declare",
        "generated job 'qg:push:quality' uses stage 'test' that the root "
        ".gitlab-ci.yml stages do not declare",
    )


def test_a_root_stage_defined_through_reference_tags_is_not_rejected(tmp_path: Path) -> None:
    project = include_project(tmp_path, ci_mode="include")
    write_root(
        tmp_path,
        """\
.setup: &setup
  script: [echo hi]
stages:
  - setup
  - !reference [.not-declared, stage]
root-setup:
  stage: setup
""",
    )
    # The !reference inside stages makes the list uninspectable, so no stage
    # problem may be reported, and !reference must not become a root job name.
    assert project.validate().problems == ()


def test_legitimate_root_anchor_and_reference_tags_still_validate(tmp_path: Path) -> None:
    project = include_project(tmp_path, ci_mode="include")
    write_root(
        tmp_path,
        """\
.setup: &setup
  script:
    - !reference [.common, script]
stages: [setup, test]
include: [{local: .qg/gitlab-ci.yml}]
common:
  script: [echo]
root-setup:
  stage: setup
  <<: *setup
.qg-internal:not: [a, job, by, name]
""",
    )
    assert project.validate().problems == ()


def test_missing_or_absent_root_file_is_not_a_problem(tmp_path: Path) -> None:
    project = include_project(tmp_path, ci_mode="include")
    assert project.validate().problems == ()
    write_root(tmp_path, "broken: [unclosed\n")
    assert project.validate().problems == ()


def test_standalone_mode_has_no_generated_include_and_reports_nothing(tmp_path: Path) -> None:
    source = yaml.safe_load(starter("main"))
    values = source["provider"]["configuration"]
    assert isinstance(values, dict)
    values["publisher-user-id"] = 1
    (tmp_path / "qg.yaml").write_text(yaml.safe_dump(source, sort_keys=False))
    project = Project.open(tmp_path)
    project.generate()
    assert project.validate().problems == ()
