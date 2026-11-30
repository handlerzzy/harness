from __future__ import annotations

import asyncio
import copy
import json
from datetime import UTC, datetime, timedelta
from email.utils import format_datetime
from pathlib import Path
from typing import Any

import httpx
import pytest

from aster_harness import AgentTool, create_harness, create_session
from aster_harness._task_budget import TaskBudget
from aster_harness.models import Models
from aster_harness.providers._recovery import ProviderFailure, retry_delay_ms

from .test_sdk import chunk, sse
from .test_sdk_tools import call, recorder, tool_chunk


class InterruptedBody(httpx.AsyncByteStream):
    async def __aiter__(self):
        yield sse(chunk("abandoned"), done=False)
        yield sse(tool_chunk(call(0, '{"value":', call_id="unfinished", name="record")), done=False)
        raise httpx.RemoteProtocolError("connection lost")


async def test_stream_recovery_keeps_attempts_separate_and_never_replays_tools(tmp_path: Path) -> None:
    requests: list[dict[str, Any]] = []
    effects = tmp_path / "effects"

    def respond(request: httpx.Request) -> httpx.Response:
        requests.append(json.loads(request.content))
        if len(requests) == 1:
            return httpx.Response(
                200,
                content=sse(
                    tool_chunk(call(0, '{"value":"once"}', call_id="write", name="record"), finish="tool_calls")
                ),
            )
        if len(requests) == 2:
            return httpx.Response(200, stream=InterruptedBody())
        return httpx.Response(200, content=sse(chunk("done", finish="stop")))

    async with httpx.AsyncClient(transport=httpx.MockTransport(respond)) as client:
        session = await create_session(cwd=tmp_path)
        harness = create_harness(
            api_key="secret",
            base_url="https://test/v1",
            model_id="test",
            cwd=tmp_path,
            context_window=4096,
            max_tokens=128,
            http_client=client,
            tools=[recorder(effects)],
            stream_max_retries=1,
            session=session,
        )
        events: list[dict[str, Any]] = []
        harness.subscribe(lambda event: events.append(copy.deepcopy(event)))
        reply = await asyncio.wait_for(harness.prompt("Record once"), 2)
        entries = await session.get_entries()
    assert reply["content"] == [{"type": "text", "text": "done"}]
    assert effects.read_text() == "write:once\n"
    assert requests[1] == requests[2]
    failed = [e["message"] for e in entries if e["type"] == "message" and e["message"].get("stopReason") == "error"]
    assert len(failed) == 1 and failed[0]["content"][0]["text"] == "abandoned"
    assert [e["retryKind"] for e in events if e["type"] == "model_retry"] == ["stream"]
    assert len([e for e in events if e["type"] == "tool_execution_start"]) == 1
    assert len([e for e in events if e["type"] == "agent_end"]) == 1
    assert events[-1]["type"] == "settled"


@pytest.mark.parametrize(
    "raw,code", [({"code": "invalid_api_key"}, "invalid_api_key"), ({"message": "bad"}, "provider_error")]
)
async def test_permanent_stream_errors_are_not_retried(tmp_path: Path, raw: dict[str, Any], code: str) -> None:
    calls = []

    def respond(request: httpx.Request):
        calls.append(request)
        return httpx.Response(200, content=sse({"error": raw}))

    async with httpx.AsyncClient(transport=httpx.MockTransport(respond)) as client:
        models = Models(api_key="secret", http_client=client, stream_max_retries=3)
        result = await models.complete_simple(
            {"id": "test", "baseUrl": "https://test/v1", "maxTokens": 32}, {"messages": []}
        )
    assert len(calls) == 1
    assert result["errorCode"] == code and result["retryable"] is False


async def test_request_and_stream_retries_share_a_bounded_attempt_budget() -> None:
    calls = []
    budget = TaskBudget(4, 100000, 4096, lambda: None, lambda: None)

    def respond(request: httpx.Request):
        calls.append(request)
        return httpx.Response(200, stream=InterruptedBody()) if len(calls) % 2 == 0 else httpx.Response(503)

    async with httpx.AsyncClient(transport=httpx.MockTransport(respond)) as client:
        models = Models(
            api_key="secret", http_client=client, task_budget=budget, stream_max_retries=1, retry_base_delay_ms=0
        )
        result = await models.complete_simple(
            {"id": "test", "baseUrl": "https://test/v1", "maxTokens": 32}, {"messages": []}
        )
    assert result["stopReason"] == "error"
    assert len(calls) == budget.attempts == 4
    assert budget.inflight_attempts == budget.inflight_tokens == 0
    assert budget.snapshot()["unknown_attempts"] == 4


async def test_cancel_during_stream_backoff_prevents_redispatch(tmp_path: Path) -> None:
    calls = []

    def respond(request: httpx.Request):
        calls.append(request)
        return httpx.Response(200, stream=InterruptedBody())

    async with httpx.AsyncClient(transport=httpx.MockTransport(respond)) as client:
        harness = create_harness(
            api_key="secret",
            base_url="https://test/v1",
            model_id="test",
            cwd=tmp_path,
            context_window=4096,
            max_tokens=128,
            http_client=client,
            stream_max_retries=2,
        )
        harness.on("before_provider_request", lambda _: {"streamOptions": {"retryBaseDelayMs": 1000}})
        retrying = asyncio.Event()
        harness.subscribe(lambda event: retrying.set() if event["type"] == "model_retry" else None)
        task = asyncio.create_task(harness.prompt("go"))
        await asyncio.wait_for(retrying.wait(), 1)
        await asyncio.wait_for(harness.abort(), 1)
        result = await asyncio.wait_for(task, 1)
        await asyncio.wait_for(harness.wait_for_idle(), 1)
    assert result["stopReason"] == "aborted" and len(calls) == 1


@pytest.mark.parametrize("header", ["NaN", "-1", "nonsense"])
def test_retry_after_is_bounded_and_invalid_headers_fall_back(header: str, monkeypatch: pytest.MonkeyPatch) -> None:
    monkeypatch.setattr("aster_harness.providers._recovery.random.uniform", lambda a, b: 1.0)
    delay = retry_delay_ms(500, 1000, 1, httpx.Headers({"Retry-After": header}))
    assert delay == 500
    for too_long in ("120", format_datetime(datetime.now(UTC) + timedelta(hours=1))):
        with pytest.raises(ProviderFailure, match="wait limit"):
            retry_delay_ms(500, 1000, 1, httpx.Headers({"Retry-After": too_long}))


async def test_retry_event_exposes_server_wait() -> None:
    calls = []

    def respond(request: httpx.Request):
        calls.append(request)
        return (
            httpx.Response(429, headers={"Retry-After-Ms": "1"})
            if len(calls) == 1
            else httpx.Response(200, content=sse(chunk("done", finish="stop")))
        )

    async with httpx.AsyncClient(transport=httpx.MockTransport(respond)) as client:
        models = Models(api_key="secret", http_client=client, max_retry_delay_ms=2)
        stream = models.stream_simple({"id": "test", "baseUrl": "https://test/v1", "maxTokens": 32}, {"messages": []})
        events = [event async for event in stream]
        assert (await stream.result())["stopReason"] == "stop"
    assert events[0]["type"] == "retry" and events[0]["delayMs"] == 1


async def test_excessive_server_wait_stops_instead_of_retrying_too_early() -> None:
    calls = []

    def respond(request: httpx.Request):
        calls.append(request)
        return httpx.Response(429, headers={"Retry-After": "99999"})

    async with httpx.AsyncClient(transport=httpx.MockTransport(respond)) as client:
        models = Models(api_key="secret", http_client=client)
        result = await models.complete_simple(
            {"id": "test", "baseUrl": "https://test/v1", "maxTokens": 32}, {"messages": []}
        )
    assert len(calls) == 1 and result["errorCode"] == "retry_after_exceeds_limit"


@pytest.mark.parametrize(
    "status,headers,body",
    [
        (429, {}, {"error": {"code": "insufficient_quota"}}),
        (503, {"x-should-retry": "false"}, {"error": {"message": "do not repeat"}}),
    ],
)
async def test_provider_quota_and_explicit_no_retry_do_not_spin(status, headers, body) -> None:
    calls = []

    def respond(request: httpx.Request):
        calls.append(request)
        return httpx.Response(status, headers=headers, json=body)

    async with httpx.AsyncClient(transport=httpx.MockTransport(respond)) as client:
        models = Models(api_key="secret", http_client=client, stream_max_retries=2)
        result = await models.complete_simple(
            {"id": "test", "baseUrl": "https://test/v1", "maxTokens": 32}, {"messages": []}
        )
    assert len(calls) == 1 and result["retryable"] is False and result["httpStatus"] == status


async def test_heartbeat_without_tokens_cannot_evade_attempt_deadline() -> None:
    calls = []

    class Heartbeats(httpx.AsyncByteStream):
        async def __aiter__(self):
            while True:
                yield b": heartbeat\n\n"
                await asyncio.sleep(0.001)

    def respond(request: httpx.Request):
        calls.append(request)
        return httpx.Response(200, stream=Heartbeats())

    async with httpx.AsyncClient(transport=httpx.MockTransport(respond)) as client:
        models = Models(
            api_key="secret", http_client=client, stream_max_retries=1, timeout_ms=10, retry_base_delay_ms=0
        )
        result = await asyncio.wait_for(
            models.complete_simple({"id": "test", "baseUrl": "https://test/v1", "maxTokens": 32}, {"messages": []}), 1
        )
    assert len(calls) == 2 and result["errorCode"] == "timeout"


async def test_guard_blocks_unstarted_calls_in_a_sequential_batch(tmp_path: Path) -> None:
    executions = 0

    def execute(*args):
        nonlocal executions
        executions += 1
        raise ValueError("same error")

    tool = AgentTool(
        "probe", "probe", "probe", {"type": "object", "properties": {}}, execute, execution_mode="sequential"
    )
    body = sse(tool_chunk(*(call(n, "{}", call_id=f"c{n}", name="probe") for n in range(5)), finish="tool_calls"))
    requests = []

    def respond(request: httpx.Request):
        requests.append(request)
        return httpx.Response(200, content=body)

    async with httpx.AsyncClient(transport=httpx.MockTransport(respond)) as client:
        harness = create_harness(
            api_key="secret",
            base_url="https://test/v1",
            model_id="test",
            cwd=tmp_path,
            context_window=4096,
            max_tokens=128,
            http_client=client,
            tools=[tool],
            max_repeated_tool_failures=3,
        )
        await asyncio.wait_for(harness.prompt("go"), 1)
    assert executions == 3 and len(requests) == 1


@pytest.mark.parametrize("recover", [True, False])
async def test_provider_overflow_compacts_once_then_recovers_or_stops(tmp_path: Path, recover: bool) -> None:
    requests = []
    overflows = 0
    summaries = 0

    def respond(request: httpx.Request):
        nonlocal overflows, summaries
        payload = json.loads(request.content)
        requests.append(payload)
        if payload["messages"][0]["content"].startswith("You are a context summarization assistant."):
            summaries += 1
            return httpx.Response(
                200, content=sse(chunk("Preserve original task; old details summarized.", finish="stop"))
            )
        if payload["messages"][-1]["content"] == "finish" and (overflows == 0 or not recover):
            overflows += 1
            return httpx.Response(
                400, json={"error": {"code": "context_length_exceeded", "message": "input too large"}}
            )
        return httpx.Response(200, content=sse(chunk("done", finish="stop")))

    async with httpx.AsyncClient(transport=httpx.MockTransport(respond)) as client:
        harness = create_harness(
            api_key="secret",
            base_url="https://test/v1",
            model_id="test",
            cwd=tmp_path,
            context_window=4096,
            max_tokens=128,
            http_client=client,
            compaction_settings={"keepRecentTokens": 100, "reserveTokens": 512},
        )
        for word in ("old", "middle", "recent"):
            await harness.prompt(word + "x" * 1000)
        reply = await asyncio.wait_for(harness.prompt("finish"), 2)
    assert reply["stopReason"] == ("stop" if recover else "error")
    assert summaries == 1 and overflows == (1 if recover else 2)


@pytest.mark.parametrize("succeed_between", [False, True])
async def test_identical_failed_tools_stop_but_success_resets_guard(tmp_path: Path, succeed_between: bool) -> None:
    invocations = 0
    requests = 0

    def execute(*args):
        nonlocal invocations
        invocations += 1
        if succeed_between and invocations == 2:
            return {"content": [{"type": "text", "text": "progress"}]}
        raise ValueError("same failure")

    tool = AgentTool("probe", "probe", "probe", {"type": "object", "properties": {}}, execute)

    def respond(request: httpx.Request):
        nonlocal requests
        requests += 1
        if requests == 5:
            return httpx.Response(200, content=sse(chunk("done", finish="stop")))
        return httpx.Response(
            200, content=sse(tool_chunk(call(0, "{}", call_id=f"call-{requests}", name="probe"), finish="tool_calls"))
        )

    async with httpx.AsyncClient(transport=httpx.MockTransport(respond)) as client:
        harness = create_harness(
            api_key="secret",
            base_url="https://test/v1",
            model_id="test",
            cwd=tmp_path,
            context_window=4096,
            max_tokens=128,
            http_client=client,
            tools=[tool],
            max_repeated_tool_failures=3,
        )
        events = []
        harness.subscribe(events.append)
        result = await asyncio.wait_for(harness.prompt("go"), 2)
    assert requests == (5 if succeed_between else 3)
    assert invocations == (4 if succeed_between else 3)
    assert any(e["type"] == "loop_stalled" for e in events) is not succeed_between
    if succeed_between:
        assert result["stopReason"] == "stop"
