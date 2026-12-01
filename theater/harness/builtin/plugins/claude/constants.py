"""Claude Code-native keys, markers, and bounded limits."""

from __future__ import annotations

from typing import Final

from theater.constants.harness import HARNESS_MCP_TOOL_TIMEOUT_SECONDS

CLAUDE_RECEIPT_EVENTS = ("SessionStart", "PreCompact")
CLAUDE_THINKING_SUMMARIES_KEY: Final = "showThinkingSummaries"
#: Fullscreen owns the mouse, so links and selection work under tmux `mouse on`.
CLAUDE_TUI_KEY: Final = "tui"
CLAUDE_TUI_DEFAULT: Final = "fullscreen"

#: Claude moves MCP calls past this many ms to the background (default 120000, 0 disables).
CLAUDE_MCP_AUTO_BACKGROUND_ENV: Final = "CLAUDE_CODE_MCP_AUTO_BACKGROUND_MS"
#: Launch value: past the tool timeout, so a full-length await stays in the foreground.
CLAUDE_MCP_AUTO_BACKGROUND_MS: Final = int((HARNESS_MCP_TOOL_TIMEOUT_SECONDS + 20) * 1000)
#: Claude's own default when the variable is unset.
CLAUDE_MCP_AUTO_BACKGROUND_DEFAULT_MS: Final = 120_000
#: Seconds an await stays under Claude's backgrounding threshold.
CLAUDE_MCP_AUTO_BACKGROUND_MARGIN_SECONDS: Final = 10.0

IDLE_PROMPTS = (">", "> ")
APPROVAL_MARKER = "Esc to cancel"
TRUST_MARKER = "Yes, I trust this folder"
WORKING_MARKER = "esc to interrupt"
IDLE_FOOTER = "? for shortcuts"
IDLE_AGENTS_FOOTER = "← for agents"
MODE_LINE_PREFIXES = ("⏸", "⏵⏵")

#: Below this pane width the bare mode-line footer is byte-identical to the
#: idle footer (observed at 40 columns on Claude 2.1.312), so it proves nothing.
NARROW_PANE_COLUMNS: Final = 50

_SCREEN_TAIL_LINES = 6
_CWD_PROBE_RECORDS = 20
_CWD_PROBE_BYTES = 256 * 1024
_RESUME_CWD_SUFFIX_BYTES = 256 * 1024
_RESUME_CWD_SUFFIX_RECORDS = 128
_LOSS_CANDIDATE_PROBES = 8

_WRITE_TOOLS: dict[str, str] = {
    "Write": "file_path",
    "Edit": "file_path",
    "MultiEdit": "file_path",
    "NotebookEdit": "notebook_path",
}
_READ_TOOLS: dict[str, str] = {"Read": "file_path"}

#: Records and messages remembered to resolve a marker's parent chain across transcript reads.
SEAL_NODE_LIMIT: Final = 2048
SEAL_MESSAGE_LIMIT: Final = 32
#: Retained raw answer text; exceeding the budget fails instead of truncating a final answer.
SEAL_TEXT_BYTES_LIMIT: Final = 1 << 20
#: Non-assistant records (an attachment) allowed between a marker and its final assistant record.
SEAL_MAX_HOPS: Final = 4
