"""Supported public frontend API for Theater clients and terminal providers.

The package is intentionally connect-only.  Importing it must never start a
daemon, terminal provider, or user interface.
"""

from theater.constants.daemon import (
    TERMINAL_RUNTIME_RESTART_TERMINATION_REASON,
    TMUX_RESTART_TERMINATION_REASON,
)
from theater.constants.harness import HARNESS_COMPAT_SANDBOX_ENV as SANDBOX_ENV
from theater.frontend._results import (
    AcceptedOperation,
    FrontendResult,
    JobsAwaitResult,
    OperationAwaitResult,
    Page,
    StateFollowResult,
)
from theater.frontend.capabilities import ConnectionChannel, ConnectionRole
from theater.frontend.client import (
    CapabilityUnavailable,
    ClientStateError,
    ConnectionLane,
    FrontendClient,
    FrontendClientConfig,
    FrontendClientError,
    FrontendResponseError,
    IdempotencyRequirementError,
    MethodRoleError,
    NegotiationError,
    RequestTimedOut,
    ResponseCorrelationError,
    ResponseValidationError,
)
from theater.frontend.dto import (
    Controls,
    Event,
    EventCursor,
    EventTransaction,
    HandshakeResult,
    Job,
    Operation,
    Participant,
    Provider,
    ResumeCandidate,
    SnapshotPage,
    TranscriptBindResult,
    TranscriptCandidate,
    TranscriptEvent,
    TranscriptIdentity,
    TranscriptReadPage,
    Workspace,
)
from theater.frontend.errors import ErrorCode, ErrorValue, FrontendError
from theater.frontend.local_catalog import local_harness_catalog
from theater.frontend.provider import (
    CallbackHandler,
    CallbackRequest,
    CallbackResponse,
    ProviderClient,
    ProviderClientConfig,
    ProviderClientError,
    ProviderConnectionError,
    ProviderGenerationError,
    ProviderHandshakeError,
    ProviderHandshakeRefused,
    ProviderProtocolError,
)
from theater.frontend.state_sync import (
    StateProjection,
    StateResnapshotRequired,
    StateSynchronizationError,
    StateSynchronizer,
)
from theater.frontend.transport import (
    FrontendTransportError,
    RequestUncertain,
    TransportBusy,
    TransportConnectionError,
    TransportProtocolError,
    TransportStateError,
)

#: Termination reasons Theater sets when the host or terminal runtime restarted unexpectedly.
RESTART_TERMINATION_REASONS: frozenset[str] = frozenset(
    {TMUX_RESTART_TERMINATION_REASON, TERMINAL_RUNTIME_RESTART_TERMINATION_REASON}
)

__all__ = [
    "RESTART_TERMINATION_REASONS",
    "SANDBOX_ENV",
    "AcceptedOperation",
    "CallbackHandler",
    "CallbackRequest",
    "CallbackResponse",
    "CapabilityUnavailable",
    "ClientStateError",
    "ConnectionChannel",
    "ConnectionLane",
    "ConnectionRole",
    "Controls",
    "ErrorCode",
    "ErrorValue",
    "Event",
    "EventCursor",
    "EventTransaction",
    "FrontendClient",
    "FrontendClientConfig",
    "FrontendClientError",
    "FrontendError",
    "FrontendResponseError",
    "FrontendResult",
    "FrontendTransportError",
    "HandshakeResult",
    "IdempotencyRequirementError",
    "Job",
    "JobsAwaitResult",
    "MethodRoleError",
    "NegotiationError",
    "Operation",
    "OperationAwaitResult",
    "Page",
    "Participant",
    "Provider",
    "ProviderClient",
    "ProviderClientConfig",
    "ProviderClientError",
    "ProviderConnectionError",
    "ProviderGenerationError",
    "ProviderHandshakeError",
    "ProviderHandshakeRefused",
    "ProviderProtocolError",
    "RequestTimedOut",
    "RequestUncertain",
    "ResponseCorrelationError",
    "ResponseValidationError",
    "ResumeCandidate",
    "SnapshotPage",
    "StateFollowResult",
    "StateProjection",
    "StateResnapshotRequired",
    "StateSynchronizationError",
    "StateSynchronizer",
    "TranscriptBindResult",
    "TranscriptCandidate",
    "TranscriptEvent",
    "TranscriptIdentity",
    "TranscriptReadPage",
    "TransportBusy",
    "TransportConnectionError",
    "TransportProtocolError",
    "TransportStateError",
    "Workspace",
    "local_harness_catalog",
]
