from __future__ import annotations

import asyncio
import json
import subprocess
import tarfile
from pathlib import Path

import httpx
import pytest

from aster_harness import TaskConfig, start_task
from tests.test_sdk import chunk, sse
from tests.test_sdk_tools import call, tool_chunk


def git(root: Path, *args: str) -> bytes:
    return subprocess.run(["git", "-C", str(root), *args], check=True, capture_output=True).stdout


def repository(tmp_path: Path) -> Path:
    source = tmp_path / "source"
    source.mkdir()
    git(source, "init", "-q")
    git(source, "config", "user.email", "test@invalid")
    git(source, "config", "user.name", "Test")
    (source / "AGENTS.md").write_text("Project rule: include source paths in conclusions.\n")
    (source / "value.py").write_text("VALUE = 1\n")
    (source / ".gitignore").write_text("ignored*\n")
    git(source, "add", ".")
    git(source, "commit", "-qm", "initial")
    (source / "value.py").write_text("VALUE = 2\n")
    git(source, "add", "value.py")
    (source / "value.py").write_text("VALUE = 3\n")
    (source / "notes.txt").write_text("Uncommitted material to summarize.\n")
    (source / "ignored.txt").write_text("private\n")
    return source


def config(source: Path, tmp_path: Path, client: httpx.AsyncClient, **options) -> TaskConfig:
    return TaskConfig(
        repository=source,
        storage_dir=tmp_path / "out",
        goal="Delegate an implementation",
        api_key="test-secret-key",
        base_url="https://example.invalid/v1",
        model_id="test",
        context_window=32768,
        max_tokens=512,
        http_client=client,
        **options,
    )


def tool(name: str, args: dict, call_id: str) -> httpx.Response:
    return httpx.Response(
        200, content=sse(tool_chunk(call(0, json.dumps(args), call_id=call_id, name=name), finish="tool_calls"))
    )


def done(text: str) -> httpx.Response:
    return httpx.Response(200, content=sse(chunk(text, finish="stop")))


@pytest.mark.parametrize("allow_links", [False, True])
async def test_worker_continues_with_its_session_and_workspace(tmp_path: Path, allow_links: bool) -> None:
    source = repository(tmp_path)
    if allow_links:
        (source / "link.txt").symlink_to("notes.txt")
    events: list[dict] = []
    parent_count = 0
    worker_requests: list[dict] = []
    parent_requests: list[dict] = []

    def respond(request: httpx.Request) -> httpx.Response:
        nonlocal parent_count
        payload = json.loads(request.content)
        if request.extensions["aster_agent"] != "main":
            worker_requests.append(payload)
            if len(worker_requests) == 1:
                return tool("write", {"path": "worker.txt", "content": "first"}, "first-write")
            if len(worker_requests) == 2:
                return done("Remember the cobalt marker")
            return done("Follow-up completed")
        parent_requests.append(payload)
        parent_count += 1
        if parent_count == 1:
            return tool("subagent", {"task": "Create the first artifact"}, "spawn")
        if parent_count == 2:
            return tool("wait_child", {"timeout": 5}, "wait-first")
        if parent_count == 3:
            receipt = next(e for e in events if e.get("toolCallId") == "spawn" and e["type"] == "tool_execution_end")
            return tool(
                "subagent",
                {"worker_id": receipt["result"]["details"]["worker_id"], "task": "Recall the marker"},
                "continue",
            )
        if parent_count == 4:
            return tool("wait_child", {"timeout": 5}, "wait-second")
        return done("Finished")

    async with httpx.AsyncClient(transport=httpx.MockTransport(respond)) as client:
        task = await start_task(config(source, tmp_path, client, allow_contained_symlinks=allow_links))
        task.subscribe(events.append)
        result = await asyncio.wait_for(task.result(), 20)
    assert result.reason == "completed", result.error
    continuation = next(e for e in events if e.get("toolCallId") == "continue" and e["type"] == "tool_execution_end")
    assert not continuation["isError"]
    reports = [json.loads(line) for line in result.child_reports.read_text().splitlines()]
    assert len(reports) == 2
    assert all(report["patch_complete"] for report in reports)
    assert reports[0]["worker_id"] == reports[1]["worker_id"]
    assert reports[0]["run_id"] != reports[1]["run_id"]
    assert Path(reports[1]["workspace"]).joinpath("worker.txt").read_text() == "first"
    assert "cobalt marker" in json.dumps(worker_requests[-1]["messages"])
    parent_messages = parent_requests[-1]["messages"]
    for report in reports:
        assert (
            sum(
                report["run_id"] in json.dumps(message) and "Child result" in json.dumps(message)
                for message in parent_messages
            )
            == 1
        )


async def test_running_worker_receives_steering_after_its_tool_batch(tmp_path: Path) -> None:
    source = repository(tmp_path)
    events: list[dict] = []
    worker_started = asyncio.Event()
    steering_accepted = asyncio.Event()
    parent_count = 0
    worker_requests: list[dict] = []

    async def respond(request: httpx.Request) -> httpx.Response:
        nonlocal parent_count
        payload = json.loads(request.content)
        if request.extensions["aster_agent"] != "main":
            worker_requests.append(payload)
            if len(worker_requests) == 1:
                worker_started.set()
                await steering_accepted.wait()
                return tool("write", {"path": "batch.txt", "content": "batch finished"}, "worker-write")
            return done("Steering received")
        parent_count += 1
        if parent_count == 1:
            return tool("subagent", {"task": "Work on the first request"}, "spawn-steer")
        if parent_count == 2:
            await worker_started.wait()
            receipt = next(
                e for e in events if e.get("toolCallId") == "spawn-steer" and e["type"] == "tool_execution_end"
            )
            return tool(
                "subagent",
                {"worker_id": receipt["result"]["details"]["worker_id"], "task": "Use the violet marker"},
                "steer",
            )
        return done("Parent finished")

    async with httpx.AsyncClient(transport=httpx.MockTransport(respond)) as client:
        task = await start_task(config(source, tmp_path, client))

        def observe(event: dict) -> None:
            events.append(event)
            if event.get("type") == "tool_execution_end" and event.get("toolCallId") == "steer":
                steering_accepted.set()

        task.subscribe(observe)
        result = await asyncio.wait_for(task.result(), 20)
    assert result.reason == "completed", result.error
    receipt = next(e for e in events if e.get("toolCallId") == "steer" and e["type"] == "tool_execution_end")
    assert not receipt["isError"]
    assert "violet marker" in json.dumps(worker_requests[-1]["messages"])
    messages = worker_requests[-1]["messages"]
    assert next(i for i, message in enumerate(messages) if message.get("role") == "tool") < next(
        i for i, message in enumerate(messages) if "violet marker" in json.dumps(message)
    )


async def test_message_at_worker_turn_end_is_not_lost(tmp_path: Path) -> None:
    source = repository(tmp_path)
    events: list[dict] = []
    worker_ended = asyncio.Event()
    worker_id = ""
    parent_count = 0
    worker_requests: list[dict] = []

    async def respond(request: httpx.Request) -> httpx.Response:
        nonlocal parent_count
        payload = json.loads(request.content)
        if request.extensions["aster_agent"] != "main":
            worker_requests.append(payload)
            return done("Worker response")
        parent_count += 1
        if parent_count == 1:
            return tool("subagent", {"task": "Finish the first turn"}, "spawn-race")
        if parent_count == 2:
            await worker_ended.wait()
            return tool("subagent", {"worker_id": worker_id, "task": "Handle the amber marker"}, "race-message")
        return done("Parent finished")

    def observe(event: dict) -> None:
        nonlocal worker_id
        events.append(event)
        if event.get("type") == "child_started":
            worker_id = event["child_id"]
        if event.get("type") == "child_agent_end":
            worker_ended.set()

    async with httpx.AsyncClient(transport=httpx.MockTransport(respond)) as client:
        task = await start_task(config(source, tmp_path, client))
        task.subscribe(observe)
        result = await asyncio.wait_for(task.result(), 20)
    assert result.reason == "completed", result.error
    receipt = next(e for e in events if e.get("toolCallId") == "race-message" and e["type"] == "tool_execution_end")
    assert not receipt["isError"]
    assert any("amber marker" in json.dumps(request["messages"]) for request in worker_requests)


async def test_cancel_during_steered_model_request_settles_and_does_not_replay_message(tmp_path: Path) -> None:
    source = repository(tmp_path)
    events: list[dict] = []
    first_request = asyncio.Event()
    steering_sent = asyncio.Event()
    steered_request = asyncio.Event()
    never = asyncio.Event()
    worker_requests: list[dict] = []
    worker_id = ""
    parent_count = 0

    async def respond(request: httpx.Request) -> httpx.Response:
        nonlocal parent_count
        payload = json.loads(request.content)
        if request.extensions["aster_agent"] != "main":
            worker_requests.append(payload)
            if len(worker_requests) == 1:
                first_request.set()
                await steering_sent.wait()
                return tool("write", {"path": "batch.txt", "content": "done"}, "batch-write")
            if len(worker_requests) == 2:
                steered_request.set()
                await never.wait()
            return done("Resumed")
        parent_count += 1
        if parent_count == 1:
            return tool("subagent", {"task": "Start"}, "spawn-stream")
        if parent_count == 2:
            await first_request.wait()
            return tool("subagent", {"worker_id": worker_id, "task": "Do the crimson request"}, "stream-steer")
        if parent_count == 3:
            await steered_request.wait()
            return tool("cancel_worker", {"worker_id": worker_id}, "stream-cancel")
        if parent_count == 4:
            return tool("subagent", {"worker_id": worker_id, "task": "Resume for a different task"}, "stream-resume")
        return done("Finished")

    def observe(event: dict) -> None:
        nonlocal worker_id
        events.append(event)
        if event.get("type") == "child_started" and not worker_id:
            worker_id = event["child_id"]
        if event.get("type") == "tool_execution_end" and event.get("toolCallId") == "stream-steer":
            steering_sent.set()

    async with httpx.AsyncClient(transport=httpx.MockTransport(respond)) as client:
        task = await start_task(config(source, tmp_path, client))
        task.subscribe(observe)
        result = await asyncio.wait_for(task.result(), 20)
    assert result.reason == "completed", result.error
    accepted = next(e for e in events if e.get("type") == "child_message_accepted")
    assert any(
        e.get("type") == "child_message_unprocessed" and e.get("message_id") == accepted["message_id"] for e in events
    )
    assert "crimson request" in json.dumps(worker_requests[1]["messages"])
    assert "crimson request" not in json.dumps(worker_requests[-1]["messages"])


async def test_continuing_idle_worker_respects_existing_capacity(tmp_path: Path) -> None:
    source = repository(tmp_path)
    events: list[dict] = []
    release = asyncio.Event()
    both_started = asyncio.Event()
    active_workers: set[str] = set()
    parent_count = 0
    first_worker = ""

    async def respond(request: httpx.Request) -> httpx.Response:
        nonlocal parent_count
        agent = request.extensions["aster_agent"]
        if agent != "main":
            if agent != "child-1":
                active_workers.add(agent)
                if len(active_workers) == 2:
                    both_started.set()
                await release.wait()
            return done("Worker finished")
        parent_count += 1
        if parent_count == 1:
            return tool("subagent", {"task": "Finish first"}, "capacity-first")
        if parent_count == 2:
            return tool("wait_child", {"timeout": 5}, "capacity-wait")
        if parent_count in (3, 4):
            return tool("subagent", {"task": "Hold a slot"}, f"capacity-{parent_count}")
        if parent_count == 5:
            await both_started.wait()
            return tool("subagent", {"worker_id": first_worker, "task": "Continue"}, "capacity-resume")
        release.set()
        return done("Finished")

    def observe(event: dict) -> None:
        nonlocal first_worker
        events.append(event)
        if event.get("type") == "child_started" and not first_worker:
            first_worker = event["child_id"]

    async with httpx.AsyncClient(transport=httpx.MockTransport(respond)) as client:
        task = await start_task(config(source, tmp_path, client))
        task.subscribe(observe)
        result = await asyncio.wait_for(task.result(), 20)
    assert result.reason == "completed", result.error
    failure = next(e for e in events if e.get("toolCallId") == "capacity-resume" and e["type"] == "tool_execution_end")
    assert failure["isError"]
    assert "capacity" in json.dumps(failure["result"])


async def test_wait_timeout_and_cancel_wait_do_not_cancel_local_worker(tmp_path: Path) -> None:
    source = repository(tmp_path)
    events: list[dict] = []
    release = asyncio.Event()
    parent_count = 0
    wait_count = 0
    task = None

    async def respond(request: httpx.Request) -> httpx.Response:
        nonlocal parent_count
        if request.extensions["aster_agent"] != "main":
            await release.wait()
            return done("Worker survived waiting")
        parent_count += 1
        if parent_count == 1:
            return tool("subagent", {"task": "Wait for release"}, "wait-spawn")
        if parent_count == 2:
            return tool("wait_child", {"timeout": 0}, "wait-timeout")
        if parent_count == 3:
            return tool("wait_child", {"timeout": 10}, "wait-cancelled")
        release.set()
        return done("Finished")

    def observe(event: dict) -> None:
        nonlocal wait_count
        events.append(event)
        if event.get("type") == "child_waiting":
            wait_count += 1
            if wait_count == 2:
                assert task is not None and task.cancel_wait()

    async with httpx.AsyncClient(transport=httpx.MockTransport(respond)) as client:
        task = await start_task(config(source, tmp_path, client))
        task.subscribe(observe)
        result = await asyncio.wait_for(task.result(), 20)
    assert result.reason == "completed", result.error
    for call_id, expected in (("wait-timeout", "timeout"), ("wait-cancelled", "cancelled")):
        ending = next(e for e in events if e.get("type") == "tool_execution_end" and e.get("toolCallId") == call_id)
        assert ending["result"]["details"]["type"] == expected
    report = json.loads(result.child_reports.read_text().splitlines()[0])
    assert report["stopReason"] == "completed"
    assert report["conclusion"] == "Worker survived waiting"


async def test_unconfirmed_stop_cannot_close_or_delete_worker_workspace(tmp_path: Path) -> None:
    source = repository(tmp_path)
    events: list[dict] = []
    started = asyncio.Event()
    release = asyncio.Event()
    parent_count = 0
    worker_id = ""
    workspace: Path | None = None

    async def respond(request: httpx.Request) -> httpx.Response:
        nonlocal parent_count
        if request.extensions["aster_agent"] != "main":
            started.set()
            try:
                await release.wait()
            except asyncio.CancelledError:
                await release.wait()
            return done("Released")
        parent_count += 1
        if parent_count == 1:
            return tool("subagent", {"task": "Wait on model"}, "unconfirmed-spawn")
        if parent_count == 2:
            await started.wait()
            return tool("cancel_worker", {"worker_id": worker_id}, "unconfirmed-cancel")
        if parent_count == 3:
            return tool("close_worker", {"worker_id": worker_id}, "unconfirmed-close")
        release.set()
        return done("Finished")

    def observe(event: dict) -> None:
        nonlocal worker_id, workspace
        events.append(event)
        if event.get("type") == "child_started":
            worker_id = event["child_id"]
            workspace = Path(event["workspace"])

    async with httpx.AsyncClient(transport=httpx.MockTransport(respond)) as client:
        task = await start_task(config(source, tmp_path, client))
        task.subscribe(observe)
        result = await asyncio.wait_for(task.result(), 20)
    assert result.reason == "completed", result.error
    for call_id in ("unconfirmed-cancel", "unconfirmed-close"):
        ending = next(e for e in events if e.get("type") == "tool_execution_end" and e.get("toolCallId") == call_id)
        assert ending["isError"]
    assert workspace is not None and await asyncio.to_thread(workspace.exists)
    assert not any(e.get("type") == "child_closed" for e in events)


async def test_cancel_worker_stops_command_allows_continuation_and_close_retains_artifacts(tmp_path: Path) -> None:
    import os

    source = repository(tmp_path)
    events: list[dict] = []
    parent_count = 0
    worker_count = 0
    worker_requests: list[dict] = []
    workspace: Path | None = None
    worker_id = ""
    retained_before_discard = False
    session_before_discard = False
    worker_pid = 0

    async def respond(request: httpx.Request) -> httpx.Response:
        nonlocal parent_count, worker_count, retained_before_discard, session_before_discard, worker_pid
        if request.extensions["aster_agent"] != "main":
            worker_count += 1
            worker_requests.append(json.loads(request.content))
            if worker_count == 1:
                return tool(
                    "bash",
                    {"command": "echo $$ > pid.txt; printf partial > partial.txt; sleep 60; touch never.txt"},
                    "worker-long",
                )
            return done("Continued after cancellation")
        parent_count += 1
        if parent_count == 1:
            return tool("subagent", {"task": "Start a command"}, "spawn-cancel")
        if parent_count == 2:
            assert workspace is not None

            async def wait_for_process() -> None:
                while not workspace.joinpath("partial.txt").exists():  # noqa: ASYNC110
                    await asyncio.sleep(0.01)

            await asyncio.wait_for(wait_for_process(), 5)
            worker_pid = int(workspace.joinpath("pid.txt").read_text())
            return tool(
                "subagent", {"worker_id": worker_id, "task": "Queued before cancellation"}, "steer-before-cancel"
            )
        if parent_count == 3:
            return tool("cancel_worker", {"worker_id": worker_id}, "cancel-worker")
        if parent_count == 4:
            return tool("subagent", {"worker_id": worker_id, "task": "Continue explicitly"}, "resume-worker")
        if parent_count == 5:
            return tool("wait_child", {"timeout": 5}, "wait-resume")
        if parent_count == 6:
            return tool("close_worker", {"worker_id": worker_id}, "close-worker")
        if parent_count == 7:
            return tool("subagent", {"worker_id": worker_id, "task": "Do not reopen"}, "closed-worker")
        if parent_count == 8:
            assert workspace is not None
            retained_before_discard = workspace.joinpath("partial.txt").read_text() == "partial"
            session_before_discard = (
                tmp_path / "out" / task.task_id / "child-sessions" / (worker_id + ".json")
            ).exists()
            return tool("discard_worker", {"worker_id": worker_id}, "discard-worker")
        return done("Parent finished")

    def observe(event: dict) -> None:
        nonlocal workspace, worker_id
        events.append(event)
        if event.get("type") == "child_started" and not worker_id:
            workspace = Path(event["workspace"])
            worker_id = event["child_id"]

    async with httpx.AsyncClient(transport=httpx.MockTransport(respond)) as client:
        task = await start_task(config(source, tmp_path, client))
        task.subscribe(observe)
        result = await asyncio.wait_for(task.result(), 25)
    assert result.reason == "completed", result.error
    for name in ("steer-before-cancel", "cancel-worker", "resume-worker", "close-worker", "discard-worker"):
        assert not next(e for e in events if e.get("toolCallId") == name and e["type"] == "tool_execution_end")[
            "isError"
        ]
    assert next(e for e in events if e.get("toolCallId") == "closed-worker" and e["type"] == "tool_execution_end")[
        "isError"
    ]
    assert workspace is not None
    with pytest.raises(ProcessLookupError):
        os.kill(worker_pid, 0)
    assert retained_before_discard
    assert session_before_discard
    assert not await asyncio.to_thread(workspace.exists)
    assert not await asyncio.to_thread(
        (tmp_path / "out" / task.task_id / "child-sessions" / (worker_id + ".json")).exists
    )
    reports = [json.loads(line) for line in result.child_reports.read_text().splitlines()]
    assert [report["stopReason"] for report in reports] == ["aborted", "completed"]
    assert all([not await asyncio.to_thread(Path(report["patch"]).exists) for report in reports])
    assert worker_count == 2
    assert "Queued before cancellation" not in json.dumps(worker_requests[-1]["messages"])
    accepted = next(e for e in events if e.get("type") == "child_message_accepted")
    assert any(
        e.get("type") == "child_message_unprocessed" and e.get("message_id") == accepted["message_id"] for e in events
    )


async def test_local_worker_changes_are_retained_against_dirty_baseline_without_touching_source(tmp_path: Path) -> None:
    source = repository(tmp_path)
    original = (
        git(source, "status", "--porcelain=v1"),
        git(source, "diff", "--cached"),
        git(source, "diff"),
        git(source, "symbolic-ref", "HEAD"),
    )
    events: list[dict] = []
    parent_requests: list[dict] = []
    worker_requests: list[dict] = []
    worker_started = asyncio.Event()
    parent_worked = asyncio.Event()
    parent_finished = asyncio.Event()

    async def respond(request: httpx.Request) -> httpx.Response:
        payload = json.loads(request.content)
        if request.extensions["aster_agent"] != "main":
            worker_requests.append(payload)
            worker_started.set()
            await parent_worked.wait()
            if len(worker_requests) == 1:
                return tool(
                    "bash",
                    {
                        "command": "git rev-parse --is-inside-work-tree && test ! -e ignored.txt && grep 'VALUE = 3' value.py && cat notes.txt && printf 'VALUE = 4\\n' > value.py && python3 -c 'from value import VALUE; assert VALUE == 4'"
                    },
                    "worker-verify",
                )
            await parent_finished.wait()
            return done("Updated value.py to 4; Python verification passed. notes.txt summarizes uncommitted material.")
        parent_requests.append(payload)
        if len(parent_requests) == 1:
            return tool("subagent", {"task": "Read notes.txt, update value.py to 4 and verify with Python."}, "spawn")
        if len(parent_requests) == 2:
            await worker_started.wait()
            parent_worked.set()
            return tool("write", {"path": "parent.txt", "content": "parent continues"}, "parent-write")
        return done("Main round complete")

    async with httpx.AsyncClient(transport=httpx.MockTransport(respond)) as client:
        task = await start_task(config(source, tmp_path, client))

        def observe(event: dict) -> None:
            events.append(event)
            if event["type"] == "agent_end":
                parent_finished.set()

        task.subscribe(observe)
        result = await asyncio.wait_for(task.result(), 30)
    assert result.reason == "completed", result.error
    assert result.patch_complete, result.patch_error
    assert result.child_reports is not None
    report = json.loads(result.child_reports.read_text().splitlines()[0])
    assert report["stopReason"] == "completed", report
    assert report["worker_id"] == report["child_id"]
    assert report["run_id"]
    assert Path(report["workspace"]).joinpath("value.py").read_text() == "VALUE = 4\n"
    assert not Path(report["workspace"]).joinpath("parent.txt").exists()
    patch = await asyncio.to_thread(Path(report["patch"]).read_text)
    assert "diff --git a/value.py b/value.py" in patch

    def verify_delivery() -> None:
        target = tmp_path / "patch-recipient"
        target.mkdir()
        with tarfile.open(report["baseline"]) as archive:
            archive.extractall(target, filter="data")
        assert (target / "value.py").read_text() == "VALUE = 3\n"
        git(target, "init", "-q")
        git(target, "apply", report["patch"])
        assert (target / "value.py").read_text() == "VALUE = 4\n"

    await asyncio.to_thread(verify_delivery)
    assert report["commands"][0]["is_error"] is False
    assert report["commands"][0]["result"]["details"]["exitCode"] == 0
    assert "notes.txt" not in patch and "AGENTS.md" not in patch
    assert await asyncio.to_thread(Path(report["baseline"]).exists)
    assert result.workspace.joinpath("value.py").read_text() == "VALUE = 3\n"
    assert original == (
        git(source, "status", "--porcelain=v1"),
        git(source, "diff", "--cached"),
        git(source, "diff"),
        git(source, "symbolic-ref", "HEAD"),
    )
    names = {item["function"]["name"] for item in worker_requests[0]["tools"]}
    assert {"read", "write", "edit", "bash"} <= names
    assert not names & {"subagent", "delegate"}
    assert "Project rule" in json.dumps(worker_requests[0]["messages"])
    assert "Delegate an implementation" not in json.dumps(worker_requests[0]["messages"])
    receipt = next(e for e in events if e.get("type") == "tool_execution_end" and e.get("toolCallId") == "spawn")
    assert receipt["result"]["details"]["status"] == "started"
    assert any(
        report["worker_id"] in json.dumps(p) and "Python verification passed" in json.dumps(p)
        for p in parent_requests[2:]
    )


async def test_worker_search_summary_and_wait_return_actual_sources_with_explicit_includes(tmp_path: Path) -> None:
    source = repository(tmp_path)
    (source / "ignored-included.txt").write_text("Explicit local material\n")
    events: list[dict] = []
    parent_requests: list[dict] = []
    child_requests: list[dict] = []

    def respond(request: httpx.Request) -> httpx.Response:
        payload = json.loads(request.content)
        if request.extensions["aster_agent"] != "main":
            child_requests.append(payload)
            if len(child_requests) == 1:
                return tool(
                    "bash",
                    {
                        "command": "find . -name notes.txt -print && grep -n material notes.txt && cat ignored-included.txt && test ! -e ignored.txt"
                    },
                    "search",
                )
            if len(child_requests) == 2:
                return tool("send_parent", {"message": "notes.txt:1 describes uncommitted material."}, "source-notice")
            return done(
                "Summary: notes.txt:1 describes uncommitted material; ignored-included.txt:1 supplies local material."
            )
        parent_requests.append(payload)
        if len(parent_requests) == 1:
            return tool(
                "subagent", {"task": "Search for and summarize material; return paths and line numbers."}, "spawn"
            )
        if len(parent_requests) == 2:
            return tool("wait_child", {"timeout": 5}, "wait")
        return done("Received summary")

    async with httpx.AsyncClient(transport=httpx.MockTransport(respond)) as client:
        task = await start_task(config(source, tmp_path, client, worker_include_paths=("ignored-included.txt",)))
        task.subscribe(events.append)
        result = await asyncio.wait_for(task.result(), 15)
    assert result.reason == "completed", result.error
    wait = next(e for e in events if e.get("toolCallId") == "wait" and e["type"] == "tool_execution_end")
    assert not wait["isError"]
    assert wait["result"]["details"]["type"] in {"message", "completed"}
    report = json.loads(result.child_reports.read_text().splitlines()[0])
    assert "notes.txt:1" in report["conclusion"]
    assert report["commands"][0]["result"]["details"]["exitCode"] == 0
    assert (await asyncio.to_thread(Path(report["patch"]).stat)).st_size == 0
    assert all("notes.txt:1" in json.dumps(p) for p in parent_requests[-1:])


@pytest.mark.parametrize("mode", ["fresh", "fork"])
async def test_worker_context_uses_only_completed_parent_history_when_requested(tmp_path: Path, mode: str) -> None:
    source = repository(tmp_path)
    parent_count = 0
    workers: list[dict] = []

    def respond(request: httpx.Request) -> httpx.Response:
        nonlocal parent_count
        payload = json.loads(request.content)
        if request.extensions["aster_agent"] != "main":
            workers.append(payload)
            return done("Summary from the requested context")
        parent_count += 1
        if parent_count == 1:
            return tool("read", {"path": "notes.txt"}, "historical-read")
        if parent_count == 2:
            return tool("subagent", {"task": "Summarize supplied context.", "context_mode": mode}, "incomplete-spawn")
        return done("Main response")

    async with httpx.AsyncClient(transport=httpx.MockTransport(respond)) as client:
        task = await start_task(config(source, tmp_path, client))
        result = await asyncio.wait_for(task.result(), 15)
    assert result.reason == "completed", result.error
    messages = workers[0]["messages"]
    wire = json.dumps(messages)
    assert "Project rule" in wire
    assert ("Delegate an implementation" in wire) == (mode == "fork")
    assert ("Uncommitted material to summarize" in wire) == (mode == "fork")
    assert "incomplete-spawn" not in wire
    pending: set[str] = set()
    for message in messages:
        for invocation in message.get("tool_calls", []):
            pending.add(invocation["id"])
        if message["role"] == "tool":
            assert message["tool_call_id"] in pending
            pending.remove(message["tool_call_id"])
    assert not pending


async def test_worker_gets_separate_one_time_approvals_and_cannot_delegate(tmp_path: Path) -> None:
    source = repository(tmp_path)
    approvals: list[dict] = []
    parent_count = 0
    child_count = 0
    events: list[dict] = []

    async def approval(request: dict) -> bool:
        approvals.append(request)
        return len(approvals) == 1

    def respond(request: httpx.Request) -> httpx.Response:
        nonlocal parent_count, child_count
        if request.extensions["aster_agent"] != "main":
            child_count += 1
            if child_count <= 2:
                return tool("bash", {"command": "touch denied.txt"}, f"child-command-{child_count}")
            if child_count == 3:
                return tool("subagent", {"task": "Create a descendant"}, "forbidden-descendant")
            return done("Permission denied; no changes made")
        parent_count += 1
        if parent_count == 1:
            return tool("bash", {"command": "printf parent-approved"}, "approved-parent")
        if parent_count == 2:
            return tool("subagent", {"task": "Run a command twice; verify no descendants can be created."}, "spawn")
        return done("Main response")

    async with httpx.AsyncClient(transport=httpx.MockTransport(respond)) as client:
        task = await start_task(config(source, tmp_path, client, policy="interactive", approval_handler=approval))
        task.subscribe(events.append)
        result = await asyncio.wait_for(task.result(), 15)
    assert result.reason == "completed", result.error
    assert len(approvals) == 3
    report = json.loads(result.child_reports.read_text().splitlines()[0])
    assert approvals[0]["agent_id"] != report["worker_id"]
    assert {r["agent_id"] for r in approvals[1:]} == {report["worker_id"]}
    assert {r["run_id"] for r in approvals[1:]} == {report["run_id"]}
    assert len({r["request_id"] for r in approvals}) == 3
    assert all(command["is_error"] for command in report["commands"])
    assert not Path(report["workspace"]).joinpath("denied.txt").exists()
    assert len([e for e in events if e["type"] == "child_started"]) == 1
    forbidden = next(
        e for e in events if e["type"] == "child_tool_execution_end" and e.get("toolCallId") == "forbidden-descendant"
    )
    assert forbidden["child_event"]["isError"]


@pytest.mark.parametrize(
    "args",
    [
        {"worker_id": "unknown"},
        {"worker_id": "unknown", "context_mode": "fork"},
        {"sync_workspace": True},
        {"context_mode": "invalid"},
    ],
)
async def test_unavailable_worker_operations_return_explicit_errors(tmp_path: Path, args: dict) -> None:
    source = repository(tmp_path)
    events: list[dict] = []
    calls = 0

    def respond(request: httpx.Request) -> httpx.Response:
        nonlocal calls
        assert request.extensions["aster_agent"] == "main"
        calls += 1
        if calls == 1:
            return tool("subagent", {"task": "unsupported operation", **args}, "unsupported")
        return done("Error received")

    async with httpx.AsyncClient(transport=httpx.MockTransport(respond)) as client:
        task = await start_task(config(source, tmp_path, client))
        task.subscribe(events.append)
        result = await asyncio.wait_for(task.result(), 10)
    assert result.reason == "completed", result.error
    failure = next(e for e in events if e.get("toolCallId") == "unsupported" and e["type"] == "tool_execution_end")
    assert failure["isError"]
    assert not [e for e in events if e["type"] == "child_started"]


@pytest.mark.parametrize("unsupported", ["symlink", "submodule", "sparse", "include", "plain-directory"])
async def test_unsupported_local_inputs_fail_before_model_execution(tmp_path: Path, unsupported: str) -> None:
    source = repository(tmp_path)
    options = {}
    if unsupported == "symlink":
        (source / "link").symlink_to("notes.txt")
    elif unsupported == "submodule":
        git(
            source,
            "update-index",
            "--add",
            "--cacheinfo",
            "160000",
            git(source, "rev-parse", "HEAD").decode().strip(),
            "submodule",
        )
    elif unsupported == "sparse":
        git(source, "update-index", "--skip-worktree", "value.py")
    elif unsupported == "include":
        options["worker_include_paths"] = ("../outside",)
    else:
        source = tmp_path / "plain-directory"
        source.mkdir()
    requests = []

    def respond(request: httpx.Request) -> httpx.Response:
        requests.append(request)
        return done("Must not be contacted")

    async with httpx.AsyncClient(transport=httpx.MockTransport(respond)) as client:
        with pytest.raises(ValueError):
            await start_task(config(source, tmp_path, client, **options))
    assert not requests


async def test_opted_in_task_preserves_contained_symlink_and_exports_patch(tmp_path: Path) -> None:
    source = repository(tmp_path)
    (source / "link.txt").symlink_to("notes.txt")
    calls = 0

    def respond(request: httpx.Request) -> httpx.Response:
        nonlocal calls
        calls += 1
        if calls == 1:
            return tool("write", {"path": "result.txt", "content": "delivered\n"}, "write-result")
        return done("Finished")

    async with httpx.AsyncClient(transport=httpx.MockTransport(respond)) as client:
        task = await start_task(config(source, tmp_path, client, allow_contained_symlinks=True))
        result = await asyncio.wait_for(task.result(), 15)
    assert result.reason == "completed", result.error
    assert result.patch_complete and result.patch is not None
    assert b"result.txt" in result.patch.read_bytes()
    assert b"link.txt" not in result.patch.read_bytes()
    assert result.baseline is not None
    with tarfile.open(result.baseline) as baseline:
        assert baseline.getmember("link.txt").issym()
        assert baseline.getmember("link.txt").linkname == "notes.txt"


async def test_opted_in_task_rejects_symlink_outside_workspace(tmp_path: Path) -> None:
    source = repository(tmp_path)
    (source / "escape").symlink_to("../outside")
    async with httpx.AsyncClient(transport=httpx.MockTransport(lambda request: done("unexpected"))) as client:
        with pytest.raises(ValueError, match="symlink escapes"):
            await start_task(config(source, tmp_path, client, allow_contained_symlinks=True))


async def test_changing_source_is_rejected_instead_of_delivering_a_mixed_baseline(tmp_path: Path) -> None:
    import threading

    source = repository(tmp_path)
    changing = source / "changing.txt"
    changing.write_bytes(b"A" * 1024**2)
    ready = threading.Event()
    stop = threading.Event()

    def mutate() -> None:
        while not stop.is_set():
            changing.write_bytes(b"B" * 1024**2)
            ready.set()
            changing.write_bytes(b"A" * 1024**2)

    writer = threading.Thread(target=mutate)
    writer.start()
    ready.wait(5)
    requests = []

    def respond(request: httpx.Request) -> httpx.Response:
        requests.append(request)
        return done("Must not be contacted")

    try:
        async with httpx.AsyncClient(transport=httpx.MockTransport(respond)) as client:
            with pytest.raises(ValueError, match="changed during baseline capture"):
                await start_task(config(source, tmp_path, client))
    finally:
        stop.set()
        writer.join(5)
    assert not requests


async def test_task_cancel_stops_real_worker_process_and_preserves_partial_artifacts(tmp_path: Path) -> None:
    import os

    source = repository(tmp_path)
    events: list[dict] = []
    started = asyncio.Event()
    workspace: Path | None = None
    parent_count = 0

    def respond(request: httpx.Request) -> httpx.Response:
        nonlocal parent_count
        if request.extensions["aster_agent"] != "main":
            return tool(
                "bash",
                {"command": "echo $$ > pid.txt; printf partial > partial.txt; sleep 60; touch never.txt"},
                "long-command",
            )
        parent_count += 1
        if parent_count == 1:
            return tool("subagent", {"task": "Run a long verification command"}, "spawn")
        return done("Wait for worker result")

    def observe(event: dict) -> None:
        nonlocal workspace
        events.append(event)
        if event["type"] == "child_started":
            workspace = Path(event["workspace"])
            started.set()

    async with httpx.AsyncClient(transport=httpx.MockTransport(respond)) as client:
        task = await start_task(config(source, tmp_path, client))
        task.subscribe(observe)
        await asyncio.wait_for(started.wait(), 5)
        assert workspace is not None

        async def command_running() -> None:
            while not workspace.joinpath("partial.txt").exists():  # noqa: ASYNC110 - wait for a real process's filesystem artifact
                await asyncio.sleep(0.01)

        await asyncio.wait_for(command_running(), 5)
        pid = int(workspace.joinpath("pid.txt").read_text())
        await asyncio.wait_for(task.cancel(), 10)
        result = await asyncio.wait_for(task.result(), 10)
    assert result.reason == "cancelled", result.error
    with pytest.raises(ProcessLookupError):
        os.kill(pid, 0)
    assert workspace.joinpath("partial.txt").read_text() == "partial"
    assert not workspace.joinpath("never.txt").exists()
    report = json.loads(result.child_reports.read_text().splitlines()[0])
    assert report["stopReason"] == "aborted", report
    assert (await asyncio.to_thread(Path(report["patch"]).stat)).st_size > 0
    assert report["session_saved"]


def test_existing_positional_docker_configuration_remains_compatible(tmp_path: Path) -> None:
    image = "sha256:" + "0" * 64
    config = TaskConfig(
        tmp_path, tmp_path / "out", image, "goal", "key", "https://example.invalid/v1", "test", 8192, 256
    )
    assert config.image == image
    assert config.goal == "goal"
    assert config.max_tokens == 256


async def test_explicit_empty_docker_image_is_rejected_without_native_execution(tmp_path: Path) -> None:
    source = repository(tmp_path)
    requests = []

    def respond(request: httpx.Request) -> httpx.Response:
        requests.append(request)
        return done("Should not run")

    async with httpx.AsyncClient(transport=httpx.MockTransport(respond)) as client:
        with pytest.raises(ValueError, match="image"):
            await start_task(config(source, tmp_path, client, image=""))
    assert not requests


async def test_worker_git_index_changes_cannot_hide_changes_to_baseline_files(tmp_path: Path) -> None:
    source = repository(tmp_path)
    (source / "ignored-tracked.txt").write_text("original\n")
    git(source, "add", "-f", "ignored-tracked.txt")
    parent_count = 0
    child_count = 0

    def respond(request: httpx.Request) -> httpx.Response:
        nonlocal parent_count, child_count
        if request.extensions["aster_agent"] != "main":
            child_count += 1
            if child_count == 1:
                return tool(
                    "bash",
                    {
                        "command": "git rm --cached ignored-tracked.txt && printf 'worker changed\\n' > ignored-tracked.txt"
                    },
                    "change-index",
                )
            return done("Updated ignored-tracked.txt")
        parent_count += 1
        if parent_count == 1:
            return tool("subagent", {"task": "Update ignored-tracked.txt, including after Git index changes."}, "spawn")
        return done("Main round complete")

    async with httpx.AsyncClient(transport=httpx.MockTransport(respond)) as client:
        task = await start_task(config(source, tmp_path, client))
        result = await asyncio.wait_for(task.result(), 15)
    assert result.reason == "completed", result.error
    report = json.loads(result.child_reports.read_text().splitlines()[0])

    def apply_and_check() -> None:
        recipient = tmp_path / "recipient"
        recipient.mkdir()
        with tarfile.open(report["baseline"]) as archive:
            archive.extractall(recipient, filter="data")
        git(recipient, "init", "-q")
        git(recipient, "apply", report["patch"])
        assert (recipient / "ignored-tracked.txt").read_text() == "worker changed\n"

    await asyncio.to_thread(apply_and_check)


@pytest.mark.parametrize("capacity", [0, 1, 3])
async def test_configured_worker_capacity_limits_concurrent_requests(tmp_path: Path, capacity: int) -> None:
    source = repository(tmp_path)
    events: list[dict] = []
    started: set[str] = set()
    all_started = asyncio.Event()
    release = asyncio.Event()
    parent_count = 0

    async def respond(request: httpx.Request) -> httpx.Response:
        nonlocal parent_count
        agent = request.extensions["aster_agent"]
        if agent != "main":
            started.add(agent)
            if len(started) == capacity:
                all_started.set()
            await release.wait()
            return done("Worker completed")
        parent_count += 1
        if parent_count <= capacity:
            return tool("subagent", {"task": "Wait for release"}, f"spawn-{parent_count}")
        if parent_count == capacity + 1:
            if capacity:
                await asyncio.wait_for(all_started.wait(), 10)
            return tool("subagent", {"task": "Exceed capacity"}, "excess")
        release.set()
        return done("Finished")

    async with httpx.AsyncClient(transport=httpx.MockTransport(respond)) as client:
        task = await start_task(config(source, tmp_path, client, worker_capacity=capacity))
        task.subscribe(events.append)
        result = await asyncio.wait_for(task.result(), 20)
    assert result.reason == "completed", result.error
    assert len(started) == capacity
    assert result.budget["attempts"] == parent_count + capacity
    assert result.budget["inflight_attempts"] == 0
    if capacity:
        assert any(e["budget"]["inflight_attempts"] >= capacity + 1 for e in events if e["type"] == "budget_update")
    failure = next(e for e in events if e.get("toolCallId") == "excess" and e["type"] == "tool_execution_end")
    assert failure["isError"] and "capacity" in json.dumps(failure["result"])


@pytest.mark.parametrize("stop", ["budget", "tokens", "deadline"])
async def test_concurrent_workers_share_stop_and_preserve_artifacts(tmp_path: Path, stop: str) -> None:
    source = repository(tmp_path)
    events: list[dict] = []
    requests: list[str] = []
    workspaces: list[Path] = []
    started: set[str] = set()
    both_started = asyncio.Event()
    parent_count = 0

    async def respond(request: httpx.Request) -> httpx.Response:
        nonlocal parent_count
        agent = request.extensions["aster_agent"]
        requests.append(agent)
        if agent != "main":
            if agent not in started:
                started.add(agent)
                return tool("write", {"path": f"{agent}.txt", "content": agent}, f"write-{agent}")
            if len(started) == 2:
                both_started.set()
            await asyncio.Event().wait()
        parent_count += 1
        if parent_count <= 2:
            return tool("subagent", {"task": "Write and wait"}, f"spawn-stop-{parent_count}")
        await both_started.wait()
        if stop == "deadline":
            await asyncio.Event().wait()
        return tool("read", {"path": "value.py"}, "read-until-budget")

    def observe(event: dict) -> None:
        events.append(event)
        if event.get("type") == "child_started":
            workspaces.append(Path(event["workspace"]))

    options = (
        {"max_model_attempts": 7}
        if stop == "budget"
        else {"token_budget": 45_000}
        if stop == "tokens"
        else {"task_timeout": 1.5}
    )
    async with httpx.AsyncClient(transport=httpx.MockTransport(respond)) as client:
        task = await start_task(config(source, tmp_path, client, worker_capacity=2, **options))
        task.subscribe(observe)
        result = await asyncio.wait_for(task.result(), 15)
    assert result.reason == ("deadline" if stop == "deadline" else "budget_exhausted"), result.error
    assert len(workspaces) == 2
    assert all(any(path.glob("child-*.txt")) for path in workspaces)
    assert result.budget["attempts"] == len(requests)
    assert result.budget["inflight_attempts"] == 0
    assert any(e["budget"]["inflight_attempts"] >= 3 for e in events if e["type"] == "budget_update")
    if stop == "budget":
        assert len(requests) == 7
    if stop == "tokens":
        assert result.budget["token_limit"] == 45_000
        assert result.budget["attempts"] < result.budget["max_attempts"]
        assert all(e["budget"]["charged_tokens"] <= 45_000 for e in events if e["type"] == "budget_update")


async def test_failed_worker_preparation_releases_capacity_and_preserves_other_worker(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    from aster_harness import _task_workers

    source = repository(tmp_path)
    prepare = _task_workers.prepare_worktree
    attempts = 0
    events: list[dict] = []
    release = asyncio.Event()
    first_started = asyncio.Event()
    parent_count = 0

    def fail_once(archive: bytes, directory: Path) -> Path:
        nonlocal attempts
        attempts += 1
        if attempts == 2:
            raise ValueError("injected preparation failure")
        return prepare(archive, directory)

    monkeypatch.setattr(_task_workers, "prepare_worktree", fail_once)

    async def respond(request: httpx.Request) -> httpx.Response:
        nonlocal parent_count
        if request.extensions["aster_agent"] != "main":
            first_started.set()
            await release.wait()
            return done("Worker survived")
        parent_count += 1
        if parent_count == 1:
            return tool("subagent", {"task": "Keep working"}, "survivor")
        if parent_count == 2:
            await first_started.wait()
            return tool("subagent", {"task": "Fail preparation"}, "failed-prepare")
        if parent_count == 3:
            return tool("subagent", {"task": "Use released slot"}, "replacement")
        release.set()
        return done("Finished")

    async with httpx.AsyncClient(transport=httpx.MockTransport(respond)) as client:
        task = await start_task(config(source, tmp_path, client, worker_capacity=2))
        task.subscribe(events.append)
        result = await asyncio.wait_for(task.result(), 15)
    assert result.reason == "completed", result.error
    failure = next(e for e in events if e.get("toolCallId") == "failed-prepare" and e["type"] == "tool_execution_end")
    replacement = next(e for e in events if e.get("toolCallId") == "replacement" and e["type"] == "tool_execution_end")
    assert failure["isError"] and "preparation" in json.dumps(failure["result"])
    assert not replacement["isError"]
    assert len([e for e in events if e["type"] == "child_completed"]) == 2
    assert any(e["type"] == "child_start_failed" for e in events)


async def test_unconfirmed_close_keeps_capacity_occupied(tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> None:
    from aster_harness._task_local import LocalTaskEnv

    source = repository(tmp_path)
    events: list[dict] = []
    worker_id = ""
    parent_count = 0
    original_stop = LocalTaskEnv.stop

    async def fail_worker_stop(env: LocalTaskEnv) -> None:
        if "/workers/" in env.cwd:
            raise RuntimeError("injected unconfirmed release")
        await original_stop(env)

    monkeypatch.setattr(LocalTaskEnv, "stop", fail_worker_stop)

    async def respond(request: httpx.Request) -> httpx.Response:
        nonlocal parent_count
        if request.extensions["aster_agent"] != "main":
            return done("Done")
        parent_count += 1
        if parent_count == 1:
            return tool("subagent", {"task": "Complete"}, "close-spawn")
        if parent_count == 2:
            return tool("wait_child", {"timeout": 5}, "close-wait")
        if parent_count == 3:
            return tool("close_worker", {"worker_id": worker_id}, "failed-close")
        if parent_count == 4:
            return tool("subagent", {"task": "Must not start"}, "occupied-after-close")
        return done("Finished")

    def observe(event: dict) -> None:
        nonlocal worker_id
        events.append(event)
        if event.get("type") == "child_started":
            worker_id = event["child_id"]

    async with httpx.AsyncClient(transport=httpx.MockTransport(respond)) as client:
        task = await start_task(config(source, tmp_path, client, worker_capacity=1))
        task.subscribe(observe)
        await asyncio.wait_for(task.result(), 15)
    failure = next(e for e in events if e.get("toolCallId") == "failed-close" and e["type"] == "tool_execution_end")
    occupied = next(
        e for e in events if e.get("toolCallId") == "occupied-after-close" and e["type"] == "tool_execution_end"
    )
    assert failure["isError"]
    assert occupied["isError"] and "capacity" in json.dumps(occupied["result"])
    assert len([e for e in events if e["type"] == "child_started"]) == 1
