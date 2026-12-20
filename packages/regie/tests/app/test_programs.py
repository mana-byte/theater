"""Program rows: configured programs, launching, local kill, and session-local aliases."""

from __future__ import annotations

from pathlib import Path

import pytest
from regie.contracts import ProgramSpec, UnmanagedPane
from regie.widgets import ParticipantTree
from regie.widgets.command_bar import CommandBar

from packages.regie.tests.support.app_fakes import build_app
from packages.regie.tests.support.waiting import wait_until

EXPECTED_CWD = str(Path("~/proj").expanduser())


@pytest.mark.asyncio
async def test_the_menu_lists_configured_programs_then_the_manual_leaf() -> None:
    app, _client, _presentation = build_app(
        programs=(
            ProgramSpec(name="editor", argv=("nvim",), glyph="✎"),
            ProgramSpec(name="cluster", argv=("k9s", "--namespace", "dev"), glyph="☸"),
        )
    )

    async with app.run_test() as pilot:
        await pilot.pause()
        items = app._menu_items()

    assert [item.id for item in items][:2] == ["spawn", "programs"]
    programs = items[1]
    assert programs.title == "Programs"
    assert programs.choices is not None
    choices = programs.choices.items
    assert [choice.id for choice in choices] == ["editor", "cluster", "manual"]
    assert [choice.glyph for choice in choices] == ["✎", "☸", "$"]
    assert choices[1].help == "k9s --namespace dev"
    assert choices[-1].title == "Run manually"


@pytest.mark.asyncio
async def test_launching_a_configured_program_from_the_list() -> None:
    app, _client, presentation = build_app(
        programs=(ProgramSpec(name="editor", argv=("nvim", "main.py"), glyph="✎", cwd="~/proj"),)
    )

    async with app.run_test() as pilot:
        await pilot.pause()
        app.launch_program(app.settings.programs[0])
        await wait_until(pilot, lambda: bool(presentation.programs))

    argv, cwd = presentation.programs[0]
    assert argv == ("nvim", "main.py")
    assert cwd == EXPECTED_CWD


@pytest.mark.asyncio
async def test_a_running_pane_matched_to_config_shows_its_glyph_and_name() -> None:
    app, _client, presentation = build_app(
        programs=(ProgramSpec(name="editor", argv=("nvim",), glyph="✎"),)
    )
    presentation.unmanaged = (
        UnmanagedPane("%9", "nvim", "/workspace"),
        UnmanagedPane("%10", "zsh", "/workspace"),
    )

    async with app.run_test() as pilot:
        await pilot.pause()
        tree = app.query_one(ParticipantTree)
        nodes = {key: node for _, node, key, _, _ in tree.tree_lines}

    assert nodes[("u", "%9")]["glyph"] == "✎"
    assert nodes[("u", "%9")]["name"] == "editor"
    assert nodes[("u", "%10")].get("glyph") is None  # unmatched: default "$" at render time
    assert nodes[("u", "%10")]["name"] == "zsh"  # unmatched: command as the row name


@pytest.mark.asyncio
async def test_p_opens_the_menu_on_the_first_program_and_x_goes_back() -> None:
    app, _client, _presentation = build_app(
        programs=(ProgramSpec(name="editor", argv=("nvim",), glyph="✎"),)
    )

    async with app.run_test(size=(60, 40)) as pilot:
        await pilot.pause()
        tree = app.query_one(ParticipantTree)
        tree.select("participant-1")

        await pilot.press("p")
        await wait_until(pilot, lambda: tree.selected_key == ("m", "programs/editor"))
        assert tree.menu_return == ("p", "participant-1")

        await pilot.press("x")  # inside the menu x closes it
        await wait_until(pilot, lambda: tree.selected_key == ("p", "participant-1"))
        assert not tree.in_menu


@pytest.mark.asyncio
async def test_launching_a_program_selects_stages_and_focuses_it() -> None:
    app, _client, presentation = build_app(
        programs=(ProgramSpec(name="editor", argv=("nvim",), glyph="✎"),)
    )
    # Discovery already sees the pane the fake launcher will report ("%42").
    presentation.unmanaged = (UnmanagedPane("%42", "nvim", "/workspace"),)

    async with app.run_test() as pilot:
        await pilot.pause()
        app.launch_program(app.settings.programs[0])
        await wait_until(pilot, lambda: bool(presentation.staged))
        await wait_until(pilot, lambda: bool(presentation.focused))
        tree = app.query_one(ParticipantTree)

        assert tree.selected_key == ("u", "%42")
        assert [target.terminal_id for target in presentation.staged] == ["%42"]
        assert [target.terminal_id for target in presentation.focused] == ["%42"]


@pytest.mark.asyncio
async def test_run_program_opens_the_bar_and_launches_the_typed_command() -> None:
    app, _client, presentation = build_app()

    async with app.run_test() as pilot:
        await pilot.pause()
        await app.action_run_program()
        bar = app.query_one(CommandBar)
        await wait_until(pilot, lambda: bar.is_open)
        await pilot.press(*"nvim main.py", "enter")
        await wait_until(pilot, lambda: not bar.is_open)
        await wait_until(pilot, lambda: bool(presentation.programs))

    assert presentation.programs == [(("nvim", "main.py"), str(Path.cwd()))]


@pytest.mark.asyncio
async def test_run_program_surfaces_a_launch_refusal() -> None:
    app, _client, presentation = build_app()
    presentation.program_error = "tmux is not on PATH"

    async with app.run_test() as pilot:
        await pilot.pause()
        await app.action_run_program()
        bar = app.query_one(CommandBar)
        await wait_until(pilot, lambda: bar.is_open)
        await pilot.press(*"nvim", "enter")
        await wait_until(pilot, lambda: not bar.is_open)
        await pilot.pause()

    assert presentation.programs == []


@pytest.mark.asyncio
async def test_kill_on_a_program_row_kills_locally_without_touching_the_daemon() -> None:
    app, client, presentation = build_app()
    presentation.unmanaged = (UnmanagedPane("%9", "zsh", "/workspace/shell"),)

    async with app.run_test() as pilot:
        await pilot.pause()
        tree = app.query_one(ParticipantTree)
        app.select_tree_item(("u", "%9"), "%9")
        assert tree.selected_unmanaged_pane == "%9"

        app.action_kill()
        await wait_until(pilot, lambda: presentation.killed_programs == ["%9"])

    assert client.participants.terminated == []


@pytest.mark.asyncio
async def test_program_rename_keeps_a_session_local_alias() -> None:
    app, _client, presentation = build_app()
    presentation.unmanaged = (UnmanagedPane("%9", "nvim", "/workspace"),)

    async with app.run_test() as pilot:
        await pilot.pause()
        app.select_tree_item(("u", "%9"), "%9")

        app.submit_program_rename("%9", "editor")
        assert app._program_aliases == {"%9": "editor"}
        assert app._program_alias_key("%9") == "%9"

        app.submit_program_rename("%9", "x" * 25)  # over the 24-character bound
        assert app._program_aliases == {"%9": "editor"}
        app.submit_program_rename("%77", "ghost")  # not in the discovery snapshot
        assert app._program_aliases == {"%9": "editor"}
        await pilot.pause()
