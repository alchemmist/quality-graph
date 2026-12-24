"""Offline classification of private-project job-token probes for one pinned release."""

from scripts.gitlab_capability import (
    ALLOWED,
    BLOCKED,
    DENIED,
    PASS,
    UNKNOWN_VERDICT,
    Capability,
    ProbeResult,
    classify,
    expectations_for,
    payload_state,
    publisher_capabilities,
    read_capabilities,
    report,
    sentinel_capability,
)
from scripts.gitlab_versions import release

MARKER = "<!-- quality-graph:gitlab:token-probe:notes:abc123 -->"


def observed(read: str, outcome: str, status: int | None = 200) -> ProbeResult:
    return ProbeResult(name=read, read=read, status=status, observed=outcome)


def test_a_denial_status_is_denied_and_a_success_with_the_marker_is_allowed() -> None:
    denial = ProbeResult.observed_response("notes", "notes", 403, {"message": "403"}, MARKER)
    allowance = ProbeResult.observed_response("notes", "notes", 200, [{"body": MARKER}], MARKER)

    assert denial.observed == DENIED
    assert allowance.observed == ALLOWED


def test_a_success_without_the_expected_payload_proves_nothing() -> None:
    probe = ProbeResult.observed_response("notes", "notes", 200, [{"body": "unrelated"}], MARKER)

    assert probe.observed == "unknown"


def test_a_status_that_neither_allows_nor_denies_proves_nothing() -> None:
    probe = ProbeResult.observed_response("notes", "notes", 500, "boom", MARKER)

    assert probe.observed == "unknown"


def test_a_probe_without_a_response_is_a_transport_error_not_a_denial() -> None:
    probe = ProbeResult.missing("notes", "notes")

    assert probe.status is None
    assert probe.transport_error
    assert probe.observed == "unknown"


def test_an_expected_marker_inside_a_non_string_payload_still_counts_as_read() -> None:
    assert payload_state({"notes": [{"body": MARKER}]}, MARKER) == ALLOWED
    assert payload_state({"notes": []}, MARKER) == "unknown"


def test_an_empty_expectation_never_reports_a_read() -> None:
    assert payload_state(MARKER, "") == "unknown"


def test_a_payload_that_cannot_be_serialized_proves_nothing() -> None:
    assert payload_state({1, 2, 3}, MARKER) == "unknown"


def test_a_read_agreeing_with_documentation_passes_and_one_agreeing_with_a_denial_passes() -> None:
    assert classify(observed("notes", ALLOWED), expectation=ALLOWED) == PASS
    assert classify(observed("notes", DENIED), expectation=DENIED) == PASS


def test_a_read_documented_as_allowed_but_refused_blocks_publication() -> None:
    assert classify(observed("notes", DENIED), expectation=ALLOWED) == BLOCKED


def test_a_read_that_succeeds_against_undocumented_behaviour_is_not_a_pass() -> None:
    # A private read that unexpectedly succeeds on a release that does not document it is
    # a finding to investigate, not a control to rely on.
    assert classify(observed("notes", ALLOWED), expectation=DENIED) == UNKNOWN_VERDICT


def test_an_unobservable_control_reports_unknown_for_any_expectation() -> None:
    assert classify(observed("notes", "unknown"), expectation=ALLOWED) == UNKNOWN_VERDICT
    assert classify(observed("notes", "unknown"), expectation=DENIED) == UNKNOWN_VERDICT


def test_a_pinned_release_maps_only_the_reads_it_documents() -> None:
    assert expectations_for(release("18.3")) == {"merge-request": DENIED, "notes": DENIED}
    assert expectations_for(release("18.4")) == {"merge-request": ALLOWED, "notes": ALLOWED}


def test_a_denied_pagination_page_decides_the_read_over_an_inconclusive_page() -> None:
    reads = read_capabilities(
        (
            observed("notes", "unknown", 500),
            observed("notes", DENIED, 403),
            observed("merge-request", DENIED, 403),
        ),
        expectations=expectations_for(release("18.3")),
    )

    assert [item.verdict for item in reads] == [PASS, PASS]


def test_a_refused_read_documented_as_allowed_blocks_and_names_the_remediation() -> None:
    reads = read_capabilities(
        (observed("merge-request", DENIED, 403), observed("notes", DENIED, 403)),
        expectations=expectations_for(release("19.4")),
    )

    assert [item.verdict for item in reads] == [BLOCKED, BLOCKED]
    assert all("separately reviewed protocol" in item.remediation for item in reads)


def test_a_missing_probe_is_reported_as_unknown_rather_than_as_a_denial() -> None:
    reads = read_capabilities((), expectations=expectations_for(release("19.4")))

    assert [item.verdict for item in reads] == [UNKNOWN_VERDICT, UNKNOWN_VERDICT]
    assert all("No private-project probe was observed" in item.detail for item in reads)


def test_a_verdict_leaks_no_credential_value_or_project_name() -> None:
    reads = read_capabilities(
        (
            ProbeResult.observed_response("notes", "notes", 200, [{"body": MARKER}], MARKER),
            ProbeResult.observed_response(
                "merge-request", "merge-request", 403, {"message": "403"}, "secret-marker"
            ),
        ),
        expectations=expectations_for(release("18.4")),
    )
    text = " ".join(f"{item.detail} {item.remediation}" for item in reads)

    # Naming the credential type is the point of the report; reproducing a value, a marker
    # body or a project path would turn a recorded verdict into a secret.
    assert "secret-marker" not in text
    assert "abc123" not in text
    assert "private-project" not in text.lower().replace("private project", "")


def test_a_sentinel_that_reached_the_pipeline_blocks_publication() -> None:
    assert sentinel_capability(observed("sentinel", ALLOWED)).verdict == BLOCKED


def test_a_sentinel_that_was_refused_proves_the_override_control() -> None:
    assert sentinel_capability(observed("sentinel", DENIED, 404)).verdict == PASS


def test_a_sentinel_that_was_never_probed_is_a_missing_control() -> None:
    assert sentinel_capability(None).verdict == UNKNOWN_VERDICT


def test_publication_requires_every_control_to_pass() -> None:
    passing = Capability("merge_request_read", PASS, "", "")
    notes = Capability("notes_read", PASS, "", "")
    sentinel = Capability("sentinel_denied", PASS, "", "")

    combined = publisher_capabilities((passing, notes), sentinel)

    assert combined[-1].name == "publication"
    assert combined[-1].verdict == PASS


def test_publication_is_blocked_before_it_ismerely_unverified() -> None:
    blocked = Capability("merge_request_read", BLOCKED, "", "")
    unclear = Capability("notes_read", UNKNOWN_VERDICT, "", "")
    sentinel = Capability("sentinel_denied", PASS, "", "")

    combined = publisher_capabilities((blocked, unclear), sentinel)

    assert combined[-1].verdict == BLOCKED
    assert "merge_request_read" in combined[-1].detail


def test_an_unverified_control_counts_as_missing_for_publication() -> None:
    unclear = Capability("notes_read", UNKNOWN_VERDICT, "", "")
    sentinel = Capability("sentinel_denied", PASS, "", "")

    combined = publisher_capabilities((unclear,), sentinel)

    assert combined[-1].verdict == UNKNOWN_VERDICT


def test_a_report_projects_a_verdict_without_any_probe_payload() -> None:
    sentinel = Capability("sentinel_denied", PASS, "", "")
    reads = read_capabilities(
        (observed("merge-request", DENIED, 403), observed("notes", DENIED, 403)),
        expectations=expectations_for(release("18.3")),
    )
    result = report("18.3.0+runner-18.3.0", publisher_capabilities(reads, sentinel))

    assert result["release"] == "18.3.0+runner-18.3.0"
    assert result["verdict"] == PASS
    keys = {"name", "verdict", "detail", "remediation"}
    capabilities = result["capabilities"]
    assert isinstance(capabilities, list)
    assert all(set(item) == keys for item in capabilities)


def test_a_report_reports_the_worst_blocking_verdict() -> None:
    blocking = Capability("merge_request_read", BLOCKED, "", "")
    unclear = Capability("notes_read", UNKNOWN_VERDICT, "", "")

    controls = publisher_capabilities((blocking, unclear), sentinel_capability(None))
    result = report("19.4.0", controls)

    assert result["verdict"] == BLOCKED
