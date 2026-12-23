"""Claude Code transcript records and screens parse to the expected events and readings."""

from __future__ import annotations

import json

import pytest

from tests.support.claude_screens import (
    CLAUDE_APPROVAL,
    CLAUDE_IDLE,
    CLAUDE_IDLE_AGENT_FOOTER,
    CLAUDE_IDLE_TASK_FOOTER,
    CLAUDE_TRUST,
)
from tests.support.claude_seal import claude_marker, claude_record
from tests.support.parse_rig import read_screen
from tests.support.shipped import ClaudeCodeObserver
from theater.harness import EventKind, status_after
from theater.harness.observation import ScreenConfidence, ScreenKind
from theater.models import Status

# One whole turn: user, thinking, text, tool_use, tool_result, thinking, text(end_turn), marker.


def _turn_lines() -> list[str]:
    usage = {
        "input_tokens": 3,
        "cache_creation_input_tokens": 28144,
        "cache_read_input_tokens": 0,
        "output_tokens": 221,
    }
    return [
        claude_record("u0", None, "user", message={"role": "user", "content": "read a.txt"}),
        claude_record(
            "a1",
            "u0",
            message={
                "id": "msg_a",
                "stop_reason": "tool_use",
                "usage": usage,
                "content": [{"type": "thinking", "thinking": "hm"}],
            },
        ),
        claude_record(
            "a2",
            "a1",
            message={
                "id": "msg_a",
                "stop_reason": "tool_use",
                "usage": usage,
                "content": [{"type": "text", "text": "let me read it"}],
            },
        ),
        claude_record(
            "a3",
            "a2",
            message={
                "id": "msg_a",
                "stop_reason": "tool_use",
                "usage": usage,
                "content": [
                    {
                        "type": "tool_use",
                        "id": "t1",
                        "name": "Read",
                        "input": {"file_path": "a.txt"},
                    }
                ],
            },
        ),
        claude_record(
            "u1",
            "a3",
            "user",
            message={
                "role": "user",
                "content": [{"tool_use_id": "t1", "type": "tool_result", "content": "ok"}],
            },
        ),
        claude_record(
            "b1",
            "u1",
            message={
                "id": "msg_b",
                "stop_reason": "tool_use",
                "usage": {
                    "input_tokens": 1,
                    "cache_creation_input_tokens": 38875,
                    "output_tokens": 3081,
                },
                "content": [{"type": "thinking", "thinking": "hm"}],
            },
        ),
        claude_record(
            "b2",
            "b1",
            message={
                "id": "msg_c",
                "stop_reason": "end_turn",
                "usage": {
                    "input_tokens": 1,
                    "cache_creation_input_tokens": 305,
                    "output_tokens": 166,
                },
                "content": [{"type": "text", "text": "done"}],
            },
        ),
        claude_marker("m", "b2"),
    ]


def test_claude_turn_parses_to_the_expected_event_sequence():
    observer = ClaudeCodeObserver()
    events = [event for i, line in enumerate(_turn_lines()) for event in observer.parse(line, i)]

    assert [e.kind for e in events] == [
        EventKind.USER,
        EventKind.ASSISTANT,
        EventKind.ASSISTANT,
        EventKind.TOOL_CALL,
        EventKind.TOOL_RESULT,
        EventKind.ASSISTANT,
        EventKind.ASSISTANT,
        EventKind.ASSISTANT,
    ]
    assert events[3].tool_name == "Read"
    assert events[-1].turn_end is True
    assert [e.turn_end for e in events[:-1]] == [False] * 7

    repeated = [events[i].usage for i in (1, 2, 3)]
    assert all(item is not None for item in repeated)
    assert len({item.idempotency_key for item in repeated if item is not None}) == 1
    assert events[5].text == ""
    assert events[5].usage.output_tokens == 3081


def test_a_thinking_only_record_never_ends_the_turn():
    """Its text half may follow in the same message; the empty half proves nothing."""
    record = {
        "type": "assistant",
        "message": {
            "stop_reason": "end_turn",
            "content": [{"type": "thinking", "thinking": "quietly"}],
        },
    }
    assert ClaudeCodeObserver().parse(json.dumps(record), 0) == []


@pytest.mark.parametrize(
    "stop_reason,ends",
    [("tool_use", False), (None, False), ("end_turn", True), ("max_tokens", True)],
)
def test_claude_turn_end_rule(stop_reason, ends):
    lines = [
        claude_record("u0", None, "user", message={"role": "user", "content": "go"}),
        claude_record(
            "a1",
            "u0",
            message={
                "id": "m1",
                "stop_reason": stop_reason,
                "content": [{"type": "text", "text": "hi"}],
            },
        ),
    ]
    # Only a turn that ended gets a marker; end_turn is proven by it, the others by their stop.
    if stop_reason == "end_turn":
        lines.append(claude_marker("k", "a1"))
    observer = ClaudeCodeObserver()
    events = [event for i, line in enumerate(lines) for event in observer.parse(line, i)]
    assert events[-1].turn_end is ends


def test_claude_api_errors_become_error_events():
    record = {
        "type": "system",
        "subtype": "api_error",
        "level": "error",
        "error": "overloaded_error",
    }
    events = ClaudeCodeObserver().parse(json.dumps(record), 0)
    assert [e.kind for e in events] == [EventKind.ERROR]
    assert events[0].text == "overloaded_error"
    # A failed request leaves the agent waiting, not working.
    assert status_after(events[0]) is Status.IDLE


def test_claude_approval_footer_classifies_as_approval_with_high_confidence():
    """The `Esc to cancel` footer frames every permission dialog shape: the
    write and bash dialogs ask different questions but share this footer."""
    reading = ClaudeCodeObserver().screen_reading(CLAUDE_APPROVAL)
    assert reading.kind is ScreenKind.APPROVAL
    assert reading.confidence is ScreenConfidence.HIGH


@pytest.mark.parametrize(
    ("capture", "expected", "confidence"),
    [
        pytest.param(
            "Do you want to proceed?\n  Yes\n  No\nEsc to cancel",
            ScreenKind.APPROVAL,
            ScreenConfidence.HIGH,
            id="permission-footer",
        ),
        # Captured from a real Claude 2.1.327 AskUserQuestion dialog in a 100-column
        # PTY: the footer is capitalized "Esc to cancel", and an option's own text
        # ("1. esc to interrupt") must not turn the dialog into WORKING.
        pytest.param(
            "☐ Shortcut\nWhich shortcut should stop the editor?\n❯1.esc to interrupt\n"
            "First shortcut\n2.ctrl+c\nSecond shortcut\n3. Type something.\n"
            "────────────────\n4.Chat about this\n"
            "Enter to select · ↑/↓ to navigate · Esc to cancel",
            ScreenKind.APPROVAL,
            ScreenConfidence.HIGH,
            id="captured-question-dialog",
        ),
        # At 40 columns the same footer wraps ("Esc\nto cancel"); the match must
        # survive the line break.
        pytest.param(
            "Enter to select · ↑/↓ to navigate · Esc\nto cancel",
            ScreenKind.APPROVAL,
            ScreenConfidence.HIGH,
            id="wrapped-footer-40col",
        ),
        # Captured from a real Claude 2.1.341 edit dialog: the footer is now lowercase.
        pytest.param(
            "Do you want to create EDIT-73b41505.txt?\n❯ 1. Yes\n  3. No\n"
            "tab to amend · esc to cancel",
            ScreenKind.APPROVAL,
            ScreenConfidence.HIGH,
            id="lowercase-footer-2.1.341",
        ),
        # Lowercase cancel prose in the scrollback is not the dialog footer.
        pytest.param(
            "The editor hint says esc to cancel.\nReading files...\nesc to interrupt",
            ScreenKind.WORKING,
            ScreenConfidence.HIGH,
            id="lowercase-cancel-prose-while-working",
        ),
        # Capitalized prose above a live working footer is scrollback, not a current
        # modal: the kind stays APPROVAL for the legacy display path, but confidence
        # drops to LOW so the native-status override can ignore it.
        pytest.param(
            "The editor hint says Esc to cancel.\n"
            "⏸ manual mode on · esc to interrupt · ← for agents",
            ScreenKind.APPROVAL,
            ScreenConfidence.LOW,
            id="capitalized-cancel-prose-above-working-footer",
        ),
        # An unsent composer draft containing the phrase is not a modal either:
        # captured from a real 2.1.327 PTY, the bottom line is the mode footer.
        pytest.param(
            "❯ The editor hint says Esc to cancel.\n⏸ manual mode on",
            ScreenKind.APPROVAL,
            ScreenConfidence.LOW,
            id="composer-draft-not-a-modal",
        ),
        # A question body quoting trust wording must not mask the real cancel footer:
        # HIGH current-modal evidence is evaluated for every marker before LOW hints.
        pytest.param(
            "What does Yes, I trust this folder mean?\n❯1. yes\n2. no\n"
            "4. Chat about this\nEnter to select · ↑/↓ to navigate · Esc to cancel",
            ScreenKind.APPROVAL,
            ScreenConfidence.HIGH,
            id="trust-wording-in-question-body",
        ),
    ],
)
def test_claude_cancel_footer_matching(capture, expected, confidence):
    reading = ClaudeCodeObserver().screen_reading(capture)
    assert reading.kind is expected
    assert reading.confidence is confidence


def test_claude_idle_footer_classifies_as_prompt():
    """The shortcut hint is the idle evidence when no bare composer line shows."""
    reading = ClaudeCodeObserver().screen_reading(CLAUDE_IDLE)
    assert reading.kind is ScreenKind.PROMPT
    assert reading.confidence is ScreenConfidence.HIGH


def test_claude_agents_footer_fixture_classifies_as_prompt():
    """The agent-switcher footer can replace Claude's usual shortcut hint."""
    capture = read_screen("claude_idle_agents_footer.txt")
    assert "? for shortcuts" not in capture
    reading = ClaudeCodeObserver().screen_reading(capture)
    assert reading.kind is ScreenKind.PROMPT
    assert reading.confidence is ScreenConfidence.HIGH


def test_claude_agents_footer_words_in_agent_prose_are_not_a_prompt():
    capture = "The documentation tells users to press ← for agents\n\n❯\u00a0"
    reading = ClaudeCodeObserver().screen_reading(capture)
    assert reading.kind is ScreenKind.UNKNOWN


def test_claude_bare_composer_is_not_a_prompt():
    """Claude keeps the composer visible throughout a working turn."""
    reading = ClaudeCodeObserver().screen_reading("working through it\n\n❯\u00a0")
    assert reading.kind is ScreenKind.UNKNOWN


def test_claude_manual_mode_agents_footer_classifies_as_prompt():
    capture = "\n".join(
        [
            "finished",
            "❯\u00a0",
            "  ⏸ manual mode on · PR #46559 · ← for agents",
        ]
    )
    reading = ClaudeCodeObserver().screen_reading(capture)
    assert reading.kind is ScreenKind.PROMPT


@pytest.mark.parametrize(
    ("footer"),
    [
        "⏵⏵ bypass permissions on (shift+tab to cycle)",
        "⏵⏵ accept edits on (shift+tab to cycle)",
        "⏸ plan mode on (shift+tab to cycle)",
        "⏸ manual mode on (shift+tab to cycle)",
        "⏵⏵ don't ask on (shift+tab to cycle)",
        "⏵⏵ auto mode on (shift+tab to cycle)",
        "⏵⏵ bypass permissions on",
        CLAUDE_IDLE_TASK_FOOTER,
        CLAUDE_IDLE_TASK_FOOTER.replace("bypass permissions", "accept edits"),
        CLAUDE_IDLE_AGENT_FOOTER,
        CLAUDE_IDLE_AGENT_FOOTER.replace("1 agent", "2 agents"),
        # Claude 2.1.312 renders the agent count in plan mode too.
        "⏸ plan mode on (shift+tab to cycle) · ← 1 agent",
        "⏵⏵ bypass permissions on (shift+tab to cycle) · ← 2 agents"
        "  new task? /clear to save 33k tokens",
        "⏵⏵ auto mode on (shift+tab to cycle) · ← 2 agents · PR #7711",
        "⏵⏵ auto mode on · 1 shell · ← 2 agents · ↓ to manage",
        "⏵⏵ auto mode on · 2 shells · PR #42 · ↓ to manage",
    ],
)
def test_claude_mode_line_footer_family_classifies_as_prompt(footer):
    """Bottommost mode footer → PROMPT; residual: no marker means PROMPT."""
    capture = "\n".join(["finished", "❯\u00a0", f"  {footer}"])
    reading = ClaudeCodeObserver().screen_reading(capture)
    assert reading.kind is ScreenKind.PROMPT
    assert reading.confidence is ScreenConfidence.HIGH


@pytest.mark.parametrize(
    "footer",
    [
        CLAUDE_IDLE_TASK_FOOTER.replace(" · ← 1 agent", ""),
        CLAUDE_IDLE_TASK_FOOTER.replace("⏵⏵", "⏸"),
        CLAUDE_IDLE_TASK_FOOTER.replace("122.3k tokens", "122 tokens"),
        CLAUDE_IDLE_TASK_FOOTER.replace("shift+tab to cycle", "escape to stop"),
        CLAUDE_IDLE_TASK_FOOTER + " trailing prose",
        "Quoted: " + CLAUDE_IDLE_TASK_FOOTER,
        "⏵⏵ auto mode on (shift+tab to cycle) · ← 2 agents · PR #7711 trailing",
        "⏸ auto mode on · 1 shell · ← 2 agents · ↓ to manage",
    ],
)
def test_claude_partial_or_unproved_task_footer_is_not_a_prompt(footer):
    reading = ClaudeCodeObserver().screen_reading(f"finished\n❯\u00a0\n{footer}")
    assert reading.kind is ScreenKind.UNKNOWN


@pytest.mark.parametrize(
    ("marker", "kind", "confidence"),
    [
        # Kind precedence is unchanged: a safety marker anywhere beats the task footer.
        # But real 2.1.327 PTY captures show a marker above the mode footer is composer
        # or scrollback text, not a modal, so only the working chrome stays HIGH.
        (CLAUDE_TRUST, ScreenKind.TRUST, ScreenConfidence.LOW),
        (CLAUDE_APPROVAL, ScreenKind.APPROVAL, ScreenConfidence.LOW),
        ("✻ Working… esc to interrupt", ScreenKind.WORKING, ScreenConfidence.HIGH),
    ],
)
def test_claude_safety_markers_win_over_task_footer(marker, kind, confidence):
    reading = ClaudeCodeObserver().screen_reading(f"{marker}\n{CLAUDE_IDLE_TASK_FOOTER}")
    assert reading.kind is kind
    assert reading.confidence is confidence


def test_claude_impossible_symbol_indicator_pairing_is_not_a_prompt():
    """The pause symbol never renders with bypass permissions."""
    capture = "\n".join(["finished", "❯\u00a0", "  ⏸ bypass permissions on (shift+tab to cycle)"])
    reading = ClaudeCodeObserver().screen_reading(capture)
    assert reading.kind is ScreenKind.UNKNOWN


def test_claude_is_idle_screen_delegates_to_the_reading():
    """The boolean keeps every caller, through the typed reading."""
    observer = ClaudeCodeObserver()
    assert observer.is_idle_screen("\n> ") is True
    assert observer.is_idle_screen("\n  ⏸ plan mode on (shift+tab to cycle)") is True
    assert observer.is_idle_screen("working through it\n\n❯\u00a0") is False


def test_claude_working_marker_wins_over_bottommost_mode_footer():
    """Precedence: the working marker beats the family match."""
    capture = "\n".join(
        [
            "  ✻ Working… esc to interrupt",
            "❯\u00a0",
            "  ⏵⏵ bypass permissions on (shift+tab to cycle)",
        ]
    )
    observer = ClaudeCodeObserver()
    assert observer.screen_reading(capture).kind is ScreenKind.WORKING
    assert not observer.is_idle_screen(capture)


def test_claude_mode_footer_quoted_in_prose_is_not_a_prompt():
    """Only the bottommost line matches, so mid-prose quotes stay UNKNOWN."""
    capture = "\n".join(
        ["  ⏵⏵ bypass permissions on (shift+tab to cycle)", "assistant continues", "❯\u00a0"]
    )
    observer = ClaudeCodeObserver()
    assert observer.screen_reading(capture).kind is ScreenKind.UNKNOWN
    assert not observer.is_idle_screen(capture)


def test_claude_working_accept_edits_footer_wins_over_agents_footer():
    """Working must win when the idle-looking suffix shares the same line."""
    capture = "\n".join(
        [
            "✶ Determining…",
            "❯\u00a0",
            "  ⏵⏵ accept edits on · esc to interrupt · ← for agents",
        ]
    )
    reading = ClaudeCodeObserver().screen_reading(capture)
    assert reading.kind is ScreenKind.WORKING
    assert reading.confidence is ScreenConfidence.HIGH


# A working screen read as a prompt finishes the caller's await mid-turn. Claude and vibe keep a
# prompt-like line on screen all turn; the inline marker-precedence tests pin the other side.
def test_claude_trust_dialog_classifies_as_trust_with_high_confidence():
    """The workspace-trust onboarding dialog has no approval footer.

    Without a dedicated ``TRUST`` arm it falls through to ``UNKNOWN``: the
    reducer leaves the status untouched and the send gate lets keystrokes
    through into a trust prompt, which can accept trust no human granted.
    """
    reading = ClaudeCodeObserver().screen_reading(CLAUDE_TRUST)
    assert reading.kind is ScreenKind.TRUST
    assert reading.confidence is ScreenConfidence.HIGH


def test_claude_trust_marker_does_not_match_remote_control_add_server_dialog():
    """The ``Trust this directory?`` dialog is a different screen.

    It is the remote-control add-server confirmation with options
    ``Yes, trust and add server`` / ``No, go back``. The workspace-trust
    marker ``Yes, I trust this folder`` must not fire here: matching this
    neighbour would be non-dangerous (both are genuinely awaiting input)
    but it conflates two distinct screens, and a looser marker — say a bare
    ``trust`` substring — would also catch the cloud-gateway TLS-pinning
    dialog.
    """
    capture = "\n".join(
        [
            " Trust this directory?",
            "",
            " Yes, trust and add server",
            " No, go back",
        ]
    )
    reading = ClaudeCodeObserver().screen_reading(capture)
    assert reading.kind is not ScreenKind.TRUST


def test_claude_narrow_pane_bare_mode_line_is_not_a_prompt():
    """At 40 columns the working footer is identical to the idle one (Claude 2.1.312)."""
    separator = "─" * 40
    capture = "\n".join(
        [
            "  slid downhill, and the terminus had",
            "  crept back up the valley. The glacier",
            separator,
            "❯\u00a0",
            separator,
            "  ⏸ plan mode on (shift+tab to cycle)",
        ]
    )
    reading = ClaudeCodeObserver().screen_reading(capture)
    assert reading.kind is ScreenKind.UNKNOWN
    assert reading.confidence is ScreenConfidence.LOW


def test_claude_wide_pane_bare_mode_line_still_reads_prompt():
    """Wide composer separators keep the bare footer as idle evidence."""
    separator = "─" * 80
    capture = "\n".join(["finished", "❯\u00a0", separator, "  ⏸ plan mode on (shift+tab to cycle)"])
    reading = ClaudeCodeObserver().screen_reading(capture)
    assert reading.kind is ScreenKind.PROMPT
    assert reading.confidence is ScreenConfidence.HIGH
