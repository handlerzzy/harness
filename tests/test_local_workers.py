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
