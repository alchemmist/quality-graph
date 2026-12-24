"""
Render the dependency view of the trusted event projection for a merge-request note.

Only the projected graph and the admitted evidence the publisher already verified reach this
module, so merge-request supplied text can never appear in the note. The dependency listing is
the always-available fallback: the optional Mermaid diagram is kept only when the whole note,
hidden acknowledgement markers included, still fits the GitLab note budget.
"""

from __future__ import annotations

import hashlib
import html
from dataclasses import dataclass
from typing import TYPE_CHECKING

from quality_graph_core.result import ResultStatus

if TYPE_CHECKING:
    from collections.abc import Mapping

    from qg_gitlab.admission import NodeEvidence
    from quality_graph_core.graph import Graph, Node
    from quality_graph_core.result import Result

DEPENDENCY_HEADING = "### Dependencies"
TRUNCATION_NOTICE = "_Some dependency details were omitted for the GitLab note size limit._"
NO_DIAGRAM_NOTICE = "_The diagram was omitted because it would not fit the note size limit._"
MERMAID_START = "```" + "mermaid"
MERMAID_END = "```"
MERMAID_DIRECTION = "flowchart TD"
MERMAID_ARROW = " --> "
LISTING_HEADING = "Check dependencies"
NO_RESULT_LABEL = "no result"
DEPENDENCY_SEPARATOR = ", "
DEPENDENCY_QUOTE = chr(96)
NEEDS_LABEL = "needs "
NEEDS_NONE_LABEL = "no dependencies"
NEEDS_HIDDEN = " (more not listed)"
LIST_PREFIX = "- "
NOTHING_SHOWN = "no check reported a dependency in the time the note could carry"
NO_DEPENDENCY_LINE = f"{LIST_PREFIX}{NOTHING_SHOWN}"
LIST_BOLD = "**"
LIST_SEPARATOR = " — "
UNIQUE_COUNT = 2
DIAGRAM_INDENT = "  "
OMISSION_PREFIX = "%% "
OMISSION_SUFFIX = " checks are not shown in this diagram"
IDENTIFIER_PREFIX = "qg"
IDENTIFIER_DIGITS = 12
MAX_DIAGRAM_NODES = 100
PRINTABLE_MINIMUM = 0x20
DELETE_MARK = 0x7F
MAX_DIAGRAM_TITLE = 60
MAX_DIAGRAM_STATE = 24
MAX_LISTING_TITLE = 120
NOTE_BUDGET = 900_000
LISTING_MIN_NAME = len(DEPENDENCY_QUOTE) * 2 + len(NEEDS_NONE_LABEL)
LISTING_SPACER_WIDTH = len(DEPENDENCY_SEPARATOR)
ENTRY_WIDTH = (
    len(LIST_PREFIX)
    + len(LIST_BOLD) * 2
    + len(": ")
    + len(NEEDS_LABEL)
    + len(NEEDS_HIDDEN)
    + MAX_LISTING_TITLE
)
ACKNOWLEDGED_BLOCK = f"{DEPENDENCY_HEADING}\n\n{NOTHING_SHOWN}\n"
NO_DIAGRAM_BLOCK = f"{DEPENDENCY_HEADING}\n\n{NO_DIAGRAM_NOTICE}\n"
STOPPED_LABEL = "stopped"
NOT_RUN_LABEL = "not run"

STATUS_LABELS = {
    "created": "created",
    "pending": "pending",
    "preparing": "preparing",
    "waiting_for_resource": "waiting",
    "running": "running",
    "success": "passed",
    "failed": "failed",
    "canceled": "canceled",
    "skipped": "skipped",
    "manual": "manual",
    "scheduled": "scheduled",
    "passed": "passed",
    "in_progress": "running",
    "waiting": "waiting",
    "cancelled": "canceled",
}


def _single_line(value: str) -> str:
    """Collapse the whitespace a declaration or native state could carry."""
    return " ".join(value.split())


def _named(value: str, fallback: str) -> str:
    """Name one state from the fixed vocabulary, or report what GitLab sent."""
    return STATUS_LABELS.get(value, fallback)


def native_label(native_status: str, status: str) -> str:
    """Name the native GitLab state, and name an admitted job that never started."""
    if not native_status:
        return STOPPED_LABEL if status == ResultStatus.SKIPPED.value else NOT_RUN_LABEL
    return _named(native_status, _named(status, _single_line(native_status)))


def effective_label(effective_status: str | None) -> str:
    """Name the policy result, which can differ from execution after approvals."""
    if effective_status is None:
        return NO_RESULT_LABEL
    return _named(effective_status, _single_line(effective_status))


def node_identifier(node_id: str) -> str:
    """Generate one Mermaid node identifier that cannot collide with markup."""
    digest = hashlib.sha256(node_id.encode()).hexdigest()
    return f"{IDENTIFIER_PREFIX}_{digest[:IDENTIFIER_DIGITS]}"


def _without_markup(value: str) -> str:
    """Remove the characters Mermaid would otherwise treat as node syntax."""
    markup = frozenset(('"', "'", "[", "]", "{", "}", "<", ">", "|", "`", ";"))
    return "".join(" " if character in markup else character for character in value)


def _without_note_syntax(value: str) -> str:
    """Keep listing text on one line and inert to markdown link and code syntax."""
    escaped = html.escape(value, quote=False).replace("\\", "&#92;")
    return escaped.replace("|", "&#124;").replace("`", "&#96;")


def diagram_label(title: str, node_id: str, native: str, effective: str) -> str:
    """Quote one Mermaid node label built from the title and two state names."""
    bounded = _single_line(title)[:MAX_DIAGRAM_TITLE] or node_id
    states = "/".join((native[:MAX_DIAGRAM_STATE], effective[:MAX_DIAGRAM_STATE]))
    return f'"{_without_markup(f"{bounded}/{states}")}"'


def job_link(job_url: str, label: str) -> str:
    """Return a validated job link, or nothing when GitLab gave no usable URL."""
    unsafe = frozenset(' \t\r\n"<>{}[]()\\')
    if (
        not job_url.startswith(("http://", "https://"))
        or unsafe.intersection(job_url)
        or any(
            ord(character) < PRINTABLE_MINIMUM or ord(character) == DELETE_MARK
            for character in job_url
        )
    ):
        return ""
    return f"[logs: {_without_markup(label)}]({job_url})"


@dataclass(frozen=True)
class NodeState:
    """Hold the rendered, budget-relevant view of one projected check."""

    label: str
    native: str
    effective: str
    link: str
    diagram: str
    needed: tuple[str, ...]


def _state(
    node: Node,
    item: NodeEvidence,
    results: Mapping[str, Result],
    names: Mapping[str, str],
) -> NodeState:
    """Project one trusted node and its admitted evidence into renderable parts."""
    native = native_label(item.native_status, item.status.value)
    result = results.get(node.id)
    effective = effective_label(result.status.value if result is not None else None)
    title = _single_line(node.title) or node.id
    # A title two checks share is not enough to point at one of them, so the lookup name
    # already carries an identifier that the title cap cannot cut away.
    label = names.get(node.id) or _single_line(_without_note_syntax(title))[:MAX_LISTING_TITLE]
    # Only dependencies the event projection selected are named; the shared graph may keep more.
    needed = tuple(
        _single_line(names[dependency]) for dependency in node.needs if dependency in names
    )
    return NodeState(
        label=label,
        native=_without_note_syntax(native),
        effective=_without_note_syntax(effective),
        link=job_link(item.job_url, _without_markup(title)),
        diagram=diagram_label(title, node.id, native, effective),
        needed=needed,
    )


def _carrying_identifier(name: str, node_id: str) -> str:
    """Append one identifier that the listing title limit cannot cut away."""
    suffix = f" ({node_id})"
    return f"{_single_line(name)[: MAX_LISTING_TITLE - len(suffix)]}{suffix}"


def _display_names(graph: Graph) -> dict[str, str]:
    """Name checks unambiguously so one dependency name cannot point at two checks."""
    titles = [_single_line(node.title) or node.id for node in graph.nodes]
    repeated = {title for title in titles if titles.count(title) > 1}
    names = {
        node.id: (
            _carrying_identifier(_without_note_syntax(title), node.id)
            if title in repeated
            else _single_line(_without_note_syntax(title))[:MAX_LISTING_TITLE]
        )
        for node, title in zip(graph.nodes, titles, strict=True)
    }
    # Escaping or the title cap can also make two different declared names render alike.
    collisions = {name for name in names.values() if list(names.values()).count(name) > 1}
    return {
        node_id: name if name not in collisions else _carrying_identifier(name, node_id)
        for node_id, name in names.items()
    }


def _edges(graph: Graph) -> tuple[tuple[str, str], ...]:
    """Keep only dependencies whose endpoints the event projection selected."""
    selected = {node.id for node in graph.nodes}
    return tuple(
        (dependency, node.id)
        for node in graph.nodes
        for dependency in node.needs
        if dependency in selected
    )


def _name_width(states: Mapping[str, NodeState]) -> int:
    """Measure the widest dependency name the listing could ever have to spell out."""
    widest = max((len(name) for state in states.values() for name in state.needed), default=0)
    return max(widest, LISTING_MIN_NAME)


def _entry_width(state: NodeState, name_width: int) -> int:
    """
    Measure one listing entry without building its text.

    Every dependency is charged the widest name the graph could ask for and the width an
    unlisted-dependency note could ask for, so the entry that finally renders is never wider
    than the width reserved for it. That keeps diagram shrinkage independent of which listing
    entries survived the same budget.
    """
    return (
        ENTRY_WIDTH
        + len(state.label)
        + len(state.link)
        + len(state.needed) * (name_width + LISTING_SPACER_WIDTH)
    )


def _fit_listing(
    order: tuple[str, ...],
    states: Mapping[str, NodeState],
    name_width: int,
    budget: int,
) -> tuple[NodeState, ...]:
    """
    Keep whole listing entries in declaration order and never half a line.

    The first entry is admitted even when the reserve could not pay for it, because the reserve
    is deliberately pessimistic. Without that, the widest dependency name in the graph could
    price every entry out of a note that still has room for the check it names.
    """
    kept: list[NodeState] = []
    used = 0
    for node_id in order:
        state = states[node_id]
        width = _entry_width(state, name_width)
        if kept and used + width > budget:
            break
        kept.append(state)
        used += width
    return tuple(kept)


def _entry_line(state: NodeState) -> str:
    """Render one listing entry: check, validated job link and dependency names."""
    line = f"{LIST_PREFIX}{LIST_BOLD}{state.label}{LIST_BOLD}"
    if state.link:
        line = f"{line}{LIST_SEPARATOR}{state.link}"
    dependencies = DEPENDENCY_SEPARATOR.join(
        f"{DEPENDENCY_QUOTE}{name}{DEPENDENCY_QUOTE}" for name in state.needed
    )
    detail = f"{NEEDS_LABEL}{dependencies}" if state.needed else NEEDS_NONE_LABEL
    return f"{line}: {detail}"


def _diagram_lines(
    order: tuple[str, ...],
    states: Mapping[str, NodeState],
    edges: tuple[tuple[str, str], ...],
    nodes: int,
) -> tuple[str, ...]:
    """Emit one Mermaid statement per included check, then its included edges."""
    included = frozenset(order[:nodes])
    identifiers = {node_id: node_identifier(node_id) for node_id in order[:nodes]}
    statements = [MERMAID_DIRECTION]
    statements.extend(
        f"{identifiers[node_id]}[{states[node_id].diagram}]" for node_id in order[:nodes]
    )
    statements.extend(
        f"{identifiers[source]}{MERMAID_ARROW}{identifiers[target]}"
        for source, target in edges
        if source in included and target in included
    )
    return tuple(statements)


@dataclass(frozen=True)
class View:
    """Carry one rendered dependency view and what the note budget could not afford."""

    text: str
    nodes: int
    shown: int
    omitted: int

    @property
    def width(self) -> int:
        """Return the note characters this view occupies."""
        return len(self.text)


@dataclass(frozen=True)
class Frame:
    """Bundle one rendered block with the diagram and listing sizes that produced it."""

    text: str
    nodes: int
    shown: int
    hidden: int

    def view(self, unproven: int) -> View:
        """Report the checks that rendered and the checks the view could not show."""
        return View(self.text, self.nodes, self.shown, self.hidden + unproven)


@dataclass(frozen=True)
class Projection:
    """Carry one trusted event projection with the states rendered from its evidence."""

    order: tuple[str, ...]
    states: Mapping[str, NodeState]
    edges: tuple[tuple[str, str], ...]
    unproven: int


def _project(
    graph: Graph,
    evidence: Mapping[str, NodeEvidence],
    results: Mapping[str, Result],
) -> Projection:
    """Render every projected check that admitted evidence, and keep declaration order."""
    names = _display_names(graph)
    states = {
        node.id: _state(node, evidence[node.id], results, names)
        for node in graph.nodes
        if node.id in evidence
    }
    unproven = len(graph.nodes) - len(states)
    return Projection(tuple(states), states, _edges(graph), unproven)


def _annotated(projection: Projection, nodes: int, statements: tuple[str, ...]) -> list[str]:
    """Write the diagram, or say why it is not there, and count what it left out."""
    order = projection.order
    if not statements:
        return [NO_DIAGRAM_NOTICE] if order else []
    lines = [MERMAID_START]
    lines.extend(f"{DIAGRAM_INDENT}{statement}" for statement in statements)
    dropped = len(order) - nodes
    if dropped:
        lines.append(f"{DIAGRAM_INDENT}{OMISSION_PREFIX}{dropped}{OMISSION_SUFFIX}")
    lines.append(MERMAID_END)
    return lines


def _listed(listing: tuple[NodeState, ...], order: tuple[str, ...]) -> list[str]:
    """Write the visible dependency entries, or say that the note carried none."""
    if listing:
        return ["", LISTING_HEADING, "", *(_entry_line(state) for state in listing)]
    return ["", NO_DEPENDENCY_LINE] if order else []


def _bare_width() -> int:
    """Measure the emptiest listing that still names what the note budget hid."""
    return len(NO_DIAGRAM_BLOCK) + len(TRUNCATION_NOTICE)


def _empty(projection: Projection) -> View:
    """Give the whole view up, and count every check it could not report."""
    hidden = len(projection.order) + projection.unproven
    return View("", 0, 0, hidden)


def _block(projection: Projection, listing: tuple[NodeState, ...], nodes: int) -> Frame:
    """Render the diagram for the first ``nodes`` checks plus the visible listing."""
    order, states, edges = projection.order, projection.states, projection.edges
    statements = _diagram_lines(order, states, edges, nodes) if nodes else ()
    lines = [DEPENDENCY_HEADING, "", *_annotated(projection, nodes, statements)]
    lines.extend(_listed(listing, order))
    hidden = len(order) - len(listing)
    if hidden or not order:
        lines.extend(("", TRUNCATION_NOTICE))
    shown = len(listing)
    return Frame("".join(f"{line}\n" for line in lines), nodes if statements else 0, shown, hidden)


def _acknowledged() -> Frame:
    """Say in one line that the dependency view was given no room by the note budget."""
    return Frame(ACKNOWLEDGED_BLOCK, 0, 0, 0)


def _shrunk(
    order: tuple[str, ...], states: Mapping[str, NodeState], kept: int
) -> tuple[NodeState, ...]:
    """Take the last listing entries away, which is the last thing the budget gives up."""
    return tuple(states[node_id] for node_id in order[:kept])


def dependency_view(
    graph: Graph,
    evidence: Mapping[str, NodeEvidence],
    results: Mapping[str, Result],
    budget: int,
) -> View:
    """
    Render the dependency view, dropping diagram text before listing entries.

    ``budget`` counts the characters this view may occupy in the note. The listing is measured
    first at the width its widest dependency names could claim, so diagram shrinkage is decided
    against a fixed reserve. Checks leave the diagram from the end first, then the diagram is
    dropped, and only then do listing entries go, one at a time from the end.
    """
    projection = _project(graph, evidence, results)
    order, states = projection.order, projection.states
    if budget < len(ACKNOWLEDGED_BLOCK):
        # Nothing honest fits, so the whole view is given up rather than reported as if it ran.
        return _empty(projection)
    if budget <= _bare_width():
        # Only the one sentence admitting that the budget hid something can pay for itself, so
        # it is reported alone rather than padded into a block the budget cannot really afford.
        return _acknowledged().view(len(projection.order) + projection.unproven)
    reserve = _name_width(states)
    listing = _fit_listing(order, states, reserve, max(budget - _bare_width(), 0))
    kept = len(listing) or min(len(order), 1)
    unproven = projection.unproven
    while True:
        for nodes in range(min(len(order), MAX_DIAGRAM_NODES), -1, -1):
            visible = _shrunk(order, states, kept)
            frame = _block(projection, visible, nodes)
            # Nothing can be given up any more, so the widest shape the budget could ever see wins.
            if len(frame.text) <= budget or not kept:
                return frame.view(unproven)
        if kept <= 1:
            return _acknowledged().view(len(order) + unproven)
        kept -= 1
