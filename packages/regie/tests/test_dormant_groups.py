"""Unit tests for grouped dormant persistence, probing, and bounded resume."""

from __future__ import annotations

import json
from pathlib import Path
from types import MappingProxyType, SimpleNamespace

from regie.dormant import (
    DormantSession,
    ResumeOutcome,
    is_unexpected_dormant,
    probe_dormant_sessions,
    resume_dormant_session,
)
from regie.tree import tree_for_projection
from regie.tree_layout import TreeLayout

from theater.frontend import (
    AcceptedOperation,
    ErrorValue,
    EventCursor,
    FrontendResponseError,
    FrontendTransportError,
    Operation,
    Participant,
    StateProjection,
)
from theater.frontend.dto import Response


def _participant(
    participant_id: str,
    *,
    status: str = "dead",
    harness: str = "codex",
    cwd: str | None = "/tmp/repo",
    name: str | None = None,
    session_id: str | None = "sess-1",
    resume_state: str | None = "resumable",
    termination_reason: str | None = "terminal_runtime_restarted",
) -> Participant:
    return Participant.from_wire(
        {
            "participant_id": participant_id,
            "origin": "spawned",
            "harness": harness,
            "status": status,
            "owner": {"kind": "local_operator", "revision": 1},
            "name": name,
            "cwd": cwd,
            "addressable": False,
            "presence": "absent",
            "actions": {},
            "transcript_identity": (
                {"state": "trusted", "session_id": session_id} if session_id is not None else None
            ),
            "resume_state": resume_state,
            "termination_reason": termination_reason,
        }
    )


def test_tree_layout_saved_names_round_trip_and_v2_compat(tmp_path: Path) -> None:
    path = tmp_path / "tree-layout.json"
    path.write_text(
        json.dumps(
            {
                "version": 2,
                "orders": {"grp:aaaaaaaa": ["p1"]},
                "groups": {"grp:aaaaaaaa": {"name": "Work"}},
            }
        )
        + "\n",
        encoding="utf-8",
    )
    layout, warning = TreeLayout.load(path)
    assert warning is None
    assert layout.saved_names == {}

    assert layout.sync_group_names({"p1": "billing-fix", "ungrouped": "ignored"}) is True
    assert layout.saved_names == {"p1": "billing-fix"}
    layout.save(path)

    reloaded, warning = TreeLayout.load(path)
    assert warning is None
    assert reloaded.saved_names == {"p1": "billing-fix"}

    reloaded.unplace("p1")
    assert reloaded.saved_names == {}


def test_tree_layout_nested_root_resolution_replace_and_dormant_delete() -> None:
    layout = TreeLayout()
    outer = layout.create_group("Outer")
    inner = layout.create_group("Inner", container_key=outer)
    layout.place("p1", outer, index=0)
    layout.place("p2", inner)
    layout.place("p3", outer)
    layout.saved_names["p2"] = "worker-two"

    assert layout.root_group_of("p2") == outer
    assert layout.root_group_of(inner) == outer
    assert layout.root_group_of(outer) == outer
    assert layout.group_tree_ids(outer) == [outer, inner]
    assert layout.group_member_ids(outer) == ["p1", "p3", "p2"]

    assert layout.replace_member("p2", "p2-new") is True
    assert layout.orders[inner] == ["p2-new"]
    assert layout.saved_names == {"p2-new": "worker-two"}

    # Deleting outer when the tree has dormant members drops dormant subgroups cleanly.
    assert layout.delete_group(outer, live_ids=(), dormant_ids={"p1", "p2-new", "p3"}) is True
    assert layout.groups == {}
    assert layout.saved_names == {}


def test_tree_layout_delete_group_keeps_live_and_empty_subgroups_when_not_dormant() -> None:
    layout = TreeLayout()
    outer = layout.create_group("Outer")
    dormant_sub = layout.create_group("DormantSub", container_key=outer)
    live_sub = layout.create_group("LiveSub", container_key=outer)
    layout.place("dead-1", dormant_sub)
    layout.place("live-1", live_sub)

    assert layout.delete_group(outer, live_ids=["live-1"], dormant_ids={"dead-1"}) is True
    assert outer not in layout.groups
    assert dormant_sub not in layout.groups
    assert live_sub in layout.groups
    assert live_sub in layout.orders[""]

    # Deleting an ordinary non-dormant group preserves an empty subgroup.
    live_outer = layout.create_group("LiveOuter")
    empty_sub = layout.create_group("EmptySub", container_key=live_outer)
    assert layout.delete_group(live_outer, live_ids=(), dormant_ids=()) is True
    assert empty_sub in layout.groups


def test_is_unexpected_dormant_filters_strictly() -> None:
    assert is_unexpected_dormant(
        _participant("p1", termination_reason="tmux_restart"),
        installed_harnesses={"codex"},
        saved_name="saved-alias",
    ) == DormantSession("p1", "codex", "/tmp/repo", "sess-1", name="saved-alias")
    assert (
        is_unexpected_dormant(
            _participant("p2", termination_reason="terminal_runtime_restarted"),
            installed_harnesses={"codex"},
        )
        is not None
    )
    for kwargs in (
        {"termination_reason": None},
        {"termination_reason": "spawn_failed"},
        {"termination_reason": "forgotten"},
        {"status": "idle"},
        {"resume_state": "owned_by_live"},
        {"resume_state": "no_session_id"},
        {"resume_state": "untrusted"},
        {"cwd": None},
        {"session_id": None},
        {"harness": "missing-cli"},
    ):
        assert (
            is_unexpected_dormant(
                _participant("p-bad", **kwargs),
                installed_harnesses={"codex"},
            )
            is None
        )


async def test_probe_dormant_sessions_never_prunes_empty_catalog_or_missing_harness() -> None:
    records = {
        "restart-ok": _participant("restart-ok", termination_reason="terminal_runtime_restarted"),
        "missing-cli": _participant(
            "missing-cli",
            harness="claude",
            termination_reason="terminal_runtime_restarted",
        ),
        "normal-exit": _participant("normal-exit", termination_reason=None),
        "still-live": _participant("still-live", status="idle", termination_reason=None),
    }

    class _FakeParticipants:
        async def get(self, pid: str) -> object:
            if pid == "transient":
                raise FrontendTransportError("daemon disconnected")
            if pid not in records:
                raise FrontendResponseError(
                    Response(request_id=1, ok=False, error=ErrorValue("not_found", "gone"))
                )
            return SimpleNamespace(value=records[pid])

    client = SimpleNamespace(participants=_FakeParticipants())
    # Empty catalog must never prune anything.
    found_empty, stale_empty = await probe_dormant_sessions(
        client,  # type: ignore[arg-type]
        ["restart-ok", "missing-cli", "normal-exit"],
        saved_names={},
        installed_harnesses=set(),
    )
    assert found_empty == {}
    assert stale_empty == set()

    # Uninstalled harness is skipped without pruning; only definitive non-dormant rows prune.
    found, stale = await probe_dormant_sessions(
        client,  # type: ignore[arg-type]
        ["restart-ok", "missing-cli", "normal-exit", "still-live", "gc-gone", "transient", "%42"],
        saved_names={"restart-ok": "my-chat"},
        installed_harnesses={"codex"},
    )
    assert set(found) == {"restart-ok"}
    assert found["restart-ok"].name == "my-chat"
    assert stale == {"normal-exit", "gc-gone"}


async def test_resume_dormant_session_retries_without_name_on_name_taken() -> None:
    calls: list[dict[str, object]] = []

    class _Participants:
        async def spawn(self, harness, prompt, approval, **kwargs):
            calls.append({"harness": harness, "prompt": prompt, "approval": approval, **kwargs})
            if kwargs.get("name") == "taken-alias":
                raise FrontendResponseError(
                    Response(
                        request_id=1,
                        ok=False,
                        error=ErrorValue("name_taken", "already in use"),
                    )
                )
            return SimpleNamespace(
                value=AcceptedOperation(
                    operation_id="op-1", state="succeeded", participant_id="new-id"
                )
            )

    client = SimpleNamespace(participants=_Participants(), operations=SimpleNamespace())
    session = DormantSession("old-id", "codex", "/tmp/repo", "sess-1", name="taken-alias")
    outcome = await resume_dormant_session(
        lambda: client,  # type: ignore[arg-type]
        client,  # type: ignore[arg-type]
        session,
        approval="manual",
    )
    assert outcome == ResumeOutcome("succeeded", "new-id")
    assert len(calls) == 2
    assert calls[0]["name"] == "taken-alias"
    assert calls[0]["approval"] == "manual"
    assert calls[0]["prompt"] is None
    assert "name" not in calls[1]


async def test_resume_dormant_session_distinguishes_permanent_vs_transient_failure() -> None:
    class _PendingParticipants:
        async def spawn(self, harness, prompt, approval, **kwargs):
            del harness, prompt, approval, kwargs
            return SimpleNamespace(
                value=AcceptedOperation(
                    operation_id="op-2", state="pending", participant_id="pending-id"
                )
            )

    class _Operations:
        def __init__(self, state: str, *, timed_out: bool = False) -> None:
            self._state = state
            self._timed_out = timed_out

        async def wait(self, op_id: str, *, wait_seconds: float):
            del wait_seconds
            op = Operation.from_wire(
                {
                    "operation_id": op_id,
                    "kind": "spawn",
                    "state": self._state,
                    "phase": self._state,
                    "actor": {"client_id": "regie"},
                    "target_ids": ["pending-id"],
                    "created_at": 1.0,
                    "updated_at": 1.0,
                    "result": (
                        {"participant_id": "bound-id"} if self._state == "succeeded" else None
                    ),
                }
            )
            return SimpleNamespace(value=SimpleNamespace(timed_out=self._timed_out, operation=op))

    class _TransportFailParticipants:
        async def spawn(self, *args, **kwargs):
            del args, kwargs
            raise FrontendTransportError("daemon restarting")

    session = DormantSession("old-id", "codex", "/tmp/repo", "sess-1")
    ok_client = SimpleNamespace(
        participants=_PendingParticipants(), operations=_Operations("succeeded")
    )
    assert await resume_dormant_session(
        lambda: ok_client,  # type: ignore[arg-type]
        ok_client,  # type: ignore[arg-type]
        session,
        approval="manual",
    ) == ResumeOutcome("succeeded", "bound-id")

    fail_client = SimpleNamespace(
        participants=_PendingParticipants(), operations=_Operations("failed")
    )
    assert await resume_dormant_session(
        lambda: fail_client,  # type: ignore[arg-type]
        fail_client,  # type: ignore[arg-type]
        session,
        approval="manual",
    ) == ResumeOutcome("permanent_failure")

    timeout_client = SimpleNamespace(
        participants=_PendingParticipants(), operations=_Operations("pending", timed_out=True)
    )
    assert await resume_dormant_session(
        lambda: timeout_client,  # type: ignore[arg-type]
        timeout_client,  # type: ignore[arg-type]
        session,
        approval="manual",
    ) == ResumeOutcome("transient_failure")

    transport_client = SimpleNamespace(
        participants=_TransportFailParticipants(), operations=SimpleNamespace()
    )
    assert await resume_dormant_session(
        lambda: transport_client,  # type: ignore[arg-type]
        transport_client,  # type: ignore[arg-type]
        session,
        approval="manual",
    ) == ResumeOutcome("transient_failure")


def test_tree_for_projection_renders_dormant_only_inside_groups_with_recursive_count() -> None:
    layout = TreeLayout()
    outer = layout.create_group("Backend")
    inner = layout.create_group("Auth", container_key=outer)
    layout.place("d1", outer)
    layout.place("d2", inner)
    layout.orders[""].append("d-root")

    projection = StateProjection(
        cursor=EventCursor("epoch-1", 1),
        participants=MappingProxyType({}),
        operations=MappingProxyType({}),
        jobs=MappingProxyType({}),
        providers=MappingProxyType({}),
        workspaces=MappingProxyType({}),
    )
    dormant = {
        "d1": DormantSession("d1", "codex", "/tmp/api", "s1", name="api-chat"),
        "d2": DormantSession("d2", "codex", "/tmp/auth", "s2", name="auth-chat"),
        "d-root": DormantSession("d-root", "codex", "/tmp/r", "s3", name="root-chat"),
    }
    tree = tree_for_projection(projection, layout=layout, dormant=dormant)
    assert len(tree) == 1
    outer_node = tree[0]
    assert outer_node["kind"] == "separator"
    assert outer_node["count"] == 2
    assert outer_node["dormant_count"] == 2
    assert [child["id"] for child in outer_node["children"]] == [inner, "d1"]
