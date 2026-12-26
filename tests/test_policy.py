from dataclasses import replace

import pytest

from quality_graph_core.graph import Graph
from quality_graph_core.policy import ApprovalTarget, effective_graph
from quality_graph_core.result import (
    ControlKind,
    FailureKind,
    Finding,
    Provenance,
    Result,
    ResultStatus,
    Severity,
    SourceLocation,
)
from tests.test_graph import GRAPH


def result(*, failure: FailureKind = FailureKind.QUALITY) -> Result:
    return Result(
        "lint",
        "Lint",
        ResultStatus.FAILED,
        Provenance("owner/repository", "a" * 40, 1, 1, "b" * 64, 42),
        failure,
        findings=(
            Finding(
                "error",
                Severity.ERROR,
                "Error",
                location=SourceLocation("src/app.py", 1, 1),
            ),
            Finding(
                "warning",
                Severity.WARNING,
                "Warning",
                location=SourceLocation("src/app.py", 2, 2),
            ),
        ),
    )


def test_approval_target_round_trips_stable_ledger_key() -> None:
    target = ApprovalTarget(ControlKind.FINDING, "finding")

    assert ApprovalTarget.from_key(target.key) == target
    with pytest.raises(ValueError, match="invalid approval target"):
        ApprovalTarget.from_key("invalid")
    with pytest.raises(ValueError, match="ControlKind"):
        ApprovalTarget.from_key("unknown:file")


def test_effective_graph_exposes_policy_controls_and_discards_stale_approvals() -> None:
    graph = Graph.from_yaml(GRAPH)
    finding = ApprovalTarget(ControlKind.FINDING, "error")
    file = ApprovalTarget(ControlKind.FILE, "src/app.py")
    stale = ApprovalTarget(ControlKind.FINDING, "removed")

    effective = effective_graph(graph, {"lint": result()}, {finding, file, stale})

    assert effective.targets == frozenset(
        {
            ApprovalTarget(ControlKind.FINDING, "error"),
            ApprovalTarget(ControlKind.FINDING, "warning"),
            file,
        }
    )
    assert stale not in effective.approvals
    assert effective.results["lint"].status is ResultStatus.PASSED
    checked = {control.target: control.checked for control in effective.results["lint"].controls}
    assert checked == {"error": True, "warning": False, "src/app.py": True}


def test_finding_approval_only_removes_its_own_blocking_failure() -> None:
    graph = Graph.from_yaml(GRAPH)
    approval = ApprovalTarget(ControlKind.FINDING, "error")

    effective = effective_graph(graph, {"lint": result()}, {approval})

    assert effective.results["lint"].status is ResultStatus.FAILED


@pytest.mark.parametrize(
    "failure",
    [FailureKind.COMMAND, FailureKind.ADAPTER, FailureKind.INFRASTRUCTURE],
)
def test_non_quality_failure_cannot_be_approved(failure: FailureKind) -> None:
    graph = Graph.from_yaml(GRAPH)
    approval = ApprovalTarget(ControlKind.FILE, "src/app.py")

    effective = effective_graph(graph, {"lint": result(failure=failure)}, {approval}).results[
        "lint"
    ]

    assert effective.status is ResultStatus.FAILED
    assert effective.failure_kind is failure
    checked = {(control.kind, control.target): control.checked for control in effective.controls}
    assert checked[ControlKind.FILE, "src/app.py"] is True
    assert checked[ControlKind.FINDING, "error"] is False


@pytest.mark.parametrize("failure", [FailureKind.QUALITY])
def test_node_approval_skips_failure_without_findings(failure: FailureKind) -> None:
    graph = Graph.from_yaml(GRAPH.replace("files: true", "files: true\n        node: true"))
    failed = Result(
        "lint",
        "Lint",
        ResultStatus.FAILED,
        Provenance("owner/repository", "a" * 40, 1, 1, "b" * 64, 42),
        failure,
    )
    approval = ApprovalTarget(ControlKind.NODE, "lint")

    effective = effective_graph(graph, {"lint": failed}, {approval})

    assert effective.results["lint"].status is ResultStatus.SKIPPED
    assert (
        effective_graph(graph, {"lint": failed}, set()).results["lint"].status
        is ResultStatus.FAILED
    )


def test_node_approval_cannot_skip_a_command_failure() -> None:
    graph = Graph.from_yaml(GRAPH.replace("files: true", "files: true\n        node: true"))
    failed = Result(
        "lint",
        "Lint",
        ResultStatus.FAILED,
        Provenance("owner/repository", "a" * 40, 1, 1, "b" * 64, 42),
        FailureKind.COMMAND,
    )
    approval = ApprovalTarget(ControlKind.NODE, "lint")

    effective = effective_graph(graph, {"lint": failed}, {approval})
    suppressed = effective_graph(graph, {"lint": failed}, {approval})

    # The failure stays a genuine command failure and the node exposes no
    # whole-node approval target at all.
    assert effective.results["lint"].status is ResultStatus.FAILED
    assert effective.results["lint"].failure_kind is FailureKind.COMMAND
    assert suppressed.results["lint"].status is ResultStatus.FAILED
    assert not any(
        target.kind is ControlKind.NODE and target.target == "lint" for target in effective.targets
    )
    assert approval not in effective.approvals


def test_a_preexecuted_node_approval_still_cannot_skip_a_later_command_failure() -> None:
    graph = Graph.from_yaml(GRAPH.replace("files: true", "files: true\n        node: true"))
    passed = Result(
        "lint",
        "Lint",
        ResultStatus.PASSED,
        Provenance("owner/repository", "a" * 40, 1, 1, "b" * 64, 42),
    )
    failed = replace(passed, status=ResultStatus.FAILED, failure_kind=FailureKind.COMMAND)
    approval = ApprovalTarget(ControlKind.NODE, "lint")

    # Approval is legitimately recorded while the node passes, yet a command
    # failure on the new head keeps the effective result failed.
    assert effective_graph(graph, {"lint": passed}, {approval}).results["lint"].status is (
        ResultStatus.SKIPPED
    )

    assert effective_graph(graph, {"lint": failed}, {approval}).results["lint"].status is (
        ResultStatus.FAILED
    )


def test_missing_evidence_offers_no_approval_targets() -> None:
    graph = Graph.from_yaml(GRAPH.replace("files: true", "files: true\n        node: true"))
    approval = ApprovalTarget(ControlKind.NODE, "lint")

    effective = effective_graph(graph, {}, {approval})

    assert effective.results == {}
    assert effective.targets == frozenset()
    assert approval not in effective.approvals


def test_missing_results_produce_no_targets_or_effective_results() -> None:
    effective = effective_graph(Graph.from_yaml(GRAPH), {}, set())

    assert effective.results == {}
    assert effective.targets == frozenset()


def test_node_can_disable_individual_finding_controls() -> None:
    graph = Graph.from_yaml(GRAPH.replace("files: true", "findings: false\n        files: true"))

    effective = effective_graph(graph, {"lint": result()}, set())

    assert effective.targets == frozenset({ApprovalTarget(ControlKind.FILE, "src/app.py")})


@pytest.mark.parametrize("severity", [Severity.WARNING, Severity.NOTICE])
def test_configured_severity_blocks_a_successful_report(severity: Severity) -> None:
    graph = Graph.from_yaml(GRAPH)
    lint = next(node for node in graph.nodes if node.id == "lint")
    lint = replace(lint, policy=replace(lint.policy, blocking_severities=(severity,)))
    graph = replace(graph, nodes=(replace(lint, needs=()),))
    passed = replace(
        result(),
        status=ResultStatus.PASSED,
        failure_kind=None,
        findings=(Finding("warning", severity, "Review this finding"),),
    )
    effective = effective_graph(graph, {"lint": passed}, set()).results["lint"]
    assert effective.status is ResultStatus.FAILED
    assert effective.failure_kind is FailureKind.QUALITY
    approved = effective_graph(
        graph, {"lint": passed}, {ApprovalTarget(ControlKind.FINDING, "warning")}
    ).results["lint"]
    assert approved.status is ResultStatus.PASSED


def test_successful_warning_stays_passed_under_default_error_severity() -> None:
    graph = Graph.from_yaml(GRAPH)
    lint = next(node for node in graph.nodes if node.id == "lint")
    lint = replace(lint, policy=replace(lint.policy, blocking_severities=(Severity.ERROR,)))
    graph = replace(graph, nodes=(replace(lint, needs=()),))
    passed = replace(
        result(),
        status=ResultStatus.PASSED,
        failure_kind=None,
        findings=(Finding("warning", Severity.WARNING, "Review this finding"),),
    )

    effective = effective_graph(graph, {"lint": passed}, set()).results["lint"]

    assert effective.status is ResultStatus.PASSED
    assert effective.failure_kind is None


def test_approval_at_note_limit_keeps_existing_notes() -> None:
    graph = Graph.from_yaml(GRAPH.replace("files: true", "files: true\n        node: true"))
    notes = tuple(f"note-{index}" for index in range(100))
    passed = replace(result(), status=ResultStatus.PASSED, failure_kind=None, notes=notes)
    failed = replace(result(), notes=notes)

    approved_pass = effective_graph(
        graph, {"lint": passed}, {ApprovalTarget(ControlKind.NODE, "lint")}
    ).results["lint"]
    approved_failure = effective_graph(
        graph, {"lint": failed}, {ApprovalTarget(ControlKind.FILE, "src/app.py")}
    ).results["lint"]

    assert approved_pass.status is ResultStatus.SKIPPED
    assert approved_pass.notes == notes
    assert approved_failure.status is ResultStatus.PASSED
    assert approved_failure.notes == notes


@pytest.mark.parametrize("kind", [ControlKind.FILE, ControlKind.FINDING])
def test_approval_scope_is_local_to_each_node(kind: ControlKind) -> None:
    graph = Graph.from_yaml(
        GRAPH.replace(
            "    run: make fmt-check",
            "    run: make fmt-check\n    policy: {approvals: {files: false, findings: false}}",
        )
    )
    strict = replace(result(), node_id="format", title="Formatting")
    approvals = (
        {ApprovalTarget(kind, "src/app.py")}
        if kind is ControlKind.FILE
        else {ApprovalTarget(kind, key) for key in ("error", "warning")}
    )
    state = effective_graph(graph, {"lint": result(), "format": strict}, approvals)
    assert state.results["lint"].status is ResultStatus.PASSED
    assert state.results["format"].status is ResultStatus.FAILED
