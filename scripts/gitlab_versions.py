"""
Versioned GitLab CE and Runner pairs that the laboratory can be pinned to.

Each release is identified by its upstream GitLab tag and the Docker image repository
that publishes it. A digest is only recorded here when this repository already shipped
and used that exact digest, namely the pair in ``tests/gitlab/docker-compose.yml``.
Every other pair requires the operator to resolve the digest for the upstream tag in a
registry they trust and pass it in; ``scripts.gitlab_lab`` refuses to fall back to a
mutable tag. Publishing a digest that nobody observed would pin the laboratory to an
unverified image, so unverified pairs stay digest-free and fail closed.
"""

from __future__ import annotations

import re
from dataclasses import dataclass
from typing import TYPE_CHECKING

if TYPE_CHECKING:
    from collections.abc import Mapping

CE_REPOSITORY = "gitlab/gitlab-ce"
RUNNER_REPOSITORY = "gitlab/gitlab-runner"
DIGEST_PATTERN = re.compile("sha256:[0-9a-f]{64}")
PLATFORM_PATTERN = re.compile("linux/[a-z0-9]+")
SERIES_PATTERN = re.compile("[0-9]+\\.[0-9]+")
VERSION_PATTERN = re.compile("[0-9]+\\.[0-9]+\\.[0-9]+")

PILOT_SERIES = "16.11"
PROBE_NEGATIVE_SERIES = "18.3"
PROBE_POSITIVE_SERIES = "18.4"
CURRENT_LAB_SERIES = "19.3"
TARGET_SERIES = "19.4"


@dataclass(frozen=True)
class GitLabRelease:
    """Pin one GitLab CE patch release and the Runner release paired with it."""

    series: str
    ce_version: str
    runner_version: str
    ce_tag: str
    runner_tag: str
    job_token_mr_read: bool
    job_token_notes_read: bool
    note: str
    lab_ce_digest: str = ""
    lab_runner_digest: str = ""
    # The CE image for this pair publishes some but not all host architectures, so the
    # Compose document must request the platform explicitly (e.g. an amd64-only pilot
    # image running on an arm64 host through Rosetta). Empty means the image is
    # multi-arch and the Compose platform field must stay unset.
    ce_platform: str = ""
    # An execution-only pilot seeds client execution and nothing else. The pair predates
    # job-token reads the acknowledgement gate needs, so publication on that instance can
    # only ever report BLOCKED and must not receive credentials, hooks or publication
    # settings that imply a qualification nobody recorded.
    execution_only_seed: bool = False
    # The legacy registration-token endpoint is the registration path such a CE documents;
    # the current runner-creation API attributes (``runner_type``, ``access_level``) come
    # from later minors.
    legacy_runner_registration: bool = False

    @property
    def ce_reference(self) -> str:
        """Point at the upstream source tag that documents this CE release."""
        return f"https://gitlab.com/gitlab-org/gitlab/-/tree/{self.ce_tag}"

    @property
    def runner_reference(self) -> str:
        """Point at the upstream Runner tag paired with this CE release."""
        return f"https://gitlab.com/gitlab-org/gitlab-runner/-/tree/{self.runner_tag}"

    @property
    def job_token_reads(self) -> tuple[str, ...]:
        """Name the acknowledgement reads this release documents for a job token."""
        reads: list[str] = []
        if self.job_token_mr_read:
            reads.append("merge-request")
        if self.job_token_notes_read:
            reads.append("notes")
        return tuple(reads)

    @property
    def published_job_token_reads(self) -> bool:
        """Report whether both reads the acknowledgement gate performs are documented."""
        return self.job_token_mr_read and self.job_token_notes_read

    @property
    def qualifications(self) -> tuple[str, ...]:
        """List the probe groups this pair is used for in the version matrix."""
        if not self.published_job_token_reads:
            return ("execution", "probe-negative")
        if self.series == PILOT_SERIES:
            return ("execution", "probe-negative")
        if self.series == TARGET_SERIES:
            return ("execution", "probe-positive", "end-to-end")
        return ("execution", "probe-positive")


@dataclass(frozen=True)
class LabProfile:
    """Name one probe profile and the release labels it is qualified against."""

    name: str
    purpose: str
    releases: tuple[str, ...] = ()


RELEASES: tuple[GitLabRelease, ...] = (
    GitLabRelease(
        series=PILOT_SERIES,
        ce_version="16.11.10",
        runner_version="16.11.4",
        ce_tag="v16.11.10-ce",
        runner_tag="v16.11.4",
        job_token_mr_read=False,
        job_token_notes_read=False,
        note=(
            "Oldest pilot series studied for issue 136. Neither job-token read is "
            "documented, so private-project acknowledgement cannot be assumed. Replace the "
            "patch with the exact patch the pilot instance runs before recording results; "
            "16.11 is out of security support and must not host untrusted workloads."
        ),
        execution_only_seed=True,
        legacy_runner_registration=True,
        ce_platform="linux/amd64",
    ),
    GitLabRelease(
        series=PROBE_NEGATIVE_SERIES,
        ce_version="18.3.0",
        runner_version="18.3.0",
        ce_tag="v18.3.0-ce",
        runner_tag="v18.3.0",
        job_token_mr_read=False,
        job_token_notes_read=False,
        note=(
            "Negative control for the private job-token probe: the merge-request read and "
            "the paginated note read that the acknowledgement gate performs are not "
            "explicitly allowed for job tokens on this minor."
        ),
    ),
    GitLabRelease(
        series=PROBE_POSITIVE_SERIES,
        ce_version="18.4.0",
        runner_version="18.4.0",
        ce_tag="v18.4.0-ce",
        runner_tag="v18.4.0",
        job_token_mr_read=True,
        job_token_notes_read=True,
        note=(
            "First upstream minor identified with both job-token reads the current protocol "
            "needs. This is an identification from upstream sources, not a certified "
            "production minimum, and a .0 release is not an upgrade target."
        ),
    ),
    GitLabRelease(
        series=CURRENT_LAB_SERIES,
        ce_version="19.3.1",
        runner_version="19.3.0",
        ce_tag="v19.3.1-ce",
        runner_tag="v19.3.0",
        job_token_mr_read=True,
        job_token_notes_read=True,
        note=(
            "Pair already pinned by the checked-in laboratory compose file, so its digests "
            "are the ones this repository already shipped. Reused by the full consumer "
            "scenario, including merge blocking and recovery."
        ),
        lab_ce_digest="sha256:f63df4c43029fe91db370609c0b40a1e3585cebd06e3e9637d93a9a3030eb86e",
        lab_runner_digest="sha256:1987852519bd0ca951bfbd161c523c6ec041e3b3fd8d3fb76ff89ff42e8d7d0c",
    ),
    GitLabRelease(
        series=TARGET_SERIES,
        ce_version="19.4.0",
        runner_version="19.4.0",
        ce_tag="v19.4.0-ce",
        runner_tag="v19.4.0",
        job_token_mr_read=True,
        job_token_notes_read=True,
        note=(
            "Placeholder for the maintained qualification target. The real patch, edition "
            "and Runner build must come from the GitLab upgrade-path tool for the operator's "
            "instance size, must be fully patched, and must replace this entry before any "
            "supported-version claim is published."
        ),
    ),
)

PROFILES: tuple[LabProfile, ...] = (
    LabProfile(
        name="execution-only",
        purpose=(
            "Real execution success, failure and retry on the pilot pair while publisher "
            "publication stays off; the publisher preflight is expected to report BLOCKED."
        ),
        releases=(PILOT_SERIES,),
    ),
    LabProfile(
        name="token-probes",
        purpose=(
            "Negative and positive private-project job-token probes for the merge-request "
            "and paginated note reads the acknowledgement gate depends on."
        ),
        releases=(PROBE_NEGATIVE_SERIES, PROBE_POSITIVE_SERIES),
    ),
    LabProfile(
        name="end-to-end",
        purpose=(
            "Full consumer scenario on a maintained target, including actual merge "
            "blocking, acknowledgement and recovery."
        ),
        releases=(TARGET_SERIES, CURRENT_LAB_SERIES),
    ),
)


def releases() -> tuple[GitLabRelease, ...]:
    """Return the checked-in candidate release pairs in recorded order."""
    return RELEASES


def release(label: str) -> GitLabRelease:
    """Look up one release by CE patch version or minor series."""
    for candidate in RELEASES:
        if label in {candidate.ce_version, candidate.series}:
            return candidate
    known = ", ".join(item.ce_version for item in RELEASES)
    message = f"unknown GitLab laboratory version {label!r}; recorded versions are {known}"
    raise ValueError(message)


def profiles() -> tuple[LabProfile, ...]:
    """Return the probe profiles that consume a versioned pair."""
    return PROFILES


def profile(name: str) -> LabProfile:
    """Look up one probe profile by name."""
    for candidate in PROFILES:
        if candidate.name == name:
            return candidate
    known = ", ".join(item.name for item in PROFILES)
    message = f"unknown GitLab laboratory profile {name!r}; profiles are {known}"
    raise ValueError(message)


def profile_releases(selected: str) -> tuple[GitLabRelease, ...]:
    """Return the release pairs one probe profile is qualified against."""
    return tuple(release(label) for label in profile(selected).releases)


def pinned_image(repository: str, version: str, digest: str) -> str:
    """Build one digest-addressed image reference or explain what is missing."""
    if not digest:
        message = (
            f"no image digest recorded for {repository}:{version}; resolve the digest for "
            f"the upstream release tag in a registry you trust and pass "
            f"--digest {repository}=<observed-digest>"
        )
        raise ValueError(message)
    if not DIGEST_PATTERN.fullmatch(digest):
        message = f"digest for {repository} must be sha256 followed by 64 hexadecimal characters"
        raise ValueError(message)
    return f"{repository}@{digest}"


def ce_image(pinned: GitLabRelease, digests: Mapping[str, str]) -> str:
    """Resolve the immutable CE image reference for one recorded release."""
    return pinned_image(
        CE_REPOSITORY,
        pinned.ce_version,
        digests.get(CE_REPOSITORY) or pinned.lab_ce_digest,
    )


def runner_image(pinned: GitLabRelease, digests: Mapping[str, str]) -> str:
    """Resolve the immutable Runner image reference for one recorded release."""
    return pinned_image(
        RUNNER_REPOSITORY,
        pinned.runner_version,
        digests.get(RUNNER_REPOSITORY) or pinned.lab_runner_digest,
    )


def _validate() -> None:
    """Reject ambiguous or untraceable pins as soon as this module is imported."""
    seen: set[str] = set()
    for pinned in RELEASES:
        if not SERIES_PATTERN.fullmatch(pinned.series):
            message = f"laboratory series {pinned.series!r} must be a major.minor version"
            raise ValueError(message)
        _validate_release(pinned)
        if pinned.ce_version in seen:
            message = f"duplicate GitLab laboratory version {pinned.ce_version}"
            raise ValueError(message)
        seen.add(pinned.ce_version)
    _validate_profiles()


def _validate_release(pinned: GitLabRelease) -> None:
    """Require every recorded pin to identify one patch release through its tag."""
    for name, version, tag, suffix in (
        ("CE", pinned.ce_version, pinned.ce_tag, "-ce"),
        ("Runner", pinned.runner_version, pinned.runner_tag, ""),
    ):
        if not VERSION_PATTERN.fullmatch(version):
            message = f"{name} version {version!r} must be a major.minor.patch release"
            raise ValueError(message)
        if not version.startswith(f"{pinned.series}."):
            message = f"{name} version {version} does not belong to series {pinned.series}"
            raise ValueError(message)
        if tag != f"v{version}{suffix}":
            message = f"{name} tag {tag!r} does not identify release {version}"
            raise ValueError(message)
    for digest in (pinned.lab_ce_digest, pinned.lab_runner_digest):
        if digest and not DIGEST_PATTERN.fullmatch(digest):
            message = f"{pinned.ce_version} records an unusable laboratory digest"
            raise ValueError(message)
    if pinned.ce_platform and not PLATFORM_PATTERN.fullmatch(pinned.ce_platform):
        message = (
            f"{pinned.ce_version} records CE platform {pinned.ce_platform!r}; it must be "
            f"a linux/<architecture> platform"
        )
        raise ValueError(message)
    if pinned.execution_only_seed and pinned.published_job_token_reads:
        message = f"{pinned.ce_version} cannot seed publication and stay execution-only"
        raise ValueError(message)


def _validate_profiles() -> None:
    """Require every profile to name only recorded release series."""
    series = {item.series for item in RELEASES}
    for selected in PROFILES:
        unknown = {label for label in selected.releases if label not in series}
        if unknown:
            message = f"laboratory profile {selected.name} names unknown releases {sorted(unknown)}"
            raise ValueError(message)


_validate()
