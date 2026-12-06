import pytest

from qg_github.operational import AdmissionPolicy, revision_receipt


@pytest.mark.parametrize("event", ["schedule", "workflow_dispatch", "pull_request", "push"])
def test_only_operational_events_can_issue_receipts(event: str) -> None:
    def run() -> dict[str, str]:
        return revision_receipt(
            event=event,
            payload={"repository": {"full_name": "a/b"}, "inputs": {"sha": "spoof"}},
            policy=AdmissionPolicy("a/b", "main", frozenset(), frozenset()),
            workflow_ref="refs/heads/main",
            workflow_sha="1" * 40,
        )

    if event in {"push", "pull_request"}:
        with pytest.raises(ValueError, match="unexpected operational event"):
            run()
    else:
        assert run() == {"trigger": event, "declaration_sha": "1" * 40, "repository": "a/b"}


@pytest.mark.parametrize("failure", ["", "ref", "repository", "missing", "producer", "state"])
def test_deployment_admission(failure: str) -> None:
    record = {"environment": "production", "performed_via_github_app": {"id": 9}}

    def run() -> dict[str, str]:
        return revision_receipt(
            event="deployment_status",
            payload={
                "repository": {"full_name": "fork/b" if failure == "repository" else "a/b"},
                "deployment": None if failure == "missing" else {**record, "sha": "2" * 40},
                "deployment_status": {
                    **record,
                    "state": "failure" if failure == "state" else "success",
                },
            },
            policy=AdmissionPolicy(
                "a/b",
                "main",
                frozenset({"production"}),
                frozenset({8 if failure == "producer" else 9}),
            ),
            workflow_ref="refs/pull/1/head" if failure == "ref" else "refs/heads/main",
            workflow_sha="1" * 40,
        )

    if failure:
        with pytest.raises(
            TypeError if failure == "missing" else ValueError,
            match=r"untrusted|unexpected|missing|outside",
        ):
            run()
    else:
        assert run()["deployed_sha"] == "2" * 40
