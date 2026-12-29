"""Check repository wiki navigation without building or fetching the public site."""

from __future__ import annotations

import re
import sys
from pathlib import Path
from urllib.parse import unquote

ROUTER = Path("docs/README.md")
INTERNAL = Path("docs/internal")
ENTRY = Path("AGENTS.md")
SKILL = Path(".agents/skills/maintain-wiki/SKILL.md")
REQUIRED = {
    ENTRY,
    ROUTER,
    SKILL,
    *(INTERNAL / f"{name}.md" for name in ("entities", "symptoms", "maintenance")),
}
LINK = re.compile(r"\]\(([^\s()]+)\)")


def prose(path: Path) -> list[str]:
    """Exclude fenced examples from heading and inline link scans."""
    lines = []
    fence = ""
    for line in path.read_text(encoding="utf-8").splitlines():
        if fence:
            if line.strip().startswith(fence) and not line.strip().strip(fence[0]):
                fence = ""
        elif match := re.match(r"^ {0,3}(`{3,}|~{3,})", line):
            fence = match[1]
        else:
            lines.append(line)
    return lines


def headings(path: Path) -> set[str]:
    """Return slugs for the simple ATX headings used by wiki destinations."""
    return {
        re.sub(r"[^\w -]", "", line.partition(" ")[2].strip().lower()).replace(" ", "-")
        for line in prose(path)
        if re.match(r"^#{1,6} ", line)
    }


def links(root: Path, page: Path, errors: list[str]) -> set[Path]:
    """Resolve repository-relative inline links, collecting actionable errors."""
    targets = set()
    for line in prose(root / page):
        for raw in LINK.findall(re.sub(r"`[^`]*`", "", line)):
            if re.match(r"(?:[a-zA-Z][\w+.-]*:|//)", raw):
                continue
            name, _, fragment = raw.partition("#")
            target = (root / page).parent / unquote(name) if name else root / page
            target = target.resolve()
            if not target.is_relative_to(root) or not target.exists():
                errors.append(f"{page}: missing or outside repository: {raw}")
                continue
            targets.add(target.relative_to(root))
            if (
                fragment
                and target.is_file()
                and target.suffix == ".md"
                and unquote(fragment) not in headings(target)
            ):
                errors.append(f"{page}: unknown heading: {raw}")
    return targets


def check(root: Path) -> list[str]:
    """Require onboarding and reachability from the router through wiki pages only."""
    root = root.resolve()
    pages = {path.relative_to(root) for path in (root / INTERNAL).rglob("*.md")}
    errors = []
    edges = {}
    for page in sorted(pages | REQUIRED):
        if not (root / page).is_file():
            errors.append(f"missing entry: {page}")
        else:
            edges[page] = links(root, page, errors)
    if ROUTER not in edges.get(ENTRY, set()):
        errors.append(f"{ENTRY} must link to {ROUTER}")
    pending = [ROUTER]
    visited = set()
    while pending:
        page = pending.pop()
        visited.add(page)
        pending.extend((edges.get(page, set()) & pages) - visited)
    errors.extend(f"unreachable from {ROUTER}: {page}" for page in sorted(pages - visited))
    return errors


if __name__ == "__main__":
    problems = check(Path(__file__).resolve().parents[1])
    if problems:
        sys.exit("\n".join(problems))
