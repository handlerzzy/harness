from __future__ import annotations

import asyncio
from pathlib import Path

import httpx
import pytest

from aster_harness import start_task
from tests.test_local_workers import config, done, repository, tool


@pytest.mark.parametrize("allow_links", [False, True])
async def test_idle_worker_can_sync_parent_changes_before_continuing(tmp_path: Path, allow_links: bool) -> None:
    source = repository(tmp_path)
    if allow_links:
        (source / "link.txt").symlink_to("notes.txt")
    events: list[dict] = []
    notices: asyncio.Queue = asyncio.Queue()
    parent_step = 0
    child_step = 0

    async def respond(request: httpx.Request) -> httpx.Response:
        nonlocal parent_step, child_step
        if request.extensions["aster_agent"] != "main":
            child_step += 1
            if child_step == 1:
                return tool("write", {"path": "worker.txt", "content": "first\n"}, "first-write")
            if child_step == 3:
                return tool("read", {"path": "parent.txt"}, "read-parent")
            return done("Worker finished")
        parent_step += 1
        if parent_step == 1:
            return tool("subagent", {"task": "First change"}, "spawn")
        if parent_step == 2:
            report = await asyncio.wait_for(notices.get(), 30)
            return tool("integrate_worker", {"worker_id": report["child_id"], "run_id": report["run_id"]}, "integrate")
        if parent_step == 3:
            return tool("write", {"path": "parent.txt", "content": "new parent code\n"}, "parent-write")
        if parent_step == 4:
            worker = next(e["child_id"] for e in events if e["type"] == "child_started")
            return tool("subagent", {"worker_id": worker, "task": "Continue", "sync_workspace": True}, "sync")
        if parent_step == 5:
            sync = next(e for e in events if e.get("toolCallId") == "sync" and e["type"] == "tool_execution_end")
            if not sync["isError"]:
                await asyncio.wait_for(notices.get(), 30)
        return done("Done")

    def observe(event: dict) -> None:
        events.append(event)
        if event["type"] == "child_completed":
            notices.put_nowait(event)

    async with httpx.AsyncClient(transport=httpx.MockTransport(respond)) as client:
        task = await start_task(config(source, tmp_path, client, allow_contained_symlinks=allow_links))
        task.subscribe(observe)
        result = await asyncio.wait_for(task.result(), 120)
    assert result.reason == "completed", result.error
    integration = next(e for e in events if e.get("toolCallId") == "integrate" and e["type"] == "tool_execution_end")
    assert integration["result"]["details"]["status"] == "integrated"
    sync = next(e for e in events if e.get("toolCallId") == "sync" and e["type"] == "tool_execution_end")
    assert not sync["isError"], sync
    read = next(e for e in events if e.get("toolCallId") == "read-parent" and e["type"] == "child_tool_execution_end")
    assert not read["child_event"]["isError"]
    assert "new parent code" in str(read["child_event"]["result"])


async def test_sync_retains_unintegrated_changes_and_does_not_redeliver_parent_code(tmp_path: Path) -> None:
    source = repository(tmp_path)
    events: list[dict] = []
    notices: asyncio.Queue = asyncio.Queue()
    parent_step = 0
    child_step = 0

    async def respond(request: httpx.Request) -> httpx.Response:
        nonlocal parent_step, child_step
        if request.extensions["aster_agent"] != "main":
            child_step += 1
            if child_step == 1:
                return tool("write", {"path": "worker.txt", "content": "unintegrated\n"}, "worker-write")
            if child_step == 3:
                return tool("write", {"path": "second.txt", "content": "second\n"}, "second-write")
            return done("Worker finished")
        parent_step += 1
        if parent_step == 1:
            return tool("subagent", {"task": "First change"}, "spawn")
        if parent_step == 2:
            await asyncio.wait_for(notices.get(), 30)
            return tool("write", {"path": "parent.txt", "content": "before sync\n"}, "before-sync")
        if parent_step == 3:
            worker = next(e["child_id"] for e in events if e["type"] == "child_started")
            return tool("subagent", {"worker_id": worker, "task": "Continue", "sync_workspace": True}, "sync")
        if parent_step == 4:
            await asyncio.wait_for(notices.get(), 30)
            return tool("write", {"path": "parent.txt", "content": "after sync\n"}, "after-sync")
        if parent_step == 5:
            reports = [e for e in events if e["type"] == "child_completed"]
            return tool(
                "integrate_worker", {"worker_id": reports[-1]["child_id"], "run_id": reports[-1]["run_id"]}, "integrate"
            )
        return done("Done")

    def observe(event: dict) -> None:
        events.append(event)
        if event["type"] == "child_completed":
            notices.put_nowait(event)

    async with httpx.AsyncClient(transport=httpx.MockTransport(respond)) as client:
        task = await start_task(config(source, tmp_path, client))
        task.subscribe(observe)
        result = await asyncio.wait_for(task.result(), 60)
    assert result.reason == "completed", result.error
    integration = next(e for e in events if e.get("toolCallId") == "integrate" and e["type"] == "tool_execution_end")
    assert integration["result"]["details"]["status"] == "integrated"
    assert (result.workspace / "worker.txt").read_text() == "unintegrated\n"
    assert (result.workspace / "second.txt").read_text() == "second\n"
    assert (result.workspace / "parent.txt").read_text() == "after sync\n"


async def test_sync_conflict_preserves_both_versions_and_does_not_start_task(tmp_path: Path) -> None:
    source = repository(tmp_path)
    events: list[dict] = []
    notices: asyncio.Queue = asyncio.Queue()
    parent_step = 0
    child_step = 0

    async def respond(request: httpx.Request) -> httpx.Response:
        nonlocal parent_step, child_step
        if request.extensions["aster_agent"] != "main":
            child_step += 1
            if child_step == 1:
                return tool("write", {"path": "value.py", "content": "VALUE = 10\n"}, "worker-write")
            return done("Worker finished")
        parent_step += 1
        if parent_step == 1:
            return tool("subagent", {"task": "Change value"}, "spawn")
        if parent_step == 2:
            await asyncio.wait_for(notices.get(), 30)
            return tool("write", {"path": "value.py", "content": "VALUE = 20\n"}, "parent-write")
        if parent_step == 3:
            worker = next(e["child_id"] for e in events if e["type"] == "child_started")
            return tool("subagent", {"worker_id": worker, "task": "Continue", "sync_workspace": True}, "sync")
        return done("Done")

    def observe(event: dict) -> None:
        events.append(event)
        if event["type"] == "child_completed":
            notices.put_nowait(event)

    async with httpx.AsyncClient(transport=httpx.MockTransport(respond)) as client:
        task = await start_task(config(source, tmp_path, client))
        task.subscribe(observe)
        result = await asyncio.wait_for(task.result(), 60)
    assert result.reason == "completed", result.error
    sync = next(e for e in events if e.get("toolCallId") == "sync" and e["type"] == "tool_execution_end")
    assert sync["result"]["details"]["status"] == "conflict"
    assert sync["result"]["details"]["paths"] == ["value.py"]
    assert Path(sync["result"]["details"]["workspace"]).joinpath("value.py").read_text() == "VALUE = 10\n"
    assert (result.workspace / "value.py").read_text() == "VALUE = 20\n"
    assert child_step == 2


async def test_cancelling_during_sync_preserves_both_workspaces(tmp_path: Path, monkeypatch) -> None:
    import threading

    from aster_harness import _task_workers

    source = repository(tmp_path)
    events: list[dict] = []
    notices: asyncio.Queue = asyncio.Queue()
    syncing = threading.Event()
    captured = asyncio.Event()
    captured_thread = threading.Event()
    stopped = asyncio.Event()
    loop = asyncio.get_running_loop()
    release = threading.Event()
    original_capture = _task_workers.capture_git
    parent_step = 0
    child_step = 0

    def slow_capture(root, *args):
        if syncing.is_set() and "/workers/" in str(root) and not captured_thread.is_set():
            captured_thread.set()
            loop.call_soon_threadsafe(captured.set)
            if not release.wait(15):
                raise TimeoutError("test did not release synchronization")
        return original_capture(root, *args)

    monkeypatch.setattr(_task_workers, "capture_git", slow_capture)

    async def respond(request: httpx.Request) -> httpx.Response:
        nonlocal parent_step, child_step
        if request.extensions["aster_agent"] != "main":
            child_step += 1
            if child_step == 1:
                return tool("write", {"path": "worker.txt", "content": "worker\n"}, "worker-write")
            return done("Worker finished")
        parent_step += 1
        if parent_step == 1:
            return tool("subagent", {"task": "First change"}, "spawn")
        if parent_step == 2:
            await asyncio.wait_for(notices.get(), 30)
            return tool("write", {"path": "parent.txt", "content": "parent\n"}, "parent-write")
        if parent_step == 3:
            worker = next(e["child_id"] for e in events if e["type"] == "child_started")
            return tool("subagent", {"worker_id": worker, "task": "Continue", "sync_workspace": True}, "sync")
        return done("Done")

    def observe(event: dict) -> None:
        events.append(event)
        if event["type"] == "child_completed":
            notices.put_nowait(event)
        if event.get("type") == "tool_execution_start" and event.get("toolCallId") == "sync":
            syncing.set()
        if event.get("type") == "task_stop_requested":
            stopped.set()

    async with httpx.AsyncClient(transport=httpx.MockTransport(respond)) as client:
        task = await start_task(config(source, tmp_path, client))
        task.subscribe(observe)
        try:
            await asyncio.wait_for(captured.wait(), 30)
            cancelling = asyncio.create_task(task.cancel())
            await asyncio.wait_for(stopped.wait(), 10)
            release.set()
            await asyncio.wait_for(cancelling, 15)
            result = await asyncio.wait_for(task.result(), 15)
        finally:
            release.set()
    assert result.reason == "cancelled", result.error
    workspace = Path(next(e["workspace"] for e in events if e["type"] == "child_started"))
    assert (workspace / "worker.txt").read_text() == "worker\n"
    assert not (workspace / "parent.txt").exists()
    assert (result.workspace / "parent.txt").read_text() == "parent\n"
    assert not any(e["type"] == "child_workspace_synced" for e in events)
    assert child_step == 2


async def test_parallel_workers_integrate_then_sync_and_integrate_again(tmp_path: Path) -> None:
    source = repository(tmp_path)
    events: list[dict] = []
    notices: asyncio.Queue = asyncio.Queue()
    parent_step = 0
    counts: dict[str, int] = {}
    worker_requests: list[dict] = []

    async def respond(request: httpx.Request) -> httpx.Response:
        nonlocal parent_step
        agent = request.extensions["aster_agent"]
        if agent != "main":
            import json

            if agent == "child-1":
                worker_requests.append(json.loads(request.content))
            counts[agent] = counts.get(agent, 0) + 1
            count = counts[agent]
            if count == 1:
                return tool("write", {"path": f"{agent}.txt", "content": f"{agent} first\n"}, f"write-{agent}")
            if agent == "child-1" and count == 3:
                return tool("read", {"path": "parent.txt"}, "read-parent-second")
            if agent == "child-1" and count == 4:
                return tool("write", {"path": "second.txt", "content": "second round\n"}, "second-write")
            return done("Worker finished")
        parent_step += 1
        if parent_step in (1, 2):
            return tool("subagent", {"task": f"Work {parent_step}"}, f"spawn-{parent_step}")
        if parent_step == 3:
            await asyncio.wait_for(notices.get(), 30)
            await asyncio.wait_for(notices.get(), 30)
        started = [e for e in events if e["type"] == "child_started" and not e.get("continuation")]
        if parent_step in (3, 4):
            report = next(
                e
                for e in events
                if e["type"] == "child_completed" and e["child_id"] == started[parent_step - 3]["child_id"]
            )
            return tool(
                "integrate_worker",
                {"worker_id": report["child_id"], "run_id": report["run_id"]},
                f"integrate-{parent_step}",
            )
        if parent_step == 5:
            return tool("write", {"path": "parent.txt", "content": "new code\n"}, "parent-write")
        if parent_step == 6:
            return tool(
                "subagent",
                {"worker_id": started[0]["child_id"], "task": "Continue work", "sync_workspace": True},
                "sync",
            )
        if parent_step == 7:
            report = await asyncio.wait_for(notices.get(), 30)
            return tool(
                "integrate_worker", {"worker_id": report["child_id"], "run_id": report["run_id"]}, "integrate-second"
            )
        return done("Done")

    def observe(event: dict) -> None:
        events.append(event)
        if event["type"] == "child_completed":
            notices.put_nowait(event)

    async with httpx.AsyncClient(transport=httpx.MockTransport(respond)) as client:
        task = await start_task(config(source, tmp_path, client))
        task.subscribe(observe)
        result = await asyncio.wait_for(task.result(), 60)
    assert result.reason == "completed", result.error
    for call in ("integrate-3", "integrate-4", "integrate-second"):
        event = next(e for e in events if e.get("toolCallId") == call and e["type"] == "tool_execution_end")
        assert event["result"]["details"]["status"] == "integrated"
    assert (result.workspace / "child-1.txt").read_text() == "child-1 first\n"
    assert (result.workspace / "child-2.txt").read_text() == "child-2 first\n"
    assert (result.workspace / "parent.txt").read_text() == "new code\n"
    assert (result.workspace / "second.txt").read_text() == "second round\n"
    messages = str(worker_requests[-1]["messages"])
    assert "Worker finished" in messages
    assert "observations" in messages and "stale" in messages


async def test_running_worker_rejects_sync_without_steering(tmp_path: Path) -> None:
    source = repository(tmp_path)
    events: list[dict] = []
    started = asyncio.Event()
    release = asyncio.Event()
    parent_step = 0

    async def respond(request: httpx.Request) -> httpx.Response:
        nonlocal parent_step
        if request.extensions["aster_agent"] != "main":
            started.set()
            await release.wait()
            return done("Worker finished")
        parent_step += 1
        if parent_step == 1:
            return tool("subagent", {"task": "Work"}, "spawn")
        if parent_step == 2:
            await asyncio.wait_for(started.wait(), 30)
            worker = next(e["child_id"] for e in events if e["type"] == "child_started")
            return tool("subagent", {"worker_id": worker, "task": "Continue", "sync_workspace": True}, "sync-running")
        release.set()
        return done("Done")

    async with httpx.AsyncClient(transport=httpx.MockTransport(respond)) as client:
        task = await start_task(config(source, tmp_path, client))
        task.subscribe(events.append)
        result = await asyncio.wait_for(task.result(), 60)
    assert result.reason == "completed", result.error
    sync = next(e for e in events if e.get("toolCallId") == "sync-running" and e["type"] == "tool_execution_end")
    assert sync["isError"]
    assert "idle" in str(sync["result"])
    assert not any(e["type"] == "child_message_accepted" for e in events)
    assert not any(e["type"] == "child_workspace_synced" for e in events)
