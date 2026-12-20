"""Régie-local participant tree organization actions."""

from __future__ import annotations

from regie.app_parts._shared import _AppBase, logger
from regie.tree import participant_groups
from regie.tree_layout import TreeLayout
from regie.widgets import ParticipantTree
from regie.widgets.renameable import RenameableRow
from theater.frontend import StateProjection


class TreeOrganization(_AppBase):
    def _initialize_tree_layout(self) -> None:
        if self._tree_layout_path is None:
            return
        self._tree_layout, warning = TreeLayout.load(self._tree_layout_path)
        if warning is not None:
            logger.warning(warning)
            self.notify(warning, title="tree layout", severity="warning", timeout=10)

    def action_move_tree_row(self, offset: int) -> None:
        if self._usage_panel.in_footer:
            return
        tree = self.query_one(ParticipantTree)
        key = tree.selected_key
        projection = self._state.projection
        if key is None or key[0] not in {"p", "s", "u"} or projection is None:
            return
        context = self._organization_context(key, projection)
        if context is None:
            return
        parent_id, siblings = context
        if not self._tree_layout.move(
            parent_id,
            key[1],
            offset,
            siblings,
            self._active_row_ids(projection),
        ):
            return
        self._save_tree_layout()
        self._show_projection(projection)

    async def action_add_separator(self) -> None:
        """Insert an unnamed heading above the selected row and name it in place."""
        if self._usage_panel.in_footer:
            return
        tree = self.query_one(ParticipantTree)
        key = tree.selected_key
        projection = self._state.projection
        if key is None or key[0] not in {"p", "s", "u"} or projection is None:
            return
        context = self._organization_context(key, projection)
        if context is None:
            return
        parent_id, siblings = context
        separator_id = self._tree_layout.insert_separator(
            parent_id, key[1], "", siblings, self._active_row_ids(projection), pending=True
        )
        self._show_projection(projection)
        tree.select_key(("s", separator_id))
        self.call_after_refresh(self._begin_separator_name, separator_id)

    def _begin_separator_name(self, separator_id: str) -> None:
        row = self.query_one(ParticipantTree)._key_widgets.get(("s", separator_id))
        if isinstance(row, RenameableRow):
            self.run_worker(row.begin_rename(), exclusive=False)
        else:
            self.separator_edit_closed(separator_id, committed=False)

    def separator_edit_closed(self, separator_id: str, *, committed: bool) -> None:
        """An unnamed separator the user left without naming disappears again."""
        if committed or separator_id != self._tree_layout.pending:
            return
        self._tree_layout.discard_pending()
        if (projection := self._state.projection) is not None:
            self._show_projection(projection)

    def rename_separator(self, separator_id: str, name: str) -> None:
        if not self._tree_layout.rename_separator(separator_id, name):
            return
        self._save_tree_layout()
        if (projection := self._state.projection) is not None:
            self._show_projection(projection)

    def toggle_separator(self, separator_id: str) -> None:
        """Fold or unfold one section; the heading keeps the cursor."""
        if not self._tree_layout.toggle_separator(separator_id):
            return
        self._save_tree_layout()
        if (projection := self._state.projection) is not None:
            self._show_projection(projection)
        self.query_one(ParticipantTree).select_key(("s", separator_id))

    def toggle_fold(self, participant_id: str) -> None:
        """Fold or unfold an agent's children; the row keeps the cursor."""
        projection = self._state.projection
        if projection is None or participant_id not in projection.participants:
            return
        has_children = bool(participant_groups(projection).siblings.get(participant_id))
        if not has_children and participant_id not in self._tree_layout.folded:
            return  # nothing to fold, and nothing hidden to bring back
        self._tree_layout.toggle_fold(participant_id)
        self._tree_layout.prune_folded(projection.participants)
        self._save_tree_layout()
        self._show_projection(projection)
        self.query_one(ParticipantTree).select_key(("p", participant_id))

    def action_toggle_fold(self) -> None:
        """Fold the selected row: an agent's children, or a section."""
        if self._usage_panel.in_footer:
            return
        key = self.query_one(ParticipantTree).selected_key
        if key is None:
            return
        if key[0] == "s":
            self.toggle_separator(key[1])
        elif key[0] == "p":
            self.toggle_fold(key[1])

    def _separator_selected(self) -> bool:
        key = self.query_one(ParticipantTree).selected_key
        return key is not None and key[0] == "s"

    def delete_separator(self, separator_id: str) -> None:
        if not self._tree_layout.delete_separator(separator_id):
            return
        self._save_tree_layout()
        if (projection := self._state.projection) is not None:
            self._show_projection(projection)

    def _active_row_ids(self, projection: StateProjection) -> list[str]:
        """Participants plus program pane ids, so stored orders keep both root row kinds."""
        return [*projection.participants, *(pane.pane_id for pane in self._unmanaged or ())]

    def _organization_context(
        self,
        key: tuple[str, str],
        projection: StateProjection,
    ) -> tuple[str | None, list[str]] | None:
        program_panes = [pane.pane_id for pane in self._unmanaged or ()]
        if key[0] == "p":
            participant = projection.participants.get(key[1])
            if participant is None:
                return None
            parent_id = (
                participant.parent_id if participant.parent_id in projection.participants else None
            )
        elif key[0] == "s" and key[1] in self._tree_layout.separators:
            parent_key = self._tree_layout.parent_key_for_separator(key[1])
            if parent_key is None:
                return None
            parent_id = parent_key or None
            if parent_id is not None and parent_id not in projection.participants:
                return None
        elif key[0] == "u" and key[1] in program_panes:
            parent_id = None  # program panes are roots of the same tree as the agents
        else:
            return None
        siblings = participant_groups(projection).siblings.get(parent_id, [])
        if parent_id is None:
            # Roots share one sibling list — agents and program panes alike — so a
            # move or a new heading keeps every root row in the stored order.
            siblings = [*siblings, *program_panes]
        if key[1] not in self._tree_layout.ordered(parent_id, siblings):
            return None
        return parent_id, siblings

    def _save_tree_layout(self) -> None:
        if self._tree_layout_path is None:
            return
        try:
            self._tree_layout.save(self._tree_layout_path)
        except OSError as exc:
            logger.warning("tree layout save failed: %s", exc)
            self.notify(f"tree layout save failed: {exc}", severity="warning")


__all__ = ["TreeOrganization"]
