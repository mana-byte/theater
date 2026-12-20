"""The participant tree model and its persisted layout."""

from __future__ import annotations

import json
from types import MappingProxyType

from regie.tree import rows_for_projection, tree_for_projection
from regie.tree_layout import TreeLayout

from theater.frontend import EventCursor, Participant, StateProjection


def _participant(
    participant_id: str, *, parent_id: str | None = None, name: str | None = None
) -> Participant:
    return Participant.from_wire(
        {
            "participant_id": participant_id,
            "origin": "spawned",
            "harness": "codex",
            "status": "idle",
            "owner": {"kind": "local_operator", "revision": 1},
            "parent_id": parent_id,
            "name": name,
            "addressable": False,
            "presence": "unknown",
            "actions": {},
        }
    )


def test_tree_keeps_stable_ids_and_lineage_when_display_names_change() -> None:
    parent = _participant("parent-id", name="renamed parent")
    child = _participant("child-id", parent_id="parent-id", name="renamed child")
    projection = StateProjection(
        cursor=EventCursor("stream-a", 1),
        participants=MappingProxyType({parent.participant_id: parent, child.participant_id: child}),
        operations=MappingProxyType({}),
        jobs=MappingProxyType({}),
        providers=MappingProxyType({}),
        workspaces=MappingProxyType({}),
    )

    rows = rows_for_projection(projection, participant_detail="cwd", cwd_segments=2)

    assert [(row.participant_id, row.depth, row.label) for row in rows] == [
        ("parent-id", 0, "renamed parent"),
        ("child-id", 1, "renamed child"),
    ]


def test_tree_projection_preserves_public_transcript_identity() -> None:
    participant = Participant.from_wire(
        {
            "participant_id": "participant-a",
            "origin": "spawned",
            "harness": "codex",
            "status": "idle",
            "owner": {"kind": "local_operator", "revision": 1},
            "addressable": False,
            "presence": "unknown",
            "actions": {},
            "transcript_identity": {
                "state": "trusted",
                "session_id": "session-a",
                "provenance": "exact",
                "location": "/tmp/transcript.jsonl",
                "domain": None,
                "detail": None,
            },
        }
    )
    projection = StateProjection(
        cursor=EventCursor("stream-a", 1),
        participants=MappingProxyType({participant.participant_id: participant}),
        operations=MappingProxyType({}),
        jobs=MappingProxyType({}),
        providers=MappingProxyType({}),
        workspaces=MappingProxyType({}),
    )

    [node] = tree_for_projection(projection, harness_icons={"codex": "◈"})

    assert node["transcript_identity"] == participant.transcript_identity.to_wire()
    assert node["icon"] == "◈"


def test_internal_nodes_keep_participant_kind_absent_and_pending_extras() -> None:
    participant = _participant("participant-a")
    projection = StateProjection(
        cursor=EventCursor("stream-a", 1),
        participants=MappingProxyType({participant.participant_id: participant}),
        operations=MappingProxyType({}),
        jobs=MappingProxyType({}),
        providers=MappingProxyType({}),
        workspaces=MappingProxyType({}),
    )

    participant_node, pending_node = tree_for_projection(
        projection, pending_spawn={"id": "old", "kind": "other", "cwd": "/tmp", "extra": 17}
    )

    assert "kind" not in participant_node
    assert pending_node == {
        "id": "new",
        "kind": "spawn",
        "cwd": "/tmp",
        "extra": 17,
        "children": [],
    }


def test_tree_layout_round_trips_order_and_preserves_unknown_ids(tmp_path) -> None:
    path = tmp_path / "tree-layout.json"
    layout = TreeLayout(
        orders={
            "": ["missing", "participant-b", "grp:1234abcd"],
            "grp:1234abcd": ["participant-a"],
        },
        groups={"grp:1234abcd": {"name": "Backend"}},
    )

    layout.save(path)
    loaded, warning = TreeLayout.load(path)

    assert warning is None
    assert loaded.orders == layout.orders
    assert loaded.groups == layout.groups
    assert loaded.ordered(None, ["participant-b", "participant-c"]) == (
        "participant-b",
        "grp:1234abcd",
        "participant-c",
    )
    assert "missing" in loaded.orders[""]
    assert path.stat().st_mode & 0o777 == 0o600


def test_a_version_1_layout_migrates_positional_sections_into_groups(tmp_path) -> None:
    path = tmp_path / "tree-layout.json"
    path.write_text(
        json.dumps(
            {
                "version": 1,
                "orders": {"": ["participant-a", "sep:1234abcd", "participant-b", "participant-c"]},
                "separators": {"sep:1234abcd": {"name": "Backend", "collapsed": True}},
                "folded": ["participant-a"],
            }
        ),
        encoding="utf-8",
    )

    layout, warning = TreeLayout.load(path)

    assert warning is None
    assert layout.groups == {"sep:1234abcd": {"name": "Backend", "collapsed": True}}
    assert layout.orders == {
        "": ["participant-a", "sep:1234abcd"],
        "sep:1234abcd": ["participant-b", "participant-c"],
    }
    assert layout.folded == {"participant-a"}

    layout.save(path)
    assert json.loads(path.read_text(encoding="utf-8"))["version"] == 2


def test_group_mutations_keep_ids_scoped_to_their_container(monkeypatch) -> None:
    layout = TreeLayout(orders={"parent": ["child-a", "child-b"]})
    monkeypatch.setattr("regie.tree_layout.secrets.token_hex", lambda _length: "1234abcd")

    group_id = layout.create_group(" Backend ", container_key="parent", above_id="child-b")
    assert group_id == "grp:1234abcd"
    assert layout.ordered("parent", ["child-a", "child-b"]) == (
        "child-a",
        "grp:1234abcd",
        "child-b",
    )

    assert layout.place("child-b", group_id)
    assert layout.container_of("child-b") == group_id
    assert layout.ordered("parent", ["child-a"]) == ("child-a", "grp:1234abcd")
    assert layout.ordered(group_id, [], alive={"child-b"}) == ("child-b",)

    assert layout.rename_group(group_id, "Services")
    assert layout.groups[group_id]["name"] == "Services"
    assert layout.move("parent", group_id, -1, ["child-a", group_id], {"child-a", "child-b"})
    assert layout.ordered("parent", ["child-a"]) == ("grp:1234abcd", "child-a")

    assert layout.delete_group(group_id)
    assert group_id not in layout.groups and group_id not in layout.orders["parent"]
    assert layout.container_of("child-b") is None  # the member returns to its default container


def test_move_is_bounded_and_changes_only_the_requested_sibling_list() -> None:
    layout = TreeLayout(
        orders={
            "": ["root-a", "root-b", "child-a"],
            "root-a": ["ghost", "child-a", "child-b"],
        },
    )

    active = {"root-a", "root-b", "child-a", "child-b"}
    assert not layout.move(None, "root-a", -1, ["root-a", "root-b"], active)
    assert layout.move("root-a", "child-a", 1, ["child-a", "child-b"], active)
    assert not layout.move("root-a", "child-a", 1, ["child-a", "child-b"], active)
    assert layout.orders == {
        "": ["root-a", "root-b"],
        "root-a": ["child-b", "child-a"],
    }


def test_corrupt_or_unknown_layout_is_ignored_without_being_overwritten(tmp_path) -> None:
    path = tmp_path / "tree-layout.json"
    original = json.dumps({"version": 99, "orders": {}, "separators": {}})
    path.write_text(original, encoding="utf-8")

    layout, warning = TreeLayout.load(path)

    assert layout == TreeLayout()
    assert warning == "tree layout ignored: unsupported or missing version"
    assert path.read_text(encoding="utf-8") == original


# ---- folding an agent's children -------------------------------------------------------------


def _family(statuses: dict[str, str] | None = None) -> StateProjection:
    """root -> (a -> a1, b), plus an unrelated other."""
    parents = {"a": "root", "a1": "a", "b": "root"}
    people = {"root": _participant("root", name="root"), "other": _participant("other")}
    for pid, parent in parents.items():
        people[pid] = _participant(pid, parent_id=parent, name=pid)
    for pid, status in (statuses or {}).items():
        people[pid] = Participant.from_wire({**people[pid].to_wire(), "status": status})
    return StateProjection(
        cursor=EventCursor("stream", 1),
        participants=MappingProxyType(people),
        operations=MappingProxyType({}),
        jobs=MappingProxyType({}),
        providers=MappingProxyType({}),
        workspaces=MappingProxyType({}),
    )


def _flatten(nodes) -> list[str]:
    return [item for node in nodes for item in (node["id"], *_flatten(node["children"]))]


def test_a_folded_participant_hides_every_descendant_and_counts_them() -> None:
    layout = TreeLayout(folded={"root"})
    forest = tree_for_projection(_family(), layout=layout)

    assert _flatten(forest) == ["root", "other"]
    root = forest[0]
    assert root["hidden_count"] == 3  # a, a1 and b: every level, not just the children
    assert sorted(root["hidden_ids"]) == ["a", "a1", "b"]
    assert root["hidden_status"] is None and root["children"] == []


def test_folding_an_inner_agent_leaves_the_rest_of_the_tree_alone() -> None:
    forest = tree_for_projection(_family(), layout=TreeLayout(folded={"a"}))
    assert _flatten(forest) == ["root", "a", "b", "other"]
    assert forest[0]["children"][0]["hidden_count"] == 1


def test_a_fold_shows_the_worst_state_it_hides() -> None:
    awaiting = tree_for_projection(
        _family({"a1": "awaiting_input", "b": "working"}), layout=TreeLayout(folded={"root"})
    )
    assert awaiting[0]["hidden_status"] == "awaiting_input"
    working = tree_for_projection(_family({"b": "working"}), layout=TreeLayout(folded={"root"}))
    assert working[0]["hidden_status"] == "working"


def test_a_participant_with_nothing_below_it_has_nothing_to_fold() -> None:
    forest = tree_for_projection(_family(), layout=TreeLayout(folded={"other", "b"}))
    assert "hidden_count" not in forest[1] and _flatten(forest) == _flatten(
        tree_for_projection(_family())
    )


def test_a_fold_counts_what_a_folded_group_below_it_already_hides() -> None:
    layout = TreeLayout(
        orders={"root": ["grp:1234abcd"], "grp:1234abcd": ["a", "b"]},
        groups={"grp:1234abcd": {"name": "Later", "collapsed": True}},
        folded={"root"},
    )
    forest = tree_for_projection(_family(), layout=layout)
    assert forest[0]["hidden_count"] == 3  # the group's agents are still below root


def test_folds_are_saved_only_while_there_are_any_and_forgotten_when_the_agent_is_gone(
    tmp_path,
) -> None:
    path = tmp_path / "tree-layout.json"
    layout = TreeLayout()
    layout.save(path)
    assert "folded" not in json.loads(path.read_text())  # files stay as older Régies wrote them

    assert layout.toggle_fold("root") is True and layout.toggle_fold("a") is True
    layout.save(path)
    loaded, warning = TreeLayout.load(path)
    assert warning is None and loaded.folded == {"root", "a"}

    loaded.prune_folded(["root", "other"])
    assert loaded.folded == {"root"}
    assert loaded.toggle_fold("root") is False and loaded.folded == set()


def test_a_corrupt_folded_list_discards_the_layout_without_overwriting_it(tmp_path) -> None:
    path = tmp_path / "tree-layout.json"
    original = json.dumps({"version": 1, "orders": {}, "separators": {}, "folded": [1]})
    path.write_text(original, encoding="utf-8")

    layout, warning = TreeLayout.load(path)

    assert layout == TreeLayout() and warning is not None and "folded" in warning
    assert path.read_text(encoding="utf-8") == original


def test_an_outer_fold_counts_and_summarises_what_an_inner_fold_already_hides() -> None:
    forest = tree_for_projection(
        _family({"a1": "awaiting_input"}), layout=TreeLayout(folded={"a", "root"})
    )
    root = forest[0]
    assert root["hidden_count"] == 3 and sorted(root["hidden_ids"]) == ["a", "a1", "b"]
    assert root["hidden_status"] == "awaiting_input"  # the inner fold's trouble is not lost


def test_a_fold_counts_hidden_agents_by_state_worst_first_each_agent_once() -> None:
    from regie.marks import MarkKind, RowMark

    statuses = {"a": "working", "a1": "awaiting_input", "b": "dead"}
    forest = tree_for_projection(_family(statuses), layout=TreeLayout(folded={"root"}))
    assert forest[0]["hidden_states"] == {"dead": 1, "awaiting_input": 1, "working": 1}

    # A blocked send beside a working turn counts once, as the thing that needs the human.
    marks = {"a": RowMark(MarkKind.BLOCKED, "op", "⊘", "$warning", "blocked · busy")}
    marked = tree_for_projection(
        _family({"a": "working"}), layout=TreeLayout(folded={"root"}), marks=marks
    )
    assert marked[0]["hidden_states"] == {"awaiting_input": 1}

    calm = tree_for_projection(_family(), layout=TreeLayout(folded={"root"}))
    assert calm[0]["hidden_states"] == {}


def test_a_collapsed_group_counts_and_shows_through_a_folded_parent_inside_it() -> None:
    def section(folded: set[str]) -> dict:
        layout = TreeLayout(
            orders={"root": ["grp:1234abcd"], "grp:1234abcd": ["a", "b"]},
            groups={"grp:1234abcd": {"name": "Later", "collapsed": True}},
            folded=folded,
        )
        return tree_for_projection(_family({"a1": "awaiting_input"}), layout=layout)[0]["children"][
            0
        ]

    open_parent, folded_parent = section(set()), section({"a"})
    for heading in (open_parent, folded_parent):
        assert heading["count"] == 3
        assert sorted(heading["folded"]) == ["a", "a1", "b"]  # the hidden child is still killed
        assert heading["folded_status"] == "awaiting_input"


def test_a_folded_parent_shows_through_a_collapsed_group_whose_child_is_folded() -> None:
    layout = TreeLayout(
        orders={"root": ["grp:1234abcd"], "grp:1234abcd": ["a", "b"]},
        groups={"grp:1234abcd": {"name": "Later", "collapsed": True}},
        folded={"a", "root"},
    )
    root = tree_for_projection(_family({"a1": "awaiting_input"}), layout=layout)[0]
    assert root["hidden_count"] == 3 and sorted(root["hidden_ids"]) == ["a", "a1", "b"]
    assert root["hidden_status"] == "awaiting_input"


# ---- program panes in the same tree -----------------------------------------------------------


def _program(pane: str, command: str, **extra: object) -> dict:
    return {"pane": pane, "command": command, "cwd": "/workspace", **extra}


def test_program_panes_are_roots_ordered_with_the_agents_by_the_layout() -> None:
    programs = [_program("%9", "nvim", name="editor", glyph="✎"), _program("%3", "lazygit")]
    forest = tree_for_projection(_family(), programs=programs)
    assert [node["id"] for node in forest] == ["root", "other", "%9", "%3"]
    editor, runner = forest[2], forest[3]
    assert editor["kind"] == "program" and editor["name"] == "editor"
    assert editor["glyph"] == "✎" and editor["tmux_pane"] == "%9"
    assert editor["addressable"] is False and editor["children"] == []
    assert runner["name"] == "lazygit" and "glyph" not in runner  # command is the fallback name

    layout = TreeLayout(orders={"": ["%3", "root", "%9", "other"]})
    forest = tree_for_projection(_family(), layout=layout, programs=programs)
    assert [node["id"] for node in forest] == ["%3", "root", "%9", "other"]


def test_a_group_heads_and_folds_its_program_pane_members() -> None:
    programs = [_program("%9", "nvim"), _program("%3", "lazygit")]
    orders = {"": ["root", "other", "grp:1234abcd"], "grp:1234abcd": ["%9", "%3"]}
    layout = TreeLayout(orders=orders, groups={"grp:1234abcd": {"name": "Tools"}})
    forest = tree_for_projection(_family(), layout=layout, programs=programs)
    assert [node["id"] for node in forest] == ["root", "other", "grp:1234abcd"]
    heading = forest[2]
    assert heading["count"] == 2  # the group counts program leaves like agents
    assert [child["id"] for child in heading["children"]] == ["%9", "%3"]

    collapsed = TreeLayout(
        orders=orders,
        groups={"grp:1234abcd": {"name": "Tools", "collapsed": True}},
    )
    forest = tree_for_projection(_family(), layout=collapsed, programs=programs)
    assert [node["id"] for node in forest] == ["root", "other", "grp:1234abcd"]
    heading = forest[2]
    assert heading["count"] == 2
    assert heading["folded"] == ["%9", "%3"]
    assert heading["folded_status"] is None  # idle programs show no status through the fold
    assert heading["children"] == []
