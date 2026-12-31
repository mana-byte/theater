"""Session control prompts and their public-capability submissions."""

from __future__ import annotations

from regie.app_parts._shared import _AppBase
from regie.controllers.actions import ActionRecord
from regie.controllers.controls import format_controls_report
from regie.controllers.staging import StageOutcome
from regie.resume import ResumeCandidate
from regie.tmux.command import TmuxError
from regie.ui_constants import REGIE_CONTROLS_REPORT_TIMEOUT_SECONDS
from regie.widgets import ParticipantTree
from regie.widgets.command_bar import CommandBar
from theater.frontend import (
    FrontendClientError,
    FrontendResponseError,
    FrontendTransportError,
)


class ControlActions(_AppBase):
    def capability_reason(self, participant_id: str, action: str) -> str | None:
        """Return a public capability refusal without inferring harness-specific policy."""
        projection = self._state.projection
        if projection is None:
            return "orchestration state has not loaded"
        if projection.stale:
            return "orchestration state is stale; wait for a fresh snapshot"
        participant = projection.participants.get(participant_id)
        if participant is None:
            return "participant is not in the active public projection"
        capability = participant.actions.get(action)
        if capability is None:
            return "action is not advertised by the public projection"
        if capability.supported and capability.route_available and capability.admissible:
            return None
        return capability.reason or capability.detail or "action is currently unavailable"

    def _control_refusal(self, participant_id: str, action: str) -> ActionRecord | None:
        reason = self.capability_reason(participant_id, action)
        return self._actions.refuse_locally(action, participant_id, reason) if reason else None

    async def action_send(self) -> None:
        await self._prompt_control("send", self.submit_send)

    async def action_queue_followup(self) -> None:
        await self._prompt_control("followup", self.submit_followup, hint="⏎ queue   esc cancel")

    async def _prompt_control(
        self, verb: str, submit: object, *, hint: str = "⏎ send   esc cancel"
    ) -> None:
        participant_id = self._selected_id()
        if participant_id is None:
            return
        participant = self._state.projection and self._state.projection.participants.get(
            participant_id
        )
        target = (participant and participant.name) or participant_id

        def receive(prompt: str) -> str | None:
            if not prompt.strip():
                return "type a message, or esc to cancel"
            assert callable(submit)
            self._start_action(submit(participant_id, prompt.strip()))
            return None

        await self.query_one(CommandBar).open(
            f"{verb} → {target}", on_submit=receive, placeholder="message", hint=hint
        )

    def action_interrupt_session(self) -> None:
        participant_id = self._selected_id()
        if participant_id is None:
            return
        self._start_action(self.submit_interrupt(participant_id))

    async def _show_controls(self, participant_id: str) -> None:
        async with self._controls_inspection_lock:
            try:
                controls = (await self._clients.controls.controls.get(participant_id)).value
            except (
                FrontendClientError,
                FrontendResponseError,
                FrontendTransportError,
                TypeError,
            ) as exc:
                self.notify(f"controls unavailable: {exc}", severity="warning")
                return
        self.notify(
            format_controls_report(controls),
            title="Session controls",
            timeout=REGIE_CONTROLS_REPORT_TIMEOUT_SECONDS,
            markup=False,
        )

    def action_kill(self) -> None:
        if self._usage_panel.in_footer:
            return
        tree = self.query_one(ParticipantTree)
        if tree.selected_key is not None and tree.selected_key[0] == "s":
            row = tree._key_widgets.get(tree.selected_key)
            # A folded group goes with its heading: every agent it hides is killed too.
            # Program panes the group hides are left running: they are not daemon
            # participants, and killing a user's editor with unsaved work is unrecoverable.
            projection = self._state.projection
            participants = projection.participants if projection is not None else {}
            for participant_id in sorted(getattr(row, "folded_ids", ())):
                if participant_id in participants:
                    self._start_action(self.submit_termination(participant_id))
            self.delete_separator(tree.selected_key[1])
            return
        participant_id = self._selected_id()
        if participant_id is None:
            pane_id = self._selected_unmanaged_pane()
            if pane_id is not None:
                self.run_worker(self._kill_program(pane_id), exclusive=False)
                return
            return
        self._start_action(self.submit_termination(participant_id))

    async def _kill_program(self, pane_id: str) -> None:
        """Kill a program row locally; the presentation layer gates on fresh absence."""
        try:
            await self.presentation.kill_program_pane(pane_id)
        except TmuxError as exc:
            self.notify(str(exc), severity="warning")
            return
        self._program_aliases.pop(pane_id, None)
        projection = self._state.projection
        if projection is not None and self._view_active:
            await self._refresh_unmanaged(projection, force=True)
            if (current := self._state.projection) is not None:
                self._show_projection(current)

    async def submit_send(self, participant_id: str, prompt: str) -> ActionRecord:
        if refusal := self._control_refusal(participant_id, "send"):
            return refusal
        return await self._actions.send(participant_id, prompt)

    async def submit_followup(self, participant_id: str, prompt: str) -> ActionRecord:
        if refusal := self._control_refusal(participant_id, "queue_followup"):
            return refusal
        return await self._actions.queue_followup(participant_id, prompt)

    async def submit_interrupt(self, participant_id: str) -> ActionRecord:
        if refusal := self._control_refusal(participant_id, "interrupt"):
            return refusal
        return await self._actions.interrupt(participant_id)

    async def submit_termination(self, participant_id: str) -> ActionRecord:
        projection = self._state.projection
        participant = None if projection is None else projection.participants.get(participant_id)
        if participant is not None:
            result = await self._staging.unstage_participant(participant)
            if result is not None:
                if result.outcome is StageOutcome.FAILED:
                    return self._actions.refuse_locally(
                        "terminate",
                        participant_id,
                        result.reason or "could not release staged pane",
                    )
                self._show_stage_result(result)
        if self._tree_layout.container_of(participant_id) in self._tree_layout.groups:
            self._tree_layout.unplace(participant_id)
            self._save_tree_layout()
        # A kill announces itself: the row leaves with the reverse reveal, roots included.
        self.query_one(ParticipantTree).announce_kill(participant_id)
        return await self._actions.terminate(participant_id)

    async def submit_spawn(
        self,
        harness: str,
        prompt: str,
        approval: str,
        *,
        cwd: str,
    ) -> ActionRecord:
        return await self._actions.spawn(harness, prompt, approval, cwd=cwd)

    async def submit_resume(
        self,
        candidate: ResumeCandidate,
        prompt: str,
        approval: str,
    ) -> ActionRecord:
        if not candidate.available or candidate.cwd is None or candidate.session_id is None:
            return self._actions.refuse_locally(
                "resume",
                candidate.participant_id,
                candidate.reason or "session cannot be resumed",
            )
        return await self._actions.resume(
            candidate.participant_id,
            harness=candidate.harness,
            cwd=candidate.cwd,
            session_id=candidate.session_id,
            approval=approval,
            prompt=prompt,
        )

    async def retry_action(self, action: str, target_id: str) -> ActionRecord | None:
        """Retry only an explicitly selected uncertain action with its retained key."""
        return await self._actions.retry(action, target_id)

    def latest_uncertain_action(self) -> ActionRecord | None:
        return next(
            (
                record
                for record in reversed(self._actions.records)
                if record.state.value == "uncertain"
            ),
            None,
        )

    def retry_latest_action(self) -> None:
        record = self.latest_uncertain_action()
        if record is not None:
            self._start_action(self.retry_action(record.action, record.target_id))
