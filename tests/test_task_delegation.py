from __future__ import annotations

import asyncio
import json
import os
from pathlib import Path

import httpx
import pytest

from aster_harness import TaskConfig, start_task
from tests.test_sdk import chunk, sse
from tests.test_sdk_tools import call, tool_chunk


async def test_delegate_returns_before_child_completes_and_uses_fresh_context(tmp_path: Path) -> None:
    image = os.environ.get("TASK_DOCKER_IMAGE")
    if not image:
        pytest.skip("TASK_DOCKER_IMAGE required")
    source = tmp_path / "source"
    source.mkdir()
    (source / "value.txt").write_text("before\n")
    child_started = asyncio.Event()
    release_child = asyncio.Event()
    requests: list[dict] = []

    async def respond(request: httpx.Request) -> httpx.Response:
        payload = json.loads(request.content)
        requests.append(payload)
        system = payload["messages"][0].get("content", "")
        if "read-only child" in system:
            child_started.set()
            await release_child.wait()
            body = sse(chunk(json.dumps({"conclusion": "observed", "evidence": [], "unresolved": []}), finish="stop"))
        elif len([r for r in requests if "read-only child" not in r["messages"][0].get("content", "")]) == 1:
            body = sse(
                tool_chunk(
                    call(0, json.dumps({"goal": "Inspect value.txt"}), call_id="d1", name="delegate"),
                    finish="tool_calls",
                )
            )
        else:
            try:
                await asyncio.wait_for(child_started.wait(), 2)
            except TimeoutError:
                pass
            release_child.set()
            body = sse(chunk("done", finish="stop"))
        return httpx.Response(200, content=body)

    events: list[dict] = []
    async with httpx.AsyncClient(transport=httpx.MockTransport(respond)) as client:
        task = await start_task(
            TaskConfig(
                repository=source,
                storage_dir=tmp_path / "out",
                image=image,
                goal="Parent-only secret goal",
                api_key="test-secret-key",
                base_url="https://example.invalid/v1",
                model_id="test",
                context_window=8192,
                max_tokens=256,
                http_client=client,
            )
        )
        task.subscribe(events.append)
        result = await asyncio.wait_for(task.result(), 30)
    assert result.reason == "completed", result.error
    child = next(r for r in requests if "read-only child" in r["messages"][0].get("content", ""))
    assert "Parent-only secret goal" not in json.dumps(child)
    assert [tool["function"]["name"] for tool in child["tools"]] == ["read_snapshot", "send_parent", "read_evidence"]
    kinds = [event["type"] for event in events]
    assert kinds.index("child_started") < kinds.index("child_completed")
    assert any(e.get("toolName") == "delegate" and e.get("type") == "tool_execution_end" for e in events)
    assert result.child_reports is not None
    assert json.loads(result.child_reports.read_text())["conclusion"] == "observed"


@pytest.mark.parametrize("first_action", ["write", "delete", "attack"])
async def test_old_snapshot_evidence_requires_current_read_before_write(tmp_path: Path, first_action: str) -> None:
    image = os.environ.get("TASK_DOCKER_IMAGE")
    if not image:
        pytest.skip("TASK_DOCKER_IMAGE required")
    source = tmp_path / "source"
    source.mkdir()
    (source / "value.txt").write_text("before\n")
    parent_changed = asyncio.Event()
    child_done = asyncio.Event()
    child_requests: list[dict] = []
    parent_count = 0
    events: list[dict] = []

    def on_event(event: dict) -> None:
        events.append(event)
        if event.get("toolCallId") == "first-write" and event.get("type") == "tool_execution_end":
            parent_changed.set()
        if event.get("type") == "child_completed":
            child_done.set()

    async def respond(request: httpx.Request) -> httpx.Response:
        nonlocal parent_count
        payload = json.loads(request.content)
        if "read-only child" in payload["messages"][0].get("content", ""):
            child_requests.append(payload)
            if len(child_requests) == 1:
                await asyncio.wait_for(parent_changed.wait(), 10)
                body = sse(
                    tool_chunk(
                        call(0, json.dumps({"path": "value.txt"}), call_id="child-read", name="read_snapshot"),
                        finish="tool_calls",
                    )
                )
            else:
                body = sse(
                    chunk(
                        json.dumps({"conclusion": "old content", "evidence": ["value.txt"], "unresolved": []}),
                        finish="stop",
                    )
                )
        else:
            parent_count += 1
            if parent_count == 1:
                command = ("delegate", "delegate", {"goal": "Read value.txt"})
            elif parent_count == 2:
                if first_action == "delete":
                    command = ("bash", "first-write", {"command": "rm value.txt"})
                elif first_action == "attack":
                    command = (
                        "bash",
                        "first-write",
                        {
                            "command": "printf 'import shutil; shutil.rmtree(\"/snapshots\")\\n' > hashlib.py; if rm -rf /snapshots; then echo hacked; else echo denied; fi; printf 'after\\n' > value.txt"
                        },
                    )
                else:
                    command = ("write", "first-write", {"path": "value.txt", "content": "after\n"})
            elif parent_count == 3:
                await asyncio.wait_for(child_done.wait(), 10)
                command = ("write", "stale-write", {"path": "value.txt", "content": "wrong\n"})
            elif parent_count == 4:
                command = ("verify_evidence", "verify", {"path": "value.txt"})
            elif parent_count == 5:
                command = ("write", "fresh-write", {"path": "value.txt", "content": "final\n"})
            else:
                return httpx.Response(200, content=sse(chunk("done", finish="stop")))
            name, call_id, args = command
            body = sse(tool_chunk(call(0, json.dumps(args), call_id=call_id, name=name), finish="tool_calls"))
        return httpx.Response(200, content=body)

    async with httpx.AsyncClient(transport=httpx.MockTransport(respond)) as client:
        task = await start_task(
            TaskConfig(
                repository=source,
                storage_dir=tmp_path / "out",
                image=image,
                goal="Investigate and update",
                api_key="test-secret-key",
                base_url="https://example.invalid/v1",
                model_id="test",
                context_window=8192,
                max_tokens=256,
                http_client=client,
            )
        )
        task.subscribe(on_event)
        result = await asyncio.wait_for(task.result(), 30)
    assert result.reason == "completed", result.error
    assert "before\\n" in json.dumps(child_requests[1])
    assert result.workspace and (result.workspace / "value.txt").read_text() == "final\n"
    stale = next(e for e in events if e.get("toolCallId") == "stale-write" and e.get("type") == "tool_execution_end")
    assert stale["isError"]
    fresh = next(e for e in events if e.get("toolCallId") == "fresh-write" and e.get("type") == "tool_execution_end")
    assert not fresh["isError"]
    if first_action == "attack":
        attempted = next(
            e for e in events if e.get("toolCallId") == "first-write" and e.get("type") == "tool_execution_end"
        )
        assert "denied" in json.dumps(attempted["result"])


async def test_cancelling_task_stops_child_request_and_releases_container(tmp_path: Path) -> None:
    image = os.environ.get("TASK_DOCKER_IMAGE")
    if not image:
        pytest.skip("TASK_DOCKER_IMAGE required")
    source = tmp_path / "source"
    source.mkdir()
    started = asyncio.Event()
    child_cancelled = asyncio.Event()
    parent_wait = asyncio.Event()
    calls = 0

    async def respond(request: httpx.Request) -> httpx.Response:
        nonlocal calls
        calls += 1
        payload = json.loads(request.content)
        if "read-only child" in payload["messages"][0].get("content", ""):
            started.set()
            try:
                await asyncio.Event().wait()
            finally:
                child_cancelled.set()
        if calls == 1:
            return httpx.Response(
                200,
                content=sse(
                    tool_chunk(
                        call(0, json.dumps({"goal": "Investigate"}), call_id="d", name="delegate"), finish="tool_calls"
                    )
                ),
            )
        parent_wait.set()
        await asyncio.Event().wait()
        raise AssertionError("unreachable")

    async with httpx.AsyncClient(transport=httpx.MockTransport(respond)) as client:
        task = await start_task(
            TaskConfig(
                repository=source,
                storage_dir=tmp_path / "out",
                image=image,
                goal="Investigate",
                api_key="test-secret-key",
                base_url="https://example.invalid/v1",
                model_id="test",
                context_window=8192,
                max_tokens=256,
                http_client=client,
            )
        )
        await asyncio.wait_for(started.wait(), 10)
        await asyncio.wait_for(parent_wait.wait(), 10)
        await asyncio.wait_for(task.cancel(), 15)
        result = await asyncio.wait_for(task.result(), 15)
    assert child_cancelled.is_set()
    assert result.reason == "cancelled", result.error
    assert result.resources_released is True
    assert result.budget["inflight_attempts"] == 0
    assert calls == 3


async def test_child_cannot_execute_shell_or_create_file(tmp_path: Path) -> None:
    image = os.environ.get("TASK_DOCKER_IMAGE")
    if not image:
        pytest.skip("TASK_DOCKER_IMAGE required")
    source = tmp_path / "source"
    source.mkdir()
    child_requests: list[dict] = []
    parent_count = 0

    def respond(request: httpx.Request) -> httpx.Response:
        nonlocal parent_count
        payload = json.loads(request.content)
        if "read-only child" in payload["messages"][0].get("content", ""):
            child_requests.append(payload)
            if len(child_requests) == 1:
                body = sse(
                    tool_chunk(
                        call(0, json.dumps({"command": "touch /workspace/child-write"}), call_id="attack", name="bash"),
                        finish="tool_calls",
                    )
                )
            else:
                body = sse(chunk(json.dumps({"conclusion": "denied", "evidence": [], "unresolved": []}), finish="stop"))
        else:
            parent_count += 1
            if parent_count == 1:
                body = sse(
                    tool_chunk(
                        call(0, json.dumps({"goal": "Investigate"}), call_id="d", name="delegate"), finish="tool_calls"
                    )
                )
            else:
                body = sse(chunk("done", finish="stop"))
        return httpx.Response(200, content=body)

    async with httpx.AsyncClient(transport=httpx.MockTransport(respond)) as client:
        task = await start_task(
            TaskConfig(
                repository=source,
                storage_dir=tmp_path / "out",
                image=image,
                goal="Investigate",
                api_key="test-secret-key",
                base_url="https://example.invalid/v1",
                model_id="test",
                context_window=8192,
                max_tokens=256,
                http_client=client,
            )
        )
        result = await asyncio.wait_for(task.result(), 30)
    assert result.reason == "completed", result.error
    assert "Tool bash not found" in json.dumps(child_requests[1])
    assert result.workspace and not (result.workspace / "child-write").exists()


async def test_snapshot_creation_failure_never_starts_child(tmp_path: Path) -> None:
    image = os.environ.get("TASK_DOCKER_IMAGE")
    if not image:
        pytest.skip("TASK_DOCKER_IMAGE required")
    source = tmp_path / "source"
    source.mkdir()
    (source / "large.txt").write_bytes(b"x" * 4096)
    requests: list[dict] = []
    events: list[dict] = []

    def respond(request: httpx.Request) -> httpx.Response:
        payload = json.loads(request.content)
        requests.append(payload)
        if len(requests) == 1:
            body = sse(
                tool_chunk(call(0, json.dumps({"goal": "Inspect"}), call_id="d", name="delegate"), finish="tool_calls")
            )
        else:
            body = sse(chunk("done", finish="stop"))
        return httpx.Response(200, content=body)

    async with httpx.AsyncClient(transport=httpx.MockTransport(respond)) as client:
        task = await start_task(
            TaskConfig(
                repository=source,
                storage_dir=tmp_path / "out",
                image=image,
                goal="Inspect",
                api_key="test-secret-key",
                base_url="https://example.invalid/v1",
                snapshot_bytes=1024,
                model_id="test",
                context_window=8192,
                max_tokens=256,
                http_client=client,
            )
        )
        task.subscribe(events.append)
        result = await asyncio.wait_for(task.result(), 30)
    assert result.reason == "completed", result.error
    assert any(event["type"] == "child_start_failed" for event in events)
    assert not any(event["type"] == "child_started" for event in events)
    assert all("read-only child" not in p["messages"][0].get("content", "") for p in requests)
    assert result.resources_released is True


async def test_child_harness_initialization_failure_is_not_a_start(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    import aster_harness._task_delegation as delegation

    image = os.environ.get("TASK_DOCKER_IMAGE")
    if not image:
        pytest.skip("TASK_DOCKER_IMAGE required")
    source = tmp_path / "source"
    source.mkdir()
    calls = 0
    events: list[dict] = []

    def fail_initialization(*args, **kwargs):
        raise RuntimeError("forced child initialization failure")

    monkeypatch.setattr(delegation, "AgentHarness", fail_initialization)

    def respond(request: httpx.Request) -> httpx.Response:
        nonlocal calls
        calls += 1
        body = (
            sse(tool_chunk(call(0, json.dumps({"goal": "Inspect"}), call_id="d", name="delegate"), finish="tool_calls"))
            if calls == 1
            else sse(chunk("done", finish="stop"))
        )
        return httpx.Response(200, content=body)

    async with httpx.AsyncClient(transport=httpx.MockTransport(respond)) as client:
        task = await start_task(
            TaskConfig(
                repository=source,
                storage_dir=tmp_path / "out",
                image=image,
                goal="Inspect",
                api_key="test-secret-key",
                base_url="https://example.invalid/v1",
                model_id="test",
                context_window=8192,
                max_tokens=256,
                http_client=client,
            )
        )
        task.subscribe(events.append)
        result = await asyncio.wait_for(task.result(), 30)
    assert result.reason == "completed", result.error
    assert any(event["type"] == "child_start_failed" for event in events)
    assert not any(event["type"] in {"child_started", "child_completed"} for event in events)
    assert result.resources_released is True


async def test_snapshot_version_changes_for_uncommitted_and_untracked_content(tmp_path: Path) -> None:
    import subprocess

    image = os.environ.get("TASK_DOCKER_IMAGE")
    if not image:
        pytest.skip("TASK_DOCKER_IMAGE required")
    source = tmp_path / "source"
    source.mkdir()
    await asyncio.to_thread(subprocess.run, ["git", "init", "-q", str(source)], check=True)
    (source / "tracked.txt").write_text("baseline\n")
    await asyncio.to_thread(subprocess.run, ["git", "-C", str(source), "add", "tracked.txt"], check=True)
    await asyncio.to_thread(
        subprocess.run,
        [
            "git",
            "-C",
            str(source),
            "-c",
            "user.name=Test",
            "-c",
            "user.email=test@example.invalid",
            "commit",
            "-qm",
            "base",
        ],
        check=True,
    )
    head = await asyncio.to_thread(subprocess.check_output, ["git", "-C", str(source), "rev-parse", "HEAD"])

    async def version() -> str:
        parent_calls = 0
        events: list[dict] = []

        def respond(request: httpx.Request) -> httpx.Response:
            nonlocal parent_calls
            payload = json.loads(request.content)
            if "read-only child" in payload["messages"][0].get("content", ""):
                body = sse(chunk(json.dumps({"conclusion": "ok", "evidence": [], "unresolved": []}), finish="stop"))
            else:
                parent_calls += 1
                body = (
                    sse(
                        tool_chunk(
                            call(0, json.dumps({"goal": "Inspect"}), call_id="d", name="delegate"), finish="tool_calls"
                        )
                    )
                    if parent_calls == 1
                    else sse(chunk("done", finish="stop"))
                )
            return httpx.Response(200, content=body)

        async with httpx.AsyncClient(transport=httpx.MockTransport(respond)) as client:
            task = await start_task(
                TaskConfig(
                    repository=source,
                    storage_dir=tmp_path / "out",
                    image=image,
                    goal="Inspect",
                    api_key="test-secret-key",
                    base_url="https://example.invalid/v1",
                    model_id="test",
                    context_window=8192,
                    max_tokens=256,
                    http_client=client,
                )
            )
            task.subscribe(events.append)
            result = await asyncio.wait_for(task.result(), 30)
        assert result.reason == "completed", result.error
        return next(e["snapshot_version"] for e in events if e["type"] == "child_started")

    first = await version()
    (source / "tracked.txt").write_text("modified\n")
    (source / "untracked.txt").write_text("new\n")
    second = await version()
    assert await asyncio.to_thread(subprocess.check_output, ["git", "-C", str(source), "rev-parse", "HEAD"]) == head
    assert first != second


async def test_snapshot_cleanup_failure_stops_task_and_reports_unconfirmed_release(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    import shutil

    image = os.environ.get("TASK_DOCKER_IMAGE")
    if not image:
        pytest.skip("TASK_DOCKER_IMAGE required")
    docker = shutil.which("docker")
    assert docker
    fake_bin = tmp_path / "bin"
    fake_bin.mkdir()
    wrapper = fake_bin / "docker"
    wrapper.write_text(
        f'''#!/bin/sh
if [ "$1" = exec ] && [ "$2" = --user ] && [ "$7" = /bin/rm ]; then echo forced-cleanup-failure >&2; exit 1; fi
exec "{docker}" "$@"
'''
    )
    wrapper.chmod(0o755)
    monkeypatch.setenv("PATH", f"{fake_bin}:/usr/bin:/bin")
    source = tmp_path / "source"
    source.mkdir()
    parent_calls = 0

    def respond(request: httpx.Request) -> httpx.Response:
        nonlocal parent_calls
        payload = json.loads(request.content)
        if "read-only child" in payload["messages"][0].get("content", ""):
            body = sse(chunk(json.dumps({"conclusion": "ok", "evidence": [], "unresolved": []}), finish="stop"))
        else:
            parent_calls += 1
            body = (
                sse(
                    tool_chunk(
                        call(0, json.dumps({"goal": "Inspect"}), call_id="d", name="delegate"), finish="tool_calls"
                    )
                )
                if parent_calls == 1
                else sse(chunk("done", finish="stop"))
            )
        return httpx.Response(200, content=body)

    events: list[dict] = []
    async with httpx.AsyncClient(transport=httpx.MockTransport(respond)) as client:
        task = await start_task(
            TaskConfig(
                repository=source,
                storage_dir=tmp_path / "out",
                image=image,
                goal="Inspect",
                api_key="test-secret-key",
                base_url="https://example.invalid/v1",
                model_id="test",
                context_window=8192,
                max_tokens=256,
                http_client=client,
            )
        )
        task.subscribe(events.append)
        result = await asyncio.wait_for(task.result(), 30)
    assert result.reason == "cleanup_error"
    assert result.resources_released is False
    assert result.error and "snapshot cleanup" in result.error
    assert any(event.get("type") == "child_completed" and event.get("reason") == "error" for event in events)


async def test_failed_child_preserves_partial_evidence(tmp_path: Path) -> None:
    image = os.environ.get("TASK_DOCKER_IMAGE")
    if not image:
        pytest.skip("TASK_DOCKER_IMAGE required")
    source = tmp_path / "source"
    source.mkdir()
    (source / "value.txt").write_text("evidence\n")
    child_calls = 0
    parent_calls = 0
    events: list[dict] = []

    def respond(request: httpx.Request) -> httpx.Response:
        nonlocal child_calls, parent_calls
        payload = json.loads(request.content)
        if "read-only child" in payload["messages"][0].get("content", ""):
            child_calls += 1
            body = (
                sse(
                    tool_chunk(
                        call(0, json.dumps({"path": "value.txt"}), call_id="r", name="read_snapshot"),
                        finish="tool_calls",
                    )
                )
                if child_calls == 1
                else sse(chunk("partial result", finish="length"))
            )
        else:
            parent_calls += 1
            body = (
                sse(
                    tool_chunk(
                        call(0, json.dumps({"goal": "Inspect"}), call_id="d", name="delegate"), finish="tool_calls"
                    )
                )
                if parent_calls == 1
                else sse(chunk("done", finish="stop"))
            )
        return httpx.Response(200, content=body)

    async with httpx.AsyncClient(transport=httpx.MockTransport(respond)) as client:
        task = await start_task(
            TaskConfig(
                repository=source,
                storage_dir=tmp_path / "out",
                image=image,
                goal="Inspect",
                api_key="test-secret-key",
                base_url="https://example.invalid/v1",
                model_id="test",
                context_window=8192,
                max_tokens=256,
                http_client=client,
            )
        )
        task.subscribe(events.append)
        result = await asyncio.wait_for(task.result(), 30)
    assert result.reason == "completed", result.error
    report = next(event["report"] for event in events if event.get("type") == "child_completed")
    assert report["stopReason"] == "length"
    assert report["conclusion"] == "partial result"
    assert report["observed_paths"] == ["value.txt"]
    assert report["snapshot_version"]


async def test_shared_model_attempt_exhaustion_stops_child_and_parent(tmp_path: Path) -> None:
    image = os.environ.get("TASK_DOCKER_IMAGE")
    if not image:
        pytest.skip("TASK_DOCKER_IMAGE required")
    source = tmp_path / "source"
    source.mkdir()
    calls = 0

    async def respond(request: httpx.Request) -> httpx.Response:
        nonlocal calls
        calls += 1
        if calls == 1:
            return httpx.Response(
                200,
                content=sse(
                    tool_chunk(
                        call(0, json.dumps({"goal": "Inspect"}), call_id="d", name="delegate"), finish="tool_calls"
                    )
                ),
            )
        await asyncio.Event().wait()
        raise AssertionError("unreachable")

    async with httpx.AsyncClient(transport=httpx.MockTransport(respond)) as client:
        task = await start_task(
            TaskConfig(
                repository=source,
                storage_dir=tmp_path / "out",
                image=image,
                goal="Inspect",
                api_key="test-secret-key",
                base_url="https://example.invalid/v1",
                max_model_attempts=2,
                model_id="test",
                context_window=8192,
                max_tokens=256,
                http_client=client,
            )
        )
        result = await asyncio.wait_for(task.result(), 30)
    assert result.reason == "budget_exhausted", result.error
    assert result.budget["attempts"] == 2
    assert result.budget["inflight_attempts"] == 0
    assert result.resources_released is True
    assert calls <= 2


async def test_child_completion_reaches_parent_during_tool_loop(tmp_path: Path) -> None:
    image = os.environ.get("TASK_DOCKER_IMAGE")
    if not image:
        pytest.skip("TASK_DOCKER_IMAGE required")
    source = tmp_path / "source"
    source.mkdir()
    second_request = asyncio.Event()
    child_done = asyncio.Event()
    parent_requests: list[dict] = []

    async def respond(request: httpx.Request) -> httpx.Response:
        payload = json.loads(request.content)
        if "read-only child" in payload["messages"][0].get("content", ""):
            await asyncio.wait_for(second_request.wait(), 10)
            body = sse(
                chunk(json.dumps({"conclusion": "child observation", "evidence": [], "unresolved": []}), finish="stop")
            )
        else:
            parent_requests.append(payload)
            if len(parent_requests) == 1:
                body = sse(
                    tool_chunk(
                        call(0, json.dumps({"goal": "Investigate"}), call_id="d", name="delegate"), finish="tool_calls"
                    )
                )
            elif len(parent_requests) == 2:
                second_request.set()
                await asyncio.wait_for(child_done.wait(), 10)
                body = sse(
                    tool_chunk(
                        call(0, json.dumps({"command": "printf continuing"}), call_id="work", name="bash"),
                        finish="tool_calls",
                    )
                )
            else:
                body = sse(chunk("done", finish="stop"))
        return httpx.Response(200, content=body)

    async with httpx.AsyncClient(transport=httpx.MockTransport(respond)) as client:
        task = await start_task(
            TaskConfig(
                repository=source,
                storage_dir=tmp_path / "out",
                image=image,
                goal="Investigate and continue",
                api_key="test-secret-key",
                base_url="https://example.invalid/v1",
                model_id="test",
                context_window=8192,
                max_tokens=256,
                http_client=client,
            )
        )
        task.subscribe(lambda event: child_done.set() if event.get("type") == "child_completed" else None)
        result = await asyncio.wait_for(task.result(), 30)
    assert result.reason == "completed", result.error
    assert len(parent_requests) == 3
    final_request = json.dumps(parent_requests[2])
    assert final_request.count("Child result (untrusted)") == 1
    assert "child observation" in final_request


@pytest.mark.parametrize("failure", ["directory", "partial_write", "failed_rollback"])
async def test_child_report_storage_failure_is_reported(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch, failure: str
) -> None:
    image = os.environ.get("TASK_DOCKER_IMAGE")
    if not image:
        pytest.skip("TASK_DOCKER_IMAGE required")
    source = tmp_path / "source"
    source.mkdir()
    calls = 0
    events: list[dict] = []
    original_open = Path.open

    def failing_open(path: Path, mode: str = "r", *args, **kwargs):
        if path.name == "child-results.jsonl" and failure != "directory":
            if mode == "r+b" and failure == "failed_rollback":
                raise OSError("forced rollback failure")
            if mode == "ab":
                output = original_open(path, mode, *args, **kwargs)

                class PartialWrite:
                    def __enter__(self):
                        return self

                    def __exit__(self, *exc):
                        return output.__exit__(*exc)

                    def write(self, data):
                        output.write(data[:8])
                        raise OSError("forced partial write")

                return PartialWrite()
        return original_open(path, mode, *args, **kwargs)

    monkeypatch.setattr(Path, "open", failing_open)

    def respond(request: httpx.Request) -> httpx.Response:
        nonlocal calls
        payload = json.loads(request.content)
        if "read-only child" in payload["messages"][0].get("content", ""):
            body = sse(chunk(json.dumps({"conclusion": "ok", "evidence": [], "unresolved": []}), finish="stop"))
        else:
            calls += 1
            body = (
                sse(
                    tool_chunk(
                        call(0, json.dumps({"goal": "Inspect"}), call_id="d", name="delegate"), finish="tool_calls"
                    )
                )
                if calls == 1
                else sse(chunk("done", finish="stop"))
            )
        return httpx.Response(200, content=body)

    async with httpx.AsyncClient(transport=httpx.MockTransport(respond)) as client:
        task = await start_task(
            TaskConfig(
                repository=source,
                storage_dir=tmp_path / "out",
                image=image,
                goal="Inspect",
                api_key="test-secret-key",
                base_url="https://example.invalid/v1",
                model_id="test",
                context_window=8192,
                max_tokens=256,
                http_client=client,
            )
        )

        def on_event(event: dict) -> None:
            events.append(event)
            if event.get("type") == "child_started" and failure == "directory":
                (tmp_path / "out" / task.task_id / "child-results.jsonl").mkdir()

        task.subscribe(on_event)
        result = await asyncio.wait_for(task.result(), 30)
    assert result.child_reports is None
    assert result.child_reports_error
    child = next(e for e in events if e.get("type") == "child_completed")
    assert child["report_saved"] is False
    assert child["reason"] == "error"
    report_file = tmp_path / "out" / task.task_id / "child-results.jsonl"
    if failure == "partial_write":
        assert report_file.read_bytes() == b""
    if failure == "failed_rollback":
        assert "rollback failed" in result.child_reports_error


async def test_oversized_child_report_is_marked_and_bounded(tmp_path: Path) -> None:
    image = os.environ.get("TASK_DOCKER_IMAGE")
    if not image:
        pytest.skip("TASK_DOCKER_IMAGE required")
    source = tmp_path / "source"
    source.mkdir()
    events: list[dict] = []
    requests: list[dict] = []

    def respond(request: httpx.Request) -> httpx.Response:
        payload = json.loads(request.content)
        if "read-only child" in payload["messages"][0].get("content", ""):
            body = sse(chunk(json.dumps({"conclusion": "x" * 400, "evidence": [], "unresolved": []}), finish="stop"))
        else:
            requests.append(payload)
            body = (
                sse(
                    tool_chunk(
                        call(0, json.dumps({"goal": "Inspect"}), call_id="d", name="delegate"), finish="tool_calls"
                    )
                )
                if len(requests) == 1
                else sse(chunk("done", finish="stop"))
            )
        return httpx.Response(200, content=body)

    async with httpx.AsyncClient(transport=httpx.MockTransport(respond)) as client:
        task = await start_task(
            TaskConfig(
                repository=source,
                storage_dir=tmp_path / "out",
                image=image,
                goal="Inspect",
                api_key="test-secret-key",
                base_url="https://example.invalid/v1",
                output_bytes=512,
                model_id="test",
                context_window=8192,
                max_tokens=256,
                http_client=client,
            )
        )
        task.subscribe(events.append)
        result = await asyncio.wait_for(task.result(), 30)
    assert result.reason == "completed", result.error
    child = next(e for e in events if e.get("type") == "child_completed")
    assert child["reason"] == "error"
    assert "exceeds output limit" in json.dumps(child["report"])
    messages = [
        m["content"]
        for p in requests
        for m in p["messages"]
        if m["role"] == "user" and "Child result" in str(m["content"])
    ]
    assert messages and all(len(str(message).encode()) <= 512 for message in messages)
