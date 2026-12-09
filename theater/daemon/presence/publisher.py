"""Coalesced presence change publication; safety stays in snapshots and revisions."""

from __future__ import annotations

import asyncio
import logging
from collections.abc import Callable, Sequence

from theater.constants.refusals import TRANSIENT_PRESENCE_REASONS
from theater.daemon.presence.contracts import PresenceSnapshot, PresenceState

logger = logging.getLogger("theater.daemon.presence")

PRESENCE_PUBLISH_COALESCE_SECONDS = 0.25


class PresenceChangePublisher:
    """Batch change notifications within a short window; publish only net state changes."""

    def __init__(
        self,
        emit: Callable[[str], None],
        snapshot: Callable[[str], PresenceSnapshot],
        *,
        window: float = PRESENCE_PUBLISH_COALESCE_SECONDS,
        hold: float,
    ) -> None:
        self._emit = emit
        self._snapshot = snapshot
        self._window = window
        self._hold = hold
        self._pending: dict[str, None] = {}
        #: The state every client last saw per participant; missing means views may differ.
        self._shown: dict[str, PresenceState] = {}
        self._held_since: dict[str, float] = {}
        self._timer: asyncio.TimerHandle | None = None
        self._closed = False

    def publish(self, participant_id: str) -> None:
        if self._closed:
            return
        self._pending[participant_id] = None
        self._arm()

    def shown(self, participant_id: str, state: PresenceState) -> None:
        """A projection showed ``state``; if that differs, the next delivery publishes again."""
        if self._shown.get(participant_id) is not state:
            self._shown.pop(participant_id, None)

    def retain(self, participant_ids: set[str]) -> None:
        """Forget what clients saw of participants no longer live."""
        for participant_id in self._shown.keys() - participant_ids:
            del self._shown[participant_id]

    def flush(self) -> None:
        self._disarm()  # a fired timer must never block the next window
        if self._closed or not self._pending:
            return
        pending, self._pending = tuple(self._pending), {}
        self._deliver(pending)
        if self._pending:
            self._arm()  # held participants are re-checked every window

    def close(self) -> None:
        """Cancel the timer and drop pending notifications; never publish after."""
        self._closed = True
        self._disarm()
        self._pending.clear()

    def _deliver(self, participant_ids: Sequence[str]) -> None:
        try:
            now: float | None = asyncio.get_running_loop().time()
        except RuntimeError:
            now = None  # no loop can time a hold: publish now instead of losing it
        for participant_id in participant_ids:
            try:
                self._deliver_one(participant_id, now)
            except Exception:
                self._shown.pop(participant_id, None)  # clients may have missed this change
                logger.exception("publishing presence change for %s failed", participant_id)

    def _deliver_one(self, participant_id: str, now: float | None) -> None:
        snapshot = self._snapshot(participant_id)
        if (
            now is not None
            and snapshot.state is PresenceState.UNKNOWN
            and snapshot.reason in TRANSIENT_PRESENCE_REASONS
        ):
            held_since = self._held_since.setdefault(participant_id, now)
            if now - held_since < self._hold:
                self._pending[participant_id] = None  # a re-inspection usually settles it back
                return
        self._held_since.pop(participant_id, None)
        if self._shown.get(participant_id) is snapshot.state:
            return  # the change settled where clients last saw it
        self._shown[participant_id] = snapshot.state
        self._emit(participant_id)

    def _arm(self) -> None:
        if self._timer is not None:
            return
        try:
            loop = asyncio.get_running_loop()
        except RuntimeError:
            self.flush()  # no loop to defer on: publish now instead of losing it
            return
        self._timer = loop.call_later(self._window, self.flush)

    def _disarm(self) -> None:
        if self._timer is not None:
            self._timer.cancel()  # a no-op once the handle has already fired
            self._timer = None


__all__ = ["PRESENCE_PUBLISH_COALESCE_SECONDS", "PresenceChangePublisher"]
