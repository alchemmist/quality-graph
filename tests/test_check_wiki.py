from pathlib import Path

import pytest
from scripts.check_wiki import ENTRY, INTERNAL, REQUIRED, ROUTER, check


@pytest.fixture
def wiki(tmp_path: Path) -> Path:
    for page in REQUIRED:
        path = tmp_path / page
        path.parent.mkdir(parents=True, exist_ok=True)
        path.write_text("")
    (tmp_path / ENTRY).write_text("[wiki](docs/README.md)")
    (tmp_path / ROUTER).write_text(
        "[index](internal/entities.md#find-it) [errors](internal/symptoms.md)"
    )
    (tmp_path / INTERNAL / "entities.md").write_text(
        "# Find it\n[edit](maintenance.md) [self](#find-it) [source](../../AGENTS.md)\n"
        "[web](https://example.org) `[inline](missing)`\n~~~md\n[example](missing)\n~~~"
    )
    return tmp_path


def test_valid_transitive_navigation(wiki: Path) -> None:
    assert check(wiki) == []


@pytest.mark.parametrize(
    ("link", "error"),
    [
        ("absent.py", "missing"),
        ("../../../outside", "outside repository"),
        ("entities.md#absent", "unknown heading"),
    ],
)
def test_bad_destination(wiki: Path, link: str, error: str) -> None:
    (wiki / INTERNAL / "maintenance.md").write_text(f"[link]({link})")
    problems = check(wiki)
    assert len(problems) == 1
    assert error in problems[0]
    assert link in problems[0]


def test_missing_entry_and_disconnected_cycle(wiki: Path) -> None:
    (wiki / ENTRY).unlink()
    for source, target in [("a", "b"), ("b", "a")]:
        (wiki / INTERNAL / f"{source}.md").write_text(f"[next]({target}.md)")
    problems = check(wiki)
    assert "missing entry: AGENTS.md" in problems
    assert sum("unreachable" in problem for problem in problems) == 2
