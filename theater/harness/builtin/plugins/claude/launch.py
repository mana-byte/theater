"""Claude Code launch and receipt-hook settings.

MCP config carries the participant id without excluding user servers.
"""

from __future__ import annotations

import json
import shlex
import uuid
from collections.abc import Mapping
from dataclasses import replace
from pathlib import Path

from theater import paths
from theater.constants.cli import TRANSCRIPT_RECEIPT_COMMAND
from theater.harness.base import (
    APPROVALS,
    LaunchPlan,
    ResumeLaunchOverlay,
    theater_binary,
)
from theater.harness.contracts.callbacks import LaunchContext, ResumeContext, ResumePreflightContext
from theater.harness.contracts.manifest import LaunchManifest
from theater.harness.contracts.runtime import RuntimeProbeContext
from theater.harness.normalization import literal_prompt_argument
from theater.harness.transcript.discovery import root_domain_overlay
from theater.models import BadRequest

from .compatibility import probe_claude_native_compatibility
from .config_root import claude_config_env, claude_config_root, claude_projects_root
from .constants import (
    CLAUDE_MCP_AUTO_BACKGROUND_ENV,
    CLAUDE_MCP_AUTO_BACKGROUND_MS,
    CLAUDE_RECEIPT_EVENTS,
    CLAUDE_THINKING_SUMMARIES_KEY,
    CLAUDE_TUI_DEFAULT,
    CLAUDE_TUI_KEY,
)
from .hooks import ClaudeHook, ClaudeHookEntry, ClaudeSettings


def _claude_settings_path(participant_id: str) -> Path:
    return paths.participant_launch_dir(participant_id) / "claude.settings.json"


def _receipt_hook_command(participant_id: str, token_path: Path) -> str:
    """Command run by Claude lifecycle hooks."""
    return shlex.join(
        [
            theater_binary(),
            TRANSCRIPT_RECEIPT_COMMAND,
            "--id",
            participant_id,
            "--token-file",
            str(token_path),
        ]
    )


def _hook_string(data: Mapping[str, object], *names: str) -> str | None:
    """Extract the first non-empty string value for any of ``names``."""
    for name in names:
        value = data.get(name)
        if isinstance(value, str) and value:
            return value
    return None


def _claude_receipt_settings(participant_id: str, token_path: Path) -> ClaudeSettings:
    """Build launch-local receipt hooks without modifying user settings.

    Stop is excluded: unlike SessionStart/PreCompact it does not prove a transcript location.
    """
    hook: ClaudeHook = {
        "type": "command",
        "command": _receipt_hook_command(participant_id, token_path),
    }
    entry: ClaudeHookEntry = {"hooks": [hook]}
    settings: ClaudeSettings = {"hooks": {event: [entry] for event in CLAUDE_RECEIPT_EVENTS}}
    user_keys = _user_settings_keys()
    if CLAUDE_THINKING_SUMMARIES_KEY not in user_keys:
        settings[CLAUDE_THINKING_SUMMARIES_KEY] = True
    if CLAUDE_TUI_KEY not in user_keys:
        settings[CLAUDE_TUI_KEY] = CLAUDE_TUI_DEFAULT
    return settings


def _user_settings_keys() -> frozenset[str]:
    """Keys the user set in Claude's settings; unreadable settings count as none."""
    settings_path = claude_config_root() / "settings.json"
    try:
        settings = json.loads(settings_path.read_text(encoding="utf-8"))
    except (OSError, UnicodeError, json.JSONDecodeError):
        return frozenset()
    return frozenset(settings) if isinstance(settings, dict) else frozenset()


def plan_launch(context: LaunchContext) -> LaunchPlan:
    """Build Claude's launch plan and isolated receipt-hook settings."""
    compatibility = probe_claude_native_compatibility(RuntimeProbeContext(binary=context.binary))
    if not compatibility.supported:
        raise BadRequest(f"refusing to launch Claude: {compatibility.reason}")
    # Project .claude/settings*.json is not consulted: no planner cwd, and --settings outranks it.
    settings_path = _claude_settings_path(context.participant_id)
    token_path = (
        paths.participant_observation_dir(context.participant_id, "claude") / "receipt-token"
    )
    argv = [
        context.binary or "claude",
        f"--mcp-config={context.config_path}",
        f"--settings={settings_path}",
    ]
    native_session_id = str(uuid.uuid4())
    argv.append(f"--session-id={native_session_id}")
    if context.model:
        argv.append(f"--model={context.model}")
    if context.reasoning_effort:
        argv.append(f"--effort={context.reasoning_effort}")
    if context.resume:
        argv += [f"--resume={context.resume}", "--fork-session"]
    if context.approval == "yolo":
        argv.append("--dangerously-skip-permissions")
    elif context.approval == "edits":
        argv += ["--permission-mode", "acceptEdits"]
    elif context.approval == "manual":
        # Explicit, so the launch cannot inherit a permissive `permissions.defaultMode`.
        argv += ["--permission-mode", "default"]
    if context.prompt:
        # Commander treats any element starting with "-" as an option, so a
        # prompt like "--dangerously-skip-permissions" must not sit bare.
        argv.append(literal_prompt_argument(context.prompt))
    return LaunchPlan(
        argv=argv,
        # The child's env comes from the terminal provider, not the daemon, so
        # pin the root only when configured — else observer and child diverge.
        env={
            **claude_config_env(),
            CLAUDE_MCP_AUTO_BACKGROUND_ENV: str(CLAUDE_MCP_AUTO_BACKGROUND_MS),
        },
        files={
            settings_path: json.dumps(
                _claude_receipt_settings(context.participant_id, token_path), indent=2
            )
            + "\n",
        },
        private_files={},
        session_id=native_session_id,
        receipt_token_path=token_path,
    )


def resume_launch_overlay(context: ResumeContext) -> ResumeLaunchOverlay:
    return _resume_launch_overlay(context, claude_projects_root())


def _resume_launch_overlay(context: ResumeContext, root: Path) -> ResumeLaunchOverlay:
    domain = root_domain_overlay(
        context.predecessor, str(root.resolve()), "Claude", resolve_declared=True, noun="root"
    )
    from .identity import authoritative_resume_cwd

    return replace(
        domain,
        cwd=authoritative_resume_cwd(
            root=root,
            session_id=context.predecessor.session_id,
            known_location=context.predecessor.transcript_location,
        ),
    )


def resume_preflight(context: ResumePreflightContext) -> None:
    _resume_preflight(context, claude_projects_root())


def _resume_preflight(context: ResumePreflightContext, root: Path) -> None:
    from .identity import materialized_resume_transcript

    root_domain_overlay(
        context.predecessor, str(root.resolve()), "Claude", resolve_declared=True, noun="root"
    )
    materialized_resume_transcript(
        root=root,
        session_id=context.predecessor.session_id,
        known_location=context.predecessor.transcript_location,
    )


LAUNCH = LaunchManifest(
    planner=plan_launch,
    approvals=APPROVALS,
    supports_model=True,
    supports_reasoning_effort=True,
    supports_resume=True,
    resume_preflight=resume_preflight,
    resume_planner=resume_launch_overlay,
    resume_strategy="fork",
)
