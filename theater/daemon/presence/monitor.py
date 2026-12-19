"""Provider-backed human-presence monitor."""

from __future__ import annotations

import asyncio
import contextlib
import logging
import time
from collections.abc import Callable, Sequence
from dataclasses import dataclass

from theater.constants.presence import (
    PRESENCE_CLOSE_TIMEOUT_SECONDS,
    PRESENCE_INVENTORY_STALE_SECONDS,
    PRESENCE_REFRESH_INTERVAL_SECONDS,
    PRESENCE_REFRESH_TIMEOUT_SECONDS,
)
from theater.constants.refusals import TRANSIENT_PRESENCE_REASONS, human_present_next
from theater.daemon.presence.contracts import PresenceSnapshot, PresenceState
from theater.daemon.presence.provider import ExitHandler, ProviderPresenceSource
from theater.daemon.presence.publisher import (
    PRESENCE_PUBLISH_COALESCE_SECONDS,
    PresenceChangePublisher,
)
from theater.models import HumanPresent, NotFound, TerminalBindingRecord

#: Overall bound on waiting out provider-state churn before refusing.
TRANSIENT_WAIT_SECONDS = 5.0
#: Re-inspect at least this often: a recovered provider need not bump the revision.
TRANSIENT_RECHECK_SECONDS = 0.25
logger = logging.getLogger("theater.daemon.presence")


@dataclass(frozen=True, slots=True)
class _TargetRefresh:
    task: asyncio.Task[None]
    screen_max_bytes: int


class PresenceMonitor:
    """Cache exact provider inspection evidence and fail closed on route loss."""

    def __init__(
        self,
        registry,
        *,
        refresh_interval: float = PRESENCE_REFRESH_INTERVAL_SECONDS,
        stale_after: float = PRESENCE_INVENTORY_STALE_SECONDS,
        arm_check_interval: float | None = None,
        clock=time.monotonic,
        on_change: Callable[[str], None] | None = None,
        publish_window: float = PRESENCE_PUBLISH_COALESCE_SECONDS,
        transient_wait: float = TRANSIENT_WAIT_SECONDS,
    ) -> None:
        del arm_check_interval
        self._transient_wait = transient_wait
        self._registry = registry
        self._refresh_interval = refresh_interval
        self._stale_after = stale_after
        self._clock = clock
        self._on_change = on_change
        # Transient churn is held as long as admission waits it out before refusing.
        self._publisher = PresenceChangePublisher(
            self._emit_change, self.snapshot, window=publish_window, hold=transient_wait
        )
        self._revision = 0
        self._revision_event = asyncio.Event()
        self._wake = asyncio.Event()
        self._published_states: dict[str, PresenceState] = {}
        self._refresh_task: asyncio.Task[None] | None = None
        self._refresh_reuse = 0.0
        self._target_tasks: dict[str, _TargetRefresh] = {}
        self._scoped_tasks: set[asyncio.Task[None]] = set()
        self._loop_task: asyncio.Task[None] | None = None
        self._provider = ProviderPresenceSource(
            registry,
            clock=clock,
            refresh_timeout=PRESENCE_REFRESH_TIMEOUT_SECONDS,
        )
        self._stopping = False

    @property
    def revision(self) -> int:
        return self._revision

    @property
    def observed_at(self) -> float | None:
        snapshots = self._provider.observed_at_values()
        return max(snapshots) if snapshots else None

    def snapshot(self, participant_id: str) -> PresenceSnapshot:
        if self._stopping:
            return PresenceSnapshot(PresenceState.UNKNOWN, "monitor-closed", self._revision, None)
        try:
            self._registry.get(participant_id)
        except NotFound:
            return PresenceSnapshot(PresenceState.ABSENT, "unregistered", self._revision, None)
        provider = self._provider.snapshot(
            participant_id,
            revision=self._revision,
            stale_after=self._stale_after,
        )
        if provider is not None:
            return provider
        # Historical RC9 pane fields and a healthy native route do not prove
        # that no human is present.  Missing applicable evidence protects.
        return PresenceSnapshot(
            PresenceState.UNKNOWN,
            "no-terminal-presence-evidence",
            self._revision,
            None,
        )

    def snapshot_for_binding(
        self,
        participant_id: str,
        binding: TerminalBindingRecord | None,
        *,
        allow_reconciling: bool = False,
    ) -> PresenceSnapshot:
        """Project presence against a binding read inside the caller's transaction."""
        if self._stopping:
            return PresenceSnapshot(PresenceState.UNKNOWN, "monitor-closed", self._revision, None)
        snapshot = self._provider.snapshot_for_binding(
            participant_id,
            binding,
            revision=self._revision,
            stale_after=self._stale_after,
            allow_reconciling=allow_reconciling,
        )
        if snapshot is None:
            snapshot = PresenceSnapshot(
                PresenceState.UNKNOWN,
                "no-terminal-presence-evidence",
                self._revision,
                None,
            )
        # Journal events and state snapshots project only through here: track what they show.
        self._publisher.shown(participant_id, snapshot.state)
        return snapshot

    async def refresh(self, *, reuse_within: float = 0.0) -> None:
        """Refresh every participant, except those observed within ``reuse_within`` seconds."""
        if self._stopping:
            return
        while (task := self._refresh_task) is not None and not task.done():
            reuse = self._refresh_reuse
            await asyncio.shield(task)
            if reuse <= reuse_within:
                return  # the run we joined was at least as fresh as asked
        self._refresh_reuse = reuse_within
        task = asyncio.create_task(self._refresh_owned(reuse_within), name="presence-refresh-once")
        self._refresh_task = task
        await asyncio.shield(task)

    async def require_absent(self, participant_id: str) -> None:
        try:
            self._registry.get(participant_id)
        except NotFound:
            return
        loop = asyncio.get_running_loop()
        deadline = loop.time() + self._transient_wait
        await self._refresh_target(participant_id, fresh=True)
        snapshot = self.snapshot(participant_id)
        # Only provider churn is waited out, and only a fresh inspection may grant absence.
        while snapshot.reason in TRANSIENT_PRESENCE_REASONS and not self._stopping:
            remaining = deadline - loop.time()
            if remaining <= 0:
                break
            with contextlib.suppress(TimeoutError):
                await asyncio.wait_for(
                    self.wait_for_change(snapshot.revision),
                    min(remaining, TRANSIENT_RECHECK_SECONDS),
                )
            await self._refresh_target(participant_id, fresh=True)
            snapshot = self.snapshot(participant_id)
        if snapshot.state is not PresenceState.ABSENT:
            raise HumanPresent(
                f"human presence for {participant_id!r} is {snapshot.state.value} "
                f"({snapshot.reason}); not mutating",
                details={"next": human_present_next(snapshot.reason)},
            )

    def configure_terminal_service(
        self,
        terminal_service,
        *,
        exit_handler: ExitHandler | None = None,
    ) -> None:
        self._provider.configure(terminal_service, exit_handler=exit_handler)

    def invalidate_provider(
        self,
        provider_id: str,
        generation: int,
        invalidated_terminals: Sequence[str] | None = None,
    ) -> None:
        """Forget provider evidence; explicit ``invalidated_terminals`` scope the re-check."""
        if self._stopping:
            return
        invalidated = self._provider.invalidate(
            provider_id, generation, invalidated_terminals=invalidated_terminals
        )
        if invalidated is None:
            return
        if invalidated_terminals is not None and not invalidated:
            return  # named terminals hold no cached evidence: nothing to re-check
        self._bump_revision()
        for participant_id in invalidated:
            before = self._published_states.get(participant_id)
            self._published_states[participant_id] = PresenceState.UNKNOWN
            if before is not PresenceState.UNKNOWN:
                self._publish_change(participant_id, before)
        if invalidated_terminals is None:
            self._wake.set()
        else:
            self._schedule_scoped_refresh(invalidated)

    def _schedule_scoped_refresh(self, participant_ids: Sequence[str]) -> None:
        for participant_id in participant_ids:
            task = asyncio.create_task(
                self._refresh_target(participant_id, fresh=True),
                name=f"presence-scoped-{participant_id}",
            )
            self._scoped_tasks.add(task)
            task.add_done_callback(self._scoped_tasks.discard)

    def terminal_screen(self, participant_id: str) -> str | None:
        return self._provider.screen(participant_id, stale_after=self._stale_after)

    async def capture_screen(self, participant_id: str, *, max_bytes: int) -> str | None:
        """Request bounded display evidence without refreshing unrelated terminals."""
        if self._stopping:
            return None
        await self._refresh_target(participant_id, fresh=True, screen_max_bytes=max_bytes)
        return None if self._stopping else self.terminal_screen(participant_id)

    async def wait_for_change(self, after_revision: int) -> int:
        while self._revision <= after_revision:
            event = self._revision_event
            await event.wait()
        return self._revision

    async def start(self) -> None:
        if self._loop_task is not None:
            return
        self._stopping = False
        await self.refresh()
        self._loop_task = asyncio.create_task(self._loop(), name="presence-refresh")

    async def reconcile(self) -> None:
        await self.refresh()

    async def aclose(self) -> None:
        self._stopping = True
        self._publisher.close()
        tasks = [
            task
            for task in (
                self._loop_task,
                self._refresh_task,
                *(pending.task for pending in self._target_tasks.values()),
                *self._scoped_tasks,
            )
            if task is not None
        ]
        try:
            async with asyncio.timeout(PRESENCE_CLOSE_TIMEOUT_SECONDS):
                for task in tasks:
                    task.cancel()
                if tasks:
                    await asyncio.gather(*tasks, return_exceptions=True)
        except TimeoutError:
            pass
        self._loop_task = self._refresh_task = None
        self._target_tasks.clear()
        self._scoped_tasks.clear()

    async def _refresh_owned(self, reuse_within: float = 0.0) -> None:
        participants = tuple(self._registry.list())
        due = [
            item
            for item in participants
            if reuse_within <= 0 or not self._provider.is_recent(item.id, reuse_within)
        ]
        await asyncio.gather(*(self._refresh_target(item.id) for item in due))
        if not self._stopping:
            if not participants:
                self._bump_revision()
            live_ids = {participant.id for participant in participants}
            for participant_id in self._published_states.keys() - live_ids:
                self._published_states.pop(participant_id, None)
            self._publisher.retain(live_ids)
            self._provider.retain(live_ids)
            self._publisher.flush()

    async def _refresh_target(
        self, participant_id: str, *, fresh: bool = False, screen_max_bytes: int = 0
    ) -> None:
        if self._stopping:
            return
        pending = self._target_tasks.get(participant_id)
        while (
            pending is not None
            and not pending.task.done()
            and (fresh or pending.screen_max_bytes < screen_max_bytes)
        ):
            # Admission needs new evidence; display also needs a screen-bearing inspection.
            await asyncio.shield(pending.task)
            if self._stopping:
                return
            fresh = False
            pending = self._target_tasks.get(participant_id)
        if pending is None or pending.task.done():
            task = asyncio.create_task(
                self._refresh_participant(participant_id, screen_max_bytes=screen_max_bytes),
                name=f"presence-refresh-{participant_id}",
            )
            pending = _TargetRefresh(task, screen_max_bytes)
            self._target_tasks[participant_id] = pending
            task.add_done_callback(lambda done: self._forget_target(participant_id, done))
        await asyncio.shield(pending.task)

    def _forget_target(self, participant_id: str, task: asyncio.Task[None]) -> None:
        pending = self._target_tasks.get(participant_id)
        if pending is not None and pending.task is task:
            self._target_tasks.pop(participant_id, None)
        if not task.cancelled() and task.exception() is not None:
            logger.error(
                "presence refresh failed for %s", participant_id, exc_info=task.exception()
            )

    async def _refresh_participant(self, participant_id: str, *, screen_max_bytes: int = 0) -> None:
        try:
            participant = self._registry.get(participant_id)
        except NotFound:
            return
        observed = self.snapshot(participant_id).state
        published = self._published_states.get(participant_id, observed)
        if published is not observed and not self._stopping:
            self._bump_revision()
            self._published_states[participant_id] = observed
            self._publish_change(participant_id, published)
        await self._provider.refresh((participant,), screen_max_bytes=screen_max_bytes)
        if not self._stopping:
            after = self.snapshot(participant_id).state
            before = self._published_states.get(participant_id, observed)
            self._published_states[participant_id] = after
            if before is not after:
                self._bump_revision()
                self._publish_change(participant_id, before)

    def _publish_change(self, participant_id: str, before: PresenceState | None) -> None:
        logger.info(
            "presence %s %s -> %s reason=%s rev=%d",
            participant_id,
            before or PresenceState.UNKNOWN,
            self._published_states[participant_id],
            self.snapshot(participant_id).reason,
            self._revision,
        )
        self._publisher.publish(participant_id)

    def _emit_change(self, participant_id: str) -> None:
        if self._on_change is not None:
            self._on_change(participant_id)  # the publisher logs failures, forgets what clients saw

    def _bump_revision(self) -> None:
        self._revision += 1
        pending = self._revision_event
        self._revision_event = asyncio.Event()
        pending.set()

    async def _loop(self) -> None:
        while not self._stopping:
            with contextlib.suppress(TimeoutError):
                await asyncio.wait_for(self._wake.wait(), self._refresh_interval)
            self._wake.clear()
            # Evidence gathered by another path counts; a quarter interval leaves staleness slack.
            await self.refresh(reuse_within=self._refresh_interval / 4)


__all__ = ["PresenceMonitor"]
