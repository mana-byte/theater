"""State-follow synchronization and projection rendering into the tree."""

from __future__ import annotations

from contextlib import AbstractContextManager, nullcontext, suppress
from time import monotonic, time

from textual.containers import Vertical
from textual.timer import Timer

from regie.app_parts._shared import _AppBase, logger
from regie.contracts import LocalPresentationTarget, PresentationTarget, ProgramSpec
from regie.controllers.surface import SurfaceMode
from regie.dashboard import WelcomeDashboard
from regie.latency import startup_milestone
from regie.marks import next_expiry, row_marks
from regie.presentation import matches_terminal_identity, stageability
from regie.state import StateController
from regie.tree_layout import TreeLayout
from regie.ui_constants import REGIE_UNMANAGED_POLL_INTERVAL_SECONDS
from regie.widgets import ParticipantTree
from theater.frontend import (
    FrontendClientError,
    FrontendResponseError,
    FrontendTransportError,
    StateProjection,
    StateSynchronizationError,
)


def _tree_layout_fingerprint(layout: TreeLayout) -> tuple[object, ...]:
    """Content snapshot of the mutable layout; edits re-render without a state change."""
    orders = tuple((parent, tuple(entries)) for parent, entries in sorted(layout.orders.items()))
    groups = tuple(
        sorted(
            (group_id, record.get("name"), record.get("collapsed") is True)
            for group_id, record in layout.groups.items()
        )
    )
    return orders, groups, tuple(sorted(layout.folded))


_STATE_READ_ERRORS = (
    FrontendClientError,
    FrontendResponseError,
    FrontendTransportError,
    StateSynchronizationError,
    TypeError,
)


async def attempt_snapshot(
    state: StateController, *, phase: AbstractContextManager[None] | None = None
) -> StateProjection | Exception:
    try:
        with phase if phase is not None else nullcontext():
            return await state.initialize()
    except _STATE_READ_ERRORS as exc:
        return exc


async def attempt_catch_up(state: StateController, *, phase: AbstractContextManager[None]) -> None:
    """Best-effort incremental sync; a read error only makes the caller refetch a snapshot."""
    with suppress(*_STATE_READ_ERRORS), phase:
        await state.catch_up()


def _program_specs_by_command(programs: tuple[ProgramSpec, ...]) -> dict[str, ProgramSpec]:
    """Map command basename → configured spec; the first configured match wins."""
    specs: dict[str, ProgramSpec] = {}
    for spec in programs:
        specs.setdefault(spec.argv[0].rsplit("/", 1)[-1], spec)
    return specs


def holds_routed(projection: StateProjection | None, participant_id: str) -> bool:
    """Whether a current projection already holds the participant with its terminal route."""
    if projection is None or projection.stale:
        return False
    participant = projection.participants.get(participant_id)
    return participant is not None and participant.terminal_route is not None


class ProjectionSync(_AppBase):
    #: Inputs of the last completed tree render; an equal fingerprint means it is current.
    _projection_fingerprint: tuple[object, ...] | None = None
    #: Operations whose failure the cursor has rested on, and the timer that redraws a mark due
    #: to fade; both replaced, never mutated, so a class default is safe.
    _seen_operations: frozenset[str] = frozenset()
    _mark_expiry_timer: Timer | None = None

    async def _tick_synchronize(self) -> None:
        if not self._view_active:
            return
        await self._sync_gate.run(self._synchronize_projection)

    async def _synchronize_projection(self, *, following: bool = False) -> bool:
        if not self._view_active:
            return False
        previous = self._state.projection
        was_stale = previous is not None and previous.stale
        try:
            projection = (
                await self._state.follow() if following else await self._state.synchronize()
            )
        except _STATE_READ_ERRORS as exc:
            self._show_state_error(exc)
            stale_projection = self._state.projection
            if stale_projection is not None:
                self._show_projection(stale_projection)
            return False
        if not self._view_active or projection is None:
            return False
        changed = previous is None or previous.cursor != projection.cursor or was_stale
        self._last_state_error = None
        if following and not changed and not projection.catalog_dirty:
            return False
        self._show_projection(projection)
        self._render_pending_actions()
        decorations = (self._harnesses, self._unmanaged, self._staging.staged_target)
        if was_stale and not projection.stale:
            await self._actions.refresh_pending()
        await self._refresh_catalog_if_dirty(projection)
        await self._refresh_unmanaged(projection)
        current = self._state.projection or projection
        if current is not projection or decorations != (
            self._harnesses,
            self._unmanaged,
            self._staging.staged_target,
        ):
            self._show_projection(current)
        self._render_pending_actions()
        return changed

    async def _refresh_local_projection(self) -> None:
        projection = self._state.projection
        if not self._view_active or projection is None:
            return
        await self._refresh_unmanaged(projection)
        if (current := self._state.projection) is not None:
            self._show_projection(current)
        self._render_pending_actions()

    async def _refresh_unmanaged(self, projection: StateProjection, *, force: bool = False) -> None:
        """Refresh local-only panes independently from the public state stream."""
        if not self._view_active:
            return
        checked_at = monotonic()
        if (
            not force
            and self._unmanaged_polled_at is not None
            and checked_at - self._unmanaged_polled_at < REGIE_UNMANAGED_POLL_INTERVAL_SECONDS
        ):
            return
        self._unmanaged_polled_at = checked_at
        try:
            panes = await self.presentation.unmanaged_panes(
                harness_commands={
                    entry.name: tuple(
                        command
                        for command in (entry.binary, *entry.binaries)
                        if command is not None
                    )
                    for entry in self._harnesses
                    if entry.binary
                }
            )
        except Exception as exc:
            logger.debug("unmanaged pane refresh failed: %s", exc)
            if self._unmanaged is None:
                self._unmanaged = ()
            return
        if not self._view_active:
            return
        projection = self._state.projection or projection
        managed = {
            route.identity.terminal_id
            for participant in projection.participants.values()
            if (route := participant.terminal_route) is not None
        }
        self._unmanaged = tuple(pane for pane in panes if pane.pane_id not in managed)
        stage_result = await self._staging.reconcile()
        if stage_result is not None:
            self._show_stage_result(stage_result)

    async def _refresh_catalog_if_dirty(self, projection: StateProjection) -> None:
        """Coalesce catalog invalidations into one bounded public refetch."""
        if not projection.catalog_dirty:
            return
        generation = projection.catalog_generation
        if await self._load_catalog():
            self._state.acknowledge_catalogs(generation)

    def _program_alias_key(self, pane_id: str) -> str | None:
        """The alias key for a program pane still present in the last discovery snapshot."""
        if any(pane.pane_id == pane_id for pane in self._unmanaged or ()):
            return pane_id
        return None

    def _show_projection(self, projection: StateProjection) -> None:
        if not self._view_active:
            return
        self._sync_dormant_state(projection)
        stage_reasons = {
            participant.participant_id: eligibility.reason
            for participant in projection.participants.values()
            if not (
                eligibility := stageability(participant, projection.providers, self.presentation)
            ).allowed
            and eligibility.reason is not None
        }
        selected = self._navigation.reconcile(projection.participants)
        staged = self._staging.staged_target
        staged_id = self._participant_id_for_target(staged, projection)
        staged_unmanaged_id = (
            staged.terminal_id if isinstance(staged, LocalPresentationTarget) else None
        )
        harness_icons = {
            harness.name: harness.icon for harness in self._harnesses if harness.icon is not None
        }
        managed = {
            route.identity.terminal_id
            for participant in projection.participants.values()
            if (route := participant.terminal_route) is not None
        }
        if isinstance(staged, PresentationTarget):
            managed.add(staged.terminal_id)
        specs = _program_specs_by_command(self.settings.programs)
        unmanaged = []
        for pane in self._unmanaged or ():
            if pane.pane_id in managed:
                continue
            spec = specs.get(pane.command.rsplit("/", 1)[-1])
            unmanaged.append(
                {
                    **pane.to_tree_row(),
                    "icon": harness_icons.get(pane.harness or ""),
                    "name": self._program_aliases.get(pane.pane_id)
                    or (spec.name if spec is not None else None),
                    "glyph": spec.glyph if spec is not None else None,
                }
            )
        marks = row_marks(
            projection.operations.values(),
            projection.participants,
            now=time(),
            seen=self._seen_operations,
        )
        self._schedule_mark_expiry(next_expiry(marks.values()))
        # Every input tree.show_projection reads: an equal fingerprint is a redundant render.
        # Providers and cursor are absent: the tree reads them only through stage_reasons.
        fingerprint = (
            projection.stale,
            projection.participants,
            tuple(sorted(stage_reasons.items())),
            tuple(sorted(harness_icons.items())),
            selected,
            staged_id,
            staged_unmanaged_id,
            (
                (staged.provider_id, staged.terminal_id, staged.terminal_incarnation)
                if isinstance(staged, PresentationTarget)
                else None
            ),
            self._surface.trajectory_participant_id,
            self.settings.participant_detail,
            self.settings.cwd_segments,
            _tree_layout_fingerprint(self._tree_layout),
            tuple(sorted(marks.items())),
            (
                tuple(sorted(self._pending_spawn.items()))
                if self._pending_spawn is not None
                else None
            ),
            tuple(tuple(sorted(row.items())) for row in unmanaged),
            tuple(sorted(self._dormant.sessions.items())),
            tuple(sorted(self._dormant.resuming_ids)),
        )
        rows_unchanged = fingerprint == self._projection_fingerprint
        self._projection_fingerprint = fingerprint
        self.presentation.retain(managed)
        if not rows_unchanged:
            tree = self.query_one(ParticipantTree)
            selected = tree.show_projection(
                projection,
                participant_detail=self.settings.participant_detail,
                cwd_segments=self.settings.cwd_segments,
                stage_reasons=stage_reasons,
                harness_icons=harness_icons,
                selected_id=selected,
                staged_id=staged_id,
                staged_unmanaged_id=staged_unmanaged_id,
                trajectory_id=self._surface.trajectory_participant_id,
                layout=self._tree_layout,
                pending_spawn=self._pending_spawn,
                unmanaged=unmanaged,
                marks=marks,
                dormant=self._dormant.sessions,
                resuming_ids=self._dormant.resuming_ids,
            )
            self._navigation.select(selected)
            self.call_after_refresh(self._sync_ambience)  # rows changed: so did the free band
        self._sync_surface()
        if self._initial_projection_pending:
            self._finish_initial_projection()
            self.call_after_refresh(
                startup_milestone, "participants_ready", self._startup_started_at
            )

    def _schedule_mark_expiry(self, expires_at: float | None) -> None:
        """Redraw once the soonest self-fading mark is due; nothing else would."""
        if self._mark_expiry_timer is not None:
            self._mark_expiry_timer.stop()
            self._mark_expiry_timer = None
        if expires_at is not None:
            delay = max(0.0, expires_at - time()) + 0.05
            self._mark_expiry_timer = self.set_timer(delay, self._redraw_marks)

    def _redraw_marks(self) -> None:
        self._mark_expiry_timer = None
        if (projection := self._state.projection) is not None:
            self._show_projection(projection)

    def on_participant_tree_mark_seen(self, message: ParticipantTree.MarkSeen) -> None:
        """A failure the cursor has rested on stops asking for attention."""
        message.stop()
        self._seen_operations |= {message.operation_id}
        if (projection := self._state.projection) is not None:
            self._show_projection(projection)

    @staticmethod
    def _participant_id_for_target(
        target: object,
        projection: StateProjection,
    ) -> str | None:
        if not isinstance(target, PresentationTarget):
            return None
        for participant_id, participant in projection.participants.items():
            if matches_terminal_identity(target, participant):
                return participant_id
        return None

    def _show_state_error(self, exc: Exception) -> None:
        projection = self._state.projection
        state = "stale" if projection is not None else "unavailable"
        signature = (state, str(exc))
        if signature == self._last_state_error:
            return
        self._last_state_error = signature
        logger.warning("state %s: %s", state, exc)
        if projection is None:
            self.notify(f"state {state}: {exc}", severity="warning")

    def _sync_surface(self) -> None:
        dashboard = self.query_one("#catalog-dashboard", WelcomeDashboard)
        trajectory = self._trajectory_view()
        pane_staged = self._staging.staged_target is not None
        self.query_one("#right-surface", Vertical).set_class(pane_staged, "-pane-staged")
        dashboard.set_staged(pane_staged or self._surface.mode is SurfaceMode.TRAJECTORY)
        dashboard.display = self._surface.mode is SurfaceMode.DASHBOARD
        if trajectory is not None and self._surface.mode is not SurfaceMode.TRAJECTORY:
            # A trajectory that is no longer shown is closed, not kept live in the background.
            self._trajectory_view_widget = None
            self._trajectory_navigation.clear()
            trajectory.remove()
        tree = self.query_one(ParticipantTree)
        projection = self._state.projection
        staged_id = (
            self._participant_id_for_target(self._staging.staged_target, projection)
            if projection is not None
            else None
        )
        tree.mark_surfaces(
            staged_id=staged_id,
            staged_unmanaged_id=(
                self._staging.staged_target.terminal_id
                if isinstance(self._staging.staged_target, LocalPresentationTarget)
                else None
            ),
            trajectory_id=self._surface.trajectory_participant_id,
        )
