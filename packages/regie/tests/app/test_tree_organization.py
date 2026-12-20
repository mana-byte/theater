"""Tree organization in the UI: reordering, separators, folding and heavy rails."""

from __future__ import annotations

from dataclasses import replace
from pathlib import Path
from types import MappingProxyType

import pytest
from regie.contracts import UnmanagedPane
from regie.paths import RegiePaths
from regie.render.glyphs import separator_label
from regie.tree_layout import TreeLayout
from regie.ui_constants import REGIE_TREE_SEPARATOR_STYLE as SEPARATOR_STYLE
from regie.widgets import ParticipantTree
from regie.widgets.command_bar import CommandBar
from regie.widgets.name_editor import NameEditor
from regie.widgets.separator import SeparatorRow
from textual.geometry import Offset
from textual.pilot import Pilot
from textual.widgets import Input, Static

from packages.regie.tests.support.app_fakes import build_app, make_participant, make_projection
from packages.regie.tests.support.waiting import press_until, wait_until


async def _open_group_menu(pilot: Pilot, tree: ParticipantTree) -> None:
    """Press g and wait for the group list to unfold on its first choice."""
    await pilot.press("g")
    await wait_until(pilot, lambda: ("m", "group/new") in tree._key_widgets)


async def _pick_group_choice(pilot: Pilot, tree: ParticipantTree, choice: str) -> None:
    """Pick a choice of the open group list: a group id, 'new', or 'none'."""
    tree.select_key(("m", f"group/{choice}"))
    await pilot.press("enter")


async def test_jk_reorders_roots_and_stays_out_of_the_usage_footer(tmp_path: Path) -> None:
    path = tmp_path / "tree-layout.json"
    app, _client, _presentation = build_app(tree_layout_path=path)

    async with app.run_test() as pilot:
        tree = app.query_one(ParticipantTree)
        await wait_until(pilot, lambda: len(tree.participant_ids) == 2)
        tree.select("participant-1")
        await pilot.press("shift+j")
        await wait_until(
            pilot,
            lambda: tree.participant_ids == ("participant-2", "participant-1"),
        )
        assert tree.selected_key == ("p", "participant-1")

        await press_until(pilot, "j", lambda: app._usage_panel.in_footer)
        await pilot.press("shift+k", "minus")
        assert tree.participant_ids == ("participant-2", "participant-1")
        assert not app.query(NameEditor)


async def test_jk_on_a_child_stays_within_its_parent(tmp_path: Path) -> None:
    root = make_participant("participant-1", name="root")
    first = make_participant("participant-2", name="first", parent_id=root.participant_id)
    second = make_participant("participant-3", name="second", parent_id=root.participant_id)
    other = make_participant("participant-4", name="other")
    projection = replace(
        make_projection(),
        participants=MappingProxyType(
            {item.participant_id: item for item in (root, first, second, other)}
        ),
    )
    app, _client, _presentation = build_app(
        tree_layout_path=tmp_path / "tree-layout.json",
        projection=projection,
    )

    async with app.run_test() as pilot:
        tree = app.query_one(ParticipantTree)
        await wait_until(pilot, lambda: len(tree.participant_ids) == 4)
        tree.select(second.participant_id)
        await pilot.press("shift+k")
        await wait_until(
            pilot,
            lambda: (
                tree.participant_ids
                == (
                    root.participant_id,
                    second.participant_id,
                    first.participant_id,
                    other.participant_id,
                )
            ),
        )
        assert tree.selected_key == ("p", second.participant_id)


async def test_group_menu_creates_a_group_holding_the_row_then_persists_across_reload(
    tmp_path: Path,
) -> None:
    path = tmp_path / "tree-layout.json"
    app, _client, _presentation = build_app(tree_layout_path=path)

    async with app.run_test() as pilot:
        tree = app.query_one(ParticipantTree)
        await wait_until(pilot, lambda: len(tree.participant_ids) == 2)
        bar = app.query_one(CommandBar)
        tree.select("participant-2")
        await _open_group_menu(pilot, tree)
        await _pick_group_choice(pilot, tree, "new")
        # The bar opens under the tree; Esc leaves without creating anything.
        await wait_until(pilot, lambda: bar.is_open)
        assert not path.exists()
        await pilot.press("escape")
        await wait_until(pilot, lambda: not bar.is_open)
        assert not app._tree_layout.groups

        tree.select("participant-2")
        await _open_group_menu(pilot, tree)
        await _pick_group_choice(pilot, tree, "new")
        await wait_until(pilot, lambda: bar.is_open)
        await pilot.press(*"Backend", "enter")
        await wait_until(pilot, path.exists)
        await wait_until(pilot, lambda: not bar.is_open)
        # The heading stands where the row was, holding it as its only member.
        group_key = next(key for key in tree.selectable_keys if key[0] == "s")
        widget = tree._key_widgets[group_key]
        assert isinstance(widget, SeparatorRow)
        assert "BACKEND" in str(widget.render())
        nodes = {key: node for _, node, key, _, _ in tree.tree_lines}
        assert [child["id"] for child in nodes[group_key]["children"]] == ["participant-2"]

        assert widget.size.height == 3
        label = widget._render_label()
        # The heading has its own theme slot, unlike every other tree glyph.
        assert any(
            label.plain[span.start : span.end] == "BACKEND" and span.style == SEPARATOR_STYLE
            for span in label.spans
        )
        await wait_until(pilot, lambda: "BACKEND · 1" in widget.render_line(1).text)

        renamed = "Backend services"
        tree.select_key(group_key)
        await pilot.press("r")
        await wait_until(pilot, lambda: bool(widget.query(NameEditor)))
        await pilot.press(*renamed, "enter")  # the editor opens with the name selected
        await wait_until(pilot, lambda: renamed.upper() in widget.render_line(1).text)

    loaded, warning = TreeLayout.load(path)
    assert warning is None
    assert loaded.groups[group_key[1]] == {"name": renamed}

    fresh, _client, _presentation = build_app(tree_layout_path=path)
    async with fresh.run_test() as pilot:
        tree = fresh.query_one(ParticipantTree)
        await wait_until(pilot, lambda: group_key in tree.selectable_keys)


async def test_group_actions_do_not_control_participants_and_x_deletes(tmp_path: Path) -> None:
    path = RegiePaths(tmp_path).tree_layout_path
    group_id = "grp:1234abcd"
    TreeLayout(
        orders={"": [group_id], group_id: ["participant-1", "participant-2"]},
        groups={group_id: {"name": "Backend"}},
    ).save(path)
    app, client, presentation = build_app(tree_layout_path=path)

    async with app.run_test() as pilot:
        tree = app.query_one(ParticipantTree)
        group_key = ("s", group_id)
        await wait_until(pilot, lambda: group_key in tree.selectable_keys)
        tree.select_key(group_key)
        notes: list[str] = []
        app.notify = lambda message, **_kwargs: notes.append(str(message))  # type: ignore[method-assign]
        await pilot.press("h", "l", "shift+h", "shift+l")  # Enter folds; tested separately
        await pilot.pause()
        assert notes == []  # staging or opening a trajectory on a heading is silently a no-op
        await pilot.press("s", "i", "f")
        await pilot.pause()
        assert client.controls.requests == []
        assert client.participants.terminated == []
        assert presentation.staged == []

        await pilot.press("x")  # an open group goes alone: its agents stay
        await wait_until(pilot, lambda: group_key not in tree.selectable_keys)
        assert client.participants.terminated == []
        # The members return to their default container: the root.
        await wait_until(pilot, lambda: len(tree.participant_ids) == 2)

    loaded, warning = TreeLayout.load(path)
    assert warning is None
    assert group_id not in loaded.groups


async def test_a_group_counts_its_members_and_enter_folds_it(tmp_path: Path) -> None:
    path = RegiePaths(tmp_path).tree_layout_path
    group_id = "grp:1234abcd"
    TreeLayout(
        orders={"": [group_id], group_id: ["participant-1", "participant-2"]},
        groups={group_id: {"name": "Backend"}},
    ).save(path)
    app, _client, _presentation = build_app(tree_layout_path=path)

    async with app.run_test() as pilot:
        tree = app.query_one(ParticipantTree)
        key = ("s", group_id)
        await wait_until(pilot, lambda: key in tree.selectable_keys)

        def heading() -> str:  # empty until the row is laid out, so wait on it
            return tree._key_widgets[key].render_line(1).text

        await wait_until(pilot, lambda: "▾ BACKEND · 2" in heading())
        tree.select_key(key)
        await pilot.press("enter")
        await wait_until(pilot, lambda: tree.participant_ids == ())
        await wait_until(pilot, lambda: "▸ BACKEND · 2" in heading())
        assert tree.selected_key == key

        # A click anywhere on the heading but its name folds too; a click on the name renames.
        row = tree._key_widgets[key]
        await pilot.click(row, offset=Offset(row.gutter.left + 30, 0))
        await wait_until(pilot, lambda: "▾ BACKEND · 2" in heading())
        name_at = heading().index("BACKEND")
        await pilot.click(row, offset=Offset(row.gutter.left + name_at, 1))
        await wait_until(pilot, lambda: bool(app.query(NameEditor)))
        assert "▾" in heading()
        await pilot.press("escape")
        await pilot.click(row, offset=Offset(row.gutter.left + 30, 2))  # fold again to persist
        await wait_until(pilot, lambda: "▸ BACKEND · 2" in heading())

    assert TreeLayout.load(path)[0].groups[group_id] == {
        "name": "Backend",
        "collapsed": True,
    }
    reopened, _client, _presentation = build_app(tree_layout_path=path)
    async with reopened.run_test() as pilot:
        tree = reopened.query_one(ParticipantTree)
        await wait_until(pilot, lambda: ("s", group_id) in tree.selectable_keys)
        assert tree.participant_ids == ()  # the fold survives a restart


async def test_a_fold_hiding_the_staged_agent_carries_its_stage_bar(tmp_path: Path) -> None:
    path = RegiePaths(tmp_path).tree_layout_path
    group_id = "grp:1234abcd"
    TreeLayout(
        orders={"": [group_id], group_id: ["participant-1", "participant-2"]},
        groups={group_id: {"name": "Backend"}},
    ).save(path)
    app, _client, presentation = build_app(tree_layout_path=path)

    async with app.run_test() as pilot:
        tree = app.query_one(ParticipantTree)
        key = ("s", group_id)
        await wait_until(pilot, lambda: key in tree.selectable_keys)
        tree.select("participant-1")
        await pilot.press("enter")
        await wait_until(pilot, lambda: bool(presentation.staged))

        def bar() -> str:
            return tree._key_widgets[key].render_line(1).text[:1]

        assert bar() != "▌"  # open: the agent's own row shows the bar
        tree.select_key(key)
        await pilot.press("enter")
        await wait_until(pilot, lambda: tree.participant_ids == ())
        await wait_until(pilot, lambda: bar() == "▌")
        await pilot.press("enter")
        await wait_until(pilot, lambda: bar() != "▌")


async def test_x_on_a_folded_group_kills_the_agents_it_hides(tmp_path: Path) -> None:
    path = RegiePaths(tmp_path).tree_layout_path
    group_id = "grp:1234abcd"
    TreeLayout(
        orders={"": ["participant-1", group_id], group_id: ["participant-2"]},
        groups={group_id: {"name": "Backend", "collapsed": True}},
    ).save(path)
    app, client, _presentation = build_app(tree_layout_path=path)

    async with app.run_test() as pilot:
        tree = app.query_one(ParticipantTree)
        key = ("s", group_id)
        await wait_until(pilot, lambda: key in tree.selectable_keys)
        tree.select_key(key)
        await pilot.press("x")
        await wait_until(pilot, lambda: key not in tree.selectable_keys)
        await wait_until(pilot, lambda: client.participants.terminated == ["participant-2"])
    # Only the folded group goes: the agent above the heading is untouched.
    assert group_id not in TreeLayout.load(path)[0].groups


@pytest.mark.parametrize(
    ("statuses", "glyph"),
    [
        (("idle", "idle"), None),
        (("working", "idle"), "spinner"),
        (("working", "awaiting_input"), "!"),
        (("working", "dead"), "✗"),
        (("dead", "awaiting_input"), "!"),
    ],
)
def test_a_folded_heading_shows_the_strongest_status_it_hides(statuses, glyph) -> None:
    from regie.motions.spinner import spinner_frame
    from regie.tree import tree_for_projection

    group_id = "grp:1234abcd"
    agents = [
        make_participant(f"participant-{index}", name=f"a{index}", status=status)
        for index, status in enumerate(statuses)
    ]
    projection = replace(
        make_projection(),
        participants=MappingProxyType({agent.participant_id: agent for agent in agents}),
    )
    members = [agent.participant_id for agent in agents]

    def heading(collapsed: bool) -> str:
        record = {"name": "Backend", **({"collapsed": True} if collapsed else {})}
        layout = TreeLayout(orders={"": [group_id], group_id: members}, groups={group_id: record})
        node = tree_for_projection(projection, layout=layout)[0]
        return separator_label(
            "Backend", "├── ", count=2, collapsed=collapsed, status=node.get("folded_status")
        ).plain.splitlines()[1]

    marker = {None: "▸", "spinner": spinner_frame(0), "!": "!", "✗": "✗"}[
        glyph
    ]  # replaces the chevron
    assert heading(collapsed=True) == f"├── {marker} BACKEND · 2"
    assert heading(collapsed=False) == "├── ▾ BACKEND · 2"  # open: the agents show themselves


async def test_a_hovered_or_selected_group_draws_heavy_rails_to_what_it_can_fold(
    tmp_path: Path,
) -> None:
    path = RegiePaths(tmp_path).tree_layout_path
    group_id = "grp:1234abcd"
    TreeLayout(
        orders={"": ["participant-1", group_id], group_id: ["participant-2"]},
        groups={group_id: {"name": "Backend"}},
    ).save(path)
    app, _client, _presentation = build_app(tree_layout_path=path)

    async with app.run_test() as pilot:
        tree = app.query_one(ParticipantTree)
        key = ("s", group_id)
        await wait_until(pilot, lambda: key in tree.selectable_keys)
        above, heading, member = (
            tree._key_widgets[k] for k in (("p", "participant-1"), key, ("p", "participant-2"))
        )

        def lines() -> tuple[str, str, str]:
            return tuple(w.render_line(1).text for w in (above, heading, member))  # type: ignore[return-value]

        tree.select_key(("p", "participant-1"))
        await wait_until(pilot, lambda: lines()[1].startswith("├── "))
        light_above, _, light_member = lines()
        assert light_above.startswith("├── ")
        assert "└── " in light_member and "┗━━" not in light_member

        await pilot.hover(heading)
        await wait_until(pilot, lambda: lines()[1].startswith("┝━━ "))
        hover_above, _, hover_member = lines()
        assert hover_above.startswith("├── ")  # the row above is no part of the group
        assert "┗━━ " in hover_member  # the member's rail runs heavy from the heading

        tree.select_key(key)
        await wait_until(pilot, lambda: lines()[1].startswith("┝━━ "))

        # An await route pulsing along its branch takes over from the highlight.
        member.set_overlay({(1, 0): (">", "$warning")})
        await wait_until(pilot, lambda: lines()[2].startswith(">"))


async def test_jk_reorders_a_program_row_with_the_root_agents(tmp_path: Path) -> None:
    path = tmp_path / "tree-layout.json"
    app, _client, presentation = build_app(tree_layout_path=path)
    presentation.unmanaged = (UnmanagedPane("%9", "nvim", "/workspace"),)

    async with app.run_test() as pilot:
        tree = app.query_one(ParticipantTree)
        await wait_until(pilot, lambda: ("u", "%9") in tree.selectable_keys)
        tree.select_key(("u", "%9"))
        await pilot.press("shift+k")
        await wait_until(
            pilot,
            lambda: (
                [key for key in tree.selectable_keys if key[0] in {"p", "u"}]
                == [("p", "participant-1"), ("u", "%9"), ("p", "participant-2")]
            ),
        )
        assert tree.selected_key == ("u", "%9")

    loaded, warning = TreeLayout.load(path)
    assert warning is None
    assert loaded.orders[""] == ["participant-1", "%9", "participant-2"]


async def test_group_menu_files_a_program_row_under_a_group_and_folds_it(
    tmp_path: Path,
) -> None:
    path = tmp_path / "tree-layout.json"
    app, _client, presentation = build_app(tree_layout_path=path)
    presentation.unmanaged = (UnmanagedPane("%9", "nvim", "/workspace"),)

    async with app.run_test() as pilot:
        tree = app.query_one(ParticipantTree)
        bar = app.query_one(CommandBar)
        await wait_until(pilot, lambda: ("u", "%9") in tree.selectable_keys)
        tree.select_key(("u", "%9"))
        await _open_group_menu(pilot, tree)
        await _pick_group_choice(pilot, tree, "new")
        await wait_until(pilot, lambda: bar.is_open)
        await pilot.press(*"Tools", "enter")
        await wait_until(pilot, path.exists)
        await wait_until(pilot, lambda: not bar.is_open)
        group_key = next(key for key in tree.selectable_keys if key[0] == "s")
        nodes = {key: node for _, node, key, _, _ in tree.tree_lines}
        assert nodes[group_key]["count"] == 1  # the heading counts the program row
        assert [child["id"] for child in nodes[group_key]["children"]] == ["%9"]

        tree.select_key(group_key)
        await pilot.press("enter")  # fold the group: the program row hides with it
        await wait_until(pilot, lambda: ("u", "%9") not in tree.selectable_keys)
        await pilot.press("enter")
        await wait_until(pilot, lambda: ("u", "%9") in tree.selectable_keys)

    loaded, warning = TreeLayout.load(path)
    assert warning is None
    assert loaded.groups[group_key[1]] == {"name": "Tools"}
    assert loaded.orders[group_key[1]] == ["%9"]


async def test_x_on_a_folded_group_spares_the_program_panes_it_hides(
    tmp_path: Path,
) -> None:
    path = RegiePaths(tmp_path).tree_layout_path
    group_id = "grp:1234abcd"
    TreeLayout(
        orders={"": ["participant-1", group_id], group_id: ["participant-2", "%9"]},
        groups={group_id: {"name": "Backend", "collapsed": True}},
    ).save(path)
    app, client, presentation = build_app(tree_layout_path=path)
    presentation.unmanaged = (UnmanagedPane("%9", "nvim", "/workspace"),)

    async with app.run_test() as pilot:
        tree = app.query_one(ParticipantTree)
        key = ("s", group_id)
        await wait_until(pilot, lambda: key in tree.selectable_keys)
        # The collapsed group hides the agent and the program pane below it.
        assert ("p", "participant-2") not in tree.selectable_keys
        assert ("u", "%9") not in tree.selectable_keys
        tree.select_key(key)
        await pilot.press("x")
        await wait_until(pilot, lambda: client.participants.terminated == ["participant-2"])
        await wait_until(pilot, lambda: key not in tree.selectable_keys)
        assert ("u", "%9") in tree.selectable_keys  # the pane reappears with its group gone

    assert presentation.killed_programs == []  # left running: no local kill either


async def test_group_menu_files_a_row_into_an_existing_group_without_typing(
    tmp_path: Path,
) -> None:
    path = tmp_path / "tree-layout.json"
    app, _client, _presentation = build_app(tree_layout_path=path)

    async with app.run_test() as pilot:
        tree = app.query_one(ParticipantTree)
        bar = app.query_one(CommandBar)
        await wait_until(pilot, lambda: len(tree.participant_ids) == 2)
        tree.select("participant-1")
        await _open_group_menu(pilot, tree)
        await _pick_group_choice(pilot, tree, "new")
        await wait_until(pilot, lambda: bar.is_open)
        await pilot.press(*"Backend", "enter")
        await wait_until(pilot, lambda: not bar.is_open)
        group_id = next(iter(app._tree_layout.groups))

        # participant-2 is still a root row; picking the group from the list files it.
        tree.select("participant-2")
        await _open_group_menu(pilot, tree)
        choice = next(item for item in app._menu_items() if item.id == "group").choices.items[1]
        assert choice.id == group_id and choice.help == "1 agent"  # what the list shows
        await _pick_group_choice(pilot, tree, group_id)
        await wait_until(pilot, lambda: app._tree_layout.container_of("participant-2") == group_id)
        nodes = {key: node for _, node, key, _, _ in tree.tree_lines}
        assert sorted(child["id"] for child in nodes[("s", group_id)]["children"]) == [
            "participant-1",
            "participant-2",
        ]
        assert nodes[("s", group_id)]["count"] == 2

    loaded, warning = TreeLayout.load(path)
    assert warning is None
    assert loaded.orders[group_id] == ["participant-1", "participant-2"]
    assert loaded.orders[""] == [group_id]


async def test_shift_jk_stays_inside_a_group_and_no_group_ungroups(
    tmp_path: Path,
) -> None:
    path = RegiePaths(tmp_path).tree_layout_path
    group_id = "grp:1234abcd"
    TreeLayout(
        orders={"": [group_id], group_id: ["participant-1", "participant-2"]},
        groups={group_id: {"name": "Backend"}},
    ).save(path)
    app, _client, _presentation = build_app(tree_layout_path=path)

    async with app.run_test() as pilot:
        tree = app.query_one(ParticipantTree)
        key = ("s", group_id)
        await wait_until(pilot, lambda: key in tree.selectable_keys)

        tree.select_key(("p", "participant-1"))
        await pilot.press("shift+k")  # bounded at the top of the group: no eject
        await pilot.pause()
        assert app._tree_layout.orders[group_id] == ["participant-1", "participant-2"]

        tree.select_key(("p", "participant-2"))
        await pilot.press("shift+k")  # reordering inside the group still works
        await wait_until(
            pilot, lambda: app._tree_layout.orders[group_id] == ["participant-2", "participant-1"]
        )

        tree.select_key(("p", "participant-2"))
        await _open_group_menu(pilot, tree)
        await _pick_group_choice(pilot, tree, "none")  # back to the default container
        await wait_until(pilot, lambda: app._tree_layout.container_of("participant-2") is None)
        nodes = {key: node for _, node, key, _, _ in tree.tree_lines}
        assert [child["id"] for child in nodes[key]["children"]] == ["participant-1"]


async def test_a_group_files_inside_another_and_the_list_hides_cycles(tmp_path: Path) -> None:
    path = RegiePaths(tmp_path).tree_layout_path
    outer, inner = "grp:aaaa0000", "grp:bbbb0000"
    TreeLayout(
        orders={"": [outer, inner], outer: ["participant-1"], inner: ["participant-2"]},
        groups={outer: {"name": "Outer"}, inner: {"name": "Inner"}},
    ).save(path)
    app, _client, _presentation = build_app(tree_layout_path=path)

    async with app.run_test() as pilot:
        tree = app.query_one(ParticipantTree)
        await wait_until(pilot, lambda: ("s", inner) in tree.selectable_keys)

        tree.select_key(("s", inner))
        await _open_group_menu(pilot, tree)
        await _pick_group_choice(pilot, tree, outer)
        await wait_until(pilot, lambda: app._tree_layout.container_of(inner) == outer)
        nodes = {key: node for _, node, key, _, _ in tree.tree_lines}
        assert [child["id"] for child in nodes[("s", outer)]["children"]] == [
            "participant-1",
            inner,
        ]

        # Filing Outer into its own descendant is impossible: the list hides both.
        tree.select_key(("s", outer))
        await _open_group_menu(pilot, tree)
        assert ("m", f"group/{inner}") not in tree._key_widgets
        assert ("m", f"group/{outer}") not in tree._key_widgets
        await pilot.press("escape")


async def test_group_bar_suggests_names_and_tab_completes_them(tmp_path: Path) -> None:
    path = RegiePaths(tmp_path).tree_layout_path
    backend, ops = "grp:aaaa0000", "grp:bbbb0000"
    TreeLayout(
        orders={"": [backend, ops], backend: ["participant-2"], ops: []},
        groups={backend: {"name": "Backend"}, ops: {"name": "Ops"}},
    ).save(path)
    app, _client, _presentation = build_app(tree_layout_path=path)

    async with app.run_test() as pilot:
        tree = app.query_one(ParticipantTree)
        bar = app.query_one(CommandBar)
        await wait_until(pilot, lambda: ("p", "participant-1") in tree.selectable_keys)
        field = lambda: bar.query_one("#command-bar-input", Input)  # noqa: E731
        suggestions = lambda: str(bar.query_one("#command-bar-suggestions", Static).render())  # noqa: E731

        tree.select("participant-1")
        await _open_group_menu(pilot, tree)
        await _pick_group_choice(pilot, tree, "new")
        await wait_until(pilot, lambda: bar.is_open)
        # An empty field lists every group; typing narrows the suggestions.
        await wait_until(pilot, lambda: "Backend" in suggestions() and "Ops" in suggestions())
        await pilot.press("b")
        await wait_until(pilot, lambda: "Backend" in suggestions() and "Ops" not in suggestions())

        await pilot.press("tab")  # completes to the first match
        await wait_until(pilot, lambda: field().value == "Backend")
        await pilot.press("enter")
        await wait_until(pilot, lambda: not bar.is_open)
        assert app._tree_layout.container_of("participant-1") == backend
        nodes = {key: node for _, node, key, _, _ in tree.tree_lines}
        assert [child["id"] for child in nodes[("s", backend)]["children"]] == [
            "participant-2",
            "participant-1",
        ]

        # Tab cycles through all candidates when the field is empty.
        tree.select_key(("s", ops))
        await _open_group_menu(pilot, tree)
        await _pick_group_choice(pilot, tree, "new")
        await wait_until(pilot, lambda: bar.is_open)
        await pilot.press("tab")
        await wait_until(pilot, lambda: field().value == "Backend")
        await pilot.press("tab")
        await wait_until(pilot, lambda: field().value == "Ops")
        await pilot.press("escape")
