"""Dormant grouped-session discovery and bounded whole-group resume over the public SDK."""

from __future__ import annotations

import asyncio
import contextlib
import logging
from collections.abc import Callable, Collection, Mapping, Sequence
from dataclasses import dataclass, field
from uuid import uuid4

from theater.frontend import (
    AcceptedOperation,
    FrontendClient,
    FrontendClientError,
    FrontendResponseError,
    FrontendTransportError,
    Participant,
    ResponseCorrelationError,
    ResponseValidationError,
)

logger = logging.getLogger("regie")

#: Termination reasons Theater sets when the host/tmux runtime restarted unexpectedly.
UNEXPECTED_TERMINATION_REASONS = frozenset({"tmux_restart", "terminal_runtime_restarted"})
GROUP_RESUME_CONCURRENCY = 2
_WAIT_SECONDS = 30.0
_MAX_WAIT_ROUNDS = 4


@dataclass(frozen=True, slots=True)
class DormantSession:
    """One unexpectedly stopped grouped participant eligible for whole-group resume."""

    participant_id: str
    harness: str
    cwd: str
    session_id: str
    name: str | None = None
    description: str | None = None


@dataclass(slots=True)
class DormantState:
    """Mutable session-local state for dormant discovery and active group resumes."""

    sessions: dict[str, DormantSession] = field(default_factory=dict)
    probed: set[str] = field(default_factory=set)
    probe_lock: asyncio.Lock = field(default_factory=asyncio.Lock)
    resuming_ids: set[str] = field(default_factory=set)
    resuming_groups: set[str] = field(default_factory=set)
    just_resumed_ids: set[str] = field(default_factory=set)


def is_unexpected_dormant(
    participant: Participant,
    *,
    installed_harnesses: Collection[str],
    saved_name: str | None = None,
) -> DormantSession | None:
    """Classify one dead participant; return a DormantSession only when safely resumable."""
    if participant.status != "dead":
        return None
    if participant.termination_reason not in UNEXPECTED_TERMINATION_REASONS:
        return None
    if participant.resume_state != "resumable":
        return None
    if participant.harness not in installed_harnesses:
        return None
    session_id = (
        participant.transcript_identity.session_id
        if participant.transcript_identity is not None
        else None
    )
    if not participant.cwd or not session_id:
        return None
    return DormantSession(
        participant_id=participant.participant_id,
        harness=participant.harness,
        cwd=participant.cwd,
        session_id=session_id,
        name=participant.name or saved_name,
        description=participant.description,
    )


async def probe_dormant_sessions(
    client: FrontendClient,
    candidate_ids: Sequence[str],
    *,
    saved_names: Mapping[str, str],
    installed_harnesses: Collection[str],
) -> tuple[dict[str, DormantSession], set[str]]:
    """Inspect non-live grouped member ids; return (dormant, stale_ids_to_prune).

    Transient transport failures never prune so a temporary daemon disconnect cannot
    erase saved group sessions.
    """
    dormant: dict[str, DormantSession] = {}
    stale: set[str] = set()
    for participant_id in candidate_ids:
        if participant_id.startswith("%"):
            continue  # tmux program pane id, not a Theater participant
        try:
            participant = (await client.participants.get(participant_id)).value
        except FrontendResponseError as exc:
            if exc.value.code == "not_found":
                stale.add(participant_id)
            continue
        except (
            FrontendTransportError,
            FrontendClientError,
            ResponseCorrelationError,
            ResponseValidationError,
            TypeError,
        ) as exc:
            logger.debug("dormant probe skipped for %s: %s", participant_id, exc)
            continue
        if participant.status != "dead":
            continue  # still live in daemon (e.g. awaiting bridge restart reconciliation)
        session = is_unexpected_dormant(
            participant,
            installed_harnesses=installed_harnesses,
            saved_name=saved_names.get(participant_id),
        )
        if session is not None:
            dormant[participant_id] = session
        else:
            stale.add(participant_id)
    return dormant, stale


async def resume_dormant_session(
    client_factory: Callable[[], FrontendClient],
    root_client: FrontendClient,
    session: DormantSession,
    *,
    approval: str,
) -> str | None:
    """Resume one dormant session silently; return the new participant id or None."""
    client = client_factory()
    owned = client is not root_client
    try:
        accepted = await _submit_resume(client, session, approval=approval)
        if accepted is None:
            return None
        return await _await_spawn(client, accepted)
    except asyncio.CancelledError:
        raise
    except Exception as exc:
        logger.debug("dormant resume failed for %s: %s", session.participant_id, exc)
        return None
    finally:
        if owned:
            with contextlib.suppress(Exception):
                await client.close()


async def _submit_resume(
    client: FrontendClient,
    session: DormantSession,
    *,
    approval: str,
) -> AcceptedOperation | None:
    """Submit spawn(resume=...), retrying once without name if another live agent owns it."""
    names: tuple[str | None, ...] = (session.name, None) if session.name else (None,)
    for index, name in enumerate(names):
        try:
            kwargs: dict[str, object] = {
                "cwd": session.cwd,
                "resume": session.session_id,
                "idempotency_key": uuid4().hex,
            }
            if name is not None:
                kwargs["name"] = name
            return (
                await client.participants.spawn(
                    session.harness,
                    None,
                    approval,
                    **kwargs,  # type: ignore[arg-type]
                )
            ).value
        except FrontendResponseError as exc:
            if exc.value.code == "name_taken" and index == 0 and len(names) > 1:
                continue
            logger.debug(
                "dormant resume refused for %s: %s: %s",
                session.participant_id,
                exc.value.code,
                exc.value.message,
            )
            return None
        except (
            FrontendTransportError,
            FrontendClientError,
            ResponseCorrelationError,
            ResponseValidationError,
            TypeError,
        ) as exc:
            logger.debug("dormant resume error for %s: %s", session.participant_id, exc)
            return None
    return None


async def _await_spawn(client: FrontendClient, accepted: AcceptedOperation) -> str | None:
    if accepted.state == "succeeded":
        return accepted.participant_id
    if accepted.state not in {"pending", "accepted", "running"}:
        return None
    for _ in range(_MAX_WAIT_ROUNDS):
        try:
            observed = (
                await client.operations.wait(accepted.operation_id, wait_seconds=_WAIT_SECONDS)
            ).value
        except (
            FrontendResponseError,
            FrontendTransportError,
            FrontendClientError,
            ResponseCorrelationError,
            ResponseValidationError,
            TypeError,
        ):
            return None
        if observed.timed_out:
            continue
        operation = observed.operation
        if operation.state == "succeeded":
            result = operation.result
            if isinstance(result, Mapping):
                new_id = result.get("participant_id")
                if isinstance(new_id, str) and new_id:
                    return new_id
            return accepted.participant_id
        if operation.state not in {"pending", "accepted", "running"}:
            return None
    return None


__all__ = [
    "GROUP_RESUME_CONCURRENCY",
    "UNEXPECTED_TERMINATION_REASONS",
    "DormantSession",
    "DormantState",
    "is_unexpected_dormant",
    "probe_dormant_sessions",
    "resume_dormant_session",
]
