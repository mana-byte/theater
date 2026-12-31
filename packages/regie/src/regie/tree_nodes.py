"""Mutable node shapes shared by the tree projection and renderer."""

from __future__ import annotations

from collections.abc import Mapping
from typing import Literal, NotRequired, TypedDict

from regie.marks import RowMark


class LayoutGroup(TypedDict):
    """A named tree group as stored in the layout file."""

    name: str
    collapsed: NotRequired[Literal[True]]


class ParticipantNode(TypedDict):
    id: str
    parent_id: str | None
    tier: str
    harness: str
    icon: str | None
    status: str
    cwd: str | None
    name: str | None
    description: str | None
    addressable: bool
    human_presence: dict[str, str]
    trusted_identity: Mapping[str, object] | None
    transcript_identity: Mapping[str, object] | None
    tmux_pane: str | None
    usage_cost_microcents: int | None
    children: list[TreeNode]
    stage_reason: NotRequired[str]
    mark: NotRequired[RowMark]
    #: Set when the participant's children are folded away: how many, which, and the worst state.
    hidden_count: NotRequired[int]
    hidden_ids: NotRequired[list[str]]
    hidden_status: NotRequired[str | None]
    hidden_states: NotRequired[dict[str, int]]
    hidden_agents: NotRequired[list[TreeNode]]


class SeparatorNode(TypedDict):
    """A group heading row; layout groups render as these nodes, children included."""

    id: str
    kind: Literal["separator"]
    name: str
    collapsed: bool
    count: int
    children: list[TreeNode]
    folded_agents: NotRequired[list[TreeNode]]
    folded: NotRequired[list[str]]
    folded_status: NotRequired[str | None]
    dormant_count: NotRequired[int]
    stage_reason: NotRequired[str]


class PendingSpawnNode(TypedDict):
    id: str
    kind: Literal["spawn"]
    children: list[TreeNode]
    stage_reason: NotRequired[str]


class ProgramNode(TypedDict):
    """An unmanaged program pane as a leaf of the same tree as the agents.

    Not a daemon participant: the id is the tmux pane id, plumbing never shown.
    """

    id: str
    kind: Literal["program"]
    tier: str
    harness: str
    icon: str | None
    name: str
    status: str
    cwd: str | None
    tmux_pane: str | None
    addressable: bool
    glyph: NotRequired[str]
    stage_reason: NotRequired[str]
    children: list[TreeNode]


class DormantNode(TypedDict):
    """An unexpectedly stopped grouped participant awaiting whole-group resume."""

    id: str
    kind: Literal["dormant"]
    tier: str
    harness: str
    icon: str | None
    status: str
    cwd: str | None
    name: str | None
    description: str | None
    addressable: bool
    stage_reason: NotRequired[str]
    children: list[TreeNode]


type TreeNode = ParticipantNode | DormantNode | SeparatorNode | PendingSpawnNode | ProgramNode


class RawRenderNode(TypedDict, total=False):
    """Optional renderer fields; callers may still pass any ordinary dictionary."""

    id: str
    kind: str
    name: str | None
    tier: str
    harness: str
    icon: str | None
    status: str
    cwd: str | None
    tmux_pane: str | None
    addressable: bool
    human_presence: dict[str, str]
    description: str | None
    stage_reason: str
    usage_cost_microcents: int | None
    mark: RowMark | None
    unread: bool
    hidden_count: int
    hidden_ids: list[str]
    hidden_status: str | None
    hidden_states: dict[str, int]
    collapsed: bool
    count: int
    folded: list[str]
    folded_status: str | None
    dormant_count: int
    #: Options-menu rows: what is drawn, in which style, and whether the root is unfolded.
    title: str
    help: str | None
    glyph: str
    style: str
    chevron: str | None
    enabled: bool
    open: bool
    shortcut: str
    filter: str
    children: list[RenderNode]


type RenderNode = TreeNode | RawRenderNode
