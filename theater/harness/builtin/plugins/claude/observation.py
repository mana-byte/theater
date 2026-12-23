"""Claude durable-source and screen declarations."""

from __future__ import annotations

from dataclasses import replace
from functools import partial
from pathlib import Path

from theater.harness.contracts.channels import (
    ChannelCapability,
    ChannelDeclaration,
    ChannelKind,
    HookBinding,
    HookDeliveryMode,
    SignalKind,
    SignalOwnership,
)
from theater.harness.contracts.manifest import (
    HookChannelManifest,
    IdentityManifest,
    ObservationManifest,
    OtelChannelManifest,
    ScreenManifest,
    SourceManifest,
)
from theater.harness.transcript import file_stream_floor

from .callbacks import (
    operator_candidate_admitter,
    receipt_validator,
    screen_classifier,
    session_continuation_prover,
    source_factory,
    transcript_candidates,
)
from .compatibility import probe_claude_hooks
from .hooks import (
    CLAUDE_SESSION_HOOK_EVENTS,
    CLAUDE_TOOL_HOOK_EVENTS,
    correlate_session_hook,
    correlate_tool_hook,
    decode_session_hook,
    decode_tool_hook,
    install_native_hooks,
)
from .observer import ClaudeCodeObserver

TRANSCRIPT = ChannelDeclaration(
    id="transcript",
    kind=ChannelKind.TRANSCRIPT,
    capabilities=(
        ChannelCapability(SignalKind.IDENTITY, SignalOwnership.PRIMARY),
        ChannelCapability(SignalKind.CONTENT, SignalOwnership.PRIMARY),
        ChannelCapability(SignalKind.TURN, SignalOwnership.PRIMARY),
        ChannelCapability(SignalKind.MODEL, SignalOwnership.PRIMARY),
        ChannelCapability(SignalKind.TOOL, SignalOwnership.PRIMARY),
        ChannelCapability(SignalKind.TIMING, SignalOwnership.PRIMARY),
        ChannelCapability(SignalKind.USAGE, SignalOwnership.PRIMARY),
        ChannelCapability(SignalKind.LINEAGE, SignalOwnership.PRIMARY),
    ),
)

_NATIVE_HOOKS = HookChannelManifest(
    declaration=ChannelDeclaration(
        id="native-hooks",
        kind=ChannelKind.HOOK,
        capabilities=(ChannelCapability(SignalKind.LIFECYCLE, SignalOwnership.ENRICHMENT),),
    ),
    bindings=tuple(
        HookBinding(
            event=event,
            signals=(SignalKind.LIFECYCLE,),
            decoder=decoder,
            correlation=correlation,
            delivery=HookDeliveryMode.BEST_EFFORT,
        )
        for events, decoder, correlation in (
            (CLAUDE_TOOL_HOOK_EVENTS, decode_tool_hook, correlate_tool_hook),
            (CLAUDE_SESSION_HOOK_EVENTS, decode_session_hook, correlate_session_hook),
        )
        for event in events
    ),
    installer=install_native_hooks,
    probe=probe_claude_hooks,
)

_NATIVE_OTEL = OtelChannelManifest(
    declaration=ChannelDeclaration(id="native-otel", kind=ChannelKind.OTEL),
    unavailable_reason="emitted schema/fan-out/launch correlation unverified.",
)

OBSERVATION = ObservationManifest(
    primary=SourceManifest(factory=source_factory, channel=TRANSCRIPT),
    screen=ScreenManifest(classifier=screen_classifier),
    identity=IdentityManifest(
        stream_floor=file_stream_floor,
        transcript_candidates=transcript_candidates,
        receipt_validator=receipt_validator,
        session_continuation_prover=session_continuation_prover,
        operator_candidate_admitter=operator_candidate_admitter,
    ),
    trajectory_capabilities=ClaudeCodeObserver.trajectory_capabilities,
    enrichments=(_NATIVE_HOOKS, _NATIVE_OTEL),
)


def observation_for(root: Path) -> ObservationManifest:
    """Build the same observation manifest against an explicit transcript root."""
    primary = OBSERVATION.primary
    if primary is None:
        raise RuntimeError("Claude manifest has no primary source")
    return replace(
        OBSERVATION,
        primary=replace(primary, factory=partial(source_factory, root=root)),
        identity=IdentityManifest(
            stream_floor=file_stream_floor,
            transcript_candidates=partial(transcript_candidates, root=root),
            receipt_validator=partial(receipt_validator, root=root),
            session_continuation_prover=partial(session_continuation_prover, root=root),
            operator_candidate_admitter=partial(operator_candidate_admitter, root=root),
        ),
    )
