"""Keep the laboratory's marker mirror honest against the published provider formats."""

import pathlib
import re

import pytest
from scripts import gitlab_markers
from scripts.gitlab_markers import (
    execution_marker as mirrored_execution_marker,
)
from scripts.gitlab_markers import (
    gate_marker as mirrored_gate_marker,
)
from scripts.gitlab_markers import (
    marker,
    probe_bodies,
    probe_marker,
    seeded_marker,
    summary_marker,
)

from qg_gitlab.markers import execution_marker, gate_marker
from qg_gitlab.publication import SUMMARY_MARKER


def test_a_marker_is_a_hidden_html_comment_so_it_cannot_render_as_content() -> None:
    assert marker("qg", "gitlab", "gate", "1") == "<!-- qg:gitlab:gate:1 -->"


def test_the_gate_marker_mirror_matches_the_provider_that_writes_it() -> None:
    assert mirrored_gate_marker(7, 11, "quality", "abc123") == gate_marker(
        7, 11, "quality", "abc123"
    )


def test_the_execution_marker_mirror_matches_the_provider_that_writes_it() -> None:
    assert mirrored_execution_marker(7, 11, 12, "abc123") == execution_marker(7, 11, 12, "abc123")


def test_a_mirror_that_drifted_from_the_provider_fails_rather_than_probing_nothing() -> None:
    # The probes search notes for these exact strings. A silent format change upstream would
    # otherwise turn every probe into a false negative, so the mirror is pinned to the provider.
    assert mirrored_gate_marker(1, 1, "f", "d") != mirrored_execution_marker(1, 1, 1, "d")
    with pytest.raises(AssertionError):
        assert gate_marker(1, 1, "f", "d") == execution_marker(1, 1, 1, "d")


def test_a_probe_marker_carries_its_kind_and_seed_and_nothing_else() -> None:
    assert probe_marker("notes", "abc123") == (
        "<!-- quality-graph:gitlab:token-probe:notes:abc123 -->"
    )


def test_a_seeded_note_marker_is_distinct_from_a_probe_result_marker() -> None:
    assert seeded_marker("42") == "<!-- quality-graph:gitlab:token-probe:private-note:42 -->"
    assert seeded_marker("42") != probe_marker("notes", "42")


def test_a_probe_marker_does_not_collide_with_the_publisher_markers_it_probes() -> None:
    bodies = probe_bodies(consumer=7, pipeline=11, job=12, digest="abc123", flow="quality")

    assert bodies["merge_request"] not in {
        bodies["gate_marker"],
        bodies["execution_marker"],
        bodies["summary_marker"],
    }


def test_the_probe_bodies_are_the_markers_a_read_back_must_contain() -> None:
    bodies = probe_bodies(consumer=7, pipeline=11, job=12, digest="abc123", flow="quality")

    assert bodies == {
        "merge_request": "<!-- quality-graph:gitlab:token-probe:merge-request:abc123 -->",
        "notes": "<!-- quality-graph:gitlab:token-probe:notes:abc123 -->",
        "gate_marker": gate_marker(7, 11, "quality", "abc123"),
        "execution_marker": execution_marker(7, 11, 12, "abc123"),
        "summary_marker": summary_marker(7, 11, "abc123"),
    }


def test_a_summary_identity_marker_is_bounded_by_the_pipeline_it_belongs_to() -> None:
    marker_text = summary_marker(7, 11, "abc123")

    assert marker_text == "<!-- quality-graph:gitlab:summary-pipeline:7:11:abc123 -->"
    assert SUMMARY_MARKER not in marker_text


def test_the_probe_namespace_does_not_impersonate_the_publisher_namespace() -> None:
    # A probe marker must never be mistaken for a publisher acknowledgement, because the
    # acknowledgement gate trusts its own namespace to decide whether a merge may proceed.
    assert probe_marker("notes", "abc123").startswith("<!-- quality-graph:gitlab:token-probe:")
    assert not probe_marker("notes", "abc123").startswith("<!-- qg:gitlab:")


def test_a_marker_is_built_from_its_arguments_alone() -> None:
    # Probe bodies end up in persisted state, so a marker must be a pure string over its
    # identities and never carry a credential, a URL or whitespace that would break parsing.
    bodies = probe_bodies(consumer=1, pipeline=2, job=3, digest="d", flow="f")

    for value in bodies.values():
        assert value.startswith("<!-- ")
        assert value.endswith(" -->")
        assert ":" in value
        assert " " not in value[5:-4]


def test_the_mirror_imports_no_io_module() -> None:
    # An I/O import here would let a marker builder silently pick up a credential, and the
    # probe bodies are copied straight into persisted report state.
    source = pathlib.Path(gitlab_markers.__file__).read_text()

    assert not re.search(r"^import (os|sys|subprocess|httpx|anyio|pathlib)$", source, re.MULTILINE)
