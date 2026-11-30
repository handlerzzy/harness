from __future__ import annotations

import asyncio
from pathlib import Path

import httpx

from aster_harness import start_task
from tests.test_local_workers import config, done, repository, tool


async def test_delivery_can_be_integrated_once_without_losing_parent_changes(tmp_path: Path) -> None:
    source = repository(tmp_path)
    events: list[dict] = []
    completed = asyncio.Event()
    parent_count = 0
    child_count = 0

    async def respond(request: httpx.Request) -> httpx.Response:
        nonlocal parent_count, child_count
        if request.extensions["aster_agent"] != "main":
            child_count += 1
            if child_count == 1:
                return tool("write", {"path": "worker.txt", "content": "worker contribution\n"}, "worker-write")
            return done("Worker complete")
        parent_count += 1
        if parent_count == 1:
            return tool("subagent", {"task": "Create worker.txt"}, "spawn")
        if parent_count == 2:
            await asyncio.wait_for(completed.wait(), 120)
        if parent_count in (2, 3):
            notice = next(e for e in events if e["type"] == "child_completed")
            return tool(
                "integrate_worker",
                {"worker_id": notice["child_id"], "run_id": notice["run_id"]},
                "integrate" if parent_count == 2 else "repeat",
            )
        return done("Parent complete")

    def observe(event: dict) -> None:
        events.append(event)
        if event["type"] == "child_completed":
            completed.set()

    async with httpx.AsyncClient(transport=httpx.MockTransport(respond)) as client:
        task = await start_task(config(source, tmp_path, client))
        task.subscribe(observe)
        result = await asyncio.wait_for(task.result(), 180)
    assert result.reason == "completed", result.error
    integration = next(e for e in events if e.get("toolCallId") == "integrate" and e["type"] == "tool_execution_end")
    repeated = next(e for e in events if e.get("toolCallId") == "repeat" and e["type"] == "tool_execution_end")
    assert not integration["isError"]
    assert integration["result"]["details"]["status"] == "integrated"
    assert repeated["result"]["details"]["status"] == "already_integrated"
    assert result.workspace.joinpath("worker.txt").read_text() == "worker contribution\n"
    assert result.workspace.joinpath("value.py").read_text() == "VALUE = 3\n"
    assert not (source / "worker.txt").exists()


async def test_conflict_can_be_returned_to_same_worker_for_incremental_revision(tmp_path: Path) -> None:
    source = repository(tmp_path)
    events: list[dict] = []
    notices = asyncio.Queue()
    parent_step = 0
    counts: dict[str, int] = {}

    async def respond(request: httpx.Request) -> httpx.Response:
        nonlocal parent_step
        agent = request.extensions["aster_agent"]
        if agent != "main":
            counts[agent] = counts.get(agent, 0) + 1
            count = counts[agent]
            if agent == "child-1" and count == 1:
                return tool("write", {"path": "value.py", "content": "VALUE = 10\n"}, "first-change")
            if agent == "child-2" and count == 1:
                return tool("write", {"path": "value.py", "content": "VALUE = 20\n"}, "conflicting-change")
            if agent == "child-2" and count == 3:
                return tool("write", {"path": "value.py", "content": "VALUE = 10\n"}, "revised-change")
            if agent == "child-2" and count == 4:
                return tool("write", {"path": "extra.py", "content": "EXTRA = 2\n"}, "extra-change")
            return done("Worker finished")
        parent_step += 1
        if parent_step in (1, 2):
            return tool("subagent", {"task": "Change value"}, f"spawn-{parent_step}")
        if parent_step == 3:
            await asyncio.wait_for(notices.get(), 30)
            await asyncio.wait_for(notices.get(), 30)
        started = [e for e in events if e["type"] == "child_started" and not e.get("continuation")]
        if parent_step in (3, 4):
            worker = started[parent_step - 3]["child_id"]
            report = next(e for e in events if e["type"] == "child_completed" and e["child_id"] == worker)
            return tool(
                "integrate_worker", {"worker_id": worker, "run_id": report["run_id"]}, f"integrate-{parent_step}"
            )
        if parent_step == 5:
            return tool("subagent", {"worker_id": started[1]["child_id"], "task": "Revise using VALUE = 10"}, "revise")
        if parent_step == 6:
            await asyncio.wait_for(notices.get(), 30)
            reports = [e for e in events if e["type"] == "child_completed" and e["child_id"] == started[1]["child_id"]]
            return tool(
                "integrate_worker",
                {"worker_id": started[1]["child_id"], "run_id": reports[-1]["run_id"]},
                "integrate-revision",
            )
        return done("Parent complete")

    def observe(event: dict) -> None:
        events.append(event)
        if event["type"] == "child_completed":
            notices.put_nowait(event)

    async with httpx.AsyncClient(transport=httpx.MockTransport(respond)) as client:
        task = await start_task(config(source, tmp_path, client))
        task.subscribe(observe)
        result = await asyncio.wait_for(task.result(), 60)
    assert result.reason == "completed", result.error

    def details(call_id: str) -> dict:
        event = next(e for e in events if e.get("toolCallId") == call_id and e["type"] == "tool_execution_end")
        assert not event["isError"], event
        return event["result"]["details"]

    assert details("integrate-3")["status"] == "integrated"
    assert details("integrate-4")["status"] == "conflict"
    assert details("integrate-4")["paths"] == ["value.py"]
    assert details("integrate-revision")["status"] == "integrated"
    assert result.workspace.joinpath("value.py").read_text() == "VALUE = 10\n"
    assert result.workspace.joinpath("extra.py").read_text() == "EXTRA = 2\n"


async def test_later_round_applies_only_new_worker_changes(tmp_path: Path) -> None:
    source = repository(tmp_path)
    events: list[dict] = []
    notices = asyncio.Queue()
    parent_step = 0
    child_step = 0

    async def respond(request: httpx.Request) -> httpx.Response:
        nonlocal parent_step, child_step
        if request.extensions["aster_agent"] != "main":
            child_step += 1
            if child_step == 1:
                return tool("write", {"path": "worker.txt", "content": "first\n"}, "first-write")
            if child_step == 3:
                return tool("write", {"path": "second.txt", "content": "second\n"}, "second-write")
            return done("Worker finished")
        parent_step += 1
        if parent_step == 1:
            return tool("subagent", {"task": "First change"}, "spawn")
        if parent_step in (2, 5):
            report = await asyncio.wait_for(notices.get(), 30)
            return tool(
                "integrate_worker",
                {"worker_id": report["child_id"], "run_id": report["run_id"]},
                f"integration-{parent_step}",
            )
        if parent_step == 3:
            return tool(
                "write", {"path": "worker.txt", "content": "parent edit after first integration\n"}, "parent-edit"
            )
        if parent_step == 4:
            worker = next(e["child_id"] for e in events if e["type"] == "child_started")
            return tool("subagent", {"worker_id": worker, "task": "Second change"}, "continue")
        if parent_step == 6:
            first = next(e for e in events if e["type"] == "child_completed")
            return tool("integrate_worker", {"worker_id": first["child_id"], "run_id": first["run_id"]}, "late-first")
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
    event = next(e for e in events if e.get("toolCallId") == "integration-5" and e["type"] == "tool_execution_end")
    assert not event["isError"]
    assert event["result"]["details"]["status"] == "integrated"
    late = next(e for e in events if e.get("toolCallId") == "late-first" and e["type"] == "tool_execution_end")
    assert late["result"]["details"]["status"] == "already_integrated"
    assert result.workspace.joinpath("worker.txt").read_text() == "parent edit after first integration\n"
    assert result.workspace.joinpath("second.txt").read_text() == "second\n"


async def test_combined_workspace_is_verified_even_when_workers_pass_individually(tmp_path: Path) -> None:
    source = repository(tmp_path)
    (source / "a.py").write_text("VALUE = 1\n")
    (source / "b.py").write_text("VALUE = 1\n")
    events: list[dict] = []
    notices = asyncio.Queue()
    parent_step = 0
    counts: dict[str, int] = {}

    async def respond(request: httpx.Request) -> httpx.Response:
        nonlocal parent_step
        agent = request.extensions["aster_agent"]
        if agent != "main":
            counts[agent] = counts.get(agent, 0) + 1
            if counts[agent] == 1:
                path = "a.py" if agent == "child-1" else "b.py"
                return tool("write", {"path": path, "content": "VALUE = 2\n"}, f"write-{agent}")
            if counts[agent] == 2:
                return tool(
                    "bash",
                    {"command": "PYTHONDONTWRITEBYTECODE=1 python3 -c 'import a,b; assert a.VALUE != b.VALUE'"},
                    f"verify-{agent}",
                )
            return done("Worker finished")
        parent_step += 1
        if parent_step in (1, 2):
            return tool("subagent", {"task": "Make your change"}, f"spawn-{parent_step}")
        if parent_step in (3, 4):
            report = await asyncio.wait_for(notices.get(), 30)
            return tool(
                "integrate_worker",
                {"worker_id": report["child_id"], "run_id": report["run_id"]},
                f"integrate-{parent_step}",
            )
        return done("Done")

    def observe(event: dict) -> None:
        events.append(event)
        if event["type"] == "child_completed":
            notices.put_nowait(event)

    async with httpx.AsyncClient(transport=httpx.MockTransport(respond)) as client:
        task = await start_task(
            config(
                source,
                tmp_path,
                client,
                verification_command="PYTHONDONTWRITEBYTECODE=1 python3 -c 'import a,b; assert a.VALUE != b.VALUE'",
                max_verification_repairs=0,
            )
        )
        task.subscribe(observe)
        result = await asyncio.wait_for(task.result(), 60)
    assert result.reason == "failed"
    for agent in ("child-1", "child-2"):
        worker_check = next(
            e for e in events if e.get("toolCallId") == f"verify-{agent}" and e["type"] == "child_tool_execution_end"
        )
        assert not worker_check["child_event"]["isError"]
    assert result.verification == "failed"
    assert result.workspace.joinpath("a.py").read_text() == "VALUE = 2\n"
    assert result.workspace.joinpath("b.py").read_text() == "VALUE = 2\n"
    integration = next(e for e in events if e.get("toolCallId") == "integrate-4" and e["type"] == "tool_execution_end")
    verification = next(e for e in events if e["type"] == "verification_result")
    assert verification["workspace_sha256"] == integration["result"]["details"]["workspace_sha256"]


async def test_worker_deletion_and_addition_are_integrated(tmp_path: Path) -> None:
    source = repository(tmp_path)
    events: list[dict] = []
    notices = asyncio.Queue()
    parent_step = 0
    child_step = 0

    async def respond(request: httpx.Request) -> httpx.Response:
        nonlocal parent_step, child_step
        if request.extensions["aster_agent"] != "main":
            child_step += 1
            if child_step == 1:
                return tool("bash", {"command": "rm notes.txt && printf added > new.txt"}, "change-files")
            return done("Worker finished")
        parent_step += 1
        if parent_step == 1:
            return tool("subagent", {"task": "Change files"}, "spawn")
        if parent_step == 2:
            report = await asyncio.wait_for(notices.get(), 30)
            return tool("integrate_worker", {"worker_id": report["child_id"], "run_id": report["run_id"]}, "integrate")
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
    assert not integration["isError"]
    assert integration["result"]["details"]["status"] == "integrated"
    assert result.workspace.joinpath("new.txt").read_text() == "added"
    assert not result.workspace.joinpath("notes.txt").exists()
    assert source.joinpath("notes.txt").exists()


async def test_parent_change_during_integration_approval_is_not_overwritten(tmp_path: Path) -> None:
    source = repository(tmp_path)
    events: list[dict] = []
    notices = asyncio.Queue()
    parent_step = 0
    child_step = 0
    task = None

    async def approve(request: dict) -> bool:
        if request["agent_id"] == task.agent_id and request["tool_name"] == "write":
            workspace = tmp_path / "out" / task.task_id / "local" / "workspace"
            workspace.joinpath("value.py").write_text("VALUE = 99\n")
        return True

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
            report = await asyncio.wait_for(notices.get(), 30)
            return tool("integrate_worker", {"worker_id": report["child_id"], "run_id": report["run_id"]}, "integrate")
        return done("Done")

    def observe(event: dict) -> None:
        events.append(event)
        if event["type"] == "child_completed":
            notices.put_nowait(event)

    async with httpx.AsyncClient(transport=httpx.MockTransport(respond)) as client:
        task = await start_task(
            config(source, tmp_path, client, policy="interactive", approval_tools=("write",), approval_handler=approve)
        )
        task.subscribe(observe)
        result = await asyncio.wait_for(task.result(), 60)
    assert result.reason == "completed", result.error
    integration = next(e for e in events if e.get("toolCallId") == "integrate" and e["type"] == "tool_execution_end")
    assert integration["isError"]
    assert result.workspace.joinpath("value.py").read_text() == "VALUE = 99\n"
