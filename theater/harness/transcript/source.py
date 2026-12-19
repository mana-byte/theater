"""TranscriptSource: tail an append-only transcript file; nothing above it knows it is a file."""

from __future__ import annotations

import asyncio
import errno
import hashlib
import logging
import os
import time
from collections.abc import Awaitable, Callable
from dataclasses import replace
from pathlib import Path
from typing import TYPE_CHECKING, BinaryIO, ClassVar

from theater.constants.observation import ROTATION_PROBE_MAX_SECONDS, ROTATION_PROBE_MIN_SECONDS
from theater.constants.trajectory import TRAJECTORY_PAGE_RECORD_LIMIT
from theater.harness.channels.filesystem import WatchGate
from theater.harness.contracts.events import Event
from theater.harness.contracts.source import (
    Attachment,
    Batch,
    History,
    HistoryPage,
    IdentityLossEvidence,
    ReceiptAdmission,
    Source,
    SourceContractError,
    StreamPoint,
)
from theater.harness.contracts.trajectory import ParsedRecord, TrajectoryFact
from theater.harness.transcript.attachment import AttachSnapshot, attach_point
from theater.harness.transcript.history import HistoryPageError, HistoryParseContext, HistoryReader
from theater.models import Status
from theater.provenance import (
    TranscriptProvenance,
    is_trusted_provenance,
    normalize_provenance,
)
from theater.transcript_identity import (
    TRANSCRIPT_IDENTITY_LOST_CODE,
    TRANSCRIPT_SOURCE_UNAVAILABLE_CODE,
    trusted_location_unavailable_reason,
)

if TYPE_CHECKING:
    from theater.harness.transcript.observer import TranscriptObserver

logger = logging.getLogger("theater.harness.source")

#: Bytes fetched per cooperative read.
_DRAIN_READ_CHUNK_BYTES = 256 * 1024
#: Records parsed atomically per poll.
_DRAIN_PARSE_SLICE_RECORDS = 32


class _ProbeBackoff:
    """Exponential spacing for an expensive probe; activity makes it due again."""

    def __init__(self) -> None:
        self._interval = ROTATION_PROBE_MIN_SECONDS
        self._next = 0.0
        self._activity: object = None

    def due(self, *, activity: object) -> bool:
        if activity != self._activity:
            self._activity, self._interval, self._next = activity, ROTATION_PROBE_MIN_SECONDS, 0.0
        return time.monotonic() >= self._next

    def record(self, *, found: bool) -> None:
        self._interval = (
            ROTATION_PROBE_MIN_SECONDS
            if found
            else min(self._interval * 2, ROTATION_PROBE_MAX_SECONDS)
        )
        self._next = time.monotonic() + self._interval


def _prefix_digest(path: Path, size: int) -> bytes:
    """SHA-256 of the first ``size`` bytes of ``path``, read in bounded chunks."""
    digest = hashlib.sha256()
    with path.open("rb") as fh:
        while size > 0 and (chunk := fh.read(min(size, _DRAIN_READ_CHUNK_BYTES))):
            digest.update(chunk)
            size -= len(chunk)
    return digest.digest()


class TranscriptSource(Source):
    """Tail an append-only transcript file. What ``TranscriptObserver`` returns.

    Holds the byte offset, record index and mtime that used to live on the
    observer's cursor. Nothing above it knows the input is a file.
    """

    #: Trailing complete records the attach scan hands to ``_stage_attachment``.
    _attach_tail: ClassVar[int] = 1

    def __init__(
        self,
        observer: TranscriptObserver,
        *,
        cwd: str | None,
        session_id: str | None = None,
        after: float | None = None,
        allow_refresh: bool = False,
        exact_attachments: bool = False,
        session_provenance: str | TranscriptProvenance | None = None,
        collision_domain: str | None = None,
        known_location: str | None = None,
    ) -> None:
        self._observer = observer
        self._cwd = cwd
        #: Updated when attach reveals the harness's own session id for re-attach.
        self._session_id = session_id
        self._after = after
        self._allow_refresh = allow_refresh
        self._exact_attachments = exact_attachments
        self._session_provenance = normalize_provenance(session_provenance)
        self.collision_domain = collision_domain
        self._domain_root = Path(collision_domain).resolve() if collision_domain else None
        self._known_location = Path(known_location) if known_location else None
        self._known_location_provenance = (
            self._session_provenance
            if self._known_location is not None
            else TranscriptProvenance.HEURISTIC
        )
        #: Proven locations with strength; held here so proof and trust agree.
        self._proven: dict[Path, TranscriptProvenance] = {}
        self._rotation_probe = _ProbeBackoff()
        self.path: Path | None = None
        self.offset = 0
        self.index = 0
        self.mtime = 0
        self._drain_buffer = bytearray()
        self._drain_buffer_start = 0
        self._drain_complete_records = 0
        #: Wall clock of the last buffer fill; stamped on batches to isolate theater-side latency.
        self._drain_read_at: float | None = None
        self._pending: tuple[Path, int, int, int, str | None] | None = None
        #: Prevent concurrent cursor advancement while a read yields.
        self._draining = False
        self._detach_after_drain = False
        #: Trusted pin must be absent twice before ENOENT becomes identity loss.
        self._missing_trusted_pin_once: Path | None = None
        #: One same-exact-session relocation lookup per missing-pin episode.
        self._relocation_attempted = False
        #: Notifications only mark this dirty; a quiet watched file skips the per-poll stat.
        self._watch_gate = WatchGate()
        self._caught_up = False
        #: File end behind a held-back mutable tail; unchanged size and mtime mean nothing new.
        self._held_tail_end: int | None = None
        #: SHA-256 of bytes [0, offset) this source consumed itself; None after a mid-file attach.
        self._consumed_digest: hashlib._Hash | None = None

    def bind_wakeup(self, wakeup: Callable[[], None] | None) -> None:
        """Let filesystem notifications rouse the watch loop; polling stays the fallback."""
        self._watch_gate.set_wake(wakeup)

    async def aclose(self) -> None:
        self._watch_gate.release()

    async def read(self) -> Batch:
        self._require_decision()
        return await self._guard_source_read(self._read_once)

    async def _read_once(self) -> Batch:
        if self.path is None:
            if reason := self._trusted_known_location_unavailable_reason():
                assert self._known_location is not None
                return await self._confirmed_missing_pin_batch(self._known_location, reason)
            try:
                attached = await self._attach()
            except OSError as exc:
                if self._known_location_is_trusted() and exc.errno == errno.ENOENT:
                    assert self._known_location is not None
                    return await self._confirmed_missing_pin_batch(
                        self._known_location,
                        f"trusted transcript pin {str(self._known_location)!r} "
                        "no longer exists on disk",
                    )
                self._missing_trusted_pin_once = None
                self._relocation_attempted = False
                return self._source_unavailable_batch(exc)
            self._missing_trusted_pin_once = None
            self._relocation_attempted = False
            return Batch(attached=attached) if attached else Batch(waiting=True)
        try:
            batch = await self._drain()
        except OSError as exc:
            if self._path_is_trusted_pin(self.path) and exc.errno == errno.ENOENT:
                return await self._confirmed_missing_pin_batch(
                    self.path,
                    f"trusted transcript pin {str(self.path)!r} no longer exists on disk",
                )
            if exc.errno == errno.ENOENT:
                self._missing_trusted_pin_once = None
                self._relocation_attempted = False
                self._known_location = None
                self._detach()
                return Batch(waiting=True)
            self._missing_trusted_pin_once = None
            self._relocation_attempted = False
            return self._source_unavailable_batch(exc)
        self._missing_trusted_pin_once = None
        self._relocation_attempted = False
        return batch

    async def _guard_source_read(self, operation: Callable[[], Awaitable[Batch]]) -> Batch:
        if self._draining:
            raise RuntimeError("a transcript read is already in progress on this source")
        self._draining = True
        try:
            try:
                batch = await operation()
            except Exception:
                if self._detach_after_drain:
                    return Batch(waiting=True)
                raise
            return Batch(waiting=True) if self._detach_after_drain else batch
        finally:
            self._draining = False
            if self._detach_after_drain:
                self._detach_after_drain = False
                self._pending = None
                self._detach()

    async def refresh(self) -> Batch:
        """Propose the newest transcript if the harness started a new one.

        By cwd alone, since rotation keeps the old stream. Same path means idle: return an empty
        batch and never reset the screen or rescue clocks.
        """
        self._require_decision()
        return await self._guard_source_read(self._refresh_once)

    async def _refresh_once(self) -> Batch:
        path = await self._proven_rotation()
        if path is None and self._allow_refresh:
            path = await self._locate(session_id=None)
        if path is None or path == self.path:
            return Batch()
        session_id = self._observer.session_id(path)
        if self._trusted_pin_is_being_replaced_by_guess(path, session_id):
            # Heuristic movement is never an attachment; probe reports it only.
            return Batch()
        logger.info("transcript rotated: %s -> %s", self.path, path)
        attached = await self._attach(path)
        return Batch(attached=attached) if attached else Batch()

    async def probe_identity_loss(self) -> IdentityLossEvidence | None:
        """Look for a newer heuristic candidate without staging it; trusted rotations belong to
        refresh.
        """
        if self.path is None or not self._path_is_trusted_pin(self.path):
            return None
        candidate = await asyncio.to_thread(
            self._observer.identity_loss_candidate,
            cwd=self._cwd,
            current=self.path,
            current_mtime_ns=self.mtime,
            after=self._after,
        )
        if candidate is None or candidate == self.path or not self._inside_domain(candidate):
            return None
        session_id = self._observer.session_id(candidate)
        if is_trusted_provenance(self.correlation_for(candidate, session_id)):
            return None
        return IdentityLossEvidence(location=str(candidate), session_id=session_id)

    def commit_attachment(self) -> None:
        """Make the observer-accepted candidate the live transcript."""
        if self._pending is None:
            raise RuntimeError("no transcript attachment is pending")
        path, offset, index, mtime, session_id = self._pending
        provenance = normalize_provenance(self.correlation_for(path, session_id))
        self.path, self.offset, self.index, self.mtime = path, offset, index, mtime
        self._clear_drain_buffer()
        # Only bytes read from the top can later prove a same-size mtime change was a mere touch.
        self._consumed_digest = hashlib.sha256() if offset == 0 else None
        if session_id:
            if provenance is not TranscriptProvenance.EXACT:
                # The id was read off a guessed file; an exact claim would launder it.
                self._session_provenance = TranscriptProvenance.HEURISTIC
            self._session_id = session_id
        self._known_location = path
        self._known_location_provenance = provenance
        self._pending = None

    def discard_attachment(self) -> None:
        """Reject a candidate while continuing to watch the accepted file."""
        if self._pending is None:
            raise RuntimeError("no transcript attachment is pending")
        self._pending = None

    def revoke_attachment(self) -> None:
        """Return to discovery after an exact claimant proves this was wrong."""
        self._pending = None
        self._defer_or_detach()
        # The id came from the revoked file; retaining it would re-select it.
        self._session_id = None
        self._known_location = None
        self._known_location_provenance = TranscriptProvenance.HEURISTIC

    def admit_exact_location(self, *, location: str, session_id: str) -> ReceiptAdmission:
        """Use a receipt-proven path on the next read."""
        path = Path(location)
        self._pending = None
        self._session_id = session_id
        self._session_provenance = TranscriptProvenance.EXACT
        self._known_location = path
        self._known_location_provenance = TranscriptProvenance.EXACT
        self._proven[path] = TranscriptProvenance.EXACT
        if self.path == path:
            self._detach_after_drain = False
            return "accepted"
        self._defer_or_detach()
        return "staged"

    async def history(self, *, last_n: int) -> History:
        """Re-read the whole transcript unclipped, located from scratch since the source may never
        have polled.
        """
        pinned = self._known_location is not None
        path = self.path
        if path is None and self._known_location is not None:
            if reason := self._trusted_known_location_unavailable_reason():
                return History(
                    error_code=TRANSCRIPT_IDENTITY_LOST_CODE,
                    error=reason,
                    pinned=True,
                )
            path = await self._upgraded(self._known_location)
        if path is None:
            path = await self._locate(session_id=self._session_id)
        if path is None:
            return History(pinned=pinned)
        if path_error := self._history_path_error(path, pinned=pinned):
            return path_error
        try:
            events = await asyncio.to_thread(
                self._read_all,
                path,
                strict=self._path_is_trusted_pin(path),
            )
        except OSError as exc:
            if exc.errno != errno.ENOENT:
                return History(
                    error_code=TRANSCRIPT_SOURCE_UNAVAILABLE_CODE,
                    error=f"transcript source {str(path)!r} is unavailable: {exc}",
                    pinned=True,
                )
            return History(
                error_code=TRANSCRIPT_IDENTITY_LOST_CODE,
                error=f"trusted transcript pin {str(path)!r} no longer exists on disk",
                pinned=True,
            )
        events = [event for event in events if not event.usage_only]
        return History(
            location=str(path),
            events=events[-last_n:] if last_n > 0 else events,
            correlation=self.correlation_for(path, self._observer.session_id(path)),
            collision_domain=self.collision_domain,
            pinned=pinned,
        )

    async def history_page(
        self,
        *,
        before: str | None = None,
        snapshot: str | None = None,
        limit: int = TRAJECTORY_PAGE_RECORD_LIMIT,
        include_full_text: bool = False,
    ) -> HistoryPage:
        """Read a bounded JSONL window without touching the live tail cursor."""
        if error := self._history_page_request_error(before, snapshot, limit):
            return error
        limit = min(limit, TRAJECTORY_PAGE_RECORD_LIMIT)
        page_cursor = before if before is not None else snapshot
        pinned = self._known_location is not None
        resolved = await self._history_page_location(page_cursor, pinned=pinned)
        if isinstance(resolved, HistoryPage):
            return resolved
        path = resolved
        if path_error := self._history_path_error(path, pinned=pinned):
            return self._history_page_path_error(path_error, page_cursor)
        try:
            reader = self._history_reader()
            end, end_index, cursor_identity = (
                reader.decode_page_cursor(page_cursor, path)
                if page_cursor is not None
                else (None, None, None)
            )
            live_offset = self.offset if page_cursor is None and self.path == path else None
            live_index = self.index if page_cursor is None and self.path == path else None
            result = await asyncio.to_thread(
                reader.read_page,
                path,
                end=end,
                end_index=end_index if page_cursor is not None else live_index,
                live_offset=live_offset,
                limit=limit,
                expected_identity=cursor_identity,
                include_full_text=include_full_text,
            )
        except HistoryPageError as exc:
            return HistoryPage(error_code=exc.code, error=str(exc), pinned=pinned)
        except ValueError as exc:
            return HistoryPage(error_code="history_cursor_invalid", error=str(exc), pinned=pinned)
        except OSError as exc:
            if exc.errno == errno.ENOENT and self._path_is_trusted_pin(path):
                return HistoryPage(
                    error_code=TRANSCRIPT_IDENTITY_LOST_CODE,
                    error=f"trusted transcript pin {str(path)!r} no longer exists on disk",
                    pinned=True,
                )
            return HistoryPage(
                error_code=TRANSCRIPT_SOURCE_UNAVAILABLE_CODE,
                error=f"transcript source {str(path)!r} is unavailable: {exc}",
                pinned=pinned,
            )
        session_id = self._observer.session_id(path)
        snapshot_cursor = reader.encode_page_cursor(
            path, result.page_end, result.page_end_index, result.identity
        )
        return HistoryPage(
            location=str(path),
            events=result.events,
            complete_events=result.complete_events if include_full_text else None,
            trajectory=result.facts,
            trajectory_events=result.trajectory_events,
            cursor=snapshot_cursor,
            snapshot_cursor=snapshot_cursor,
            older_cursor=(
                reader.encode_page_cursor(
                    path, result.start, result.start_index, result.older_identity
                )
                if 0 < result.start < result.page_end
                else None
            ),
            has_older=0 < result.start < result.page_end,
            provenance=self.correlation_for(path, session_id),
            collision_domain=self.collision_domain,
            pinned=pinned,
        )

    @staticmethod
    def _history_page_request_error(
        before: str | None, snapshot: str | None, limit: int
    ) -> HistoryPage | None:
        if type(limit) is not int or limit <= 0:
            return HistoryPage(
                error_code="invalid_limit", error="history page limit must be positive"
            )
        if before is not None and snapshot is not None:
            return HistoryPage(
                error_code="history_cursor_invalid",
                error="history page accepts either an older cursor or a snapshot cursor",
            )
        return None

    async def _history_page_location(
        self, page_cursor: str | None, *, pinned: bool
    ) -> Path | HistoryPage:
        path = self.path
        if path is None and self._known_location is not None:
            if reason := self._trusted_known_location_unavailable_reason():
                return HistoryPage(
                    error_code=TRANSCRIPT_IDENTITY_LOST_CODE, error=reason, pinned=True
                )
            path = await self._upgraded(self._known_location)
        if path is None:
            path = await self._locate(session_id=self._session_id)
        if path is not None:
            return path
        if page_cursor is not None:
            return HistoryPage(
                error_code="history_cursor_invalid",
                error="history cursor cannot be used because the transcript is unavailable",
                pinned=pinned,
            )
        return HistoryPage(pinned=pinned)

    @staticmethod
    def _history_page_path_error(error: History, page_cursor: str | None) -> HistoryPage:
        if page_cursor is not None and error.error_code is None:
            return HistoryPage(
                location=error.location,
                error_code="history_cursor_invalid",
                error="history cursor cannot be used because the transcript is unavailable",
                provenance=error.correlation,
                pinned=error.pinned,
            )
        return HistoryPage(
            location=error.location,
            error_code=error.error_code,
            error=error.error,
            provenance=error.correlation,
            pinned=error.pinned,
        )

    def _history_path_error(self, path: Path, *, pinned: bool) -> History | None:
        """Validate a history location without turning generic I/O into loss."""
        try:
            inside_domain = self._inside_domain(path)
        except OSError as exc:
            return History(
                error_code=TRANSCRIPT_SOURCE_UNAVAILABLE_CODE,
                error=f"transcript source {str(path)!r} is unavailable: {exc}",
                pinned=pinned,
            )
        if not inside_domain:
            if self._path_is_trusted_pin(path):
                return History(
                    error_code=TRANSCRIPT_IDENTITY_LOST_CODE,
                    error=(
                        f"trusted transcript pin {str(path)!r} no longer exists inside its "
                        "trusted transcript domain"
                    ),
                    pinned=True,
                )
            return History(pinned=pinned)
        if pinned:
            try:
                path.stat()
            except OSError as exc:
                # Never replace an admitted historical location with a cwd guess.
                if self._path_is_trusted_pin(path) and exc.errno == errno.ENOENT:
                    return History(
                        error_code=TRANSCRIPT_IDENTITY_LOST_CODE,
                        error=f"trusted transcript pin {str(path)!r} no longer exists on disk",
                        pinned=True,
                    )
                if exc.errno != errno.ENOENT:
                    return History(
                        error_code=TRANSCRIPT_SOURCE_UNAVAILABLE_CODE,
                        error=f"transcript source {str(path)!r} is unavailable: {exc}",
                        pinned=True,
                    )
                return History(pinned=True)
        return None

    def correlation_for(self, path: Path, session_id: str | None) -> str:
        """How well *path* is known to belong to this participant; per location, not per source.

        Trusted via ``exact_attachments``, the proof channel, or exact session provenance; persisted
        proven/operator provenance trusts only the persisted location.
        """
        if self._exact_attachments and self._inside_domain(path):
            return str(TranscriptProvenance.EXACT)
        if path in self._proven:
            return str(self._proven[path])
        if (
            self._known_location is not None
            and path == self._known_location
            and is_trusted_provenance(self._known_location_provenance)
        ):
            return str(self._known_location_provenance)
        if (
            self._session_provenance is TranscriptProvenance.EXACT
            and self._session_id is not None
            and session_id is not None
            and session_id == self._session_id
        ):
            return str(TranscriptProvenance.EXACT)
        return str(TranscriptProvenance.HEURISTIC)

    def _read_all(self, path: Path, *, strict: bool = False) -> list[Event]:
        events: list[Event] = []
        try:
            with path.open("rb") as fh:
                offset = 0
                for index, raw in enumerate(fh):
                    line = raw.decode("utf-8", errors="replace").strip()
                    if line:
                        parsed = self._parse_record(line, index, clip_text=False)
                        decorated = self._decorate_parsed(parsed, offset)
                        events.extend(decorated.events)
                    offset += len(raw)
        except OSError:
            if strict:
                raise
            # A transcript that vanished mid-read is the same non-event here.
            return []
        return events

    def _history_parse_context(self) -> HistoryParseContext:
        """Select the parser and seed hook for one bounded history read."""
        return HistoryParseContext(
            parse_record=lambda line, index: self._parse_record(line, index, clip_text=False),
            prepare_history_parse=self._prepare_history_parse,
        )

    def _history_reader(self) -> HistoryReader:
        context = self._history_parse_context()
        return HistoryReader(
            parse_record=context.parse_record,
            decorate_parsed=self._decorate_parsed,
            prepare_history_parse=context.prepare_history_parse,
        )

    def _prepare_history_parse(self, fh: BinaryIO, start: int) -> None:
        """Let a stateful adapter seed bounded context before forward parsing."""

    def _parse_record(self, line: str, index: int, *, clip_text: bool) -> ParsedRecord:
        missing = object()
        parser = getattr(self._observer, "parse_record", missing)
        if parser is missing:
            return ParsedRecord(
                events=tuple(self._observer.parse(line, index, clip_text=clip_text))
            )
        if not callable(parser):
            raise SourceContractError("TranscriptObserver.parse_record must be callable")
        parsed = parser(line, index, clip_text=clip_text)
        if not isinstance(parsed, ParsedRecord):
            raise SourceContractError("TranscriptObserver.parse_record must return ParsedRecord")
        return parsed

    def _reset_stream(self) -> None:
        """Tell an observer that the line stream restarted, so it drops cross-record state.

        Optional, like ``parse_record``; observers without it are unaffected.
        """
        reset = getattr(self._observer, "reset_stream", None)
        if callable(reset):
            reset()

    @staticmethod
    def _decorate_parsed(parsed: ParsedRecord, source_offset: int) -> ParsedRecord:
        return ParsedRecord(
            events=tuple(replace(event, source_offset=source_offset) for event in parsed.events),
            trajectory=tuple(
                replace(fact, source_offset=source_offset) for fact in parsed.trajectory
            ),
            trajectory_events=(
                None
                if parsed.trajectory_events is None
                else tuple(
                    replace(event, source_offset=source_offset)
                    for event in parsed.trajectory_events
                )
            ),
            status=parsed.status,
        )

    @staticmethod
    def _advance_status_hint(current: Status | None, parsed: ParsedRecord) -> Status | None:
        """Resolve record-local status evidence in transcript order."""
        if any(not event.usage_only for event in parsed.events):
            current = None
        return parsed.status if parsed.status is not None else current

    # ---- internals ------------------------------------------------------

    def _known_location_is_trusted(self) -> bool:
        return self._known_location is not None and is_trusted_provenance(
            self._known_location_provenance
        )

    def _path_is_trusted_pin(self, path: Path | None) -> bool:
        return (
            path is not None
            and self._known_location is not None
            and path == self._known_location
            and is_trusted_provenance(self._known_location_provenance)
        )

    def _trusted_known_location_unavailable_reason(self) -> str | None:
        return trusted_location_unavailable_reason(
            location=str(self._known_location) if self._known_location is not None else None,
            provenance=str(self._known_location_provenance),
            domain=str(self._domain_root) if self._domain_root is not None else None,
        )

    @staticmethod
    def _identity_lost_batch(reason: str) -> Batch:
        return Batch(
            waiting=True,
            error_code=TRANSCRIPT_IDENTITY_LOST_CODE,
            error=reason,
        )

    @staticmethod
    def _source_unavailable_batch(exc: OSError) -> Batch:
        return Batch(
            waiting=True,
            error_code=TRANSCRIPT_SOURCE_UNAVAILABLE_CODE,
            error=f"transcript source is unavailable: {exc}",
        )

    async def _confirmed_missing_pin_batch(self, path: Path, reason: str) -> Batch:
        """Require consecutive pin absence, checked against a healthy root.

        First sighting tries one exact-session relocation (Claude renames on cwd change); trackers
        update first so a rejected candidate cannot retry forever.
        """
        first_sighting = self._missing_trusted_pin_once != path
        if first_sighting:
            self._missing_trusted_pin_once = path
            self._relocation_attempted = False
        if not self._relocation_attempted:
            self._relocation_attempted = True
            replacement = await self._exact_relocation(path)
            if replacement is not None:
                attached = await self._attach(replacement)
                if attached is not None:
                    return Batch(attached=attached)
        root = self._domain_root or path.parent
        try:
            if not root.is_dir():
                raise NotADirectoryError(errno.ENOTDIR, "transcript root is unavailable", root)
        except OSError as exc:
            self._missing_trusted_pin_once = None
            self._relocation_attempted = False
            return self._source_unavailable_batch(exc)
        return Batch(waiting=True) if first_sighting else self._identity_lost_batch(reason)

    async def _exact_relocation(self, missing: Path) -> Path | None:
        """A harness-verified replacement for *missing*, or ``None``; only for a proven-exact
        session id.
        """
        if self._session_id is None or self._session_provenance is not TranscriptProvenance.EXACT:
            return None
        candidate = await asyncio.to_thread(
            self._observer.exact_relocation_candidate, session_id=self._session_id
        )
        if candidate is None or candidate == missing or not self._inside_domain(candidate):
            return None
        return candidate

    def _trusted_pin_is_being_replaced_by_guess(self, path: Path, session_id: str | None) -> bool:
        return (
            self.path is not None
            and self._path_is_trusted_pin(self.path)
            and path != self.path
            and not is_trusted_provenance(self.correlation_for(path, session_id))
        )

    async def _proven_rotation(self) -> Path | None:
        """A process-proven replacement, if this adapter can supply one.

        The proof spawns ``ps`` and ``lsof``; while the transcript stays quiet the
        probe backs off instead of repeating every relocate window.
        """
        if self.path is None or not self._observer.proves_ownership:
            return None
        if not self._rotation_probe.due(activity=self.mtime):
            return None
        invalidate = getattr(self._observer, "invalidate_process_proof", None)
        if callable(invalidate):
            invalidate()
        proven = await asyncio.to_thread(self._observer.proven_transcript, cwd=self._cwd)
        rotated = proven is not None and proven != self.path and self._inside_domain(proven)
        self._rotation_probe.record(found=rotated)
        if proven is None or not rotated:
            return None
        self._proven[proven] = TranscriptProvenance.PROVEN
        return proven

    def _detach(self) -> None:
        """Forget an accepted file that vanished; collision rejection is staged."""
        self.path = None
        self.offset = self.index = self.mtime = 0
        self._consumed_digest = None
        self._clear_drain_buffer()
        self._watch_gate.release()
        self._reset_stream()

    def _defer_or_detach(self) -> None:
        if self._draining:
            self._detach_after_drain = True
        else:
            self._detach()

    def _clear_drain_buffer(self) -> None:
        self._drain_buffer.clear()
        self._drain_buffer_start = 0
        self._drain_complete_records = 0
        self._caught_up = False
        self._held_tail_end = None

    def _require_decision(self) -> None:
        if self._pending is not None:
            raise RuntimeError("attachment must be committed or discarded before reading again")

    def _inside_domain(self, path: Path) -> bool:
        if self._domain_root is None:
            return True
        try:
            path.resolve().relative_to(self._domain_root)
        except ValueError:
            return False
        return True

    async def _locate(self, *, session_id: str | None) -> Path | None:
        if not self._cwd:
            return None
        path = await asyncio.to_thread(
            self._observer.find_transcript,
            cwd=self._cwd,
            session_id=session_id,
            after=self._after,
        )
        if path is not None and not self._inside_domain(path):
            logger.warning(
                "transcript candidate %s is outside source domain %s", path, self._domain_root
            )
            return None
        return path

    async def _upgraded(self, pinned: Path) -> Path:
        """*pinned*, unless the observer can prove a better location.

        A heuristic pin is otherwise permanent, so offer it to the proof channel; never
        `find_transcript`, whose cwd guess could drift onto a sibling's file.
        """
        if not self._observer.proves_ownership:
            return pinned
        if (
            normalize_provenance(self.correlation_for(pinned, self._observer.session_id(pinned)))
            is not TranscriptProvenance.HEURISTIC
        ):
            return pinned
        proven = await asyncio.to_thread(self._observer.proven_transcript, cwd=self._cwd)
        if proven is None or not self._inside_domain(proven):
            return pinned
        self._proven[proven] = TranscriptProvenance.PROVEN
        if proven == pinned:
            return pinned
        logger.info(
            "transcript %s is held open by this participant's own process; "
            "replacing the location admitted from cwd evidence (%s)",
            proven,
            pinned,
        )
        return proven

    async def _attach(self, path: Path | None = None) -> Attachment | None:
        """Stage the end of a transcript. None if there is not one yet.

        Pass `path` to propose a known file (a rotation); omit it to go looking.
        """
        if path is None:
            path = self._known_location
            if path is not None and not self._inside_domain(path):
                path = None
            if path is not None:
                try:
                    path.stat()
                except OSError as exc:
                    if exc.errno != errno.ENOENT or self._path_is_trusted_pin(path):
                        raise
                    path = None
            if path is not None:
                path = await self._upgraded(path)
            if path is None:
                path = await self._locate(session_id=self._session_id)
            if path is None:
                return None
        if not self._inside_domain(path):
            return None
        snapshot = await asyncio.to_thread(attach_point, path, self._attach_tail)
        size, lines, last_line = snapshot.size, snapshot.lines, snapshot.last_line
        session_id = self._observer.session_id(path)
        last_event: Event | None = None
        status: Status | None = None
        self._reset_stream()  # every staged attachment starts without a prior stream's state
        if last_line is not None:
            parsed = self._parse_record(last_line, lines - 1, clip_text=True)
            semantic = [event for event in parsed.events if not event.usage_only]
            last_event = semantic[-1] if semantic else None
            status = parsed.status
        offset, index = size, lines
        if last_line is not None and await asyncio.to_thread(
            self._ends_with_tail, path, last_line, size
        ):
            offset, index = size - len(last_line.encode("utf-8")) - 1, lines - 1
        self._pending = (path, offset, index, snapshot.mtime, session_id)
        attachment = Attachment(
            location=str(path),
            session_id=session_id,
            skipped=lines,
            last_event=last_event,
            status=status,
            point=StreamPoint(records=lines, size=size, dev=snapshot.dev, ino=snapshot.ino),
            correlation=self.correlation_for(path, session_id),
            collision_domain=self.collision_domain,
        )
        try:
            return await self._stage_attachment(snapshot, attachment)
        except BaseException:
            # A refused or cancelled refinement leaves no candidate and no half-primed stream.
            self._pending = None
            self._reset_stream()
            raise

    async def _stage_attachment(
        self, snapshot: AttachSnapshot, attachment: Attachment
    ) -> Attachment:
        """Refine the staged attachment from the scan's tail; raise to withdraw it.

        The default keeps it. A subclass may ``_restage`` the read position.
        """
        return attachment

    def _restage(self, *, offset: int, index: int) -> None:
        """Move the staged read position; a candidate withdrawn meanwhile stays withdrawn."""
        if self._pending is not None:
            path, _, _, mtime, session_id = self._pending
            self._pending = (path, offset, index, mtime, session_id)

    def _ends_with_tail(self, path: Path, last_line: str, size: int) -> bool:
        """Whether the file ends exactly with a mutable-tail record, so attach stops before it."""
        mutable_tail = getattr(self._observer, "mutable_tail", None)
        if not callable(mutable_tail) or not mutable_tail(last_line):
            return False
        expected = last_line.encode("utf-8") + b"\n"
        with path.open("rb") as fh:
            fh.seek(0, os.SEEK_END)
            if fh.tell() != size or size < len(expected):
                return False
            fh.seek(-len(expected), os.SEEK_END)
            return fh.read() == expected

    @staticmethod
    def _log_rewrite(path: Path, size: int, end: int, mtime: int, new_mtime: int) -> None:
        logger.info(
            "transcript %s was rewritten (size %d, offset %d, mtime %d -> %d); "
            "re-reading from the top",
            path,
            size,
            end,
            mtime,
            new_mtime,
        )

    def _nothing_new(self, size: int, offset: int, new_mtime: int, mtime: int) -> bool:
        """Caught up at the end, or behind an untouched held-back tail."""
        if self._drain_buffer:
            return False
        if size == offset:
            self.mtime = new_mtime
        elif size != self._held_tail_end or new_mtime != mtime:
            self._held_tail_end = None
            return False
        self._caught_up = True
        return True

    def _holds_tail(self, line: str, unread_bytes: int) -> bool:
        """A mutable tail ending the file stays unconsumed until something follows it."""
        mutable_tail = getattr(self._observer, "mutable_tail", None)
        return unread_bytes == 0 and callable(mutable_tail) and bool(mutable_tail(line))

    def _hold_tail(self, end: int | None) -> None:
        if end is not None:
            self._held_tail_end, self._caught_up = end, True

    def _digest_consumed(self, length: int) -> None:
        """Hash the buffered bytes the cursor advances past; a held tail waits until consumed."""
        if self._consumed_digest is not None:
            start = self._drain_buffer_start
            self._consumed_digest.update(self._drain_buffer[start : start + length])

    async def _read_bytes_unchanged(self, path: Path, end: int) -> bool:
        """Whether ``path`` still starts with exactly the ``end`` bytes this source has read."""
        if self._consumed_digest is None:
            return False
        expected = self._consumed_digest.copy()
        expected.update(self._drain_buffer[self._drain_buffer_start :])
        # No state changes before this await, so a cancelled check simply reruns on the next poll.
        unchanged = await asyncio.to_thread(_prefix_digest, path, end) == expected.digest()
        if unchanged:
            logger.debug("transcript %s was touched without a content change", path)
        return unchanged

    async def _drain(self) -> Batch:  # noqa: PLR0915 (stream-reset hook and consumed digest)
        """Read and parse one bounded, cancellation-safe batch."""
        assert self.path is not None
        path, offset, index, mtime = self.path, self.offset, self.index, self.mtime

        # Clear-before-read: a change after this point re-marks the gate for the next poll.
        due = self._watch_gate.due(path)
        if self._caught_up and not due:
            return Batch()
        self._caught_up = False
        st = path.stat()
        size = st.st_size
        buffered_end = offset + len(self._drain_buffer) - self._drain_buffer_start
        # Same size, new mtime: re-read from the top unless the bytes read so far are proven
        # unchanged (an mtime-only touch); guessing wrong corrupts.
        if size < buffered_end or (
            size == buffered_end
            and st.st_mtime_ns != mtime
            and not await self._read_bytes_unchanged(path, buffered_end)
        ):
            self._log_rewrite(path, size, buffered_end, mtime, st.st_mtime_ns)
            offset = index = 0
            self._consumed_digest = hashlib.sha256()
            self._clear_drain_buffer()
            self._reset_stream()
        if self._nothing_new(size, offset, st.st_mtime_ns, mtime):
            return Batch()

        mtime, unread_bytes = await self._fill_drain_buffer(path, offset)

        if self._drain_complete_records == 0:
            self.mtime = mtime
            return Batch()

        selected_count = min(self._drain_complete_records, _DRAIN_PARSE_SLICE_RECORDS)
        events: list[Event] = []
        trajectory: list[TrajectoryFact] = []
        trajectory_events: list[Event] = []
        status: Status | None = None
        record_offset = offset
        consumed = self._drain_buffer_start
        held_tail_end: int | None = None
        for _ in range(selected_count):
            separator = self._drain_buffer.find(b"\n", consumed)
            assert separator >= 0
            raw = self._drain_buffer[consumed:separator]
            line = raw.decode("utf-8", errors="replace")
            if separator + 1 == len(self._drain_buffer) and self._holds_tail(line, unread_bytes):
                # Stop before it: its in-place rewrite must neither re-emit nor reset the cursor.
                consumed, held_tail_end = separator + 1, record_offset + len(raw) + 1
                break
            parsed = self._parse_record(line, index, clip_text=True)
            decorated = self._decorate_parsed(parsed, record_offset)
            events.extend(decorated.events)
            trajectory.extend(decorated.trajectory)
            trajectory_events.extend(decorated.baseline_events)
            status = self._advance_status_hint(status, decorated)
            record_offset += len(raw) + 1
            index += 1
            consumed = separator + 1
        self._digest_consumed(record_offset - offset)
        offset = record_offset

        progressed = offset != self.offset
        self._drain_buffer_start = consumed
        self._drain_complete_records -= selected_count
        if self._drain_buffer_start == len(self._drain_buffer):
            self._clear_drain_buffer()
        self._hold_tail(held_tail_end)
        has_more = self._drain_complete_records > 0 or unread_bytes > 0
        self.offset, self.index, self.mtime = offset, index, mtime
        return Batch(
            events=events,
            progressed=progressed,
            has_more=has_more,
            status=status,
            trajectory=trajectory,
            trajectory_events=trajectory_events,
            read_at=self._drain_read_at,
        )

    async def _fill_drain_buffer(self, path: Path, offset: int) -> tuple[int, int]:
        if self._drain_complete_records == 0 and self._drain_buffer_start:
            del self._drain_buffer[: self._drain_buffer_start]
            self._drain_buffer_start = 0
        with path.open("rb") as fh:
            fh.seek(offset + len(self._drain_buffer) - self._drain_buffer_start)
            while self._drain_complete_records == 0:
                chunk = fh.read(_DRAIN_READ_CHUNK_BYTES)
                if not chunk:
                    break
                self._drain_buffer.extend(chunk)
                self._drain_read_at = time.time()
                self._drain_complete_records += chunk.count(b"\n")
                if self._drain_complete_records:
                    break
                await asyncio.sleep(0)
            read_stat = os.fstat(fh.fileno())
            return read_stat.st_mtime_ns, read_stat.st_size - fh.tell()
