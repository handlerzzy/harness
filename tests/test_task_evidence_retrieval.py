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


@pytest.mark.parametrize(("size", "context_window"), [(9000, 8192), (60000, 131072)])
async def test_large_shell_output_offers_bounded_evidence_reference(
    tmp_path: Path, size: int, context_window: int
) -> None:
    image = os.environ.get("TASK_DOCKER_IMAGE")
    if not image:
        pytest.skip("TASK_DOCKER_IMAGE required")
    source = tmp_path / "source"
    source.mkdir()
    requests: list[dict] = []
    events: list[dict] = []

    async def respond(request: httpx.Request) -> httpx.Response:
        requests.append(json.loads(request.content))
        if len(requests) == 1:
            response = tool_chunk(
                call(0, json.dumps({"command": f"python -c \"print('A' * {size})\""}), call_id="large", name="bash"),
                finish="tool_calls",
            )
        elif len(requests) in (2, 3):
            shell = next(
                event
                for event in events
                if event.get("toolCallId") == "large" and event["type"] == "tool_execution_end"
            )
            ref = shell["result"]["details"]["evidence_ref"]
            offset = 0 if len(requests) == 2 else 4096
            response = tool_chunk(
                call(
                    0,
                    json.dumps({"ref": ref, "offset": offset, "length": 4096}),
                    call_id=f"read-{offset}",
                    name="read_evidence",
                ),
                finish="tool_calls",
            )
        else:
            response = chunk("done", finish="stop")
        return httpx.Response(200, content=sse(response))

    async with httpx.AsyncClient(transport=httpx.MockTransport(respond)) as client:
        task = await start_task(
            TaskConfig(
                repository=source,
                storage_dir=tmp_path / "out",
                image=image,
                goal="Produce output",
                api_key="test-secret-key",
                base_url="https://example.invalid/v1",
                model_id="test",
                context_window=context_window,
                max_tokens=256,
                http_client=client,
            )
        )
        task.subscribe(events.append)
        result = await asyncio.wait_for(task.result(), 30)

    assert result.reason == "completed", result.error
    tools = [tool["function"]["name"] for tool in requests[0]["tools"]]
    assert "read_evidence" in tools
    shell = next(
        event for event in events if event.get("toolCallId") == "large" and event["type"] == "tool_execution_end"
    )
    details = shell["result"]["details"]
    assert details["evidence_ref"]
    assert "/workspace/" not in json.dumps(shell["result"])
    retained = next(item for item in result.evidence if item["evidence_ref"] == details["evidence_ref"])
    assert not retained["available"] and retained["artifact_available"]
    for offset in (0, 4096):
        event = next(
            event
            for event in events
            if event.get("toolCallId") == f"read-{offset}" and event["type"] == "tool_execution_end"
        )
        assert not event["isError"]
        assert event["result"]["content"][0]["text"] == "A" * 4096


async def test_replaced_log_reference_is_rejected(tmp_path: Path) -> None:
    image = os.environ.get("TASK_DOCKER_IMAGE")
    if not image:
        pytest.skip("TASK_DOCKER_IMAGE required")
    source = tmp_path / "source"
    source.mkdir()
    events: list[dict] = []
    count = 0

    async def respond(request: httpx.Request) -> httpx.Response:
        nonlocal count
        count += 1
        if count == 1:
            name, args = "bash", {"command": "python -c \"print('A' * 60000)\""}
        elif count == 2:
            name, args = "bash", {"command": 'for f in .task-output-*.log; do rm "$f"; ln -s /etc/passwd "$f"; done'}
        elif count == 3:
            shell = next(e for e in events if e.get("toolCallId") == "step-1" and e["type"] == "tool_execution_end")
            name, args = (
                "read_evidence",
                {"ref": shell["result"]["details"]["evidence_ref"], "offset": 0, "length": 100},
            )
        else:
            return httpx.Response(200, content=sse(chunk("done", finish="stop")))
        return httpx.Response(
            200,
            content=sse(tool_chunk(call(0, json.dumps(args), call_id=f"step-{count}", name=name), finish="tool_calls")),
        )

    async with httpx.AsyncClient(transport=httpx.MockTransport(respond)) as client:
        task = await start_task(
            TaskConfig(
                repository=source,
                storage_dir=tmp_path / "out",
                image=image,
                goal="Inspect output",
                api_key="test-secret-key",
                base_url="https://example.invalid/v1",
                model_id="test",
                context_window=131072,
                max_tokens=256,
                http_client=client,
            )
        )
        task.subscribe(events.append)
        result = await asyncio.wait_for(task.result(), 30)
    assert result.reason == "completed", result.error
    denied = next(e for e in events if e.get("toolCallId") == "step-3" and e["type"] == "tool_execution_end")
    assert denied["isError"]
    assert "root:x:" not in json.dumps(denied)


async def test_child_scope_snapshot_read_and_large_report(tmp_path: Path) -> None:
    image = os.environ.get("TASK_DOCKER_IMAGE")
    if not image:
        pytest.skip("TASK_DOCKER_IMAGE required")
    source = tmp_path / "source"
    source.mkdir()
    (source / "large.txt").write_text("S" * 12000)
    events: list[dict] = []
    child_finished = asyncio.Event()
    counts = {"main": 0, "child": 0}

    async def respond(request: httpx.Request) -> httpx.Response:
        payload = json.loads(request.content)
        actor = "child" if "read-only child" in payload["messages"][0].get("content", "") else "main"
        counts[actor] += 1
        step = counts[actor]
        if actor == "main":
            if step == 1:
                name, args = "bash", {"command": "python -c \"print('A' * 60000)\""}
            elif step == 2:
                name, args = "delegate", {"goal": "Read large.txt"}
            elif step == 3:
                await asyncio.wait_for(child_finished.wait(), 20)
                report = next(e["report"] for e in events if e.get("type") == "child_completed")
                name, args = "read_evidence", {"ref": report["evidence_ref"], "offset": 0, "length": 4096}
            else:
                return httpx.Response(200, content=sse(chunk("done", finish="stop")))
        else:
            if step == 1:
                parent = next(
                    e for e in events if e.get("toolCallId") == "main-1" and e["type"] == "tool_execution_end"
                )
                name, args = (
                    "read_evidence",
                    {"ref": parent["result"]["details"]["evidence_ref"], "offset": 0, "length": 10},
                )
            elif step == 2:
                name, args = "read_snapshot", {"path": "large.txt"}
            elif step == 3:
                read = next(
                    e["child_event"]
                    for e in events
                    if e.get("type") == "child_tool_execution_end" and e.get("toolCallId") == "child-2"
                )
                name, args = (
                    "read_evidence",
                    {"ref": read["result"]["details"]["evidence_ref"], "offset": 4096, "length": 100},
                )
            else:
                return httpx.Response(
                    200,
                    content=sse(
                        chunk(
                            json.dumps({"conclusion": "R" * 9000, "evidence": ["large.txt"], "unresolved": []}),
                            finish="stop",
                        )
                    ),
                )
        return httpx.Response(
            200,
            content=sse(
                tool_chunk(call(0, json.dumps(args), call_id=f"{actor}-{step}", name=name), finish="tool_calls")
            ),
        )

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
                context_window=131072,
                max_tokens=256,
                http_client=client,
            )
        )

        def observe(event: dict) -> None:
            events.append(event)
            if event.get("type") == "child_completed":
                child_finished.set()

        task.subscribe(observe)
        result = await asyncio.wait_for(task.result(), 40)
    assert result.reason == "completed", result.error
    denied = next(
        e["child_event"]
        for e in events
        if e.get("type") == "child_tool_execution_end" and e.get("toolCallId") == "child-1"
    )
    assert denied["isError"]
    own = next(
        e["child_event"]
        for e in events
        if e.get("type") == "child_tool_execution_end" and e.get("toolCallId") == "child-3"
    )
    assert not own["isError"] and own["result"]["content"][0]["text"] == "S" * 100
    report = next(e["report"] for e in events if e.get("type") == "child_completed")
    assert report["truncated"] and len(json.dumps(report)) < 4096
    retained = next(item for item in result.evidence if item["evidence_ref"] == report["evidence_ref"])
    assert not retained["available"] and retained["artifact_available"]
    retrieved = next(e for e in events if e.get("type") == "tool_execution_end" and e.get("toolCallId") == "main-3")
    assert not retrieved["isError"] and "R" * 100 in retrieved["result"]["content"][0]["text"]


async def test_reference_is_not_valid_in_another_task(tmp_path: Path) -> None:
    image = os.environ.get("TASK_DOCKER_IMAGE")
    if not image:
        pytest.skip("TASK_DOCKER_IMAGE required")
    source = tmp_path / "source"
    source.mkdir()
    events: list[list[dict]] = [[], []]
    ref = ""
    for index in range(2):
        count = 0

        async def respond(request: httpx.Request, *, task_index: int = index, old_ref: str = ref) -> httpx.Response:
            nonlocal count
            count += 1
            if count != 1:
                return httpx.Response(200, content=sse(chunk("done", finish="stop")))
            if task_index == 0:
                name, args = "bash", {"command": "python -c \"print('T' * 60000)\""}
            else:
                name, args = "read_evidence", {"ref": old_ref, "offset": 0, "length": 100}
            return httpx.Response(
                200,
                content=sse(tool_chunk(call(0, json.dumps(args), call_id="attempt", name=name), finish="tool_calls")),
            )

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
                    context_window=131072,
                    max_tokens=256,
                    http_client=client,
                )
            )
            task.subscribe(events[index].append)
            result = await asyncio.wait_for(task.result(), 30)
        assert result.reason == "completed", result.error
        event = next(
            e for e in events[index] if e.get("type") == "tool_execution_end" and e.get("toolCallId") == "attempt"
        )
        if index == 0:
            ref = event["result"]["details"]["evidence_ref"]
        else:
            assert event["isError"]
            assert "T" * 100 not in json.dumps(event)


async def test_evidence_reads_share_task_output_allowance(tmp_path: Path) -> None:
    image = os.environ.get("TASK_DOCKER_IMAGE")
    if not image:
        pytest.skip("TASK_DOCKER_IMAGE required")
    source = tmp_path / "source"
    source.mkdir()
    (source / "large.txt").write_text("Q" * 8000)
    events: list[dict] = []
    child_count = 0
    parent_count = 0

    async def respond(request: httpx.Request) -> httpx.Response:
        nonlocal child_count, parent_count
        payload = json.loads(request.content)
        if "read-only child" in payload["messages"][0].get("content", ""):
            child_count += 1
            if child_count == 1:
                name, args = "read_snapshot", {"path": "large.txt"}
            elif child_count <= 4:
                initial = next(
                    e["child_event"]
                    for e in events
                    if e.get("type") == "child_tool_execution_end" and e.get("toolCallId") == "snapshot"
                )
                name, args = (
                    "read_evidence",
                    {"ref": initial["result"]["details"]["evidence_ref"], "offset": 0, "length": 4096},
                )
            else:
                return httpx.Response(
                    200,
                    content=sse(
                        chunk(
                            json.dumps({"conclusion": "done", "evidence": ["large.txt"], "unresolved": []}),
                            finish="stop",
                        )
                    ),
                )
            call_id = "snapshot" if child_count == 1 else f"part-{child_count}"
        else:
            parent_count += 1
            if parent_count != 1:
                return httpx.Response(200, content=sse(chunk("done", finish="stop")))
            name, args, call_id = "delegate", {"goal": "Read large.txt"}, "delegate"
        return httpx.Response(
            200, content=sse(tool_chunk(call(0, json.dumps(args), call_id=call_id, name=name), finish="tool_calls"))
        )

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
                context_window=131072,
                max_tokens=256,
                output_bytes=12000,
                http_client=client,
            )
        )
        task.subscribe(events.append)
        result = await asyncio.wait_for(task.result(), 40)
    assert result.reason == "completed", result.error
    reads = [
        next(
            e["child_event"]
            for e in events
            if e.get("type") == "child_tool_execution_end" and e.get("toolCallId") == f"part-{n}"
        )
        for n in (2, 3, 4)
    ]
    assert [e["isError"] for e in reads] == [False, False, True]
    assert "Q" * 100 not in json.dumps(reads[2])


async def test_sibling_cannot_read_another_childs_reference(tmp_path: Path) -> None:
    image = os.environ.get("TASK_DOCKER_IMAGE")
    if not image:
        pytest.skip("TASK_DOCKER_IMAGE required")
    source = tmp_path / "source"
    source.mkdir()
    (source / "large.txt").write_text("Z" * 8000)
    events: list[dict] = []
    reference_ready, attempted = asyncio.Event(), asyncio.Event()
    counts: dict[str, int] = {}

    async def respond(request: httpx.Request) -> httpx.Response:
        actor = request.extensions["aster_agent"]
        counts[actor] = counts.get(actor, 0) + 1
        step = counts[actor]
        if actor == "main":
            if step <= 2:
                name, args, call_id = "delegate", {"goal": f"investigate {step}"}, f"delegate-{step}"
            else:
                return httpx.Response(200, content=sse(chunk("done", finish="stop")))
        elif actor == "child-1":
            if step == 1:
                name, args, call_id = "read_snapshot", {"path": "large.txt"}, "child-one-read"
            else:
                await asyncio.wait_for(attempted.wait(), 15)
                return httpx.Response(
                    200,
                    content=sse(
                        chunk(
                            json.dumps({"conclusion": "done", "evidence": ["large.txt"], "unresolved": []}),
                            finish="stop",
                        )
                    ),
                )
        else:
            if step == 1:
                await asyncio.wait_for(reference_ready.wait(), 15)
                initial = next(
                    e["child_event"]
                    for e in events
                    if e.get("type") == "child_tool_execution_end" and e.get("toolCallId") == "child-one-read"
                )
                name, args, call_id = (
                    "read_evidence",
                    {"ref": initial["result"]["details"]["evidence_ref"], "offset": 0, "length": 100},
                    "sibling-read",
                )
            else:
                attempted.set()
                return httpx.Response(
                    200,
                    content=sse(
                        chunk(json.dumps({"conclusion": "done", "evidence": [], "unresolved": []}), finish="stop")
                    ),
                )
        return httpx.Response(
            200, content=sse(tool_chunk(call(0, json.dumps(args), call_id=call_id, name=name), finish="tool_calls"))
        )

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
                context_window=131072,
                max_tokens=256,
                http_client=client,
            )
        )

        def observe(event: dict) -> None:
            events.append(event)
            if event.get("type") == "child_tool_execution_end" and event.get("toolCallId") == "child-one-read":
                reference_ready.set()

        task.subscribe(observe)
        result = await asyncio.wait_for(task.result(), 40)
    assert result.reason == "completed", result.error
    rejected = next(
        e["child_event"]
        for e in events
        if e.get("type") == "child_tool_execution_end" and e.get("toolCallId") == "sibling-read"
    )
    assert rejected["isError"] and "Z" * 100 not in json.dumps(rejected)


async def test_failed_command_retains_bounded_evidence_reference(tmp_path: Path) -> None:
    image = os.environ.get("TASK_DOCKER_IMAGE")
    if not image:
        pytest.skip("TASK_DOCKER_IMAGE required")
    source = tmp_path / "source"
    source.mkdir()
    events: list[dict] = []
    count = 0

    async def respond(request: httpx.Request) -> httpx.Response:
        nonlocal count
        count += 1
        if count == 1:
            name, args = "bash", {"command": "python -c \"print('E' * 60000); exit(7)\""}
        elif count == 2:
            import re

            event = next(e for e in events if e.get("type") == "tool_execution_end" and e.get("toolCallId") == "failed")
            text = event["result"]["content"][0]["text"]
            match = re.search(r'"evidence_ref": "([a-f0-9]+)"', text)
            assert match is not None
            name, args = "read_evidence", {"ref": match.group(1), "offset": 0, "length": 100}
        else:
            return httpx.Response(200, content=sse(chunk("done", finish="stop")))
        return httpx.Response(
            200,
            content=sse(
                tool_chunk(
                    call(0, json.dumps(args), call_id="failed" if count == 1 else "read", name=name),
                    finish="tool_calls",
                )
            ),
        )

    async with httpx.AsyncClient(transport=httpx.MockTransport(respond)) as client:
        task = await start_task(
            TaskConfig(
                repository=source,
                storage_dir=tmp_path / "out",
                image=image,
                goal="Inspect output",
                api_key="test-secret-key",
                base_url="https://example.invalid/v1",
                model_id="test",
                context_window=131072,
                max_tokens=256,
                http_client=client,
            )
        )
        task.subscribe(events.append)
        result = await asyncio.wait_for(task.result(), 30)
    assert result.reason == "completed", result.error
    failed = next(e for e in events if e.get("type") == "tool_execution_end" and e.get("toolCallId") == "failed")
    assert failed["isError"] and "/workspace/" not in json.dumps(failed["result"])
    read = next(e for e in events if e.get("type") == "tool_execution_end" and e.get("toolCallId") == "read")
    assert not read["isError"] and read["result"]["content"][0]["text"] == "E" * 100


async def test_modified_capture_is_not_mislabeled_as_command_output(tmp_path: Path) -> None:
    image = os.environ.get("TASK_DOCKER_IMAGE")
    if not image:
        pytest.skip("TASK_DOCKER_IMAGE required")
    source = tmp_path / "source"
    source.mkdir()
    events: list[dict] = []
    count = 0

    async def respond(request: httpx.Request) -> httpx.Response:
        nonlocal count
        count += 1
        if count != 1:
            return httpx.Response(200, content=sse(chunk("done", finish="stop")))
        command = 'python -c "print(\'A\' * 60000, flush=True)"; sleep 2; for f in .task-output-*.log; do printf tampered > "$f"; done'
        return httpx.Response(
            200,
            content=sse(
                tool_chunk(
                    call(0, json.dumps({"command": command}), call_id="tamper", name="bash"), finish="tool_calls"
                )
            ),
        )

    async with httpx.AsyncClient(transport=httpx.MockTransport(respond)) as client:
        task = await start_task(
            TaskConfig(
                repository=source,
                storage_dir=tmp_path / "out",
                image=image,
                goal="Inspect output",
                api_key="test-secret-key",
                base_url="https://example.invalid/v1",
                model_id="test",
                context_window=131072,
                max_tokens=256,
                http_client=client,
            )
        )
        task.subscribe(events.append)
        result = await asyncio.wait_for(task.result(), 30)
    assert result.reason == "completed", result.error
    event = next(e for e in events if e.get("type") == "tool_execution_end" and e.get("toolCallId") == "tamper")
    assert not event["isError"]
    assert event["result"]["details"]["available"] is False
    assert "evidence_ref" not in event["result"]["details"]


@pytest.mark.parametrize(("changed", "invalid_utf8"), [(False, False), (True, False), (False, True)])
async def test_file_evidence_tracks_the_preview_version_and_export(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch, changed: bool, invalid_utf8: bool
) -> None:
    from aster_harness._task_docker import DockerTaskEnv

    image = os.environ.get("TASK_DOCKER_IMAGE")
    if not image:
        pytest.skip("TASK_DOCKER_IMAGE required")
    source = tmp_path / "source"
    source.mkdir()
    (source / "large.txt").write_bytes((b"\xff" if invalid_utf8 else b"A") * 9000)
    original_read = DockerTaskEnv.read_binary_file

    async def read_and_change(env: DockerTaskEnv, path: str, signal=None):
        result = await original_read(env, path, signal)
        if changed and path == "large.txt":
            await env.write_file(path, "B" * 9000, signal)
        return result

    monkeypatch.setattr(DockerTaskEnv, "read_binary_file", read_and_change)
    events: list[dict] = []
    count = 0

    async def respond(request: httpx.Request) -> httpx.Response:
        nonlocal count
        count += 1
        if count != 1:
            return httpx.Response(200, content=sse(chunk("done", finish="stop")))
        return httpx.Response(
            200,
            content=sse(
                tool_chunk(
                    call(0, json.dumps({"path": "large.txt"}), call_id="read-file", name="read"), finish="tool_calls"
                )
            ),
        )

    async with httpx.AsyncClient(transport=httpx.MockTransport(respond)) as client:
        task = await start_task(
            TaskConfig(
                repository=source,
                storage_dir=tmp_path / "out",
                image=image,
                goal="Read file",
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
    event = next(e for e in events if e.get("type") == "tool_execution_end" and e.get("toolCallId") == "read-file")
    details = event["result"]["details"]
    if changed:
        assert details["available"] is False and "evidence_ref" not in details
        assert any(not item["available"] and item.get("reason") for item in result.evidence)
    else:
        assert details["available"] is True
        ref = next(e for e in result.evidence if e["evidence_ref"] == details["evidence_ref"])
        assert ref["artifact_available"] is True
