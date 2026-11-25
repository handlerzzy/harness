from __future__ import annotations

import asyncio
import json
import os
import time
from pathlib import Path

import httpx
import pytest

from aster_harness import LangfuseConfig, TaskConfig, start_task
from tests.test_sdk import chunk, sse
from tests.test_sdk_tools import call, tool_chunk


async def test_two_children_approval_and_filtered_observability_share_task_identity(tmp_path: Path) -> None:
    image = os.environ.get("TASK_DOCKER_IMAGE")
    if not image:
        pytest.skip("TASK_DOCKER_IMAGE required")
    source = tmp_path / "source"
    source.mkdir()
    child_started = [asyncio.Event(), asyncio.Event()]
    release = asyncio.Event()
    third_done = asyncio.Event()
    both_completed = asyncio.Event()
    child_calls = [0, 0]
    events: list[dict] = []
    exports: list[bytes] = []
    approvals: list[dict] = []
    parent_calls = 0
    approval_durations: list[float] = []

    async def receive(request: httpx.Request) -> httpx.Response:
        exports.append(request.content)
        return httpx.Response(200, json={})

    async def approve(request: dict) -> bool:
        started = time.monotonic()
        approvals.append(request)
        await asyncio.sleep(0.05)
        approval_durations.append(time.monotonic() - started)
        return True

    async def respond(request: httpx.Request) -> httpx.Response:
        nonlocal parent_calls
        payload = json.loads(request.content)
        if "read-only child" in payload["messages"][0].get("content", ""):
            identity = request.extensions["aster_agent"]
            assert identity in ("child-1", "child-2")
            index = int(identity[-1]) - 1
            child_calls[index] += 1
            if child_calls[index] == 1:
                child_started[index].set()
                await release.wait()
                child_data = tool_chunk(
                    call(
                        0, json.dumps({"message": f"child {index} ready"}), call_id=f"send{index}", name="send_parent"
                    ),
                    finish="tool_calls",
                )
            else:
                child_data = chunk(json.dumps({"conclusion": "done", "evidence": [], "unresolved": []}), finish="stop")
            return httpx.Response(200, content=sse(child_data))
        parent_calls += 1
        if parent_calls <= 3:
            if parent_calls == 3:
                await asyncio.gather(*(event.wait() for event in child_started))
            goal = ["first investigation", "second investigation", "third investigation"][parent_calls - 1]
            data = tool_chunk(
                call(0, json.dumps({"goal": goal}), call_id=f"d{parent_calls}", name="delegate"), finish="tool_calls"
            )
        elif parent_calls == 4:
            data = tool_chunk(
                call(0, json.dumps({"command": "printf approved > marker"}), call_id="shell", name="bash"),
                finish="tool_calls",
            )
        else:
            await asyncio.wait_for(both_completed.wait(), 20)
            data = chunk("done", finish="stop")
        return httpx.Response(200, content=sse(data))

    async with (
        httpx.AsyncClient(transport=httpx.MockTransport(receive)) as receiver,
        httpx.AsyncClient(transport=httpx.MockTransport(respond)) as model,
    ):
        task = await start_task(
            TaskConfig(
                repository=source,
                storage_dir=tmp_path / "out",
                image=image,
                goal="PRIVATE_GOAL_SENTINEL",
                api_key="MODEL_SECRET_SENTINEL",
                base_url="https://example.invalid/v1",
                model_id="test",
                context_window=8192,
                max_tokens=256,
                http_client=model,
                policy="interactive",
                approval_handler=approve,
                observability=LangfuseConfig(
                    base_url="https://example.invalid",
                    public_key="PUBLIC_SENTINEL",
                    secret_key="SECRET_SENTINEL",
                    http_client=receiver,
                ),
            )
        )

        def on_event(event: dict) -> None:
            events.append(event)
            if event.get("type") == "tool_execution_end" and event.get("toolCallId") == "d3":
                third_done.set()
            if len([e for e in events if e.get("type") == "child_completed"]) == 2:
                both_completed.set()

        task.subscribe(on_event)
        try:
            await asyncio.wait_for(third_done.wait(), 20)
            release.set()
            result = await asyncio.wait_for(task.result(), 40)
        except BaseException:
            release.set()
            await task.cancel()
            await task.result()
            raise

    assert result.reason == "completed", result.error
    assert result.resources_released
    assert result.workspace is not None and (result.workspace / "marker").read_text() == "approved"
    assert len(approvals) == 1 and approvals[0]["task_id"] == result.task_id
    children = [e for e in events if e.get("type") == "child_started"]
    assert len(children) == 2
    assert {e["agent_id"] for e in children} == {e["agent_id"] for e in events if e.get("type") == "child_completed"}
    assert len({e["agent_id"] for e in children}) == 2
    assert {
        e["agent_id"]
        for e in events
        if e.get("type") == "child_notification" and e.get("notification_type") == "message"
    } == {e["agent_id"] for e in children}
    assert all(e["parent_agent_id"] == result.agent_id for e in children)
    assert result.observability["sent"] > 0 and result.observability["failed"] == 0
    data = b"".join(exports)
    assert result.task_id.encode() in data
    assert all(e["agent_id"].encode() in data for e in children)
    assert all(
        value not in data
        for value in (b"PRIVATE_GOAL_SENTINEL", b"MODEL_SECRET_SENTINEL", b"SECRET_SENTINEL", b"printf approved")
    )
    assert result.trace is not None and result.trace.is_file()
    trace = [json.loads(line) for line in result.trace.read_text().splitlines()]
    assert {e["agent_id"] for e in trace if e.get("type") == "child_started"} == {e["agent_id"] for e in children}
    assert {
        (e["agent_id"], e["run_id"])
        for e in trace
        if e.get("type") == "child_notification" and e.get("notification_type") == "message"
    } == {(e["agent_id"], e["run_id"]) for e in children}
    budget_events = [e for e in trace if e.get("type") == "budget_update"]
    assert budget_events and all(e["task_id"] == result.task_id for e in budget_events)
    assert budget_events[-1]["budget"] == result.budget
    audit = [json.loads(line) for line in (result.trace.parent / "approvals.jsonl").read_text().splitlines()]
    assert {(e["task_id"], e["agent_id"], e["run_id"], e["tool_call_id"]) for e in audit} == {
        (result.task_id, result.agent_id, result.run_id, "shell")
    }
    assert [e.get("decision") for e in audit if e["type"] == "decision"] == ["approved"]
    completed = [e for e in trace if e.get("type") == "child_completed"]
    assert {(e["agent_id"], e["run_id"], e["reason"]) for e in completed} == {
        (e["agent_id"], e["run_id"], "completed") for e in children
    }
    child_results = [
        json.loads(line) for line in (result.trace.parent / "child-results.jsonl").read_text().splitlines()
    ]
    assert {(e["child_id"], e["stopReason"]) for e in child_results} == {(e["agent_id"], "completed") for e in children}
    assert any(e.get("type") == "task_end" and e.get("reason") == result.reason for e in trace)
    assert approval_durations[0] >= 0.05
    print(f"controlled approval wait seconds: {approval_durations[0]:.3f}")
    assert result.budget["attempts"] >= 6
    assert result.budget["inflight_attempts"] == 0
