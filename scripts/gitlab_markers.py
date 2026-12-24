"""
Reproduce the hidden markers a GitLab publisher leaves on a merge request.

The versioned probes and the slow scenarios must recognise the acknowledgement markers
that a real publisher job writes. This module mirrors those formats so a probe can be
validated offline. ``scripts.test_gitlab_markers`` fails the moment the provider formats
a marker differently, which keeps the laboratory honest without making a development
script import an installed provider distribution.
"""

from __future__ import annotations

PROBE_NAMESPACE = "quality-graph"
SUMMARY_MARKER = "<!-- quality-graph:gitlab:summary -->"


def marker(*fields: str) -> str:
    """Build one hidden HTML comment marker in the publisher's format."""
    joined = ":".join(fields)
    return f"<!-- {joined} -->"


def summary_marker(consumer: int, pipeline: int, digest: str) -> str:
    """
    Identify the current published summary for one execution pipeline.

    The published summary always leads with the unbounded ``SUMMARY_MARKER`` constant;
    this identity marker is the laboratory's own cross-check that the summary belongs to
    the pipeline the probe is watching.
    """
    return marker(
        "quality-graph",
        "gitlab",
        "summary-pipeline",
        *[str(value) for value in (consumer, pipeline, digest)],
    )


def gate_marker(consumer: int, pipeline: int, flow: str, digest: str) -> str:
    """Identify the trusted status installed for one flow of one execution pipeline."""
    return marker(
        "qg",
        "gitlab",
        "gate",
        *[str(value) for value in (consumer, pipeline, flow, digest)],
    )


def execution_marker(consumer: int, pipeline: int, job: int, digest: str) -> str:
    """Identify the acknowledgement written for one exact execution job."""
    return marker(
        "qg",
        "gitlab",
        "job",
        *[str(value) for value in (consumer, pipeline, job, digest)],
    )


def probe_marker(kind: str, seed: str) -> str:
    """Identify one job-token probe result recorded inside a private project."""
    return marker(PROBE_NAMESPACE, "gitlab", "token-probe", kind, seed)


def seeded_marker(seed: str) -> str:
    """
    Identify the note body that seeding writes into a private probe project.

    A probe needs a payload that already exists before the job token is used. Seeding
    writes this marker through the same REST read path the probe exercises, so a positive
    result means the job token read an existing note rather than caused one.
    """
    return probe_marker("private-note", seed)


def probe_bodies(consumer: int, pipeline: int, job: int, digest: str, flow: str) -> dict[str, str]:
    """
    Return the credential-free probe bodies a job token must be able to read back.

    Each value is content that a trusted job writes into a private consumer merge
    request. Reading a value back with ``CI_JOB_TOKEN`` proves the read returned the
    expected payload under the triggering user's permissions. The gate and execution
    marker entries additionally prove the two reads that the acknowledgement protocol
    depends on: the merge request that carries the current head pipeline and the
    paginated notes that carry the publisher's markers.
    """
    return {
        "merge_request": probe_marker("merge-request", digest),
        "notes": probe_marker("notes", digest),
        "gate_marker": gate_marker(consumer, pipeline, flow, digest),
        "execution_marker": execution_marker(consumer, pipeline, job, digest),
        "summary_marker": summary_marker(consumer, pipeline, digest),
    }
