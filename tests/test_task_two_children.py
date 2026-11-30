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


async def test_two_children_run_together_and_keep_their_identity(tmp_path: Path) -> None:
    image = os.environ.get("TASK_DOCKER_IMAGE")
    if not image:
        pytest.skip("TASK_DOCKER_IMAGE required")
    source = tmp_path / "source"
    source.mkdir()
    started = [asyncio.Event(), asyncio.Event()]
    release = asyncio.Event()
    third_finished = asyncio.Event()
    parent_calls = 0
    events: list[dict] = []
    request_agents: dict[str, str] = {}

    async def respond(request: httpx.Request) -> httpx.Response:
        nonlocal parent_calls
        payload = json.loads(request.content)
        if "read-only child" in payload["messages"][0].get("content", ""):
            content = str(payload["messages"][-1]["content"])
            index = 0 if "first investigation" in content else 1
            request_agents[f"child-{index + 1}"] = request.extensions.get("aster_agent")
            started[index].set()
            await release.wait()
            return httpx.Response(
                200,
                content=sse(
                    chunk(json.dumps({"conclusion": f"child {index}", "evidence": [], "unresolved": []}), finish="stop")
                ),
            )
        request_agents["main"] = request.extensions.get("aster_agent")
        parent_calls += 1
        if parent_calls <= 3:
            if parent_calls == 3:
                await asyncio.gather(*(event.wait() for event in started))
            goal = ["first investigation", "second investigation", "third investigation"][parent_calls - 1]
            body = sse(
                tool_chunk(
                    call(0, json.dumps({"goal": goal}), call_id=f"d{parent_calls}", name="delegate"),
                    finish="tool_calls",
                )
            )
        else:
            return httpx.Response(200, content=sse(chunk("done", finish="stop")))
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

        def on_event(event: dict) -> None:
            events.append(event)
            if event.get("type") == "tool_execution_end" and event.get("toolCallId") == "d3":
                third_finished.set()

        task.subscribe(on_event)
        try:
            await asyncio.wait_for(third_finished.wait(), 10)
        finally:
            release.set()
            result = await asyncio.wait_for(task.result(), 30)
    assert result.reason == "completed", result.error
    assert request_agents == {"main": "main", "child-1": "child-1", "child-2": "child-2"}
    third = next(
        event for event in events if event.get("toolCallId") == "d3" and event.get("type") == "tool_execution_end"
    )
    assert third["isError"]
    children = [event for event in events if event.get("type") == "child_started"]
    assert len(children) == 2
    assert children[0]["agent_id"] != children[1]["agent_id"]
    assert children[0]["snapshot_version"] == children[1]["snapshot_version"]
    completed = [event for event in events if event.get("type") == "child_completed"]
    assert {event["agent_id"] for event in completed} == {event["agent_id"] for event in children}


async def test_parent_wait_receives_child_message(tmp_path: Path) -> None:
    image = os.environ.get("TASK_DOCKER_IMAGE")
    if not image:
        pytest.skip("TASK_DOCKER_IMAGE required")
    source = tmp_path / "source"
    source.mkdir()
    child_count = 0
    parent_count = 0
    requests: list[dict] = []

    def respond(request: httpx.Request) -> httpx.Response:
        nonlocal child_count, parent_count
        payload = json.loads(request.content)
        if "read-only child" in payload["messages"][0].get("content", ""):
            child_count += 1
            if child_count == 1:
                body = sse(
                    tool_chunk(
                        call(0, json.dumps({"message": "evidence ready"}), call_id="send", name="send_parent"),
                        finish="tool_calls",
                    )
                )
            else:
                body = sse(chunk(json.dumps({"conclusion": "done", "evidence": [], "unresolved": []}), finish="stop"))
        else:
            requests.append(payload)
            parent_count += 1
            if parent_count == 1:
                body = sse(
                    tool_chunk(
                        call(0, json.dumps({"goal": "investigate"}), call_id="delegate", name="delegate"),
                        finish="tool_calls",
                    )
                )
            elif parent_count == 2:
                body = sse(
                    tool_chunk(
                        call(0, json.dumps({"timeout": 5}), call_id="wait", name="wait_child"), finish="tool_calls"
                    )
                )
            else:
                body = sse(chunk("done", finish="stop"))
        return httpx.Response(200, content=body)

    events: list[dict] = []
    async with httpx.AsyncClient(transport=httpx.MockTransport(respond)) as client:
        task = await start_task(
            TaskConfig(
                repository=source,
                storage_dir=tmp_path / "out",
                image=image,
                goal="investigate",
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
    wait = next(e for e in events if e.get("toolCallId") == "wait" and e.get("type") == "tool_execution_end")
    assert not wait["isError"]
    assert "evidence ready" in json.dumps(wait["result"])
    child = next(e for e in events if e.get("type") == "child_started")
    assert child["agent_id"] in json.dumps(wait["result"])


async def test_parent_message_reaches_the_selected_child(tmp_path: Path) -> None:
    image = os.environ.get("TASK_DOCKER_IMAGE")
    if not image:
        pytest.skip("TASK_DOCKER_IMAGE required")
    source = tmp_path / "source"
    source.mkdir()
    request_started = asyncio.Event()
    release = asyncio.Event()
    events: list[dict] = []
    child_requests: list[dict] = []
    parent_count = 0

    async def respond(request: httpx.Request) -> httpx.Response:
        nonlocal parent_count
        payload = json.loads(request.content)
        if "read-only child" in payload["messages"][0].get("content", ""):
            child_requests.append(payload)
            if len(child_requests) == 1:
                request_started.set()
                await release.wait()
            return httpx.Response(
                200,
                content=sse(chunk(json.dumps({"conclusion": "done", "evidence": [], "unresolved": []}), finish="stop")),
            )
        parent_count += 1
        if parent_count == 1:
            name, args = "delegate", {"goal": "investigate"}
        elif parent_count == 2:
            await request_started.wait()
            child = next(event for event in events if event.get("type") == "child_started")
            name, args = "send_child", {"child_id": child["agent_id"], "message": "inspect the second file"}
        else:
            return httpx.Response(200, content=sse(chunk("done", finish="stop")))
        return httpx.Response(
            200, content=sse(tool_chunk(call(0, json.dumps(args), call_id=name, name=name), finish="tool_calls"))
        )

    def on_event(event: dict) -> None:
        events.append(event)
        if event.get("type") == "tool_execution_end" and event.get("toolCallId") == "send_child":
            release.set()

    async with httpx.AsyncClient(transport=httpx.MockTransport(respond)) as client:
        task = await start_task(
            TaskConfig(
                repository=source,
                storage_dir=tmp_path / "out",
                image=image,
                goal="investigate",
                api_key="test-secret-key",
                base_url="https://example.invalid/v1",
                model_id="test",
                context_window=8192,
                max_tokens=256,
                http_client=client,
            )
        )
        task.subscribe(on_event)
        try:
            result = await asyncio.wait_for(task.result(), 30)
        finally:
            release.set()
    assert result.reason == "completed", result.error
    sent = next(
        event
        for event in events
        if event.get("type") == "tool_execution_end" and event.get("toolCallId") == "send_child"
    )
    assert not sent["isError"]
    assert len(child_requests) >= 2
    assert "inspect the second file" in json.dumps(child_requests[1]["messages"])


async def test_wait_timeout_does_not_stop_child(tmp_path: Path) -> None:
    image = os.environ.get("TASK_DOCKER_IMAGE")
    if not image:
        pytest.skip("TASK_DOCKER_IMAGE required")
    source = tmp_path / "source"
    source.mkdir()
    release = asyncio.Event()
    child_running = asyncio.Event()
    events: list[dict] = []
    parent_count = 0

    async def respond(request: httpx.Request) -> httpx.Response:
        nonlocal parent_count
        payload = json.loads(request.content)
        if "read-only child" in payload["messages"][0].get("content", ""):
            child_running.set()
            await release.wait()
            return httpx.Response(
                200,
                content=sse(
                    chunk(json.dumps({"conclusion": "finished", "evidence": [], "unresolved": []}), finish="stop")
                ),
            )
        parent_count += 1
        if parent_count == 1:
            name, args = "delegate", {"goal": "investigate"}
        elif parent_count == 2:
            await child_running.wait()
            name, args = "wait_child", {"timeout": 0.01}
        else:
            return httpx.Response(200, content=sse(chunk("done", finish="stop")))
        return httpx.Response(
            200, content=sse(tool_chunk(call(0, json.dumps(args), call_id=name, name=name), finish="tool_calls"))
        )

    def on_event(event: dict) -> None:
        events.append(event)
        if event.get("type") == "tool_execution_end" and event.get("toolCallId") == "wait_child":
            release.set()

    async with httpx.AsyncClient(transport=httpx.MockTransport(respond)) as client:
        task = await start_task(
            TaskConfig(
                repository=source,
                storage_dir=tmp_path / "out",
                image=image,
                goal="investigate",
                api_key="test-secret-key",
                base_url="https://example.invalid/v1",
                model_id="test",
                context_window=8192,
                max_tokens=256,
                http_client=client,
            )
        )
        task.subscribe(on_event)
        try:
            result = await asyncio.wait_for(task.result(), 30)
        finally:
            release.set()
    assert result.reason == "completed", result.error
    wait = next(
        event
        for event in events
        if event.get("type") == "tool_execution_end" and event.get("toolCallId") == "wait_child"
    )
    assert not wait["isError"]
    assert wait["result"]["details"]["type"] == "timeout"
    child = next(event for event in events if event.get("type") == "child_completed")
    assert child["reason"] == "completed"


async def test_task_cancel_stops_both_child_requests(tmp_path: Path) -> None:
    image = os.environ.get("TASK_DOCKER_IMAGE")
    if not image:
        pytest.skip("TASK_DOCKER_IMAGE required")
    source = tmp_path / "source"
    source.mkdir()
    started = [asyncio.Event(), asyncio.Event()]
    cancelled = [asyncio.Event(), asyncio.Event()]
    parent_waiting = asyncio.Event()
    parent_count = 0

    async def respond(request: httpx.Request) -> httpx.Response:
        nonlocal parent_count
        payload = json.loads(request.content)
        if "read-only child" in payload["messages"][0].get("content", ""):
            index = 0 if "first" in str(payload["messages"][-1]["content"]) else 1
            started[index].set()
            try:
                await asyncio.Event().wait()
            finally:
                cancelled[index].set()
        parent_count += 1
        if parent_count <= 2:
            goal = ["first", "second"][parent_count - 1]
            return httpx.Response(
                200,
                content=sse(
                    tool_chunk(
                        call(0, json.dumps({"goal": goal}), call_id=f"d{parent_count}", name="delegate"),
                        finish="tool_calls",
                    )
                ),
            )
        parent_waiting.set()
        await asyncio.Event().wait()
        raise AssertionError("unreachable")

    async with httpx.AsyncClient(transport=httpx.MockTransport(respond)) as client:
        task = await start_task(
            TaskConfig(
                repository=source,
                storage_dir=tmp_path / "out",
                image=image,
                goal="investigate",
                api_key="test-secret-key",
                base_url="https://example.invalid/v1",
                model_id="test",
                context_window=8192,
                max_tokens=256,
                http_client=client,
            )
        )
        try:
            await asyncio.wait_for(asyncio.gather(*(event.wait() for event in started), parent_waiting.wait()), 10)
        finally:
            await asyncio.wait_for(task.cancel(), 15)
        result = await asyncio.wait_for(task.result(), 15)
    assert all(event.is_set() for event in cancelled)
    assert result.reason == "cancelled", result.error
    assert result.resources_released is True
    assert result.budget["inflight_attempts"] == 0


@pytest.mark.parametrize("limit", ["attempts", "tokens"])
async def test_concurrent_child_requests_share_attempt_budget(tmp_path: Path, limit: str) -> None:
    image = os.environ.get("TASK_DOCKER_IMAGE")
    if not image:
        pytest.skip("TASK_DOCKER_IMAGE required")
    source = tmp_path / "source"
    source.mkdir()
    started = [asyncio.Event(), asyncio.Event()]
    cancelled = [asyncio.Event(), asyncio.Event()]
    requests: list[str] = []
    events: list[dict] = []
    parent_count = 0

    async def respond(request: httpx.Request) -> httpx.Response:
        nonlocal parent_count
        identity = request.extensions["aster_agent"]
        requests.append(identity)
        if identity != "main":
            index = int(identity[-1]) - 1
            started[index].set()
            try:
                await asyncio.Event().wait()
            finally:
                cancelled[index].set()
        parent_count += 1
        if parent_count <= 2:
            name, args = "delegate", {"goal": f"investigate {parent_count}"}
        else:
            await asyncio.gather(*(event.wait() for event in started))
            name, args = "read", {"path": "missing.txt"}
        return httpx.Response(
            200,
            content=sse(
                tool_chunk(call(0, json.dumps(args), call_id=f"p{parent_count}", name=name), finish="tool_calls")
            ),
        )

    async with httpx.AsyncClient(transport=httpx.MockTransport(respond)) as client:
        task = await start_task(
            TaskConfig(
                repository=source,
                storage_dir=tmp_path / "out",
                image=image,
                goal="investigate",
                api_key="test-secret-key",
                base_url="https://example.invalid/v1",
                model_id="test",
                context_window=8192,
                max_tokens=256,
                max_model_attempts=5 if limit == "attempts" else 40,
                # The coding prompt is larger than the earlier minimal role string.
                # Admit both children, then stop the next parent request while
                # both are still in flight; keep the same enforcement assertions.
                token_budget=200_000 if limit == "attempts" else 20_000,
                http_client=client,
            )
        )
        task.subscribe(events.append)
        result = await asyncio.wait_for(task.result(), 30)
    assert result.reason == "budget_exhausted", result.error
    assert sorted(requests) == ["child-1", "child-2", "main", "main", "main"]
    assert all(event.is_set() for event in cancelled)
    assert result.budget["attempts"] == 5
    assert result.budget["max_attempts"] == (5 if limit == "attempts" else 40)
    assert result.budget["unknown_attempts"] >= 2
    concurrent = [
        e["budget"] for e in events if e.get("type") == "budget_update" and e["budget"]["inflight_attempts"] >= 2
    ]
    assert concurrent
    assert all(budget["charged_tokens"] <= budget["token_limit"] for budget in concurrent)
    assert result.budget["inflight_attempts"] == 0
    assert result.resources_released is True


async def test_cancel_wait_does_not_stop_child(tmp_path: Path) -> None:
    image = os.environ.get("TASK_DOCKER_IMAGE")
    if not image:
        pytest.skip("TASK_DOCKER_IMAGE required")
    source = tmp_path / "source"
    source.mkdir()
    release = asyncio.Event()
    child_running = asyncio.Event()
    events: list[dict] = []
    waiting = asyncio.Event()
    parent_count = 0

    async def respond(request: httpx.Request) -> httpx.Response:
        nonlocal parent_count
        payload = json.loads(request.content)
        if "read-only child" in payload["messages"][0].get("content", ""):
            child_running.set()
            await release.wait()
            return httpx.Response(
                200,
                content=sse(
                    chunk(json.dumps({"conclusion": "finished", "evidence": [], "unresolved": []}), finish="stop")
                ),
            )
        parent_count += 1
        if parent_count == 1:
            name, args = "delegate", {"goal": "investigate"}
        elif parent_count == 2:
            await child_running.wait()
            name, args = "wait_child", {"timeout": 30}
        else:
            return httpx.Response(200, content=sse(chunk("done", finish="stop")))
        return httpx.Response(
            200, content=sse(tool_chunk(call(0, json.dumps(args), call_id=name, name=name), finish="tool_calls"))
        )

    def on_event(event: dict) -> None:
        events.append(event)
        if event.get("type") == "child_waiting":
            waiting.set()
        if event.get("type") == "tool_execution_end" and event.get("toolCallId") == "wait_child":
            release.set()

    async with httpx.AsyncClient(transport=httpx.MockTransport(respond)) as client:
        task = await start_task(
            TaskConfig(
                repository=source,
                storage_dir=tmp_path / "out",
                image=image,
                goal="investigate",
                api_key="test-secret-key",
                base_url="https://example.invalid/v1",
                model_id="test",
                context_window=8192,
                max_tokens=256,
                http_client=client,
            )
        )
        task.subscribe(on_event)
        try:
            await asyncio.wait_for(waiting.wait(), 10)
            assert task.cancel_wait()
            result = await asyncio.wait_for(task.result(), 30)
        finally:
            release.set()
            await task.cancel()
    assert result.reason == "completed", result.error
    wait = next(
        event
        for event in events
        if event.get("type") == "tool_execution_end" and event.get("toolCallId") == "wait_child"
    )
    assert not wait["isError"]
    assert wait["result"]["details"]["type"] == "cancelled"
    child = next(event for event in events if event.get("type") == "child_completed")
    assert child["reason"] == "completed"


async def test_message_is_delivered_only_to_addressed_child(tmp_path: Path) -> None:
    image = os.environ.get("TASK_DOCKER_IMAGE")
    if not image:
        pytest.skip("TASK_DOCKER_IMAGE required")
    source = tmp_path / "source"
    source.mkdir()
    started = [asyncio.Event(), asyncio.Event()]
    release = asyncio.Event()
    events: list[dict] = []
    child_requests: dict[str, list[dict]] = {"child-1": [], "child-2": []}
    parent_count = 0

    async def respond(request: httpx.Request) -> httpx.Response:
        nonlocal parent_count
        payload = json.loads(request.content)
        identity = request.extensions["aster_agent"]
        if identity != "main":
            child_requests[identity].append(payload)
            if len(child_requests[identity]) == 1:
                started[int(identity[-1]) - 1].set()
                await release.wait()
            return httpx.Response(
                200,
                content=sse(
                    chunk(json.dumps({"conclusion": identity, "evidence": [], "unresolved": []}), finish="stop")
                ),
            )
        parent_count += 1
        if parent_count <= 2:
            name, args = "delegate", {"goal": f"investigate {parent_count}"}
        elif parent_count == 3:
            await asyncio.gather(*(event.wait() for event in started))
            child = next(
                event
                for event in events
                if event.get("type") == "child_started" and event.get("replay_agent") == "child-1"
            )
            name, args = "send_child", {"child_id": child["agent_id"], "message": "first child only"}
        else:
            return httpx.Response(200, content=sse(chunk("done", finish="stop")))
        return httpx.Response(
            200,
            content=sse(
                tool_chunk(call(0, json.dumps(args), call_id=f"p{parent_count}", name=name), finish="tool_calls")
            ),
        )

    def on_event(event: dict) -> None:
        events.append(event)
        if event.get("type") == "tool_execution_end" and event.get("toolCallId") == "p3":
            release.set()

    async with httpx.AsyncClient(transport=httpx.MockTransport(respond)) as client:
        task = await start_task(
            TaskConfig(
                repository=source,
                storage_dir=tmp_path / "out",
                image=image,
                goal="investigate",
                api_key="test-secret-key",
                base_url="https://example.invalid/v1",
                model_id="test",
                context_window=8192,
                max_tokens=256,
                http_client=client,
            )
        )
        task.subscribe(on_event)
        try:
            result = await asyncio.wait_for(task.result(), 30)
        finally:
            release.set()
    assert result.reason == "completed", result.error
    assert len(child_requests["child-1"]) == 2
    assert "first child only" in json.dumps(child_requests["child-1"][1]["messages"])
    assert len(child_requests["child-2"]) == 1
    assert "first child only" not in json.dumps(child_requests["child-2"])


@pytest.mark.parametrize("first_completed", ["child-1", "child-2"])
async def test_replay_matches_interleaved_children_by_identity(tmp_path: Path, first_completed: str) -> None:
    from aster_harness.evaluation_replay import Replay, ReplayCall

    image = os.environ.get("TASK_DOCKER_IMAGE")
    if not image:
        pytest.skip("TASK_DOCKER_IMAGE required")
    source = tmp_path / "source"
    source.mkdir()
    child_done = {"child-1": asyncio.Event(), "child-2": asyncio.Event()}
    events: list[dict] = []
    main_calls = [
        sse(tool_chunk(call(0, json.dumps({"goal": "first"}), call_id="d1", name="delegate"), finish="tool_calls")),
        sse(tool_chunk(call(0, json.dumps({"goal": "second"}), call_id="d2", name="delegate"), finish="tool_calls")),
        *[sse(chunk("done", finish="stop"))] * 3,
    ]
    calls = [ReplayCall("main", index, "response", body) for index, body in enumerate(main_calls, 1)]
    for child in child_done:
        body = sse(chunk(json.dumps({"conclusion": child, "evidence": [], "unresolved": []}), finish="stop"))
        calls.append(ReplayCall(child, 1, "response", body))
    replay = Replay("main", calls)
    transport = replay.transport()

    async def respond(request: httpx.Request) -> httpx.Response:
        identity = request.extensions["aster_agent"]
        if identity in child_done and identity != first_completed:
            await child_done[first_completed].wait()
        elif identity == "main" and len([e for e in events if e.get("type") == "child_started"]) == 2:
            await asyncio.gather(*(event.wait() for event in child_done.values()))
        return await transport.handle_async_request(request)

    def on_event(event: dict) -> None:
        events.append(event)
        if event.get("type") == "child_started":
            identities[event["agent_id"]] = event["replay_agent"]
        if event.get("type") == "child_completed":
            child_done[identities[event["agent_id"]]].set()

    identities: dict[str, str] = {}
    async with httpx.AsyncClient(transport=httpx.MockTransport(respond)) as client:
        task = await start_task(
            TaskConfig(
                repository=source,
                storage_dir=tmp_path / "out",
                image=image,
                goal="investigate",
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
    replay.assert_complete()
    assert result.reason == "completed", result.error
    reports = [event["report"] for event in events if event.get("type") == "child_completed"]
    expected = [first_completed, "child-1" if first_completed == "child-2" else "child-2"]
    assert [report["conclusion"] for report in reports] == expected
    assert [identities[report["child_id"]] for report in reports] == expected


async def test_child_message_evidence_requires_verification_before_child_finishes(tmp_path: Path) -> None:
    image = os.environ.get("TASK_DOCKER_IMAGE")
    if not image:
        pytest.skip("TASK_DOCKER_IMAGE required")
    source = tmp_path / "source"
    source.mkdir()
    (source / "value.txt").write_text("before\n")
    release = asyncio.Event()
    child_requests = 0
    parent_requests = 0
    events: list[dict] = []

    async def respond(request: httpx.Request) -> httpx.Response:
        nonlocal child_requests, parent_requests
        identity = request.extensions["aster_agent"]
        if identity != "main":
            child_requests += 1
            if child_requests == 1:
                name, args = "read_snapshot", {"path": "value.txt"}
            elif child_requests == 2:
                name, args = "send_parent", {"message": "value.txt contains before"}
            else:
                await release.wait()
                return httpx.Response(
                    200,
                    content=sse(
                        chunk(
                            json.dumps({"conclusion": "done", "evidence": ["value.txt"], "unresolved": []}),
                            finish="stop",
                        )
                    ),
                )
        else:
            parent_requests += 1
            if parent_requests == 1:
                name, args = "delegate", {"goal": "inspect value.txt"}
            elif parent_requests == 2:
                name, args = "wait_child", {"timeout": 10}
            elif parent_requests == 3:
                name, args = "write", {"path": "value.txt", "content": "after\n"}
            else:
                return httpx.Response(200, content=sse(chunk("done", finish="stop")))
        return httpx.Response(
            200,
            content=sse(
                tool_chunk(call(0, json.dumps(args), call_id=f"{identity}-{name}", name=name), finish="tool_calls")
            ),
        )

    def on_event(event: dict) -> None:
        events.append(event)
        if event.get("type") == "tool_execution_end" and event.get("toolCallId") == "main-write":
            release.set()

    async with httpx.AsyncClient(transport=httpx.MockTransport(respond)) as client:
        task = await start_task(
            TaskConfig(
                repository=source,
                storage_dir=tmp_path / "out",
                image=image,
                goal="investigate",
                api_key="test-secret-key",
                base_url="https://example.invalid/v1",
                model_id="test",
                context_window=8192,
                max_tokens=256,
                http_client=client,
            )
        )
        task.subscribe(on_event)
        try:
            result = await asyncio.wait_for(task.result(), 30)
        finally:
            release.set()
    assert result.reason == "completed", result.error
    write = next(
        event
        for event in events
        if event.get("type") == "tool_execution_end" and event.get("toolCallId") == "main-write"
    )
    assert write["isError"]
    assert result.workspace and (result.workspace / "value.txt").read_text() == "before\n"


async def test_child_initialization_and_failure_do_not_stop_other_child(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    import aster_harness._task_delegation as delegation

    image = os.environ.get("TASK_DOCKER_IMAGE")
    if not image:
        pytest.skip("TASK_DOCKER_IMAGE required")
    source = tmp_path / "source"
    source.mkdir()
    first_running = asyncio.Event()
    release_first = asyncio.Event()
    created = 0
    parent_count = 0
    events: list[dict] = []
    original = delegation.AgentHarness

    def make_harness(*args, **kwargs):
        nonlocal created
        created += 1
        if created == 2:
            raise RuntimeError("forced initialization failure")
        return original(*args, **kwargs)

    monkeypatch.setattr(delegation, "AgentHarness", make_harness)

    async def respond(request: httpx.Request) -> httpx.Response:
        nonlocal parent_count
        identity = request.extensions["aster_agent"]
        if identity == "child-1":
            first_running.set()
            await release_first.wait()
            body = sse(
                chunk(json.dumps({"conclusion": "first finished", "evidence": [], "unresolved": []}), finish="stop")
            )
        elif identity == "child-3":
            body = sse(chunk("invalid report", finish="stop"))
        else:
            parent_count += 1
            if parent_count <= 3:
                if parent_count == 2:
                    await first_running.wait()
                body = sse(
                    tool_chunk(
                        call(
                            0,
                            json.dumps({"goal": f"investigate {parent_count}"}),
                            call_id=f"d{parent_count}",
                            name="delegate",
                        ),
                        finish="tool_calls",
                    )
                )
            else:
                body = sse(chunk("done", finish="stop"))
        return httpx.Response(200, content=body)

    identities: dict[str, str] = {}

    def on_event(event: dict) -> None:
        events.append(event)
        if event.get("type") == "child_started":
            identities[event["agent_id"]] = event["replay_agent"]
        if event.get("type") == "child_completed" and identities.get(event["agent_id"]) == "child-3":
            release_first.set()

    async with httpx.AsyncClient(transport=httpx.MockTransport(respond)) as client:
        task = await start_task(
            TaskConfig(
                repository=source,
                storage_dir=tmp_path / "out",
                image=image,
                goal="investigate",
                api_key="test-secret-key",
                base_url="https://example.invalid/v1",
                model_id="test",
                context_window=8192,
                max_tokens=256,
                http_client=client,
            )
        )
        task.subscribe(on_event)
        try:
            result = await asyncio.wait_for(task.result(), 30)
        finally:
            release_first.set()
    assert result.reason == "completed", result.error
    assert result.resources_released is True
    assert len([event for event in events if event.get("type") == "child_start_failed"]) == 1
    starts = [event for event in events if event.get("type") == "child_started"]
    assert len(starts) == 2 and starts[0]["snapshot_version"] == starts[1]["snapshot_version"]
    reports = {
        identities[event["agent_id"]]: event["report"] for event in events if event.get("type") == "child_completed"
    }
    assert reports["child-1"]["stopReason"] == "completed"
    assert reports["child-3"]["stopReason"] == "error"
    assert reports["child-3"]["unresolved"]


async def test_slot_is_not_reused_until_shared_snapshot_cleanup_finishes(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    from aster_harness._task_snapshot import RepositorySnapshot

    image = os.environ.get("TASK_DOCKER_IMAGE")
    if not image:
        pytest.skip("TASK_DOCKER_IMAGE required")
    source = tmp_path / "source"
    source.mkdir()
    started = [asyncio.Event(), asyncio.Event()]
    first_completed = asyncio.Event()
    cleanup_entered = asyncio.Event()
    release_cleanup = asyncio.Event()
    third_started = asyncio.Event()
    events: list[dict] = []
    identities: dict[str, str] = {}
    parent_count = 0
    original_cleanup = RepositorySnapshot.cleanup

    async def delayed_cleanup(snapshot: RepositorySnapshot) -> None:
        cleanup_entered.set()
        await release_cleanup.wait()
        await original_cleanup(snapshot)

    monkeypatch.setattr(RepositorySnapshot, "cleanup", delayed_cleanup)

    async def respond(request: httpx.Request) -> httpx.Response:
        nonlocal parent_count
        identity = request.extensions["aster_agent"]
        if identity != "main":
            if identity in ("child-1", "child-2"):
                started[int(identity[-1]) - 1].set()
                await asyncio.gather(*(event.wait() for event in started))
                if identity == "child-2":
                    await first_completed.wait()
            return httpx.Response(
                200,
                content=sse(
                    chunk(json.dumps({"conclusion": identity, "evidence": [], "unresolved": []}), finish="stop")
                ),
            )
        parent_count += 1
        if parent_count <= 3:
            if parent_count == 3:
                await cleanup_entered.wait()
            body = sse(
                tool_chunk(
                    call(
                        0,
                        json.dumps({"goal": f"investigate {parent_count}"}),
                        call_id=f"d{parent_count}",
                        name="delegate",
                    ),
                    finish="tool_calls",
                )
            )
        else:
            body = sse(chunk("done", finish="stop"))
        return httpx.Response(200, content=body)

    def on_event(event: dict) -> None:
        events.append(event)
        if event.get("type") == "child_started":
            identities[event["agent_id"]] = event["replay_agent"]
        if event.get("type") == "child_completed" and identities.get(event["agent_id"]) == "child-1":
            first_completed.set()
        if event.get("type") == "tool_execution_start" and event.get("toolCallId") == "d3":
            third_started.set()

    async with httpx.AsyncClient(transport=httpx.MockTransport(respond)) as client:
        task = await start_task(
            TaskConfig(
                repository=source,
                storage_dir=tmp_path / "out",
                image=image,
                goal="investigate",
                api_key="test-secret-key",
                base_url="https://example.invalid/v1",
                model_id="test",
                context_window=8192,
                max_tokens=256,
                http_client=client,
            )
        )
        task.subscribe(on_event)
        try:
            await asyncio.wait_for(third_started.wait(), 10)
            assert not any(
                event.get("type") == "tool_execution_end" and event.get("toolCallId") == "d3" for event in events
            )
        finally:
            release_cleanup.set()
        result = await asyncio.wait_for(task.result(), 30)
    assert result.reason == "completed", result.error
    assert result.resources_released is True
    assert any(event.get("type") == "child_started" and event.get("replay_agent") == "child-3" for event in events)
    assert not next(
        event for event in events if event.get("type") == "tool_execution_end" and event.get("toolCallId") == "d3"
    )["isError"]
