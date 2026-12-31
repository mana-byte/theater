"""Dormant grouped-session discovery and whole-group resume for RegieApp."""

from __future__ import annotations

import asyncio
from collections.abc import Sequence
from contextlib import nullcontext
from functools import cached_property

from regie.app_parts._shared import _AppBase, logger
from regie.app_parts.projection import attempt_catch_up
from regie.dormant import (
    DormantSession,
    DormantState,
    ResumeOutcome,
    probe_dormant_sessions,
    resume_dormant_session,
)
from regie.render.layout import Key
from regie.spawn import spawn_approval
from theater.frontend import StateProjection


class DormantGroups(_AppBase):
    @cached_property
    def _dormant(self) -> DormantState:
        return DormantState()

    def _sync_dormant_state(self, projection: StateProjection) -> None:
        """Keep saved group aliases current and probe non-live grouped members."""
        live = projection.participants
        for participant_id in list(self._dormant.sessions):
            if participant_id in live:
                del self._dormant.sessions[participant_id]
                self._dormant.probed.discard(participant_id)
        for participant_id in list(self._dormant.probed):
            if participant_id in live:
                self._dormant.probed.discard(participant_id)
        for participant_id in list(self._dormant.just_resumed_ids):
            if participant_id in live:
                self._dormant.just_resumed_ids.discard(participant_id)
        if self._tree_layout.sync_group_names(
            {participant_id: item.name for participant_id, item in live.items()}
        ):
            self._save_tree_layout()
        if not self._catalog_ready.is_set() or not self._installed_harnesses or self._closed:
            return
        candidates = [
            participant_id
            for participant_id in self._tree_layout.all_grouped_member_ids()
            if participant_id not in live
            and not participant_id.startswith("%")
            and participant_id not in self._dormant.sessions
            and participant_id not in self._dormant.probed
            and participant_id not in self._dormant.resuming_ids
            and participant_id not in self._dormant.just_resumed_ids
        ]
        if candidates:
            self.run_worker(
                self._probe_dormant_candidates(candidates),
                group="dormant-probe",
                exclusive=False,
            )

    async def _probe_dormant_candidates(self, candidates: Sequence[str]) -> None:
        async with self._dormant.probe_lock:
            if self._closed:
                return
            installed = {entry.name for entry in self._installed_harnesses}
            if not installed:
                return
            projection = self._state.projection
            live = projection.participants if projection is not None else {}
            grouped = set(self._tree_layout.all_grouped_member_ids())
            pending = [
                participant_id
                for participant_id in candidates
                if participant_id in grouped
                and participant_id not in live
                and not participant_id.startswith("%")
                and participant_id not in self._dormant.sessions
                and participant_id not in self._dormant.probed
                and participant_id not in self._dormant.resuming_ids
                and participant_id not in self._dormant.just_resumed_ids
            ]
            if not pending:
                return
            async with self._resume_discovery_lock:
                found, stale = await probe_dormant_sessions(
                    self._clients.resume,
                    pending,
                    saved_names=self._tree_layout.saved_names,
                    installed_harnesses=installed,
                )
            if self._closed:
                return
            current = self._state.projection
            live_now = current.participants if current is not None else {}
            grouped_now = set(self._tree_layout.all_grouped_member_ids())
            changed = False
            for participant_id, session in found.items():
                self._dormant.probed.add(participant_id)
                if participant_id in grouped_now and participant_id not in live_now:
                    self._dormant.sessions[participant_id] = session
                    changed = True
            prune = {
                participant_id
                for participant_id in stale
                if participant_id not in live_now
                and participant_id not in self._dormant.resuming_ids
            }
            for participant_id in prune:
                self._dormant.probed.add(participant_id)
            if prune and self._tree_layout.prune_members(prune):
                self._save_tree_layout()
                changed = True
            if changed and self._view_active and current is not None:
                self._show_projection(current)

    def _dormant_for_root_group(
        self, group_or_item_id: str
    ) -> tuple[str, list[DormantSession]] | None:
        root_group = self._tree_layout.root_group_of(group_or_item_id)
        if root_group is None:
            return None
        sessions = [
            self._dormant.sessions[participant_id]
            for participant_id in self._tree_layout.group_member_ids(root_group)
            if participant_id in self._dormant.sessions
        ]
        return (root_group, sessions) if sessions else None

    def has_dormant_in_group_tree(self, key: Key | None) -> bool:
        if key is None or key[0] not in {"s", "d"}:
            return False
        return self._dormant_for_root_group(key[1]) is not None

    def resume_dormant_group(self, group_or_item_id: str) -> bool:
        """Resume every dormant session in the outermost owning group tree (max 2 app-wide)."""
        resolved = self._dormant_for_root_group(group_or_item_id)
        if resolved is None:
            return False
        root_group, sessions = resolved
        if root_group in self._dormant.resuming_groups:
            return True
        self._dormant.resuming_groups.add(root_group)
        for session in sessions:
            self._dormant.resuming_ids.add(session.participant_id)
        if self._view_active and (projection := self._state.projection) is not None:
            self._show_projection(projection)
        self.run_worker(self._run_group_resume(root_group, sessions), exclusive=False)
        return True

    def _silent_spawn_approval(self, harness: str) -> str | None:
        choice = next(
            (item for item in self._spawn_choices() if item.harness == harness),
            None,
        )
        if choice is None or not choice.enabled:
            return None
        return spawn_approval(choice)

    async def _run_group_resume(self, root_group: str, sessions: list[DormantSession]) -> None:
        semaphore = self._dormant.resume_semaphore

        async def resume_one(session: DormantSession) -> None:
            outcome = ResumeOutcome("transient_failure")
            try:
                async with semaphore:
                    if self._closed:
                        return
                    approval = self._silent_spawn_approval(session.harness)
                    if approval is not None:
                        outcome = await resume_dormant_session(
                            self._clients.action_client,
                            self.client,
                            session,
                            approval=approval,
                        )
            except asyncio.CancelledError:
                raise
            except Exception as exc:
                logger.debug("group resume failed for %s: %s", session.participant_id, exc)
                outcome = ResumeOutcome("transient_failure")
            finally:
                self._dormant.resuming_ids.discard(session.participant_id)
                if outcome.status == "succeeded" and outcome.participant_id is not None:
                    self._dormant.sessions.pop(session.participant_id, None)
                    self._dormant.probed.discard(session.participant_id)
                    self._dormant.just_resumed_ids.add(outcome.participant_id)
                    self._tree_layout.replace_member(session.participant_id, outcome.participant_id)
                    self._save_tree_layout()
                elif outcome.status == "permanent_failure" and not self._closed:
                    self._dormant.sessions.pop(session.participant_id, None)
                    self._dormant.probed.discard(session.participant_id)
                    self._tree_layout.prune_members({session.participant_id})
                    self._save_tree_layout()
                # Transient failure or cancellation: keep dormant row & layout membership intact.
                if self._view_active and (projection := self._state.projection) is not None:
                    self._show_projection(projection)

        try:
            await asyncio.gather(*(resume_one(session) for session in sessions))
        finally:
            self._dormant.resuming_groups.discard(root_group)
            for session in sessions:
                self._dormant.resuming_ids.discard(session.participant_id)
            if not self._closed and self._view_active:
                await attempt_catch_up(self._state, phase=nullcontext())
                if (projection := self._state.projection) is not None:
                    self._show_projection(projection)

    def _clear_dormant_members(self, member_ids: Sequence[str]) -> None:
        for member_id in member_ids:
            self._dormant.sessions.pop(member_id, None)
            self._dormant.probed.discard(member_id)


__all__ = ["DormantGroups"]
