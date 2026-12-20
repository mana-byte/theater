"""Inline rename of an agent's live-only alias or a group heading's name in the tree."""

from __future__ import annotations

from textual import events

from regie.app_parts._shared import _AppBase
from regie.widgets import ParticipantTree
from regie.widgets.command_bar import CommandBar
from regie.widgets.name_editor import InlineEditor
from regie.widgets.renameable import RenameableRow


class RenameActions(_AppBase):
    async def action_rename(self) -> None:
        """Open the inline name editor on the selected agent, program, or group heading."""
        if self._usage_panel.in_footer:
            return
        tree = self.query_one(ParticipantTree)
        key = tree.selected_key
        if key is None:
            return
        row = tree._key_widgets.get(key)
        if key[0] not in {"p", "s", "u"} or not isinstance(row, RenameableRow):
            return
        await row.begin_rename()

    def submit_rename(self, participant_id: str, name: str) -> None:
        """Submit one inline rename through the same lane as other actions."""
        self._start_action(self._actions.rename(participant_id, name))

    def submit_program_rename(self, pane_id: str, name: str) -> None:
        """Store a session-local alias for a program row; the daemon never sees it."""
        if self._program_alias_key(pane_id) is None:
            self.notify("that program pane is gone", severity="warning")
            return
        name = name.strip()
        if not name or len(name) > 24:
            self.notify("program names are 1–24 characters", severity="warning")
            return
        self._program_aliases[pane_id] = name
        if (projection := self._state.projection) is not None:
            self._show_projection(projection)

    def on_mouse_down(self, event: events.MouseDown) -> None:
        # Clicks on non-focusable chrome never blur an input, so leave input modes here.
        self._cancel_rename_outside(event.screen_x, event.screen_y)
        bar = self.query_one(CommandBar)
        if bar.is_open and not bar.region.contains(event.screen_x, event.screen_y):
            bar.close()

    def _cancel_rename_outside(self, x: int, y: int) -> None:
        for editor in self.screen.query(InlineEditor):
            if not editor.region.contains(x, y):
                editor.action_cancel()


__all__ = ["RenameActions"]
