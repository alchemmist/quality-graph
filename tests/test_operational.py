import pytest

from qg_github.operational import AdmissionPolicy, RunnerRevision, revision_receipt


@pytest.mark.parametrize("event", ["schedule", "workflow_dispatch", "pull_request", "push"])
def test_only_operational_events_can_issue_receipts(event: str) -> None:
    def run() -> dict[str, str]:
        return revision_receipt(
            event=event,
            payload={"repository": {"full_name": "a/b"}, "inputs": {"sha": "spoof"}},
            policy=AdmissionPolicy("a/b", "main", frozenset(), frozenset()),
            revision=RunnerRevision("refs/heads/main", "1" * 40),
        )

    if event in {"push", "pull_request"}:
        with pytest.raises(ValueError, match="unexpected operational event"):
            run()
    else:
        assert run() == {"trigger": event, "declaration_sha": "1" * 40, "repository": "a/b"}


@pytest.mark.parametrize(
    ("failure", "message"),
    [
        ("", ""),
        ("ref", "untrusted workflow revision"),
        ("workflow_sha", "untrusted workflow revision"),
        ("repository", "unexpected event repository"),
        ("missing", "missing deployment evidence"),
        ("producer", "untrusted deployment producer"),
        ("status_app", "untrusted deployment producer"),
        ("state", "deployment outside operational check policy"),
        ("event_sha", "deployment outside operational check policy"),
        ("sha", "deployment outside operational check policy"),
        ("environment", "deployment outside operational check policy"),
        ("allowlist", "deployment outside operational check policy"),
    ],
)
def test_deployment_admission(failure: str, message: str) -> None:
    sha = "abc" if failure == "sha" else "2" * 40
    record = {"environment": "production", "performed_via_github_app": {"id": 9}}

    def run() -> dict[str, str]:
        return revision_receipt(
            event="deployment_status",
            payload={
                "repository": {"full_name": "fork/b" if failure == "repository" else "a/b"},
                "deployment": None if failure == "missing" else {**record, "sha": sha},
                "deployment_status": {
                    **record,
                    "performed_via_github_app": None if failure == "status_app" else {"id": 9},
                    "environment": "other" if failure == "environment" else "production",
                    "state": "failure" if failure == "state" else "success",
                },
            },
            policy=AdmissionPolicy(
                "a/b",
                "main",
                frozenset() if failure == "allowlist" else frozenset({"production"}),
                frozenset({8 if failure == "producer" else 9}),
            ),
            revision=RunnerRevision(
                workflow_ref="refs/pull/1/head" if failure == "ref" else "refs/heads/main",
                workflow_sha="short" if failure == "workflow_sha" else "1" * 40,
                event_sha="3" * 40 if failure == "event_sha" else sha,
            ),
        )

    if failure:
        with pytest.raises(
            TypeError if failure == "missing" else ValueError,
            match=message,
        ):
            run()
    else:
        assert run()["deployed_sha"] == "2" * 40
