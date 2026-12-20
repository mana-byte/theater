"""Persistent local ordering and grouping for the Régie participant tree.

A layout stores two things: ``orders`` maps a container key to the row ids listed in
it, in display order — ``""`` is the root, a participant id is that agent's children,
a group id is that group's members. ``groups`` records the named headings; a group id
listed in some container's order is a heading row there, and its own order list holds
its members. Membership is explicit: a row renders in the container that lists it,
else in its default container (lineage parent, or the root).
"""

from __future__ import annotations

import json
import re
import secrets
from collections.abc import Collection
from dataclasses import dataclass, field
from pathlib import Path
from typing import Any

from regie.atomic_file import atomic_write
from regie.tree_nodes import LayoutGroup

_VERSION = 2
_GROUP_ID = re.compile(r"(?:sep|grp):[0-9a-f]{8}\Z")


@dataclass(slots=True)
class TreeLayout:
    orders: dict[str, list[str]] = field(default_factory=dict)
    groups: dict[str, LayoutGroup] = field(default_factory=dict)
    #: Participants whose children are folded away; saved only while there are any.
    folded: set[str] = field(default_factory=set)

    @classmethod
    def load(cls, path: Path) -> tuple[TreeLayout, str | None]:
        try:
            value = json.loads(path.read_text(encoding="utf-8"))
        except FileNotFoundError:
            return cls(), None
        except (OSError, UnicodeError, json.JSONDecodeError) as exc:
            return cls(), f"tree layout ignored: {exc}"
        try:
            return cls._from_wire(value), None
        except (TypeError, ValueError) as exc:
            return cls(), f"tree layout ignored: {exc}"

    @classmethod
    def _from_wire(cls, value: Any) -> TreeLayout:
        if not isinstance(value, dict):
            raise TypeError("unsupported or missing version")
        version = value.get("version")
        if version == 1:
            orders, groups = _migrate_v1(value)
        elif version == _VERSION:
            raw_orders = value.get("orders")
            raw_groups = value.get("groups")
            if not isinstance(raw_orders, dict) or not isinstance(raw_groups, dict):
                raise TypeError("orders and groups must be objects")
            orders = _orders_from_wire(raw_orders)
            groups = _groups_from_wire(raw_groups)
            _validate_group_ownership(orders)
        else:
            raise ValueError("unsupported or missing version")
        layout = cls(orders, groups)
        layout.folded = _folded_from_wire(value.get("folded", []))
        return layout

    def save(self, path: Path) -> None:
        value = {
            "version": _VERSION,
            "orders": self.orders,
            "groups": self.groups,
            **({"folded": sorted(self.folded)} if self.folded else {}),
        }
        atomic_write(
            path,
            (json.dumps(value, sort_keys=True, separators=(",", ":")) + "\n").encode("utf-8"),
        )

    def ordered(
        self,
        parent_id: str | None,
        participant_ids: list[str],
        *,
        alive: Collection[str] | None = None,
    ) -> tuple[str, ...]:
        """Stored order of one container, then unstored candidates appended.

        Stored entries survive when they are alive (default: the candidates) or are
        group ids; group containers pass ``alive`` and no candidates so membership is
        purely stored, while the root and agent containers auto-append new rows.
        """
        parent_key = parent_id or ""
        available = set(participant_ids)
        living = available if alive is None else set(alive)
        stored = self.orders.get(parent_key, ())
        result = [entry for entry in stored if entry in living or entry in self.groups]
        present = set(result)
        result.extend(entry for entry in participant_ids if entry not in present)
        return tuple(result)

    def container_of(self, item_id: str) -> str | None:
        """The container key whose order lists *item_id*, or None when it is unstored."""
        return next(
            (key for key, entries in self.orders.items() if item_id in entries),
            None,
        )

    def move(
        self,
        parent_id: str | None,
        item_id: str,
        offset: int,
        sibling_ids: list[str],
        active_participant_ids: Collection[str],
    ) -> bool:
        """Swap *item_id* with its neighbor inside one container; bounded at the edges."""
        parent_key = parent_id or ""
        visible = list(self.ordered(parent_key, sibling_ids))
        if item_id not in visible:
            return False
        index = visible.index(item_id)
        target = index + offset
        if target < 0 or target >= len(visible):
            return False
        other_id = visible[target]
        stored = self._rewritten_order(parent_key, sibling_ids, active_participant_ids)
        for entry in visible:
            if entry not in stored:
                stored.append(entry)
        left, right = stored.index(item_id), stored.index(other_id)
        stored[left], stored[right] = stored[right], stored[left]
        self.orders[parent_key] = stored
        for other_parent, entries in self.orders.items():
            if other_parent != parent_key:
                self.orders[other_parent] = [entry for entry in entries if entry != item_id]
        return True

    def place(self, item_id: str, container_key: str, *, index: int | None = None) -> bool:
        """File *item_id* into *container_key*, leaving any container that held it.

        Refuses to file a group into itself or one of its own descendants.
        """
        cursor = container_key
        while cursor:
            if cursor == item_id:
                return False
            cursor = self.container_of(cursor) or ""
        for key, entries in self.orders.items():
            if key != container_key and item_id in entries:
                self.orders[key] = [entry for entry in entries if entry != item_id]
        entries = self.orders.setdefault(container_key, [])
        if item_id in entries:
            entries.remove(item_id)
        if index is None:
            entries.append(item_id)
        else:
            entries.insert(min(index, len(entries)), item_id)
        return True

    def unplace(self, item_id: str) -> str | None:
        """Drop *item_id* from its container so it returns to its default one."""
        container = self.container_of(item_id)
        if container is None:
            return None
        self.orders[container] = [entry for entry in self.orders[container] if entry != item_id]
        return container

    def create_group(
        self, name: str, *, container_key: str = "", above_id: str | None = None
    ) -> str:
        """A new named group, listed in *container_key* above *above_id* (else appended)."""
        cleaned = name.strip()
        if not cleaned:
            raise ValueError("group name must not be empty")
        group_id = self._new_group_id()
        self.groups[group_id] = {"name": cleaned}
        entries = self.orders.setdefault(container_key, [])
        if above_id is not None and above_id in entries:
            entries.insert(entries.index(above_id), group_id)
        else:
            entries.append(group_id)
        self.orders.setdefault(group_id, [])
        return group_id

    def rename_group(self, group_id: str, name: str) -> bool:
        cleaned = name.strip()
        if group_id not in self.groups or not cleaned:
            return False
        self.groups[group_id]["name"] = cleaned
        return True

    def toggle_group(self, group_id: str) -> bool:
        """Fold or unfold a group; false if it is unknown."""
        record = self.groups.get(group_id)
        if record is None:
            return False
        if record.get("collapsed"):
            del record["collapsed"]
        else:
            record["collapsed"] = True
        return True

    def delete_group(self, group_id: str) -> bool:
        """Delete a group: rows return to their default containers, subgroups move up."""
        if self.groups.pop(group_id, None) is None:
            return False
        parent_key = self.container_of(group_id) or ""
        parent = self.orders.get(parent_key, [])
        index = parent.index(group_id) if group_id in parent else len(parent)
        self.orders[parent_key] = [entry for entry in parent if entry != group_id]
        members = self.orders.pop(group_id, [])
        # Subgroups lose their container with the group: re-home them where it stood.
        subgroups = [member for member in members if member in self.groups]
        for offset, subgroup in enumerate(subgroups):
            self.orders[parent_key].insert(index + offset, subgroup)
        return True

    def toggle_fold(self, participant_id: str) -> bool:
        """Fold or unfold a participant's children; true when they are now folded."""
        if participant_id in self.folded:
            self.folded.discard(participant_id)
            return False
        self.folded.add(participant_id)
        return True

    def prune_folded(self, active_participant_ids: Collection[str]) -> None:
        """Forget folds of participants that are gone, so the file does not grow."""
        self.folded &= set(active_participant_ids)

    def _rewritten_order(
        self,
        parent_key: str,
        sibling_ids: list[str],
        active_participant_ids: Collection[str],
    ) -> list[str]:
        retained = [
            entry
            for entry in self.orders.get(parent_key, ())
            if entry in self.groups or entry in active_participant_ids
        ]
        return list(dict.fromkeys((*retained, *sibling_ids)))

    def _new_group_id(self) -> str:
        while (group_id := f"grp:{secrets.token_hex(4)}") in self.groups:
            pass
        return group_id


def _orders_from_wire(raw_orders: dict[Any, Any]) -> dict[str, list[str]]:
    orders: dict[str, list[str]] = {}
    for parent_id, entries in raw_orders.items():
        if not isinstance(parent_id, str) or not isinstance(entries, list):
            raise TypeError("each order must map a parent id to a list")
        if not all(isinstance(entry, str) and entry for entry in entries):
            raise TypeError("order entries must be non-empty strings")
        if len(entries) != len(set(entries)):
            raise ValueError("an order contains duplicate ids")
        orders[parent_id] = list(entries)
    return orders


def _groups_from_wire(raw_groups: dict[Any, Any]) -> dict[str, LayoutGroup]:
    groups: dict[str, LayoutGroup] = {}
    for group_id, record in raw_groups.items():
        if not isinstance(group_id, str) or _GROUP_ID.fullmatch(group_id) is None:
            raise ValueError("group ids must be 'grp:' (or legacy 'sep:') plus eight hex digits")
        if not isinstance(record, dict) or not {"name"} <= set(record) <= {"name", "collapsed"}:
            raise TypeError("each group holds a name and an optional collapsed flag")
        name = record.get("name")
        if not isinstance(name, str) or not name.strip():
            raise ValueError("group names must be non-empty strings")
        if record.get("collapsed", False) is not True and "collapsed" in record:
            raise TypeError("a group's collapsed flag is either true or absent")
        group: LayoutGroup = {"name": name.strip()}
        if "collapsed" in record:
            group["collapsed"] = True
        groups[group_id] = group
    return groups


def _folded_from_wire(raw: Any) -> set[str]:
    if not isinstance(raw, list) or not all(isinstance(entry, str) and entry for entry in raw):
        raise TypeError("folded must be a list of non-empty participant ids")
    return set(raw)


def _validate_group_ownership(orders: dict[str, list[str]]) -> None:
    seen: set[str] = set()
    for entries in orders.values():
        for entry in entries:
            if _GROUP_ID.fullmatch(entry):
                if entry in seen:
                    raise ValueError("a group may belong to only one container")
                seen.add(entry)


def _migrate_v1(value: dict[str, Any]) -> tuple[dict[str, list[str]], dict[str, LayoutGroup]]:
    """Version 1 stored positional sections: a separator owned the rows below it.

    Each separator becomes a group whose members are the rows that followed it, and
    the rows before the first separator stay ungrouped in their container.
    """
    raw_orders = value.get("orders")
    raw_separators = value.get("separators")
    if not isinstance(raw_orders, dict) or not isinstance(raw_separators, dict):
        raise TypeError("orders and separators must be objects")
    orders = _orders_from_wire(raw_orders)
    separators = _groups_from_wire(raw_separators)
    _validate_group_ownership(orders)
    groups: dict[str, LayoutGroup] = {}
    migrated: dict[str, list[str]] = {}
    for key, entries in orders.items():
        kept: list[str] = []
        current: str | None = None
        for entry in entries:
            if entry in separators:
                groups[entry] = separators[entry]
                kept.append(entry)
                migrated[entry] = []
                current = entry
            elif current is None:
                kept.append(entry)
            else:
                migrated[current].append(entry)
        migrated[key] = kept
    return migrated, groups


__all__ = ["TreeLayout"]
