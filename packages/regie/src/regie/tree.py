"""Stable-ID participant tree projection for the independent Régie UI."""

from __future__ import annotations

from collections.abc import Collection, Iterable, Mapping
from dataclasses import dataclass
from typing import TypeGuard, cast

from regie.dormant import DormantSession
from regie.formatting import participant_label, shorten_path
from regie.marks import MarkKind, RowMark
from regie.tree_layout import TreeLayout
from regie.tree_nodes import (
    DormantNode,
    ParticipantNode,
    PendingSpawnNode,
    ProgramNode,
    SeparatorNode,
    TreeNode,
)
from theater.frontend import Participant, StateProjection


@dataclass(frozen=True, slots=True)
class TreeRow:
    participant_id: str
    depth: int
    label: str
    detail: str
    status: str
    addressable: bool


@dataclass(frozen=True, slots=True)
class ParticipantGroups:
    ordered_ids: tuple[str, ...]
    siblings: dict[str | None, list[str]]


def participant_groups(projection: StateProjection) -> ParticipantGroups:
    """Group participants by visible parent in their stable default order."""
    participants = projection.participants
    insertion = {participant_id: index for index, participant_id in enumerate(participants)}
    ordered_ids = tuple(
        sorted(
            participants,
            key=lambda participant_id: (
                participants[participant_id].created_at is None,
                participants[participant_id].created_at or 0.0,
                insertion[participant_id],
            ),
        )
    )
    siblings: dict[str | None, list[str]] = {None: []}
    for participant_id in ordered_ids:
        participant = participants[participant_id]
        parent_id = participant.parent_id
        if parent_id not in participants or parent_id == participant_id:
            parent_id = None
        siblings.setdefault(parent_id, []).append(participant_id)
    return ParticipantGroups(ordered_ids, siblings)


def _participant_node(
    participant: Participant,
    *,
    harness_icons: Mapping[str, str] | None = None,
    participant_costs: Mapping[str, int] | None = None,
    mark: RowMark | None = None,
) -> ParticipantNode:
    route = participant.terminal_route
    terminal_id = route.identity.terminal_id if route is not None else None
    cost = (participant_costs or {}).get(participant.participant_id)
    node: ParticipantNode = {
        "id": participant.participant_id,
        "parent_id": participant.parent_id,
        "tier": participant.origin,
        "harness": participant.harness,
        "icon": (harness_icons or {}).get(participant.harness),
        "status": participant.status,
        "cwd": participant.cwd,
        "name": participant.name,
        "description": participant.description,
        "addressable": participant.addressable,
        "human_presence": {"state": participant.presence},
        "trusted_identity": participant.trusted_identity,
        "transcript_identity": (
            participant.transcript_identity.to_wire()
            if participant.transcript_identity is not None
            else None
        ),
        "tmux_pane": terminal_id,
        "usage_cost_microcents": cost,
        "children": [],
    }
    if mark is not None:
        node["mark"] = mark
    return node


def _separator_node(separator_id: str, name: str, *, collapsed: bool) -> SeparatorNode:
    return {
        "id": separator_id,
        "kind": "separator",
        "name": name,
        "collapsed": collapsed,
        "count": 0,
        "children": [],
    }


def _dormant_node(
    session: DormantSession,
    *,
    harness_icons: Mapping[str, str] | None = None,
    resuming: bool = False,
) -> DormantNode:
    return {
        "id": session.participant_id,
        "kind": "dormant",
        "tier": "spawned",
        "harness": session.harness,
        "icon": (harness_icons or {}).get(session.harness),
        "status": "resuming" if resuming else "dormant",
        "cwd": session.cwd,
        "name": session.name,
        "description": session.description,
        "addressable": False,
        "children": [],
    }


def program_node(row: dict) -> ProgramNode:
    """One unmanaged program pane as a leaf of the same tree as the agents.

    The pane id is plumbing, never shown: a row is named by its alias, its detected
    harness, or its command. ``kind="program"`` lets the renderer give these leaves
    their own look so they stand out from agents.
    """
    node: ProgramNode = {
        "id": row.get("pane", "????????"),
        "kind": "program",
        "tier": "external",
        "harness": row.get("harness") or row.get("command", "?"),
        "icon": row.get("icon"),
        "name": row.get("name") or row.get("harness") or row.get("command") or "?",
        "status": "idle",
        "cwd": row.get("cwd"),
        "tmux_pane": row.get("pane"),
        "addressable": False,
        "children": [],
    }
    glyph = row.get("glyph")
    if isinstance(glyph, str) and glyph:
        node["glyph"] = glyph
    return node


#: The status a folded heading shows for its hidden agents, strongest first: attention goes to
#: what needs the human, while the badge (`_FOLD_DISPLAY`) lists the worst first.
_FOLD_STATUSES = ("awaiting_input", "dead", "working")

#: A hidden agent whose operation failed or is in doubt shows through as the status it reads as.
_MARK_FOLD_STATUS = {
    MarkKind.BLOCKED: "awaiting_input",
    MarkKind.UNCERTAIN: "awaiting_input",
    MarkKind.FAILED: "dead",
}


#: The order a fold badge lists what it hides: the worst first.
_FOLD_DISPLAY = ("dead", "awaiting_input", "working")


def _fold_summary(agents: list[TreeNode]) -> tuple[str | None, dict[str, int]]:
    """The strongest hidden status, and how many hidden agents are in each state that deserves a
    glyph, worst first. An agent is counted once, in the state that outranks its others (a failed
    send beside a working turn counts as the failure); an all-idle fold has no status."""
    counts: dict[str, int] = {}
    for agent in agents:
        statuses = {agent.get("status")}
        mark = agent.get("mark")
        if isinstance(mark, RowMark) and mark.kind in _MARK_FOLD_STATUS:
            statuses.add(_MARK_FOLD_STATUS[mark.kind])
        if state := next((s for s in _FOLD_STATUSES if s in statuses), None):
            counts[state] = counts.get(state, 0) + 1
    status = next((state for state in _FOLD_STATUSES if state in counts), None)
    return status, {state: counts[state] for state in _FOLD_DISPLAY if state in counts}


def _is_separator(node: TreeNode) -> TypeGuard[SeparatorNode]:
    return node.get("kind") == "separator"


def _descendants(nodes: list[TreeNode]) -> list[TreeNode]:
    """Every leaf row below *nodes*, including what folded groups already hide."""
    found: list[TreeNode] = []
    for node in nodes:
        if _is_separator(node):
            if node.get("collapsed"):
                found.extend(node.get("folded_agents", []))  # already flat: each with its subtree
            else:
                found.extend(_descendants(node["children"]))
        else:
            found.append(node)
            found.extend(cast(ParticipantNode, node).get("hidden_agents", []))  # inner folds
            found.extend(_descendants(node["children"]))
    return found


def _stored_containers(layout: TreeLayout) -> dict[str, str]:
    """The first container listing each row id; explicit placement wins over defaults."""
    stored: dict[str, str] = {}
    for key, entries in layout.orders.items():
        for entry in entries:
            stored.setdefault(entry, key)
    return stored


def _default_members(groups: ParticipantGroups, program_ids: Iterable[str]) -> dict[str, list[str]]:
    """Rows belonging to each container by default, in default order, while unstored."""
    members: dict[str, list[str]] = {"": [*groups.siblings[None], *program_ids]}
    for parent_id, child_ids in groups.siblings.items():
        if parent_id is not None:
            members[parent_id] = child_ids
    return members


def tree_for_projection(
    projection: StateProjection,
    *,
    harness_icons: Mapping[str, str] | None = None,
    participant_costs: Mapping[str, int] | None = None,
    layout: TreeLayout | None = None,
    pending_spawn: Mapping[str, object] | None = None,
    marks: Mapping[str, RowMark] | None = None,
    programs: list[dict] | None = None,
    dormant: Mapping[str, DormantSession] | None = None,
    resuming_ids: Collection[str] = (),
) -> list[TreeNode]:
    """Adapt public participants to the presentation renderer's nested forest.

    A pending spawn is drawn last among the roots, where Theater places a new agent.
    Program panes are roots of the same forest. Layout groups are heading nodes whose
    children are their explicit members; a row renders in the container that lists it,
    else in its default container (lineage parent, or the root).
    """
    participants = projection.participants
    nodes = {
        participant_id: _participant_node(
            item,
            harness_icons=harness_icons,
            participant_costs=participant_costs,
            mark=(marks or {}).get(participant_id),
        )
        for participant_id, item in participants.items()
    }
    program_nodes = {node["id"]: node for node in (program_node(row) for row in programs or [])}
    resuming = set(resuming_ids)
    dormant_nodes = {
        participant_id: _dormant_node(
            session,
            harness_icons=harness_icons,
            resuming=participant_id in resuming,
        )
        for participant_id, session in (dormant or {}).items()
        if participant_id not in nodes
    }
    builder = _ForestBuilder(
        nodes,
        program_nodes,
        dormant_nodes,
        participant_groups(projection),
        layout or TreeLayout(),
    )
    roots = builder.roots()
    if pending_spawn is not None:
        roots.append(
            cast(PendingSpawnNode, {**pending_spawn, "id": "new", "kind": "spawn", "children": []})
        )
    return roots


class _ForestBuilder:
    """Builds the render forest from participant nodes, program leaves, and the layout."""

    def __init__(
        self,
        nodes: dict[str, ParticipantNode],
        program_nodes: dict[str, ProgramNode],
        dormant_nodes: dict[str, DormantNode],
        groups: ParticipantGroups,
        layout: TreeLayout,
    ) -> None:
        self._nodes = nodes
        self._program_nodes = program_nodes
        self._dormant_nodes = dormant_nodes
        self._groups = groups
        self._layout = layout
        self._alive = {*nodes, *program_nodes}
        # Explicit placement wins over the default container (corrupt duplicates
        # render once, in the first list that claims them).
        self._stored_container = _stored_containers(layout)
        self._default_members = _default_members(groups, program_nodes)
        self._visited: set[str] = set()

    def roots(self) -> list[TreeNode]:
        roots = self._build_siblings("", frozenset())
        # Safety net: anyone no container reached (lineage cycles, dead containers).
        for participant_id in self._groups.ordered_ids:
            if participant_id not in self._visited:
                roots.append(self._build_participant(participant_id, frozenset()))
        return roots

    def _build_participant(self, participant_id: str, ancestry: frozenset[str]) -> ParticipantNode:
        self._visited.add(participant_id)
        node = self._nodes[participant_id].copy()
        node["children"] = self._build_siblings(participant_id, ancestry | {participant_id})
        if participant_id in self._layout.folded and node["children"]:
            hidden = _descendants(node["children"])
            node["hidden_count"] = len(hidden)
            node["hidden_ids"] = [agent["id"] for agent in hidden]
            node["hidden_status"], node["hidden_states"] = _fold_summary(hidden)
            node["hidden_agents"] = hidden
            node["children"] = []
        return node

    def _build_group(self, group_id: str, ancestry: frozenset[str]) -> SeparatorNode | None:
        if group_id in ancestry:
            return None  # corrupt cyclic membership: skip rather than recurse forever
        record = self._layout.groups[group_id]
        children = self._build_siblings(group_id, ancestry | {group_id})
        node = _separator_node(group_id, record["name"], collapsed=bool(record.get("collapsed")))
        hidden = _descendants(children)
        node["count"] = len(hidden)
        dormant_count = sum(1 for item in hidden if item.get("kind") == "dormant")
        if dormant_count:
            node["dormant_count"] = dormant_count
        if record.get("collapsed"):
            node["folded_agents"] = hidden
            node["folded"] = [agent["id"] for agent in hidden]
            node["folded_status"] = _fold_summary(hidden)[0]
        else:
            node["children"] = children
        return node

    def _build_siblings(self, container_key: str, ancestry: frozenset[str]) -> list[TreeNode]:
        in_group = container_key in self._layout.groups
        stored = [
            entry
            for entry in self._layout.orders.get(container_key, ())
            if (
                entry in self._alive
                or entry in self._layout.groups
                or (in_group and entry in self._dormant_nodes)
            )
            and self._stored_container.get(entry) == container_key
        ]
        present = set(stored)
        defaults = [
            row_id
            for row_id in self._default_members.get(container_key, ())
            if row_id not in present and self._stored_container.get(row_id) is None
        ]
        built: list[TreeNode | None] = []
        for item_id in [*stored, *defaults]:
            built.append(self._build_row(item_id, ancestry))
        return [node for node in built if node is not None]

    def _build_row(self, item_id: str, ancestry: frozenset[str]) -> TreeNode | None:
        if item_id in self._nodes:
            if item_id not in ancestry and item_id not in self._visited:
                return self._build_participant(item_id, ancestry)
            return None
        program = self._program_nodes.get(item_id)
        if program is not None:
            return program.copy()
        dormant = self._dormant_nodes.get(item_id)
        if dormant is not None:
            return dormant.copy()
        if item_id in self._layout.groups:
            return self._build_group(item_id, ancestry)
        return None


def rows_for_projection(
    projection: StateProjection,
    *,
    participant_detail: str,
    cwd_segments: int,
) -> tuple[TreeRow, ...]:
    """Order active public participants by current visible lineage without manufacturing parents."""
    participants = projection.participants
    groups = participant_groups(projection)
    rows: list[TreeRow] = []
    visited: set[str] = set()

    def visit(participant: Participant, depth: int) -> None:
        if participant.participant_id in visited:
            return
        visited.add(participant.participant_id)
        detail = (
            participant.description
            if participant_detail == "description"
            else shorten_path(participant.cwd, segments=cwd_segments)
        )
        rows.append(
            TreeRow(
                participant.participant_id,
                depth,
                participant_label(participant),
                detail or "",
                participant.status,
                participant.addressable,
            )
        )
        for child_id in groups.siblings.get(participant.participant_id, []):
            visit(participants[child_id], depth + 1)

    for root_id in groups.siblings[None]:
        visit(participants[root_id], 0)
    for participant_id in groups.ordered_ids:
        visit(participants[participant_id], 0)
    return tuple(rows)


def render_tree(rows: Iterable[TreeRow]) -> str:
    return "\n".join(f"{'  ' * row.depth}{row.label}" for row in rows)


__all__ = [
    "TreeRow",
    "participant_groups",
    "render_tree",
    "rows_for_projection",
    "tree_for_projection",
]
