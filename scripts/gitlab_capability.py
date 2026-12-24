"""
Classify private-project job-token capability probes for one pinned GitLab release.

The acknowledgement protocol in ``qg_gitlab.runtime`` reads a merge request and its
paginated notes with ``CI_JOB_TOKEN``. Upstream documentation only makes both reads
explicit from GitLab 18.4 onwards, and public anonymous access proves nothing about a
private project. These functions turn observed probe responses into a versioned verdict
that can be recorded per release, so a negative result on 18.3 and a positive result on
18.4 are evidence rather than folklore.

Classifications are deliberately conservative. Only an unambiguous 2xx that returns the
expected payload is ``allowed``; an explicit denial is ``denied``; everything else,
including an unexpected payload shape or an unobservable control, is ``unknown`` and the
caller must treat it as a missing control.
"""

from __future__ import annotations

import json
from dataclasses import dataclass
from http import HTTPStatus
from typing import TYPE_CHECKING, cast

if TYPE_CHECKING:
    from scripts.gitlab_versions import GitLabRelease

type JsonScalar = str | int | float | bool | None
type JsonValue = JsonScalar | list[JsonValue] | dict[str, JsonValue]

ALLOWED = "allowed"
DENIED = "denied"
UNKNOWN = "unknown"

DENIAL_STATUSES = frozenset(
    {
        HTTPStatus.UNAUTHORIZED,
        HTTPStatus.FORBIDDEN,
        HTTPStatus.NOT_FOUND,
    }
)
SUCCESS_STATUSES = frozenset(range(200, 300))

PASS, BLOCKED, UNKNOWN_VERDICT = ("PASS", "BLOCKED", "UNKNOWN")

PUBLISHER_READS = ("merge-request", "notes")
REMEDIFICATION = {
    "merge-request": (
        "Upgrade to a GitLab minor that documents job-token reads of merge requests, or "
        "move acknowledgement to a separately reviewed protocol; never substitute a "
        "consumer-write credential for the job token."
    ),
    "notes": (
        "Upgrade to a GitLab minor that documents job-token reads of merge-request notes, "
        "or move acknowledgement to a separately reviewed protocol; anonymous access to a "
        "public project does not prove this read."
    ),
    "sentinel_denied": (
        "Keep the service project's minimum pipeline-variable override role at no one "
        "allowed and re-run the sentinel probe; a trigger that can set a sentinel can "
        "replace package indexes, tokens and the allowed-project list."
    ),
    "publisher_identity": (
        "Re-seed the laboratory so the publisher account identity is recorded, then confirm "
        "the publisher-user-id configuration matches it before enabling publication."
    ),
    "publication": (
        "Run execution-only flows with presentation none. Do not register a publisher "
        "webhook, schedule or publication credential until every publisher control reports "
        "PASS on this exact version."
    ),
}


@dataclass(frozen=True)
class ProbeResult:
    """Record one observed probe without its token, payload or response body."""

    name: str
    read: str
    status: int | None
    observed: str
    transport_error: bool = False

    @classmethod
    def missing(cls, name: str, read: str) -> ProbeResult:
        """Represent a probe that produced no observable HTTP response."""
        return cls(name=name, read=read, status=None, observed=UNKNOWN, transport_error=True)

    @classmethod
    def observed_response(
        cls,
        name: str,
        read: str,
        status: int,
        payload: JsonValue,
        expected: str,
    ) -> ProbeResult:
        """Classify one response by status and by whether the expected payload came back."""
        if status in SUCCESS_STATUSES:
            return cls(
                name=name,
                read=read,
                status=status,
                observed=payload_state(payload, expected),
            )
        if status in DENIAL_STATUSES:
            return cls(name=name, read=read, status=status, observed=DENIED)
        return cls(name=name, read=read, status=status, observed=UNKNOWN)


@dataclass(frozen=True)
class Capability:
    """Report one publication control as PASS, BLOCKED or UNKNOWN with remediation."""

    name: str
    verdict: str
    detail: str
    remediation: str

    @property
    def blocking(self) -> bool:
        """Report whether this control prevents publisher enablement."""
        return self.verdict != PASS


def payload_state(payload: JsonValue, expected: str) -> str:
    """Report whether an API payload carries the credential-free probe marker."""
    if not expected:
        return UNKNOWN
    try:
        text = payload if isinstance(payload, str) else json.dumps(payload, sort_keys=True)
    except (TypeError, ValueError):
        return UNKNOWN
    return ALLOWED if expected in text else UNKNOWN


def classify(probe: ProbeResult, *, expectation: str) -> str:
    """
    Turn one observation plus the release's documented expectation into a verdict.

    ``expectation`` is how the pinned release documents the read. An observation that
    contradicts a documented denial is reported as UNKNOWN rather than PASS: a private
    read that unexpectedly succeeds on an unpatched or misconfigured instance is a
    finding to investigate, not a control to rely on.
    """
    agreement = {
        (ALLOWED, ALLOWED): PASS,
        (ALLOWED, DENIED): BLOCKED,
        (DENIED, DENIED): PASS,
        (DENIED, ALLOWED): UNKNOWN_VERDICT,
    }
    return agreement.get((expectation, probe.observed), UNKNOWN_VERDICT)


def read_capabilities(
    probes: tuple[ProbeResult, ...],
    *,
    expectations: dict[str, str],
) -> tuple[Capability, ...]:
    """Classify the job-token reads that a private-project probe exercise performed."""
    capabilities: list[Capability] = []
    for read in PUBLISHER_READS:
        selected = tuple(item for item in probes if item.read == read)
        expectation = expectations.get(read, UNKNOWN)
        if not selected:
            capabilities.append(
                Capability(
                    name=f"{read.replace('-', '_')}_read",
                    verdict=UNKNOWN_VERDICT,
                    detail="No private-project probe was observed for this read.",
                    remediation=REMEDIFICATION[read],
                )
            )
            continue
        observed = _decisive(selected)
        verdict = classify(observed, expectation=expectation)
        capabilities.append(
            Capability(
                name=f"{read.replace('-', '_')}_read",
                verdict=verdict,
                detail=_describe(observed, expectation, verdict),
                remediation=REMEDIFICATION[read],
            )
        )
    return tuple(capabilities)


def sentinel_capability(probe: ProbeResult | None) -> Capability:
    """Require proof that a trigger-supplied pipeline variable could not be overridden."""
    if probe is None:
        return _sentinel(
            UNKNOWN_VERDICT,
            "No disposable service clone was probed for variable override denial.",
        )
    if probe.observed == DENIED:
        return _sentinel(
            PASS,
            "A trigger-supplied sentinel was rejected, so pipeline variables are not overridable.",
        )
    if probe.observed == ALLOWED:
        return _sentinel(
            BLOCKED,
            "A trigger-supplied sentinel reached the pipeline, so protected configuration "
            "is overridable.",
        )
    return _sentinel(
        UNKNOWN_VERDICT,
        f"The override probe returned {_status(probe.status)}, which proves nothing.",
    )


def publisher_capabilities(
    reads: tuple[Capability, ...],
    sentinel: Capability,
    extra: tuple[Capability, ...] = (),
) -> tuple[Capability, ...]:
    """
    Combine every inspected control and add the aggregate publication verdict.

    Publication is only PASS when no inspected control is blocking. An unknown control
    counts as missing, because an unverifiable control is not a control.
    """
    inspected = (*reads, sentinel, *extra)
    blocked = sorted(item.name for item in inspected if item.verdict == BLOCKED)
    unclear = sorted(item.name for item in inspected if item.verdict == UNKNOWN_VERDICT)
    if blocked:
        verdict, subject = BLOCKED, f"blocked by {', '.join(blocked)}"
    elif unclear:
        verdict, subject = UNKNOWN_VERDICT, f"unverified while {', '.join(unclear)} is unknown"
    else:
        verdict, subject = PASS, "qualified on this version"
    return (
        *inspected,
        Capability(
            name="publication",
            verdict=verdict,
            detail=f"Publisher enablement is {subject}.",
            remediation=REMEDIFICATION["publication"],
        ),
    )


def expectations_for(pinned: GitLabRelease) -> dict[str, str]:
    """Map one pinned release to the job-token reads it documents."""
    flags = cast("dict[str, object]", vars(pinned))
    return {
        "merge-request": ALLOWED if flags.get("job_token_mr_read") else DENIED,
        "notes": ALLOWED if flags.get("job_token_notes_read") else DENIED,
    }


def report(label: str, capabilities: tuple[Capability, ...]) -> dict[str, JsonValue]:
    """Project one version's capability verdicts into a credential-free report mapping."""
    blockers = [item.verdict for item in capabilities if item.blocking]
    return {
        "release": label,
        "verdict": PASS if not blockers else _worst(blockers),
        "capabilities": [
            {
                "name": item.name,
                "verdict": item.verdict,
                "detail": item.detail,
                "remediation": item.remediation,
            }
            for item in capabilities
        ],
    }


def _sentinel(verdict: str, detail: str) -> Capability:
    return Capability(
        name="sentinel_denied",
        verdict=verdict,
        detail=detail,
        remediation=REMEDIFICATION["sentinel_denied"],
    )


def _decisive(probes: tuple[ProbeResult, ...]) -> ProbeResult:
    """Prefer a decisive observation over an inconclusive one for the same read."""
    order = {ALLOWED: 0, DENIED: 1, UNKNOWN: 2}
    return min(probes, key=lambda item: (order.get(item.observed, 3), item.status is None))


def _describe(probe: ProbeResult, expectation: str, verdict: str) -> str:
    """Explain one verdict without naming tokens, projects or response content."""
    outcome = {
        ALLOWED: "a job token read the private project and returned the expected marker",
        DENIED: "a job token was refused by the private project",
        UNKNOWN: f"the probe returned {_status(probe.status)} or an unexpected payload",
    }[probe.observed]
    documented = {
        ALLOWED: "documented as allowed for job tokens",
        DENIED: "not documented as allowed for job tokens",
        UNKNOWN: "not classified upstream",
    }[expectation]
    return f"Observed {outcome}; the read is {documented} on this release, so it is {verdict}."


def _status(status: int | None) -> str:
    """Render an optional HTTP status for a single diagnostic line."""
    return "no response" if status is None else f"HTTP {status}"


def _worst(verdicts: list[str]) -> str:
    """Return the most severe verdict among the blocking controls."""
    return BLOCKED if BLOCKED in verdicts else UNKNOWN_VERDICT
