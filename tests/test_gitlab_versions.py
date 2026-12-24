"""Offline invariants of the versioned GitLab laboratory matrix."""

import pytest
from scripts.gitlab_versions import (
    CE_REPOSITORY,
    CURRENT_LAB_SERIES,
    PILOT_SERIES,
    PROBE_NEGATIVE_SERIES,
    PROBE_POSITIVE_SERIES,
    PROFILES,
    RUNNER_REPOSITORY,
    SERIES_PATTERN,
    TARGET_SERIES,
    VERSION_PATTERN,
    GitLabRelease,
    _validate_release,
    ce_image,
    profile,
    profile_releases,
    profiles,
    release,
    releases,
    runner_image,
)

DIGEST = "sha256:" + "ab" * 32
PLATFORM = "linux/amd64"


def test_every_recorded_release_names_its_ce_and_runner_pair() -> None:
    assert {item.ce_version for item in releases()} == {
        "16.11.10",
        "18.3.0",
        "18.4.0",
        "19.3.1",
        "19.4.0",
    }


def test_a_release_is_addressable_by_patch_version_or_by_minor_series() -> None:
    assert release("18.4.0") is release("18.4")


def test_an_unrecorded_version_is_rejected_naming_what_is_available() -> None:
    with pytest.raises(ValueError, match="recorded versions are"):
        release("17.2.0")


def test_an_ambiguous_version_label_cannot_be_resolved_to_a_major() -> None:
    with pytest.raises(ValueError, match="unknown GitLab laboratory version"):
        release("18")


def test_the_probe_pair_is_a_documented_change_of_state() -> None:
    negative = release(PROBE_NEGATIVE_SERIES)
    positive = release(PROBE_POSITIVE_SERIES)

    assert not negative.published_job_token_reads
    assert positive.published_job_token_reads


def test_only_reads_a_release_documents_are_claimed_for_a_job_token() -> None:
    assert release("18.3").job_token_reads == ()
    assert release("18.4").job_token_reads == ("merge-request", "notes")


def test_a_release_without_both_reads_is_never_qualified_for_publication() -> None:
    for pinned in releases():
        if not pinned.published_job_token_reads:
            assert "probe-positive" not in pinned.qualifications


def test_the_pilot_pair_runs_execution_only_even_though_it_is_old() -> None:
    assert release(PILOT_SERIES).qualifications == ("execution", "probe-negative")


def test_the_qualification_target_carries_the_end_to_end_scenario() -> None:
    assert "end-to-end" in release(TARGET_SERIES).qualifications


def test_the_current_laboratory_pair_keeps_the_digests_this_repository_shipped() -> None:
    pinned = release(CURRENT_LAB_SERIES)

    assert pinned.lab_ce_digest.startswith("sha256:")
    assert pinned.lab_runner_digest.startswith("sha256:")


def test_a_release_outside_the_current_pair_invents_no_digest() -> None:
    for pinned in releases():
        if pinned.series != CURRENT_LAB_SERIES:
            assert pinned.lab_ce_digest == ""
            assert pinned.lab_runner_digest == ""


def test_an_image_reference_is_digest_addressed_or_the_pin_fails_closed() -> None:
    pinned = release("18.3")

    with pytest.raises(ValueError, match="no image digest recorded"):
        ce_image(pinned, {})


def test_an_operator_supplied_digest_replaces_an_absent_one() -> None:
    pinned = release("18.3")

    assert ce_image(pinned, {CE_REPOSITORY: DIGEST}) == f"{CE_REPOSITORY}@{DIGEST}"
    assert runner_image(pinned, {RUNNER_REPOSITORY: DIGEST}) == f"{RUNNER_REPOSITORY}@{DIGEST}"


def test_a_mutable_tag_can_never_be_resolved_into_an_image_reference() -> None:
    with pytest.raises(ValueError, match="must be sha256"):
        ce_image(release("18.3"), {CE_REPOSITORY: "18.3.0-ce.1"})


def test_a_truncated_digest_is_rejected_rather_than_silently_accepted() -> None:
    with pytest.raises(ValueError, match="must be sha256"):
        runner_image(release("18.3"), {RUNNER_REPOSITORY: "sha256:" + "ab" * 31})


def test_a_recorded_digest_wins_when_the_operator_supplied_nothing() -> None:
    pinned = release(CURRENT_LAB_SERIES)

    assert ce_image(pinned, {}).endswith(pinned.lab_ce_digest)


def test_every_profile_names_only_recorded_release_series() -> None:
    recorded = {item.series for item in releases()}

    for selected in profiles():
        assert set(selected.releases) <= recorded


def test_a_profile_resolves_to_the_release_pairs_it_is_qualified_against() -> None:
    assert [item.series for item in profile_releases("token-probes")] == ["18.3", "18.4"]


def test_an_unknown_profile_is_rejected_naming_the_profiles() -> None:
    with pytest.raises(ValueError, match="unknown GitLab laboratory profile"):
        profile("publish-everything")


def test_every_profile_explains_its_purpose_so_results_are_not_misattributed() -> None:
    assert all(selected.purpose for selected in PROFILES)


def test_importing_the_matrix_contacts_no_registry() -> None:
    # The module validates its own pins at import time; a broken pin must fail here rather
    # than at the first container start.
    assert releases() == releases()


def test_series_and_version_patterns_reject_separator_lookalikes() -> None:
    # An unescaped dot would accept "16x11" as a series, letting a typo smuggle a
    # non-version into the recorded matrix.
    assert not SERIES_PATTERN.fullmatch("16x11")
    assert not VERSION_PATTERN.fullmatch("18x3y0")
    assert SERIES_PATTERN.fullmatch("16.11")
    assert VERSION_PATTERN.fullmatch("18.3.0")


def test_the_pilot_pair_is_recorded_as_execution_only_with_legacy_registration() -> None:
    # LAB-01: the 16.11 pilot seeds execution and nothing else, and registers its runner
    # through the registration path that CE documents, so the seed cannot quietly assume
    # a newer API on an instance that predates it.
    assert release(PILOT_SERIES).execution_only_seed is True
    assert release(PILOT_SERIES).legacy_runner_registration is True
    for pinned in releases():
        if pinned.series != PILOT_SERIES:
            assert pinned.execution_only_seed is False
            assert pinned.legacy_runner_registration is False


def test_only_the_pilot_ce_image_names_a_single_host_platform() -> None:
    # The 16.11 pilot image publishes amd64 only, so an arm64 host needs an explicit
    # platform to run it under Rosetta instead of failing to pick one.
    assert release(PILOT_SERIES).ce_platform == PLATFORM
    for pinned in releases():
        if pinned.series != PILOT_SERIES:
            assert pinned.ce_platform == ""


def test_a_release_cannot_record_an_unusable_ce_platform() -> None:
    contradiction = GitLabRelease(
        series="19.9",
        ce_version="19.9.0",
        runner_version="19.9.0",
        ce_tag="v19.9.0-ce",
        runner_tag="v19.9.0",
        job_token_mr_read=True,
        job_token_notes_read=True,
        note="contradiction for validation",
        ce_platform="amd64/linux",
    )
    with pytest.raises(ValueError, match=r"must be.*platform"):
        _validate_release(contradiction)


def test_a_release_cannot_seed_publication_and_stay_execution_only() -> None:
    contradiction = GitLabRelease(
        series="19.9",
        ce_version="19.9.0",
        runner_version="19.9.0",
        ce_tag="v19.9.0-ce",
        runner_tag="v19.9.0",
        job_token_mr_read=True,
        job_token_notes_read=True,
        note="contradiction for validation",
        execution_only_seed=True,
    )
    with pytest.raises(ValueError, match="cannot seed publication and stay execution-only"):
        _validate_release(contradiction)
