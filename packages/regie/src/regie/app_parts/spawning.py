"""Spawning and resuming: the harnesses on offer, the directory prompt, the approval choice."""

from __future__ import annotations

import shlex
from dataclasses import replace
from functools import partial
from pathlib import Path

from regie.app_parts._shared import _AppBase
from regie.contracts import ProgramSpec
from regie.resume import ResumeCandidate, ResumeDiscovery, discover_resume_sessions
from regie.spawn import SpawnChoice, spawn_approval, spawn_choices
from regie.tmux.command import TmuxError
from regie.widgets import ParticipantTree
from regie.widgets.command_bar import CommandBar
from regie.widgets.directory_input import normalize_directory
from regie.widgets.spawn_leaf import SpawnLeaf


class SpawnResume(_AppBase):
    async def load_resume_sessions(self) -> ResumeDiscovery:
        """Load the dead sessions on the resume lane's isolated ordinary-request connection."""
        async with self._resume_discovery_lock:
            discovery = await discover_resume_sessions(self._clients.resume)
        if not self._harnesses:  # catalog not loaded yet: nothing to judge by
            return discovery
        installed = {entry.name for entry in self._installed_harnesses}
        return replace(
            discovery,
            candidates=tuple(
                candidate for candidate in discovery.candidates if candidate.harness in installed
            ),
        )

    def _spawn_choices(self) -> tuple[SpawnChoice, ...]:
        return spawn_choices(self._installed_harnesses, self.settings.favourite)

    def icon_for_harness(self, harness: str) -> str | None:
        """Return the daemon-advertised icon for one canonical harness."""
        return next((entry.icon for entry in self._harnesses if entry.name == harness), None)

    def action_spawn(self) -> None:
        """Open the options menu on the harnesses, the cursor on the first."""
        self.query_one(ParticipantTree).open_menu("spawn")

    def action_programs(self) -> None:
        """Open the options menu on the programs list, the cursor on the first."""
        self.query_one(ParticipantTree).open_menu("programs")

    def launch_program(self, spec: ProgramSpec) -> None:
        """Launch one configured program picked from the options menu list."""
        cwd = Path(spec.cwd).expanduser() if spec.cwd else Path.cwd()
        if not cwd.is_absolute():
            cwd = Path.cwd() / cwd
        self.run_worker(self._launch_program(spec.argv, cwd=cwd), exclusive=False)

    async def action_run_program(self) -> None:
        """Ask for a command line and start it as a program row in Régie's own session."""
        cwd = Path.cwd()

        def receive(value: str) -> str | None:
            try:
                argv = shlex.split(value)
            except ValueError as exc:
                return f"invalid command line: {exc}"
            if not argv:
                return "type a command, or esc to cancel"
            self.run_worker(self._launch_program(tuple(argv), cwd=cwd), exclusive=False)
            return None

        await self.query_one(CommandBar).open(
            "run program",
            on_submit=receive,
            placeholder=f"command [args…]   (in {cwd})",
            hint="⏎ run   esc cancel",
        )

    async def _launch_program(self, argv: tuple[str, ...], *, cwd: Path) -> None:
        try:
            pane_id = await self.presentation.run_program(argv, cwd=str(cwd))
        except TmuxError as exc:
            self.notify(f"could not start the program: {exc}", severity="warning")
            return
        # No success notification: the new row appearing in the tree is the feedback.
        projection = self._state.projection
        if projection is not None and self._view_active:
            await self._refresh_unmanaged(projection, force=True)
            if (current := self._state.projection) is not None:
                self._show_projection(current)
            self._present_program(pane_id)

    def _present_program(self, pane_id: str) -> None:
        """A program launched from Régie opens selected, staged and focused, like a spawn."""
        tree = self.query_one(ParticipantTree)
        if ("u", pane_id) not in tree.selectable_keys:
            return  # discovery has not seen the pane yet; the next poll will
        self.select_tree_item(("u", pane_id), pane_id)
        self._submit_presentation("open", partial(self._stage_selected, "open", None, pane_id))

    def spawn_harness(self, harness: str) -> None:
        """Show the new agent's row in the tree and ask for its directory on it."""
        approval = self._spawn_approval(harness)
        if approval is None:
            return
        if self._state.projection is None:
            self.notify("orchestration state has not loaded yet", severity="warning")
            return
        self._pending_spawn = {
            "harness": harness,
            "icon": self.icon_for_harness(harness),
            "status": "idle",
            "name": "new agent",
            "approval": approval,
        }
        self._show_projection(self._state.projection)
        self.call_after_refresh(self._begin_spawn_directory)

    def _begin_spawn_directory(self) -> None:
        row = self.query_one(ParticipantTree)._key_widgets.get(("n", "new"))
        if isinstance(row, SpawnLeaf):
            self.run_worker(row.begin_rename(), exclusive=False)
        else:
            self.cancel_pending_spawn()

    def submit_pending_spawn(self, value: str) -> str | None:
        """Launch the pending spawn in *value*; return why not, keeping the row open."""
        pending = self._pending_spawn
        if pending is None:
            return None
        try:
            cwd = normalize_directory(value, base_dir=Path.cwd())
        except ValueError as exc:
            return str(exc)
        self.cancel_pending_spawn()
        harness, approval = str(pending["harness"]), str(pending["approval"])
        self._start_action(self.submit_spawn(harness, "", approval, cwd=cwd))
        return None

    def cancel_pending_spawn(self) -> None:
        if self._pending_spawn is None:
            return
        self._pending_spawn = None
        if (projection := self._state.projection) is not None:
            self._show_projection(projection)
        self._restore_tree_focus()

    def _spawn_approval(self, harness: str) -> str | None:
        choice = next(
            (item for item in self._spawn_choices() if item.harness == harness),
            None,
        )
        if choice is None:
            self.notify("harness is not in the public catalog", severity="warning")
            return None
        if not choice.enabled:
            self.notify(choice.reason or "harness launch is unavailable", severity="warning")
            return None
        approval = spawn_approval(choice)
        if approval is None:
            detail = (
                "approval policies are absent from the public catalog"
                if choice.approvals is None
                else f"no safe automatic choice among {', '.join(choice.approvals) or 'none'}"
            )
            self.notify(f"cannot spawn {harness}: {detail}", severity="warning")
        return approval

    def resume_dead_session(self, candidate: ResumeCandidate) -> None:
        """Resume the trusted dead session picked in the options menu."""
        if not candidate.available:
            self.notify(candidate.reason or "session cannot be resumed", severity="warning")
            return
        approval = self._spawn_approval(candidate.harness)
        if approval is not None:
            self._start_action(self.submit_resume(candidate, "", approval))
