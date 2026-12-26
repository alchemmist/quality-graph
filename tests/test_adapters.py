import json
from dataclasses import replace
from pathlib import Path

import pytest

from quality_graph_core.adapters import (
    MAX_REPORT_BYTES,
    MAX_SUMMARY_CHARACTERS,
    AdapterContext,
    AdapterError,
    adapt_exit,
    adapt_junit,
    adapt_native,
    adapt_sarif,
    adapter_failure,
    read_report,
)
from quality_graph_core.graph import ApprovalPolicy
from quality_graph_core.policy import policy_controls
from quality_graph_core.result import (
    ControlKind,
    FailureKind,
    JsonValue,
    Provenance,
    Result,
    ResultStatus,
    Severity,
    SourceLocation,
)


def context(*, succeeded: bool = True) -> AdapterContext:
    return AdapterContext(
        "lint",
        "Lint",
        succeeded,
        Provenance(
            "owner/repository",
            "a" * 40,
            100,
            1,
            "b" * 64,
            42,
        ),
    )


def test_exit_adapter_preserves_success_and_command_failure() -> None:
    passed = adapt_exit(context(), "Clean\n")
    failed = adapt_exit(context(succeeded=False), "Failure")

    assert passed.status is ResultStatus.PASSED
    assert passed.diagnostics[0].detail == "Clean"
    assert failed.failure_kind is FailureKind.COMMAND
    assert failed.diagnostics[0].detail == "Failure"


def test_exit_adapter_bounds_large_output() -> None:
    result = adapt_exit(context(succeeded=False), "x" * (MAX_SUMMARY_CHARACTERS + 100))

    assert len(result.diagnostics[0].detail) <= 20_000
    assert len(result.diagnostics[0].detail) == 20_000


def test_native_adapter_validates_identity_provenance_and_command_outcome() -> None:
    passed = adapt_exit(context())

    assert adapt_native(context(), passed.to_json().encode()) == passed
    reconciled = adapt_native(context(succeeded=False), passed.to_json().encode())
    assert reconciled.failure_kind is FailureKind.COMMAND
    assert reconciled.diagnostics[0].message.startswith("The declared command failed")

    with pytest.raises(AdapterError, match="identity"):
        adapt_native(context(), replace(passed, node_id="test").to_json().encode())
    other = replace(passed, provenance=replace(passed.provenance, run_attempt=2))
    with pytest.raises(AdapterError, match="provenance"):
        adapt_native(context(), other.to_json().encode())
    with pytest.raises(AdapterError, match="invalid"):
        adapt_native(context(), b"not json")


def test_sarif_adapter_translates_findings_fingerprints_and_locations() -> None:
    report = {
        "version": "2.1.0",
        "runs": [
            {
                "results": [
                    {
                        "ruleId": "F401",
                        "level": "error",
                        "message": {"text": "Unused import"},
                        "partialFingerprints": {"primaryLocationLineHash": "stable"},
                        "locations": [
                            {
                                "physicalLocation": {
                                    "artifactLocation": {"uri": "src/app.py"},
                                    "region": {
                                        "startLine": 3,
                                        "endLine": 3,
                                        "startColumn": 2,
                                        "endColumn": 4,
                                    },
                                }
                            }
                        ],
                    },
                    {
                        "level": "warning",
                        "message": {"markdown": "Warning"},
                    },
                ]
            }
        ],
    }

    result = adapt_sarif(context(), json.dumps(report).encode())

    assert result.status is ResultStatus.FAILED
    assert result.metrics[0].value == "2"
    assert result.findings[0].rule_id == "F401"
    assert result.findings[0].location.path == "src/app.py"
    assert result.findings[1].severity is Severity.WARNING
    assert len(result.annotations) == 1


def test_sarif_adapter_handles_clean_report_and_command_failure() -> None:
    report = json.dumps({"runs": [{"results": []}]}).encode()

    assert adapt_sarif(context(), report).status is ResultStatus.PASSED
    failed = adapt_sarif(context(succeeded=False), report)
    assert failed.failure_kind is FailureKind.QUALITY


def test_sarif_adapter_defaults_to_warning_and_semantic_fingerprint() -> None:
    report = json.dumps(
        {
            "runs": [
                {
                    "results": [
                        {
                            "ruleId": "note",
                            "message": {"text": "Notice"},
                            "locations": [
                                {
                                    "physicalLocation": {
                                        "artifactLocation": {"uri": "src/app.py"},
                                        "region": {"startLine": 1},
                                    }
                                }
                            ],
                        }
                    ]
                }
            ]
        }
    ).encode()

    result = adapt_sarif(context(), report)

    assert result.status is ResultStatus.PASSED
    assert result.findings[0].severity is Severity.WARNING
    assert result.findings[0].fingerprint is not None


@pytest.mark.parametrize("report", [b"not-json", b"{}", b'{"runs":{}}'])
def test_sarif_adapter_rejects_malformed_reports(report: bytes) -> None:
    with pytest.raises(AdapterError):
        adapt_sarif(context(), report)


@pytest.mark.parametrize(
    "report",
    [
        {"runs": [1]},
        {"runs": [{"results": [{"message": {"text": 1}}]}]},
        {
            "runs": [
                {
                    "results": [
                        {
                            "message": {"text": "Failure"},
                            "locations": [
                                {
                                    "physicalLocation": {
                                        "artifactLocation": {"uri": "src/app.py"},
                                        "region": {"startLine": "one"},
                                    }
                                }
                            ],
                        }
                    ]
                }
            ]
        },
    ],
)
def test_sarif_adapter_narrows_nested_values(report: dict[str, object]) -> None:
    with pytest.raises(AdapterError):
        adapt_sarif(context(), json.dumps(report).encode())


def test_junit_adapter_translates_failures_errors_and_skips() -> None:
    report = b"""<testsuites><testsuite name="suite">
      <testcase classname="tests.TestCase" name="passes" />
      <testcase classname="tests.TestCase" name="fails">
        <failure type="AssertionError" message="Expected true" />
      </testcase>
      <testcase name="errors"><error>Exploded</error></testcase>
      <testcase name="skips"><skipped /></testcase>
    </testsuite></testsuites>"""

    result = adapt_junit(context(), report)

    assert result.status is ResultStatus.FAILED
    assert result.metrics[0].value == "4"
    assert result.metrics[1].value == "2"
    assert result.metrics[2].value == "1"
    assert result.findings[0].group == "tests.TestCase"
    assert "errors: Exploded" in result.findings[1].message


def test_junit_adapter_handles_clean_report_and_command_failure() -> None:
    report = b'<testsuite><testcase name="passes" /></testsuite>'

    assert adapt_junit(context(), report).status is ResultStatus.PASSED
    result = adapt_junit(context(succeeded=False), report)
    assert result.failure_kind is FailureKind.COMMAND


@pytest.mark.parametrize("report", [b"not xml", b"<coverage />"])
def test_junit_adapter_rejects_malformed_reports(report: bytes) -> None:
    with pytest.raises(AdapterError):
        adapt_junit(context(), report)


def test_report_reader_enforces_workspace_presence_and_size(tmp_path: Path) -> None:
    report = tmp_path / "reports" / "result.json"
    report.parent.mkdir()
    report.write_bytes(b"result")

    assert read_report(tmp_path, "reports/result.json") == b"result"
    with pytest.raises(AdapterError, match="does not exist"):
        read_report(tmp_path, "missing.json")
    with pytest.raises(AdapterError, match="escapes"):
        read_report(tmp_path, "../outside.json")

    with report.open("wb") as oversized:
        oversized.seek(MAX_REPORT_BYTES)
        oversized.write(b"x")
    with pytest.raises(AdapterError, match="exceeds"):
        read_report(tmp_path, "reports/result.json")


def test_adapter_failure_is_a_distinct_portable_result() -> None:
    result = adapter_failure(context(), AdapterError("missing report"))

    assert result.failure_kind is FailureKind.ADAPTER
    assert result.diagnostics[0].kind.value == "adapter"


def test_junit_file_attribute_makes_file_approval_available() -> None:
    report = (
        b'<testsuite><testcase name="fails" file="tests/example.py">'
        b'<failure message="broken" /></testcase></testsuite>'
    )
    result = adapt_junit(context(), report)
    assert result.findings[0].location == SourceLocation("tests/example.py", 1, 1)
    controls = policy_controls("lint", result.findings, ApprovalPolicy(files=True))
    assert any(
        control.kind is ControlKind.FILE and control.target == "tests/example.py"
        for control in controls
    )


@pytest.mark.parametrize("path", ["/etc/passwd", "../secret", "tests/../../secret"])
def test_junit_rejects_file_locations_outside_the_repository(path: str) -> None:
    report = f'<testsuite><testcase name="fails" file="{path}"><failure /></testcase></testsuite>'
    with pytest.raises(ValueError, match="repository-relative"):
        adapt_junit(context(), report.encode())


def test_sarif_repeated_occurrences_have_distinct_order_independent_ids() -> None:
    findings = [
        {
            "ruleId": "same-rule",
            "level": "error",
            "message": {"text": "Repeated error"},
            "locations": [
                {
                    "physicalLocation": {
                        "artifactLocation": {"uri": "src/app.py"},
                        "region": {"startLine": line},
                    }
                }
            ],
        }
        for line in (1, 2)
    ]
    report = {"runs": [{"results": findings}]}
    result = adapt_sarif(context(), json.dumps(report).encode())
    assert len({finding.id for finding in result.findings}) == 2
    report["runs"][0]["results"].reverse()
    reversed_result = adapt_sarif(context(), json.dumps(report).encode())
    assert result.findings == tuple(reversed(reversed_result.findings))


def test_sarif_identical_occurrences_are_deduplicated() -> None:
    finding = {"ruleId": "rule", "message": {"text": "Same finding"}}
    report = {"runs": [{"results": [finding, finding]}]}
    result = adapt_sarif(context(), json.dumps(report).encode())
    assert len(result.findings) == 1


def test_sarif_protocol_errors_use_the_adapter_error_contract() -> None:
    report = {"runs": [{"results": [{"message": {"text": "x" * 1_001}}]}]}
    with pytest.raises(AdapterError, match="finding message"):
        adapt_sarif(context(), json.dumps(report).encode())


def test_sarif_partial_fingerprints_do_not_collapse_different_tools() -> None:
    finding = {
        "ruleId": "rule",
        "message": {"text": "Same finding"},
        "partialFingerprints": {"hash": "same"},
    }
    report = {
        "runs": [
            {"tool": {"driver": {"name": tool}}, "results": [finding]}
            for tool in ("first", "second")
        ]
    }
    result = adapt_sarif(context(), json.dumps(report).encode())
    assert len({item.id for item in result.findings}) == 2


@pytest.mark.parametrize(
    ("reference", "expected"),
    [
        ({"ruleId": "R"}, Severity.ERROR),
        ({"ruleIndex": 0}, Severity.ERROR),
        ({"ruleId": "R", "level": "note"}, Severity.NOTICE),
        ({"ruleId": "R", "kind": "pass"}, Severity.NOTICE),
    ],
)
def test_sarif_resolves_run_local_levels(
    reference: dict[str, JsonValue], expected: Severity
) -> None:
    rule = {"id": "R", "defaultConfiguration": {"level": "error"}}
    finding = {**reference, "message": {"text": "problem"}}
    run = {"tool": {"driver": {"name": "demo", "rules": [rule]}}, "results": [finding]}
    result = adapt_sarif(context(), json.dumps({"runs": [run]}).encode())
    assert result.findings[0].severity is expected
    assert (result.status is ResultStatus.FAILED) == (expected is Severity.ERROR)


def test_junit_duplicate_occurrences_are_stable_across_suite_order() -> None:
    case = '<testcase name="x"><failure message="oops"/></testcase>'
    linux = f'<testsuite name="linux" failures="2">{case}{case}</testsuite>'
    mac = f'<testsuite name="mac" failures="1">{case}</testsuite>'

    def collect(suites: str) -> Result:
        return adapt_junit(context(), f'<testsuites failures="3">{suites}</testsuites>'.encode())

    result = collect(linux + mac)
    assert result.status is ResultStatus.FAILED
    assert len({item.id for item in result.findings}) == 3
    assert len({item.fingerprint for item in result.findings}) == 1
    assert collect(mac + linux).findings == result.findings[2:] + result.findings[:2]


@pytest.mark.parametrize("counts", ['failures="1"', 'errors="2"', 'errors="bad"'])
def test_junit_rejects_missing_details(counts: str) -> None:
    with pytest.raises(AdapterError, match="JUnit"):
        adapt_junit(context(), f'<testsuite tests="1" {counts}/>'.encode())
    assert adapt_junit(context(), b'<testsuite tests="0"/>').status is ResultStatus.PASSED


@pytest.mark.parametrize(
    "run",
    [
        {"results": [{"message": {"text": "bad"}, "level": "ERROR"}]},
        {"invocations": [{"executionSuccessful": False}]},
    ],
)
def test_sarif_rejects_incomplete_analysis(run: dict[str, JsonValue]) -> None:
    with pytest.raises(AdapterError):
        adapt_sarif(context(), json.dumps({"runs": [run]}).encode())


def test_sarif_late_error_survives_deduplication() -> None:
    results = [{"message": {"text": level}, "level": level} for level in ("warning", "error")]
    result = adapt_sarif(context(), json.dumps({"runs": [{"results": results}]}).encode())
    assert result.status is ResultStatus.FAILED
    assert result.metrics[1].value == "1"
