from __future__ import annotations

import asyncio
import json
from pathlib import Path

import httpx

from aster_harness import start_task
from tests.test_local_workers import config, done, git, repository, tool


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
    accepted = [e for e in events if e["type"] == "child_integrated"]
    assert accepted
    for record in accepted:
        assert {
            "worker_id",
            "run_id",
            "baseline_sha256",
            "base_sha256",
            "base_run_id",
            "delivery_sha256",
            "workspace_sha256",
        } <= set(record)
    assert accepted[-1]["workspace_sha256"] == verification["workspace_sha256"]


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


async def test_main_agent_resolves_conflict_and_later_round_adds_only_new_changes(tmp_path: Path) -> None:
    source = repository(tmp_path)
    events: list[dict] = []
    notices: asyncio.Queue = asyncio.Queue()
    parent_step = 0
    counts: dict[str, int] = {}
    extra_run_id = ""

    async def respond(request: httpx.Request) -> httpx.Response:
        nonlocal parent_step, extra_run_id
        agent = request.extensions["aster_agent"]
        if agent != "main":
            counts[agent] = counts.get(agent, 0) + 1
            count = counts[agent]
            if agent == "child-1" and count == 1:
                return tool("write", {"path": "value.py", "content": "VALUE = 10\n"}, "first-change")
            if agent == "child-2" and count == 1:
                return tool("write", {"path": "value.py", "content": "VALUE = 20\n"}, "conflicting-change")
            if agent == "child-2" and count == 2:
                return tool("write", {"path": "extra.py", "content": "EXTRA = 2\n"}, "extra-change")
            return done("Worker finished")
        parent_step += 1
        started = [e for e in events if e["type"] == "child_started" and not e.get("continuation")]
        if parent_step in (1, 2):
            return tool("subagent", {"task": "Change value"}, f"spawn-{parent_step}")
        if parent_step == 3:
            await asyncio.wait_for(notices.get(), 30)
            await asyncio.wait_for(notices.get(), 30)
            first = started[0]["child_id"]
            report = next(e for e in events if e["type"] == "child_completed" and e["child_id"] == first)
            return tool("integrate_worker", {"worker_id": first, "run_id": report["run_id"]}, "integrate-first")
        if parent_step == 4:
            second = started[1]["child_id"]
            report = next(e for e in events if e["type"] == "child_completed" and e["child_id"] == second)
            return tool("integrate_worker", {"worker_id": second, "run_id": report["run_id"]}, "integrate-conflict")
        if parent_step == 5:
            return tool("write", {"path": "value.py", "content": "VALUE = 15\n"}, "resolve")
        if parent_step == 6:
            second = started[1]["child_id"]
            report = next(e for e in events if e["type"] == "child_completed" and e["child_id"] == second)
            return tool(
                "integrate_worker",
                {"worker_id": second, "run_id": report["run_id"], "resolve_conflicts": True},
                "integrate-resolved",
            )
        if parent_step == 7:
            return tool("subagent", {"worker_id": started[1]["child_id"], "task": "Add extra"}, "add-extra")
        if parent_step == 8:
            notice = await asyncio.wait_for(notices.get(), 30)
            extra_run_id = notice["run_id"]
            return tool(
                "integrate_worker",
                {"worker_id": started[1]["child_id"], "run_id": extra_run_id},
                "integrate-extra",
            )
        if parent_step == 9:
            return tool(
                "integrate_worker",
                {"worker_id": started[1]["child_id"], "run_id": extra_run_id},
                "integrate-extra-repeat",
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

    assert details("integrate-first")["status"] == "integrated"
    conflict = details("integrate-conflict")
    assert conflict["status"] == "conflict"
    assert conflict["paths"] == ["value.py"]
    assert conflict["base_run_id"] is None
    assert conflict["base"] == conflict["baseline"]
    assert await asyncio.to_thread(Path(conflict["delivery"]).is_dir)
    assert await asyncio.to_thread(Path(conflict["baseline"]).is_file)
    resolved = details("integrate-resolved")
    assert resolved["status"] == "integrated"
    assert resolved["run_id"] == conflict["run_id"]
    assert resolved["base_run_id"] is None
    assert resolved["conflicts_resolved"] == ["value.py"]
    later = details("integrate-extra")
    assert later["status"] == "integrated"
    assert later["base_run_id"] == resolved["run_id"]
    assert later["base_sha256"] == resolved["delivery_sha256"]
    assert details("integrate-extra-repeat")["status"] == "already_integrated"
    assert result.workspace.joinpath("value.py").read_text() == "VALUE = 15\n"
    assert result.workspace.joinpath("extra.py").read_text() == "EXTRA = 2\n"
    assert Path(conflict["workspace"]).joinpath("value.py").read_text() == "VALUE = 20\n"
    assert source.joinpath("value.py").read_text() == "VALUE = 3\n"


async def test_worker_change_to_parent_modified_file_preserves_uncommitted_content(tmp_path: Path) -> None:
    source = repository(tmp_path)
    events: list[dict] = []
    notices: asyncio.Queue = asyncio.Queue()
    parent_step = 0

    async def respond(request: httpx.Request) -> httpx.Response:
        nonlocal parent_step
        if request.extensions["aster_agent"] != "main":
            if sum(1 for e in events if e["type"] == "child_tool_execution_end") == 0:
                return tool(
                    "edit",
                    {"path": "value.py", "oldText": "VALUE = 3\n", "newText": "VALUE = 3\nEXTRA = 4\n"},
                    "worker-edit",
                )
            return done("Worker finished")
        parent_step += 1
        if parent_step == 1:
            return tool("subagent", {"task": "Append a constant"}, "spawn")
        if parent_step == 2:
            notice = await asyncio.wait_for(notices.get(), 30)
            return tool("integrate_worker", {"worker_id": notice["child_id"], "run_id": notice["run_id"]}, "integrate")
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
    integration = next(e for e in events if e.get("toolCallId") == "integrate" and e["type"] == "tool_execution_end")
    assert not integration["isError"]
    assert integration["result"]["details"]["status"] == "integrated"
    assert result.workspace.joinpath("value.py").read_text() == "VALUE = 3\nEXTRA = 4\n"
    assert source.joinpath("value.py").read_text() == "VALUE = 3\n"
    assert git(source, "show", ":value.py") == b"VALUE = 2\n"


async def test_closed_worker_delivery_remains_available_for_explicit_integration(tmp_path: Path) -> None:
    source = repository(tmp_path)
    events: list[dict] = []
    notices: asyncio.Queue = asyncio.Queue()
    parent_step = 0

    async def respond(request: httpx.Request) -> httpx.Response:
        nonlocal parent_step
        if request.extensions["aster_agent"] != "main":
            if sum(1 for e in events if e["type"] == "child_tool_execution_end") == 0:
                return tool("write", {"path": "closed.txt", "content": "retained\n"}, "worker-write")
            return done("Worker finished")
        parent_step += 1
        if parent_step == 1:
            return tool("subagent", {"task": "Create closed.txt"}, "spawn")
        if parent_step == 2:
            notice = await asyncio.wait_for(notices.get(), 30)
            return tool("close_worker", {"worker_id": notice["child_id"]}, "close")
        if parent_step == 3:
            notice = next(e for e in events if e["type"] == "child_completed")
            return tool("integrate_worker", {"worker_id": notice["child_id"], "run_id": notice["run_id"]}, "integrate")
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
    closed = next(e for e in events if e.get("toolCallId") == "close" and e["type"] == "tool_execution_end")
    assert not closed["isError"]
    assert closed["result"]["details"]["status"] == "closed"
    assert Path(closed["result"]["details"]["workspace"]).joinpath("closed.txt").exists()
    integration = next(e for e in events if e.get("toolCallId") == "integrate" and e["type"] == "tool_execution_end")
    assert not integration["isError"]
    assert integration["result"]["details"]["status"] == "integrated"
    assert result.workspace.joinpath("closed.txt").read_text() == "retained\n"


async def test_explicit_discard_removes_unintegrated_delivery(tmp_path: Path) -> None:
    source = repository(tmp_path)
    events: list[dict] = []
    notices: asyncio.Queue = asyncio.Queue()
    parent_step = 0

    async def respond(request: httpx.Request) -> httpx.Response:
        nonlocal parent_step
        if request.extensions["aster_agent"] != "main":
            if sum(1 for e in events if e["type"] == "child_tool_execution_end") == 0:
                return tool("write", {"path": "discarded.txt", "content": "unwanted\n"}, "worker-write")
            return done("Worker finished")
        parent_step += 1
        if parent_step == 1:
            return tool("subagent", {"task": "Create discarded.txt"}, "spawn")
        if parent_step == 2:
            notice = await asyncio.wait_for(notices.get(), 30)
            return tool("close_worker", {"worker_id": notice["child_id"]}, "close")
        if parent_step == 3:
            notice = next(e for e in events if e["type"] == "child_completed")
            return tool("discard_worker", {"worker_id": notice["child_id"]}, "discard")
        if parent_step == 4:
            notice = next(e for e in events if e["type"] == "child_completed")
            return tool("integrate_worker", {"worker_id": notice["child_id"], "run_id": notice["run_id"]}, "integrate")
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
    integration = next(e for e in events if e.get("toolCallId") == "integrate" and e["type"] == "tool_execution_end")
    assert integration["isError"]
    assert not result.workspace.joinpath("discarded.txt").exists()


async def test_later_round_conflict_reports_last_accepted_delivery_as_base(tmp_path: Path) -> None:
    source = repository(tmp_path)
    events: list[dict] = []
    notices: asyncio.Queue = asyncio.Queue()
    parent_step = 0
    counts: dict[str, int] = {}
    first_run_id = ""

    async def respond(request: httpx.Request) -> httpx.Response:
        nonlocal parent_step, first_run_id
        agent = request.extensions["aster_agent"]
        if agent != "main":
            counts[agent] = counts.get(agent, 0) + 1
            count = counts[agent]
            if count == 1:
                return tool("write", {"path": "value.py", "content": "VALUE = 10\n"}, "first-change")
            if count == 3:
                return tool(
                    "bash",
                    {"command": "printf 'VALUE = 20\\n' > value.py && printf 'EXTRA = 2\\n' > extra.py"},
                    "second-change",
                )
            return done("Worker finished")
        parent_step += 1
        worker = next((e["child_id"] for e in events if e["type"] == "child_started"), "")
        if parent_step == 1:
            return tool("subagent", {"task": "Change value"}, "spawn")
        if parent_step == 2:
            notice = await asyncio.wait_for(notices.get(), 30)
            first_run_id = notice["run_id"]
            return tool(
                "integrate_worker", {"worker_id": notice["child_id"], "run_id": notice["run_id"]}, "integrate-first"
            )
        if parent_step == 3:
            return tool("write", {"path": "value.py", "content": "VALUE = 15\n"}, "main-edit")
        if parent_step == 4:
            return tool("subagent", {"worker_id": worker, "task": "Change again"}, "continue")
        if parent_step == 5:
            notice = await asyncio.wait_for(notices.get(), 30)
            return tool(
                "integrate_worker", {"worker_id": notice["child_id"], "run_id": notice["run_id"]}, "integrate-second"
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
    second = next(e for e in events if e.get("toolCallId") == "integrate-second" and e["type"] == "tool_execution_end")
    assert not second["isError"], second
    conflict = second["result"]["details"]
    assert conflict["status"] == "conflict"
    assert conflict["paths"] == ["value.py"]
    assert conflict["base_run_id"] == first_run_id
    assert Path(conflict["base"]).name == "delivery-" + first_run_id
    assert await asyncio.to_thread(Path(conflict["base"]).is_dir)
    assert Path(conflict["baseline"]).name == "baseline.tar"
    assert result.workspace.joinpath("value.py").read_text() == "VALUE = 15\n"
    assert not result.workspace.joinpath("extra.py").exists()


async def test_worker_report_alone_does_not_change_the_integrated_workspace(tmp_path: Path) -> None:
    source = repository(tmp_path)
    events: list[dict] = []
    notices: asyncio.Queue = asyncio.Queue()
    parent_step = 0

    async def respond(request: httpx.Request) -> httpx.Response:
        nonlocal parent_step
        if request.extensions["aster_agent"] != "main":
            return done("I created claimed.py with CLAIMED = 1")
        parent_step += 1
        if parent_step == 1:
            return tool("subagent", {"task": "Create claimed.py"}, "spawn")
        if parent_step == 2:
            notice = await asyncio.wait_for(notices.get(), 30)
            return tool("integrate_worker", {"worker_id": notice["child_id"], "run_id": notice["run_id"]}, "integrate")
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
    completed = next(e for e in events if e["type"] == "child_completed")
    assert "claimed.py" in json.dumps(completed["report"])
    integration = next(e for e in events if e.get("toolCallId") == "integrate" and e["type"] == "tool_execution_end")
    assert not integration["isError"]
    assert integration["result"]["details"]["status"] == "integrated"
    assert not result.workspace.joinpath("claimed.py").exists()
    assert result.workspace.joinpath("value.py").read_text() == "VALUE = 3\n"


async def test_parent_pre_existing_deletion_is_preserved_and_not_attributed_to_worker(tmp_path: Path) -> None:
    source = repository(tmp_path)
    source.joinpath("notes.txt").unlink()
    source.joinpath("value.py").unlink()
    events: list[dict] = []
    notices: asyncio.Queue = asyncio.Queue()
    parent_step = 0

    async def respond(request: httpx.Request) -> httpx.Response:
        nonlocal parent_step
        if request.extensions["aster_agent"] != "main":
            if sum(1 for e in events if e["type"] == "child_tool_execution_end") == 0:
                return tool("write", {"path": "worker.txt", "content": "worker\n"}, "worker-write")
            return done("Worker finished")
        parent_step += 1
        if parent_step == 1:
            return tool("subagent", {"task": "Add a file"}, "spawn")
        if parent_step == 2:
            notice = await asyncio.wait_for(notices.get(), 30)
            return tool("integrate_worker", {"worker_id": notice["child_id"], "run_id": notice["run_id"]}, "integrate")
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
    integration = next(e for e in events if e.get("toolCallId") == "integrate" and e["type"] == "tool_execution_end")
    assert not integration["isError"]
    assert integration["result"]["details"]["status"] == "integrated"
    assert not result.workspace.joinpath("notes.txt").exists()
    assert not result.workspace.joinpath("value.py").exists()
    assert result.workspace.joinpath("worker.txt").read_text() == "worker\n"
    assert not source.joinpath("notes.txt").exists()
    assert not source.joinpath("value.py").exists()
    assert git(source, "show", ":value.py") == b"VALUE = 2\n"


async def test_verification_detects_changes_to_integrated_file_now_ignored(tmp_path: Path) -> None:
    source = repository(tmp_path)
    notices = asyncio.Queue()
    events: list[dict] = []
    parent_step = 0
    worker_step = 0
    report: dict = {}

    async def respond(request: httpx.Request) -> httpx.Response:
        nonlocal parent_step, worker_step, report
        if request.extensions["aster_agent"] != "main":
            worker_step += 1
            if worker_step == 1:
                return tool("write", {"path": "new-worker.txt", "content": "worker\n"}, "worker-write")
            return done("Worker finished")
        parent_step += 1
        if parent_step == 1:
            return tool("subagent", {"task": "Create a file"}, "spawn")
        if parent_step == 2:
            report = await asyncio.wait_for(notices.get(), 30)
            return tool("write", {"path": ".gitignore", "content": "ignored*\nnew-worker.txt\n"}, "ignore")
        if parent_step == 3:
            return tool("integrate_worker", {"worker_id": report["child_id"], "run_id": report["run_id"]}, "integrate")
        return done("Done")

    def observe(event: dict) -> None:
        events.append(event)
        if event["type"] == "child_completed":
            notices.put_nowait(event)

    async with httpx.AsyncClient(transport=httpx.MockTransport(respond)) as client:
        task = await start_task(
            config(source, tmp_path, client, verification_command="printf changed > new-worker.txt")
        )
        task.subscribe(observe)
        result = await asyncio.wait_for(task.result(), 60)
    assert result.reason == "failed"
    assert result.verification == "incomplete"
    assert "workspace changed during verification" in result.error


async def test_failed_multifile_integration_does_not_leave_partial_changes(tmp_path: Path) -> None:
    source = repository(tmp_path)
    (source / "a.txt").write_text("old a\n")
    (source / "readonly").mkdir()
    (source / "readonly" / "b.txt").write_text("old b\n")
    events: list[dict] = []
    notices = asyncio.Queue()
    parent_step = 0
    worker_step = 0
    report: dict = {}

    async def respond(request: httpx.Request) -> httpx.Response:
        nonlocal parent_step, worker_step, report
        if request.extensions["aster_agent"] != "main":
            worker_step += 1
            if worker_step == 1:
                return tool("write", {"path": "a.txt", "content": "new a\n"}, "write-a")
            if worker_step == 2:
                return tool("write", {"path": "readonly/b.txt", "content": "new b\n"}, "write-b")
            return done("Worker finished")
        parent_step += 1
        if parent_step == 1:
            return tool("subagent", {"task": "Change both files"}, "spawn")
        if parent_step == 2:
            report = await asyncio.wait_for(notices.get(), 30)
            return tool("bash", {"command": "chmod 555 readonly"}, "make-readonly")
        if parent_step == 3:
            return tool("integrate_worker", {"worker_id": report["child_id"], "run_id": report["run_id"]}, "integrate")
        if parent_step == 4:
            return tool("bash", {"command": "chmod 755 readonly"}, "restore-permissions")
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
    assert integration["isError"]
    assert result.workspace.joinpath("a.txt").read_text() == "old a\n"
    assert result.workspace.joinpath("readonly/b.txt").read_text() == "old b\n"


async def test_version_capture_failure_records_applied_delivery_as_unverified(tmp_path: Path) -> None:
    source = repository(tmp_path)
    events: list[dict] = []
    notices = asyncio.Queue()
    parent_step = 0
    worker_step = 0
    report: dict = {}

    async def respond(request: httpx.Request) -> httpx.Response:
        nonlocal parent_step, worker_step, report
        if request.extensions["aster_agent"] != "main":
            worker_step += 1
            if worker_step == 1:
                return tool("write", {"path": "worker.txt", "content": "w" * 1000}, "worker-write")
            return done("Worker finished")
        parent_step += 1
        if parent_step == 1:
            return tool("subagent", {"task": "Create worker content"}, "spawn")
        if parent_step == 2:
            report = await asyncio.wait_for(notices.get(), 30)
            return tool("write", {"path": "parent.txt", "content": "p" * 1000}, "parent-write")
        if parent_step in (3, 4):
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
        task = await start_task(config(source, tmp_path, client, workspace_bytes=1800))
        task.subscribe(observe)
        result = await asyncio.wait_for(task.result(), 60)
    assert result.reason == "completed", result.error
    first = next(e for e in events if e.get("toolCallId") == "integrate-3" and e["type"] == "tool_execution_end")
    retry = next(e for e in events if e.get("toolCallId") == "integrate-4" and e["type"] == "tool_execution_end")
    assert not first["isError"]
    assert first["result"]["details"]["status"] == "integrated_unverified"
    assert first["result"]["details"]["workspace_sha256"] is None
    assert retry["result"]["details"]["status"] == "already_integrated"
    assert retry["result"]["details"]["integration_status"] == "integrated_unverified"
    assert any(e["type"] == "child_integrated" and e["status"] == "integrated_unverified" for e in events)


async def test_export_after_verification_change_invalidates_pass(tmp_path: Path) -> None:
    source = repository(tmp_path)
    task = None
    events: list[dict] = []

    def respond(request: httpx.Request) -> httpx.Response:
        return done("Done")

    def observe(event: dict) -> None:
        events.append(event)
        if event["type"] == "verification_result" and event["reason"] == "passed":
            workspace = tmp_path / "out" / task.task_id / "local" / "workspace"
            workspace.joinpath("value.py").write_text("VALUE = 99\n")

    async with httpx.AsyncClient(transport=httpx.MockTransport(respond)) as client:
        task = await start_task(config(source, tmp_path, client, verification_command="true"))
        task.subscribe(observe)
        result = await asyncio.wait_for(task.result(), 60)
    assert result.reason == "failed"
    assert result.verification == "incomplete"
    assert result.workspace.joinpath("value.py").read_text() == "VALUE = 99\n"
    assert any(event["type"] == "verification_invalidated" for event in events)
