"""Régie-local tree organization: reordering, groups, and folding."""

from __future__ import annotations

from functools import partial

from regie.app_parts._shared import _AppBase, logger
from regie.menu import Loaded, MenuItem
from regie.render.layout import Key
from regie.tree import participant_groups
from regie.tree_layout import TreeLayout
from regie.widgets import ParticipantTree
from regie.widgets.command_bar import CommandBar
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
        """Shift+j/k: swap the selected row with its neighbor inside its container."""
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
        container, siblings = context
        if not self._tree_layout.move(
            container or None,
            key[1],
            offset,
            siblings,
            [*self._active_row_ids(projection), *self._dormant.sessions],
        ):
            return
        self._save_tree_layout()
        self._show_projection(projection)

    def action_group_row(self) -> None:
        """Open the options menu on the group list, the cursor on its first choice."""
        if self._usage_panel.in_footer:
            return
        tree = self.query_one(ParticipantTree)
        key = tree.selected_key
        projection = self._state.projection
        if key is None or key[0] not in {"p", "s", "u"} or projection is None:
            return
        if self._organization_context(key, projection) is None:
            return
        tree.open_menu("group")

    def _group_menu_choices(self, origin: Key | None) -> Loaded:
        """The group list the menu shows for *origin*: new, each group, and no group."""
        if origin is None:
            return Loaded(note="no row to file")
        layout = self._tree_layout
        excluded = {origin[1]}
        if origin[0] == "s":
            excluded |= self._group_descendants(origin[1])
        current = layout.container_of(origin[1])
        projection = self._state.projection
        items: list[MenuItem] = [
            MenuItem(
                "new",
                "New group…",
                "type a name in the bar",
                glyph="+",
                run=partial(self._open_group_bar, origin),
            )
        ]
        for group_id, record in sorted(
            layout.groups.items(), key=lambda item: item[1]["name"].casefold()
        ):
            if group_id in excluded:
                continue  # a heading never lists itself or its own descendants
            items.append(
                MenuItem(
                    group_id,
                    record["name"],
                    self._group_help(group_id, projection),
                    glyph="●" if current == group_id else "○",
                    run=partial(self._file_row_under, origin, group_id),
                )
            )
        items.append(
            MenuItem(
                "none",
                "No group",
                "move the heading to the roots"
                if origin[0] == "s"
                else "back to its default place",
                glyph="∅",
                run=partial(self._file_row_under, origin, None),
            )
        )
        return Loaded(tuple(items))

    def _group_descendants(self, group_id: str) -> set[str]:
        """Every group filed under *group_id*, directly or deeper."""
        found: set[str] = set()
        stack = [group_id]
        while stack:
            current = stack.pop()
            for candidate in self._tree_layout.groups:
                if candidate not in found and self._tree_layout.container_of(candidate) == current:
                    found.add(candidate)
                    stack.append(candidate)
        return found

    def _group_help(self, group_id: str, projection: StateProjection | None) -> str:
        """What a group holds, for its menu row: member counts by kind, then folded."""
        layout = self._tree_layout
        members = layout.orders.get(group_id, [])
        participants = projection.participants if projection is not None else {}
        panes = {pane.pane_id for pane in self._unmanaged or ()}
        counts = (
            ("agent", sum(1 for member in members if member in participants)),
            ("dormant", sum(1 for member in members if member in self._dormant.sessions)),
            ("program", sum(1 for member in members if member in panes)),
            ("subgroup", sum(1 for member in members if member in layout.groups)),
        )
        parts = [f"{count} {kind}{'s' if count > 1 else ''}" for kind, count in counts if count]
        help = " · ".join(parts) if parts else "empty"
        if layout.groups[group_id].get("collapsed"):
            help += " · folded"
        return help

    def _file_row_under(self, origin: Key, group_id: str | None) -> None:
        """File the origin row under *group_id*; None returns it to its default place."""
        projection = self._state.projection
        context = self._organization_context(origin, projection) if projection is not None else None
        if projection is None or context is None:
            return
        layout = self._tree_layout
        if group_id is None:
            if origin[0] == "s":
                layout.place(origin[1], "")
            else:
                layout.unplace(origin[1])
        elif not layout.place(origin[1], group_id):
            return  # refused (a cycle): the list already hides those targets
        layout.sync_group_names({pid: item.name for pid, item in projection.participants.items()})
        self._save_tree_layout()
        self._show_projection(projection)
        tree = self.query_one(ParticipantTree)
        if origin in tree.selectable_keys:
            tree.select_key(origin)
        elif group_id is not None:
            tree.select_key(("s", group_id))  # filed into a folded group: land on its heading

    def _open_group_bar(self, origin: Key) -> None:
        """The menu's New group… choice: open the bar that names a fresh group."""
        self.run_worker(self._group_bar_open(origin), exclusive=False)

    async def _group_bar_open(self, origin: Key) -> None:
        projection = self._state.projection
        if projection is None or self._organization_context(origin, projection) is None:
            return
        names = sorted(record["name"] for record in self._tree_layout.groups.values())

        def receive(value: str) -> str | None:
            return self._submit_group_key(origin, value)

        await self.query_one(CommandBar).open(
            "group row",
            on_submit=receive,
            placeholder="existing name files into it · new name creates · empty ungroups",
            hint="⏎ apply   tab complete   esc cancel",
            candidates=names,
        )

    def _submit_group_key(self, key: tuple[str, str], value: str) -> str | None:
        """Apply the group bar text; an error string keeps the bar open."""
        projection = self._state.projection
        context = self._organization_context(key, projection) if projection is not None else None
        if projection is None or context is None:
            return "that row is gone"
        layout = self._tree_layout
        item_id = key[1]
        container, siblings = context
        text = value.strip()
        target = (
            next(
                (
                    group_id
                    for group_id, record in layout.groups.items()
                    if record["name"].casefold() == text.casefold()
                ),
                None,
            )
            if text
            else None
        )
        if key[0] == "s":
            if not text:
                layout.place(item_id, "")  # a heading submitted empty goes to the root
            elif target is None:
                return f"no group named {text!r}"
            elif not layout.place(item_id, target):
                return "a group cannot be filed inside itself"
        elif not text:
            layout.unplace(item_id)
        elif target is not None:
            layout.place(item_id, target)
        else:
            # Pin the container's current visual order so the new heading lands
            # exactly where the row stood, then file the row under it.
            for index, row_id in enumerate(siblings):
                layout.place(row_id, container, index=index)
            group_id = layout.create_group(text, container_key=container, above_id=item_id)
            layout.place(item_id, group_id)
        layout.sync_group_names({pid: item.name for pid, item in projection.participants.items()})
        self._save_tree_layout()
        self._show_projection(projection)
        self.query_one(ParticipantTree).select_key(key)
        return None

    def toggle_separator(self, separator_id: str) -> None:
        """Fold or unfold one group; the heading keeps the cursor."""
        if not self._tree_layout.toggle_group(separator_id):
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
        """Fold the selected row: an agent's children, or a group."""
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
        """Delete a group: live rows return to default containers, dormant subtrees drop."""
        projection = self._state.projection
        live_ids = self._active_row_ids(projection) if projection is not None else None
        before_members = self._tree_layout.group_member_ids(separator_id)
        if not self._tree_layout.delete_group(
            separator_id,
            live_ids=live_ids,
            dormant_ids=self._dormant.sessions,
        ):
            return
        still_grouped = set(self._tree_layout.all_grouped_member_ids())
        self._clear_dormant_members([m for m in before_members if m not in still_grouped])
        self._save_tree_layout()
        if projection is not None:
            self._show_projection(projection)

    def rename_separator(self, separator_id: str, name: str) -> None:
        if not self._tree_layout.rename_group(separator_id, name):
            return
        self._save_tree_layout()
        if (projection := self._state.projection) is not None:
            self._show_projection(projection)

    def separator_edit_closed(self, separator_id: str, *, committed: bool) -> None:
        """Groups are named up front through the group bar; nothing pending to drop."""

    def _active_row_ids(self, projection: StateProjection) -> list[str]:
        """Participants plus program pane ids, so stored orders keep both row kinds."""
        return [*projection.participants, *(pane.pane_id for pane in self._unmanaged or ())]

    def _default_container(self, key: tuple[str, str], projection: StateProjection) -> str:
        if key[0] == "p":
            parent_id = projection.participants[key[1]].parent_id
            if parent_id is not None and parent_id in projection.participants:
                return parent_id
        return ""  # program panes and parentless agents default to the root

    def _container_candidates(self, container: str, projection: StateProjection) -> list[str]:
        """Rows that belong to *container* by default, excluding rows filed elsewhere."""
        if container in self._tree_layout.groups:
            return []  # group membership is purely stored
        if container == "":
            candidates = [
                *participant_groups(projection).siblings[None],
                *(pane.pane_id for pane in self._unmanaged or ()),
            ]
        else:
            candidates = participant_groups(projection).siblings.get(container, [])
        return [
            row_id
            for row_id in candidates
            if self._tree_layout.container_of(row_id) in (None, container)
        ]

    def _organization_context(
        self,
        key: tuple[str, str],
        projection: StateProjection,
    ) -> tuple[str, list[str]] | None:
        """The container key and current sibling ids of the selected row."""
        if key[0] not in {"p", "s", "u"}:
            return None
        item_id = key[1]
        if key[0] == "p" and item_id not in projection.participants:
            return None
        if key[0] == "u" and item_id not in {pane.pane_id for pane in self._unmanaged or ()}:
            return None
        if key[0] == "s" and item_id not in self._tree_layout.groups:
            return None
        container = self._tree_layout.container_of(item_id)
        if container is None:
            container = self._default_container(key, projection)
        siblings = list(
            self._tree_layout.ordered(
                container,
                self._container_candidates(container, projection),
                alive=self._active_row_ids(projection),
            )
        )
        if item_id not in siblings:
            return None
        return container, siblings

    def _save_tree_layout(self) -> None:
        if self._tree_layout_path is None:
            return
        try:
            self._tree_layout.save(self._tree_layout_path)
        except OSError as exc:
            logger.warning("tree layout save failed: %s", exc)
            self.notify(f"tree layout save failed: {exc}", severity="warning")


__all__ = ["TreeOrganization"]
