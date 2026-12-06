import pytest

from qg_github.operational import revision_receipt


@pytest.mark.parametrize("event", ["schedule", "workflow_dispatch", "pull_request", "push"])
def test_only_operational_events_can_issue_receipts(event: str) -> None:
    def run() -> dict[str, str]:
        return revision_receipt(
            event=event,
            payload={"repository": {"full_name": "a/b"}, "inputs": {"sha": "spoof"}},
            repository="a/b",
            default_branch="main",
            workflow_ref="refs/heads/main",
            workflow_sha="1" * 40,
            environments=frozenset(),
            app_ids=frozenset(),
        )

    if event in {"push", "pull_request"}:
        with pytest.raises(ValueError, match="unexpected operational event"):
            run()
    else:
        assert run() == {"trigger": event, "declaration_sha": "1" * 40, "repository": "a/b"}
