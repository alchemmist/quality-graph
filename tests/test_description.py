from qg_github.description import ensure_dashboard_link, linked_description
from qg_github.github import GitHubError, MemoryGitHubPort
from quality_graph_core.result import JsonValue

URL = "https://enterprise.example/org/repo/pull/42"
LINK = f"[Quality Graph]({URL}#issuecomment-5)<!-- quality-graph:dashboard-link -->"
PATH = "/pulls/42"


def test_description_placement_and_refresh() -> None:
    heading = "### **User description**"
    tail = "Closes #722\r\n\r\n### **PR Type**\r\nFix\r\n"
    assert linked_description(tail, URL, 5) == LINK + "\r\n\r\n" + tail
    assert linked_description(heading, URL, 5) == heading + "\n" + LINK
    prefix = "Intro\r\n" + heading + "\r\n"
    assert linked_description(prefix + tail, URL, 5) == prefix + LINK + "\r\n\r\n" + tail
    adjacent = prefix + "[PR-Beta](https://beta.example) · " + LINK + "\r\n" + tail
    assert linked_description(adjacent, URL, 5) == adjacent
    assert linked_description(adjacent, URL, 6) == adjacent.replace("comment-5", "comment-6")


def test_empty_description_and_noop() -> None:
    port = MemoryGitHubPort()
    pull: dict[str, JsonValue] = {"state": "open", "html_url": URL, "body": None}
    port.enqueue("GET", PATH, pull, pull, {**pull, "body": LINK})
    port.enqueue("PATCH", PATH, {})
    ensure_dashboard_link(port, 42, 5)
    ensure_dashboard_link(port, 42, 5)
    assert port.requests.count(("PATCH", PATH, {"body": LINK})) == 1


def test_concurrent_edit_and_incomplete_pull() -> None:
    port = MemoryGitHubPort()
    port.enqueue(
        "GET",
        PATH,
        {"state": "open", "body": None},
        {"state": "open", "html_url": URL, "body": "old"},
        {"state": "open", "body": "new"},
    )
    ensure_dashboard_link(port, 42, 5)
    ensure_dashboard_link(port, 42, 5)
    assert port.requests == [("GET", PATH, None)] * 3


def test_denial_is_nonfatal() -> None:
    class Denied(MemoryGitHubPort):
        def request(self, method: str, path: str, payload: JsonValue = None) -> JsonValue:
            assert payload is None
            raise GitHubError(method, path, 403)

    ensure_dashboard_link(Denied(), 42, 5)
