"""The sidebar's on-demand message input for send and followup, under the tree."""

from __future__ import annotations

from collections.abc import Callable, Sequence
from typing import ClassVar

from textual import events
from textual.app import ComposeResult
from textual.binding import Binding, BindingType
from textual.containers import Horizontal, Vertical
from textual.widgets import Input, Static

#: Called with the submitted text; a returned message keeps the bar open and shows it.
type Submit = Callable[[str], str | None]

#: How many suggestions the bar lists at once.
_MAX_SUGGESTIONS = 6


class _BarInput(Input):
    """Swallow tree navigation while typing; Esc leaves the bar, Tab completes."""

    BINDINGS: ClassVar[list[BindingType]] = [
        Binding("escape", "close_bar", show=False),
        Binding("tab", "cycle_suggestion(1)", show=False),
        Binding("down", "cycle_suggestion(1)", show=False),
        Binding("up", "cycle_suggestion(-1)", show=False),
        Binding("ctrl+p", "consume", show=False),
    ]

    def _bar(self) -> CommandBar | None:
        return next((node for node in self.ancestors if isinstance(node, CommandBar)), None)

    def action_close_bar(self) -> None:
        if (bar := self._bar()) is not None:
            bar.close()

    def action_cycle_suggestion(self, direction: int) -> None:
        if (bar := self._bar()) is not None:
            bar.cycle_suggestion(direction)

    def action_consume(self) -> None:
        """A tree binding must not fire while the bar holds focus."""


class CommandBar(Vertical):
    """Hidden until an action needs text; opens under the tree, closes on Enter or Esc.

    With *candidates*, a suggestion line lists the matches for the typed text (prefix
    matches first, then substring matches); Tab, Down and Up cycle through them and
    fill the field, so Enter always submits exactly what the field shows.
    """

    DEFAULT_CSS = """
    CommandBar {
        display: none;
        height: auto;
        padding: 1 2 1 2;
        border-top: tall $secondary 60%;
        background: $boost;
    }
    CommandBar.-open { display: block; }
    CommandBar #command-bar-head { height: 1; margin-bottom: 1; }
    CommandBar #command-bar-title { width: 1fr; color: $secondary; text-style: bold; }
    CommandBar #command-bar-hint { width: auto; color: $text-muted; }
    CommandBar Input {
        background: transparent;
        border: none;
        padding: 0;
        height: 1;
    }
    CommandBar Input:focus { background: transparent; border: none; }
    CommandBar #command-bar-suggestions { height: auto; color: $text-muted; }
    CommandBar #command-bar-suggestions.-empty { display: none; }
    CommandBar #command-bar-error { height: auto; margin-top: 1; color: $error; }
    CommandBar #command-bar-error.-empty { display: none; }
    """

    def __init__(self, *, id: str | None = None) -> None:
        super().__init__(id=id)
        self._submit: Submit | None = None
        self._candidates: list[str] = []
        self._matches: list[str] = []
        self._pick: str | None = None

    def compose(self) -> ComposeResult:
        with Horizontal(id="command-bar-head"):
            yield Static("", id="command-bar-title", markup=False)
            yield Static("", id="command-bar-hint", markup=False)
        yield Static("", id="command-bar-suggestions", classes="-empty", markup=False)
        yield Static("", id="command-bar-error", classes="-empty", markup=False)

    @property
    def is_open(self) -> bool:
        return self.has_class("-open")

    async def open(
        self,
        title: str,
        *,
        on_submit: Submit,
        placeholder: str = "",
        hint: str = "⏎ send   esc cancel",
        candidates: Sequence[str] | None = None,
    ) -> None:
        """Replace any open request with this one and focus its field."""
        await self._remove_field()
        self._submit = on_submit
        self._candidates = list(candidates or ())
        self._pick = None
        self.query_one("#command-bar-title", Static).update(title)
        self.query_one("#command-bar-hint", Static).update(hint)
        self._show_error("")
        field = _BarInput(placeholder=placeholder, id="command-bar-input")
        await self.mount(field, before=self.query_one("#command-bar-suggestions"))
        self._matches = self._match("")
        self._render_suggestions()
        self.add_class("-open")
        field.focus()

    def close(self) -> None:
        """Hide the bar without submitting and hand the keyboard back to the tree."""
        if not self.is_open:
            return
        self.remove_class("-open")
        self._submit = None
        self._candidates = []
        self._matches = []
        self._pick = None
        self.run_worker(self._remove_field(), exclusive=False)
        restore = getattr(self.app, "_restore_tree_focus", None)
        if callable(restore):
            restore()

    def cycle_suggestion(self, direction: int) -> None:
        """Fill the field with the next (or previous) match, cycling at the ends."""
        if not self._matches:
            return
        index = self._matches.index(self._pick) if self._pick in self._matches else -1
        self._pick = self._matches[(index + direction) % len(self._matches)]
        field = self.query_one("#command-bar-input", Input)
        field.value = self._pick
        field.cursor_position = len(self._pick)
        self._render_suggestions()

    async def _remove_field(self) -> None:
        for field in self.query(Input):
            await field.remove()

    def _show_error(self, message: str) -> None:
        error = self.query_one("#command-bar-error", Static)
        error.update(message)
        error.set_class(not message, "-empty")

    def _match(self, text: str) -> list[str]:
        """Candidates for *text*: prefix matches first, then substring matches."""
        folded = text.casefold()
        if not folded:
            return self._candidates[:_MAX_SUGGESTIONS]
        prefix = [c for c in self._candidates if c.casefold().startswith(folded)]
        rest = [c for c in self._candidates if c not in prefix and folded in c.casefold()]
        return (prefix + rest)[:_MAX_SUGGESTIONS]

    def _render_suggestions(self) -> None:
        view = self.query_one("#command-bar-suggestions", Static)
        if not self._matches:
            view.update("")
            view.set_class(True, "-empty")
            return
        parts = [f"› {name}" if name == self._pick else f"  {name}" for name in self._matches]
        view.update("   ".join(parts))
        view.set_class(False, "-empty")

    def on_input_changed(self, event: Input.Changed) -> None:
        event.stop()
        self._show_error("")
        if event.value == self._pick:
            return  # a programmatic fill from cycling: keep the pick and the list
        self._pick = None
        self._matches = self._match(event.value)
        self._render_suggestions()

    def on_input_submitted(self, event: Input.Submitted) -> None:
        event.stop()
        submit = self._submit
        if submit is None:
            return
        error = submit(event.value)
        if error:
            self._show_error(error)
            return
        self.close()

    def on_descendant_blur(self, _event: events.DescendantBlur) -> None:
        # Clicking anywhere else leaves the bar, as it leaves the inline rename.
        if self.is_open and not self.has_focus_within:
            self.call_after_refresh(self._close_if_unfocused)

    def _close_if_unfocused(self) -> None:
        if self.is_open and not self.has_focus_within:
            self.close()


__all__ = ["CommandBar"]
