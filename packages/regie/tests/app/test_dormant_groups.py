"""App tests for dormant grouped sessions: discovery, whole-group resume, and x delete."""

from __future__ import annotations

import asyncio
from dataclasses import replace
from pathlib import Path
from types import MappingProxyType, SimpleNamespace

from regie.tree_layout import TreeLayout
from regie.widgets import ParticipantTree
from regie.widgets.separator import SeparatorRow

from packages.regie.tests.support.app_fakes import (
    FakeClient,
    build_app,
    make_participant,
    make_projection,
)
from packages.regie.tests.support.waiting import wait_until
from theater.frontend import (
    AcceptedOperation,
    ErrorValue,
    FrontendResponseError,
    FrontendTransportError,
    Operation,
)
from theater.frontend import ResumeCandidate as PublicResumeCandidate
from theater.frontend.dto import Response


def _dead_restart(pid: str, *, session_id: str, cwd: str = "/tmp/repo"):
    return make_participant(
        pid,
        name=None,
        status="dead",
        cwd=cwd,
        transcript_identity={"state": "trusted", "session_id": session_id},
        resume_state="resumable",
        termination_reason="terminal_runtime_restarted",
    )


def _install_fake_resume_handlers(client: FakeClient) -> tuple[list[dict[str, object]], list[int]]:
    active = 0
    peak = [0]
    resumed_calls: list[dict[str, object]] = []
    op_counter = 0

    async def fake_spawn(
        harness, prompt, approval, *, idempotency_key, cwd=None, resume=None, name=None
    ):
        nonlocal active, op_counter
        del idempotency_key
        active += 1
        peak[0] = max(peak[0], active)
        resumed_calls.append(
            {
                "harness": harness,
                "prompt": prompt,
                "approval": approval,
                "cwd": cwd,
                "resume": resume,
                "name": name,
            }
        )
        try:
            await asyncio.sleep(0.05)
            if resume == "sess-fail":
                raise FrontendResponseError(
                    Response(
                        request_id=1,
                        ok=False,
                        error=ErrorValue("bad_request", "cannot resume"),
                    )
                )
            if resume == "sess-transient":
                raise FrontendTransportError("daemon momentarily unavailable")
            op_counter += 1
            return SimpleNamespace(
                value=AcceptedOperation(
                    operation_id=f"op-{op_counter}",
                    state="pending",
                    participant_id=f"new-{resume}",
                )
            )
        finally:
            active -= 1

    async def fake_wait(op_id: str, *, wait_seconds: float = 30.0):
        del wait_seconds
        await asyncio.sleep(0.02)
        op = Operation.from_wire(
            {
                "operation_id": op_id,
                "kind": "spawn",
                "state": "succeeded",
                "phase": "succeeded",
                "actor": {"client_id": "regie"},
                "target_ids": ["new"],
                "created_at": 1.0,
                "updated_at": 1.0,
            }
        )
        return SimpleNamespace(value=SimpleNamespace(timed_out=False, operation=op))

    client.participants.spawn = fake_spawn  # type: ignore[method-assign]
    client.operations = SimpleNamespace(wait=fake_wait)  # type: ignore[attr-defined]
    return resumed_calls, peak


async def test_enter_on_subgroup_resumes_whole_root_group_and_keeps_transient_failures(
    tmp_path: Path,
) -> None:
    layout_path = tmp_path / "tree-layout.json"
    layout = TreeLayout()
    outer = layout.create_group("Project")
    inner = layout.create_group("Workers", container_key=outer)
    layout.place("old-1", outer)
    layout.place("old-2", inner)
    layout.place("old-fail", outer)
    layout.place("old-transient", inner)
    layout.saved_names = {
        "old-1": "lead",
        "old-2": "worker-a",
        "old-fail": "broken",
        "old-transient": "flaky",
    }
    layout.save(layout_path)

    app, client, presentation = build_app(
        tree_layout_path=layout_path,
        projection=replace(make_projection(), participants=MappingProxyType({})),
    )
    client.participants.records = {
        "old-1": _dead_restart("old-1", session_id="sess-1"),
        "old-2": _dead_restart("old-2", session_id="sess-2"),
        "old-fail": _dead_restart("old-fail", session_id="sess-fail"),
        "old-transient": _dead_restart("old-transient", session_id="sess-transient"),
    }
    resumed_calls, peak = _install_fake_resume_handlers(client)

    notifications: list[str] = []
    original_notify = app.notify
    app.notify = lambda message, *a, **kw: (  # type: ignore[method-assign]
        notifications.append(str(message)),
        original_notify(message, *a, **kw),
    )[1]

    async with app.run_test() as pilot:
        tree = app.query_one(ParticipantTree)
        await wait_until(
            pilot,
            lambda: all(("d", pid) in tree.selectable_keys for pid in client.participants.records),
        )
        outer_row = tree._key_widgets[("s", outer)]
        assert isinstance(outer_row, SeparatorRow)
        assert "4 dormant · ⏎ resume" in outer_row._render_label().plain

        tree.select_key(("s", inner))
        await pilot.press("enter")
        await wait_until(pilot, lambda: not app._dormant.resuming_groups)

    assert peak[0] <= 2
    assert len(resumed_calls) == 4
    assert all(call["approval"] == "manual" and call["prompt"] is None for call in resumed_calls)
    assert notifications == []
    assert presentation.staged == []

    saved, warning = TreeLayout.load(layout_path)
    assert warning is None
    # Permanent refusal (old-fail) pruned; transient failure (old-transient) retained for retry!
    assert saved.orders[outer] == [inner, "new-sess-1"]
    assert saved.orders[inner] == ["new-sess-2", "old-transient"]
    assert saved.saved_names == {
        "new-sess-1": "lead",
        "new-sess-2": "worker-a",
        "old-transient": "flaky",
    }
    assert "old-transient" in app._dormant.sessions


async def test_app_wide_concurrency_cap_across_two_root_groups(tmp_path: Path) -> None:
    layout_path = tmp_path / "tree-layout.json"
    layout = TreeLayout()
    group_a = layout.create_group("GroupA")
    group_b = layout.create_group("GroupB")
    layout.place("a1", group_a)
    layout.place("a2", group_a)
    layout.place("b1", group_b)
    layout.place("b2", group_b)
    layout.save(layout_path)

    app, client, _presentation = build_app(
        tree_layout_path=layout_path,
        projection=replace(make_projection(), participants=MappingProxyType({})),
    )
    client.participants.records = {
        pid: _dead_restart(pid, session_id=f"s-{pid}") for pid in ("a1", "a2", "b1", "b2")
    }
    resumed_calls, peak = _install_fake_resume_handlers(client)

    async with app.run_test() as pilot:
        tree = app.query_one(ParticipantTree)
        await wait_until(
            pilot,
            lambda: all(("d", pid) in tree.selectable_keys for pid in client.participants.records),
        )
        assert app.resume_dormant_group(group_a) is True
        assert app.resume_dormant_group(group_b) is True
        await wait_until(
            pilot,
            lambda: not app._dormant.resuming_groups and not app._dormant.sessions,
        )

    assert len(resumed_calls) == 4
    assert peak[0] <= 2


async def test_single_resume_menu_hides_dormant_grouped_sessions(tmp_path: Path) -> None:
    layout_path = tmp_path / "tree-layout.json"
    layout = TreeLayout()
    group = layout.create_group("Grouped")
    layout.place("d1", group)
    layout.save(layout_path)

    app, client, _presentation = build_app(
        tree_layout_path=layout_path,
        projection=replace(make_projection(), participants=MappingProxyType({})),
    )
    client.participants.records = {"d1": _dead_restart("d1", session_id="s-d1")}
    client.participants.dead_rows = (
        PublicResumeCandidate.from_wire(
            {
                "participant_id": "d1",
                "harness": "codex",
                "resume_state": "resumable",
                "transcript_identity": {"state": "trusted", "session_id": "s-d1"},
                "cwd": "/tmp/repo",
            }
        ),
        PublicResumeCandidate.from_wire(
            {
                "participant_id": "ungrouped-dead",
                "harness": "codex",
                "resume_state": "resumable",
                "transcript_identity": {"state": "trusted", "session_id": "s-u1"},
                "cwd": "/tmp/repo",
            }
        ),
    )

    async with app.run_test() as pilot:
        tree = app.query_one(ParticipantTree)
        await wait_until(pilot, lambda: ("d", "d1") in tree.selectable_keys)
        await app._menu_fetch_resume()
        assert [item.id for item in app._menu_resume.items] == ["ungrouped-dead"]


async def test_x_deletes_whole_dormant_group_tree_without_resuming(tmp_path: Path) -> None:
    layout_path = tmp_path / "tree-layout.json"
    layout = TreeLayout()
    outer = layout.create_group("OldWork")
    inner = layout.create_group("Sub", container_key=outer)
    layout.place("old-1", outer)
    layout.place("old-2", inner)
    layout.saved_names = {"old-1": "a", "old-2": "b"}
    layout.save(layout_path)

    app, client, _presentation = build_app(
        tree_layout_path=layout_path,
        projection=replace(make_projection(), participants=MappingProxyType({})),
    )
    client.participants.records = {
        "old-1": _dead_restart("old-1", session_id="s1"),
        "old-2": _dead_restart("old-2", session_id="s2"),
    }

    async with app.run_test() as pilot:
        tree = app.query_one(ParticipantTree)
        await wait_until(pilot, lambda: ("d", "old-1") in tree.selectable_keys)
        tree.select_key(("s", outer))
        await pilot.press("x")
        await wait_until(pilot, lambda: ("s", outer) not in tree.selectable_keys)

    assert client.participants.spawned == []
    saved, warning = TreeLayout.load(layout_path)
    assert warning is None
    assert saved.groups == {}
    assert saved.saved_names == {}


async def test_refused_kill_keeps_grouped_agent_in_its_group(tmp_path: Path) -> None:
    layout_path = tmp_path / "tree-layout.json"
    layout = TreeLayout()
    group = layout.create_group("Team")
    layout.place("p1", group)
    layout.save(layout_path)

    p1 = make_participant("p1", name="alpha", cwd="/tmp/repo")
    projection = replace(make_projection(), participants=MappingProxyType({p1.participant_id: p1}))
    app, client, _presentation = build_app(tree_layout_path=layout_path, projection=projection)

    async def refused_terminate(participant_id: str, *, idempotency_key: str):
        del participant_id, idempotency_key
        raise FrontendResponseError(
            Response(
                request_id=1,
                ok=False,
                error=ErrorValue("human_present", "someone is typing"),
            )
        )

    client.participants.terminate = refused_terminate  # type: ignore[method-assign]

    async with app.run_test() as pilot:
        tree = app.query_one(ParticipantTree)
        await wait_until(pilot, lambda: ("p", "p1") in tree.selectable_keys)
        tree.select_key(("p", "p1"))
        await pilot.press("x")
        await pilot.pause()

    saved, warning = TreeLayout.load(layout_path)
    assert warning is None
    assert "p1" in saved.orders[group]
    assert saved.saved_names.get("p1") == "alpha"
