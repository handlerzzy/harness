"""Ignored task dependencies are available to both main and worker worktrees."""

import asyncio
import json
import os

import httpx

from aster_harness import start_task
from tests.test_local_workers import config, done, repository, tool


async def test_task_and_worker_can_use_isolated_ignored_dependencies(tmp_path):
    source = repository(tmp_path)
    dependencies = source / "ignored-deps"
    dependencies.mkdir()
    (dependencies / "library.txt").write_text("original dependency\n")
    (dependencies / "link.txt").symlink_to("library.txt")
    completed = asyncio.Event()
    events = []
    parent_step = 0
    child_step = 0

    async def respond(request):
        nonlocal parent_step, child_step
        if request.extensions["aster_agent"] != "main":
            child_step += 1
            if child_step == 1:
                return tool(
                    "bash",
                    {
                        "command": "printf 'worker copy\\n' > ignored-deps/library.txt; cat ignored-deps/link.txt > worker-result.txt"
                    },
                    "worker-command",
                )
            return done("worker finished")
        parent_step += 1
        if parent_step == 1:
            return tool("bash", {"command": "cat ignored-deps/link.txt > parent-result.txt"}, "parent-command")
        if parent_step == 2:
            return tool("subagent", {"task": "Use the dependency"}, "spawn")
        if parent_step == 3:
            await asyncio.wait_for(completed.wait(), 30)
            child = next(event for event in events if event["type"] == "child_completed")
            return tool("integrate_worker", {"worker_id": child["child_id"], "run_id": child["run_id"]}, "integrate")
        if parent_step == 4:
            return tool("bash", {"command": "cat ignored-deps/library.txt > after-worker.txt"}, "check-isolation")
        return done("finished")

    def observe(event):
        events.append(event)
        if event.get("type") == "child_completed":
            completed.set()

    async with httpx.AsyncClient(transport=httpx.MockTransport(respond)) as client:
        task = await start_task(config(source, tmp_path, client, runtime_dependency_paths=("ignored-deps",)))
        task.subscribe(observe)
        result = await asyncio.wait_for(task.result(), 60)
    assert result.reason == "completed", result.error
    assert (result.workspace / "parent-result.txt").read_text() == "original dependency\n"
    assert (result.workspace / "worker-result.txt").read_text() == "worker copy\n"
    assert (result.workspace / "after-worker.txt").read_text() == "original dependency\n"
    assert (dependencies / "library.txt").read_text() == "original dependency\n"
    assert "worker-result.txt" in result.patch.read_text()
    assert "ignored-deps" not in result.patch.read_text()
    assert json.loads(result.child_reports.read_text().splitlines()[0])["stopReason"] == "completed"


async def test_dependency_symlink_cannot_escape_snapshot(tmp_path):
    source = repository(tmp_path)
    dependencies = source / "ignored-deps"
    dependencies.mkdir()
    (tmp_path / "outside.txt").write_text("outside\n")
    (dependencies / "escape").symlink_to("../../outside.txt")
    called = False

    def respond(_request):
        nonlocal called
        called = True
        return done("not expected")

    async with httpx.AsyncClient(transport=httpx.MockTransport(respond)) as client:
        task = await start_task(config(source, tmp_path, client, runtime_dependency_paths=("ignored-deps",)))
        result = await asyncio.wait_for(task.result(), 30)
    assert result.reason == "failed"
    assert "symlink escapes" in result.error
    assert not called


async def test_task_preserves_dangling_links_within_dependencies(tmp_path):
    source = repository(tmp_path)
    dependencies = source / "ignored-deps"
    dependencies.mkdir()
    (dependencies / "link.txt").symlink_to("missing/file.txt")

    calls = 0

    def respond(_request):
        nonlocal calls
        calls += 1
        if calls == 1:
            return tool("bash", {"command": "readlink ignored-deps/link.txt > link-target.txt"}, "check-link")
        return done("finished")

    async with httpx.AsyncClient(transport=httpx.MockTransport(respond)) as client:
        task = await start_task(config(source, tmp_path, client, runtime_dependency_paths=("ignored-deps",)))
        result = await asyncio.wait_for(task.result(), 30)

    assert result.reason == "completed", result.error
    assert (result.workspace / "link-target.txt").read_text() == "missing/file.txt\n"


async def test_task_can_restore_directory_permissions_without_lchmod(tmp_path, monkeypatch):
    source = repository(tmp_path)
    (source / "directory").mkdir()
    (source / "directory" / "file.txt").write_text("content\n")
    process = await asyncio.create_subprocess_exec("git", "-C", str(source), "add", "directory/file.txt")
    assert await process.wait() == 0
    chmod = os.chmod

    def no_lchmod(path, mode, *, follow_symlinks=True):
        if not follow_symlinks:
            raise NotImplementedError("chmod: follow_symlinks unavailable on this platform")
        return chmod(path, mode)

    monkeypatch.setattr(os, "chmod", no_lchmod)
    async with httpx.AsyncClient(transport=httpx.MockTransport(lambda _: done("finished"))) as client:
        task = await start_task(config(source, tmp_path, client))
        result = await asyncio.wait_for(task.result(), 30)
    assert result.reason == "completed", result.error
    assert (result.workspace / "directory" / "file.txt").read_text() == "content\n"


async def test_dependency_directories_share_the_configured_size_limit(tmp_path):
    source = repository(tmp_path)
    for name in ("ignored-first", "ignored-second"):
        directory = source / name
        directory.mkdir()
        (directory / "data").write_bytes(b"x" * 600_000)
    called = False

    def respond(_request):
        nonlocal called
        called = True
        return done("not expected")

    async with httpx.AsyncClient(transport=httpx.MockTransport(respond)) as client:
        task = await start_task(
            config(
                source,
                tmp_path,
                client,
                workspace_bytes=1_000_000,
                runtime_dependency_paths=("ignored-first", "ignored-second"),
            )
        )
        result = await asyncio.wait_for(task.result(), 30)
    assert result.reason == "failed"
    assert "exceed workspace limit" in result.error
    assert not called


async def test_dependency_with_model_credential_is_rejected_before_model_call(tmp_path):
    source = repository(tmp_path)
    dependencies = source / "ignored-deps"
    dependencies.mkdir()
    (dependencies / "settings").write_text("unexpected test-secret-key content")
    called = False

    def respond(_request):
        nonlocal called
        called = True
        return done("not expected")

    async with httpx.AsyncClient(transport=httpx.MockTransport(respond)) as client:
        task = await start_task(config(source, tmp_path, client, runtime_dependency_paths=("ignored-deps",)))
        result = await asyncio.wait_for(task.result(), 30)
    assert result.reason == "failed"
    assert "contain the model credential" in result.error
    assert not called
    assert not list((tmp_path / "out").rglob("settings"))
