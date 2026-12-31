"""App tests for dormant grouped sessions: discovery, Enter whole-group resume, and x delete."""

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
from theater.frontend import AcceptedOperation, ErrorValue, FrontendResponseError, Operation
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


async def test_enter_on_subgroup_resumes_whole_root_group_with_max_2_concurrency(
    tmp_path: Path,
) -> None:
    layout_path = tmp_path / "tree-layout.json"
    layout = TreeLayout()
    outer = layout.create_group("Project")
    inner = layout.create_group("Workers", container_key=outer)
    layout.place("old-1", outer)
    layout.place("old-2", inner)
    layout.place("old-3", inner)
    layout.place("old-fail", outer)
    layout.saved_names = {
        "old-1": "lead",
        "old-2": "worker-a",
        "old-3": "worker-b",
        "old-fail": "broken",
    }
    layout.save(layout_path)

    app, client, presentation = build_app(
        tree_layout_path=layout_path,
        projection=replace(make_projection(), participants=MappingProxyType({})),
    )
    client.participants.records = {
        "old-1": _dead_restart("old-1", session_id="sess-1"),
        "old-2": _dead_restart("old-2", session_id="sess-2"),
        "old-3": _dead_restart("old-3", session_id="sess-3"),
        "old-fail": _dead_restart("old-fail", session_id="sess-fail"),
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
        await wait_until(
            pilot,
            lambda: not app._dormant.resuming_groups and not app._dormant.sessions,
        )

    assert peak[0] <= 2
    assert len(resumed_calls) == 4
    assert all(call["approval"] == "manual" and call["prompt"] is None for call in resumed_calls)
    assert {call["name"] for call in resumed_calls} == {"lead", "worker-a", "worker-b", "broken"}
    assert notifications == []
    assert presentation.staged == []

    saved, warning = TreeLayout.load(layout_path)
    assert warning is None
    assert saved.orders[outer] == [inner, "new-sess-1"]
    assert saved.orders[inner] == ["new-sess-2", "new-sess-3"]
    assert saved.saved_names == {
        "new-sess-1": "lead",
        "new-sess-2": "worker-a",
        "new-sess-3": "worker-b",
    }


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


async def test_manual_kill_unplaces_grouped_agent_immediately(tmp_path: Path) -> None:
    layout_path = tmp_path / "tree-layout.json"
    layout = TreeLayout()
    group = layout.create_group("Team")
    layout.place("p1", group)
    layout.save(layout_path)

    p1 = make_participant("p1", name="alpha", cwd="/tmp/repo")
    projection = replace(make_projection(), participants=MappingProxyType({p1.participant_id: p1}))
    app, client, _presentation = build_app(tree_layout_path=layout_path, projection=projection)

    async with app.run_test() as pilot:
        tree = app.query_one(ParticipantTree)
        await wait_until(pilot, lambda: ("p", "p1") in tree.selectable_keys)
        tree.select_key(("p", "p1"))
        await pilot.press("x")
        await wait_until(pilot, lambda: "p1" in client.participants.terminated)

    saved, warning = TreeLayout.load(layout_path)
    assert warning is None
    assert "p1" not in saved.orders[group]
    assert "p1" not in saved.saved_names
