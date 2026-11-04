from __future__ import annotations

import asyncio
import copy
import json
from pathlib import Path
from typing import Any

import httpx
import pytest

from aster_harness import create_harness, create_session, open_session

from .test_sdk import chunk, sse


def compaction_sdk(tmp_path: Path, client: httpx.AsyncClient, **options: Any):
    return create_harness(
        api_key="test-secret",
        base_url="https://model.example/v1",
        model_id="small-model",
        context_window=4096,
        max_tokens=256,
        cwd=tmp_path,
        system_prompt="Be helpful.",
        http_client=client,
        **options,
    )


def is_summary(payload: dict[str, Any]) -> bool:
    return payload["messages"][0]["content"].startswith("You are a context summarization assistant.")


async def test_manual_compaction_persists_and_reopened_session_uses_summary(tmp_path: Path) -> None:
    session = await create_session(cwd=tmp_path, sessions_root="sessions")
    requests: list[dict[str, Any]] = []

    def respond(request: httpx.Request) -> httpx.Response:
        payload = json.loads(request.content)
        requests.append(payload)
        return httpx.Response(200, content=sse(chunk("Checkpoint." if is_summary(payload) else "Done.", finish="stop")))

    async with httpx.AsyncClient(transport=httpx.MockTransport(respond)) as client:
        harness = compaction_sdk(tmp_path, client, session=session)
        events: list[dict[str, Any]] = []
        harness.subscribe(lambda event: events.append(copy.deepcopy(event)))
        for label in ("old", "middle", "recent"):
            await harness.prompt(label + ":" + "x" * 3400)
        result = await asyncio.wait_for(harness.compact("Preserve the goal"), 2)
        reopened = await open_session((await session.get_metadata())["path"])
        context = await reopened.build_context()
        assert context["messages"][0]["role"] == "compactionSummary"
        assert context["messages"][0]["summary"] == result["summary"] == "Checkpoint."
        resumed = compaction_sdk(tmp_path, client, session=reopened)
        assert (await resumed.prompt("Continue"))["stopReason"] == "stop"

    assert "Checkpoint." in requests[-1]["messages"][1]["content"]
    assert all(not m["content"].startswith("old:") for m in requests[-1]["messages"])
    assert any(m["content"].startswith("recent:") for m in requests[-1]["messages"])
    summaries = [request for request in requests if is_summary(request)]
    assert len(summaries) == 1
    assert summaries[0]["stream"] is True
    assert 0 < summaries[0]["max_completion_tokens"] <= 256
    assert "Additional focus: Preserve the goal" in summaries[0]["messages"][1]["content"]
    entry = next(entry for entry in await reopened.get_entries() if entry["type"] == "compaction")
    assert entry["firstKeptEntryId"] and entry["tokensBefore"] > 0
    assert next(event for event in events if event["type"] == "session_compact")["compactionEntry"] == entry


@pytest.mark.parametrize(
    "usage", [None, {}, {"completion_tokens": 10}, {"prompt_tokens": 0, "completion_tokens": 0, "total_tokens": 0}]
)
async def test_automatic_compaction_without_usage_runs_before_request_and_survives_reopen(
    tmp_path: Path,
    usage: dict[str, Any] | None,
) -> None:
    session = await create_session(cwd=tmp_path, sessions_root="sessions")
    requests: list[dict[str, Any]] = []

    def respond(request: httpx.Request) -> httpx.Response:
        payload = json.loads(request.content)
        requests.append(payload)
        return httpx.Response(
            200,
            content=sse(
                chunk(
                    "Auto checkpoint." if is_summary(payload) else "Done.",
                    finish="stop",
                    **({"usage": usage} if usage is not None and not is_summary(payload) else {}),
                )
            ),
        )

    async with httpx.AsyncClient(transport=httpx.MockTransport(respond)) as client:
        harness = compaction_sdk(tmp_path, client, session=session)
        events: list[dict[str, Any]] = []
        harness.subscribe(lambda event: events.append(copy.deepcopy(event)))
        for label in ("old", "middle", "recent", "current"):
            result = await asyncio.wait_for(harness.prompt(label + ":" + "x" * 3400), 2)
            assert result["stopReason"] == "stop"
        assert ("usage" in result) is (usage is not None)
        reopened = await open_session((await session.get_metadata())["path"])
        resumed = compaction_sdk(tmp_path, client, session=reopened)
        assert (await resumed.prompt("Continue"))["stopReason"] == "stop"

    summary_index = next(i for i, request in enumerate(requests) if is_summary(request))
    after = requests[summary_index + 1]["messages"]
    assert "Auto checkpoint." in after[1]["content"]
    assert all(not message["content"].startswith("old:") for message in after)
    assert after[-1]["content"].startswith("current:")
    assert requests[-1]["messages"][1] == after[1]
    entry = next(entry for entry in await reopened.get_entries() if entry["type"] == "compaction")
    expected_source = "usage+estimate" if usage and "total_tokens" in usage else "estimate"
    assert entry["details"]["contextUsage"]["source"] == expected_source
    assert entry["details"]["contextUsage"]["usageTokens"] == (0 if expected_source == "usage+estimate" else None)
    assert any(event["type"] == "compaction_end" and event["reason"] == "threshold" for event in events)


async def test_automatic_compaction_after_tools_keeps_calls_and_results_together(tmp_path: Path) -> None:
    from aster_harness import AgentTool

    from .test_sdk_tools import call, tool_chunk

    session = await create_session(cwd=tmp_path, sessions_root="sessions")
    requests: list[dict[str, Any]] = []
    executed: list[str] = []

    async def execute(call_id, arguments, signal, on_update):
        executed.append(call_id)
        return {"content": [{"type": "text", "text": "result:" + "r" * 1200}]}

    tool = AgentTool("fetch", "Fetch", "Fetch context", {"type": "object"}, execute)

    def respond(request: httpx.Request) -> httpx.Response:
        payload = json.loads(request.content)
        requests.append(payload)
        if is_summary(payload):
            body = sse(chunk("Tool checkpoint.", finish="stop"))
        elif payload["messages"][-1]["content"] == "Fetch context":
            body = sse(
                tool_chunk(
                    call(0, "{}", call_id="one", name="fetch"),
                    call(1, "{}", call_id="two", name="fetch"),
                    finish="tool_calls",
                )
            )
        else:
            body = sse(chunk("Done.", finish="stop"))
        return httpx.Response(200, content=body)

    async with httpx.AsyncClient(transport=httpx.MockTransport(respond)) as client:
        harness = compaction_sdk(tmp_path, client, session=session, tools=[tool])
        events: list[dict[str, Any]] = []
        harness.subscribe(lambda event: events.append(copy.deepcopy(event)))
        for label in ("old", "middle", "recent"):
            await harness.prompt(label + ":" + "x" * 3400)
        result = await asyncio.wait_for(harness.prompt("Fetch context"), 2)
        assert result["stopReason"] == "stop", result
        reopened = await open_session((await session.get_metadata())["path"])
        assert (await compaction_sdk(tmp_path, client, session=reopened, tools=[tool]).prompt("Continue"))[
            "stopReason"
        ] == "stop"

    assert executed == ["one", "two"]
    summary_index = next(i for i, request in enumerate(requests) if is_summary(request))
    for payload in (requests[summary_index + 1], requests[-1]):
        assert "Tool checkpoint." in payload["messages"][1]["content"]
        tool_message = next(message for message in payload["messages"] if message.get("tool_calls"))
        assert [call["id"] for call in tool_message["tool_calls"]] == ["one", "two"]
        results = [message for message in payload["messages"] if message["role"] == "tool"]
        assert [message["tool_call_id"] for message in results] == ["one", "two"]
        assert all(message["content"].startswith("result:") for message in results)
    compact_start = next(i for i, event in enumerate(events) if event["type"] == "compaction_start")
    assert len([event for event in events[:compact_start] if event["type"] == "tool_execution_end"]) == 2
    assert any(event["type"] == "settled" for event in events[compact_start:])


async def test_provider_usage_includes_cached_input_once_and_is_stale_after_compaction(tmp_path: Path) -> None:
    session = await create_session(cwd=tmp_path, sessions_root="sessions")
    requests: list[dict[str, Any]] = []

    def respond(request: httpx.Request) -> httpx.Response:
        payload = json.loads(request.content)
        requests.append(payload)
        if is_summary(payload):
            body = sse(chunk("Usage checkpoint.", finish="stop"))
        elif len(requests) == 1:
            body = sse(
                chunk(
                    "Done.",
                    finish="stop",
                    usage={
                        "prompt_tokens": 2900,
                        "completion_tokens": 200,
                        "prompt_tokens_details": {"cached_tokens": 1000},
                    },
                )
            )
        else:
            body = sse(chunk("Done.", finish="stop"))
        return httpx.Response(200, content=body)

    async with httpx.AsyncClient(transport=httpx.MockTransport(respond)) as client:
        harness = compaction_sdk(tmp_path, client, session=session)
        await harness.prompt("First")
        assert (await harness.prompt("Second"))["stopReason"] == "stop"
        reopened = await open_session((await session.get_metadata())["path"])
        assert (await compaction_sdk(tmp_path, client, session=reopened).prompt("Third"))["stopReason"] == "stop"

    entries = [entry for entry in await reopened.get_entries() if entry["type"] == "compaction"]
    assert len(entries) == 1
    assert entries[0]["details"]["contextUsage"]["usageTokens"] == 3100
    assert entries[0]["details"]["contextUsage"]["source"] == "usage+estimate"
    assert len([payload for payload in requests if is_summary(payload)]) == 1
    assert "Usage checkpoint." in requests[-1]["messages"][1]["content"]


@pytest.mark.parametrize("automatic", [False, True])
@pytest.mark.parametrize("failure", ["http", "length", "empty", "oversized"])
async def test_compaction_failure_has_a_bounded_public_outcome(tmp_path: Path, automatic: bool, failure: str) -> None:
    from aster_harness import AgentHarnessError

    session = await create_session(cwd=tmp_path, sessions_root="sessions")
    requests: list[dict[str, Any]] = []

    def respond(request: httpx.Request) -> httpx.Response:
        payload = json.loads(request.content)
        requests.append(payload)
        if not is_summary(payload):
            return httpx.Response(200, content=sse(chunk("Done.", finish="stop")))
        if failure == "http":
            return httpx.Response(401, text="Bad credentials")
        text = "" if failure == "empty" else "s" * 17000 if failure == "oversized" else "Incomplete"
        return httpx.Response(200, content=sse(chunk(text, finish="length" if failure == "length" else "stop")))

    async with httpx.AsyncClient(transport=httpx.MockTransport(respond)) as client:
        harness = compaction_sdk(tmp_path, client, session=session)
        for label in ("old", "middle", "recent"):
            await harness.prompt(label + ":" + "x" * 3400)
        events: list[dict[str, Any]] = []
        harness.subscribe(lambda event: events.append(copy.deepcopy(event)))
        if automatic:
            result = await asyncio.wait_for(harness.prompt("current:" + "x" * 3400), 2)
            assert result["stopReason"] == "error"
            assert result["errorMessage"]
            assert [event["type"] for event in events][-4:] == ["turn_end", "save_point", "agent_end", "settled"]
            assert (
                next(
                    event
                    for event in events
                    if event["type"] == "message_end" and event["message"]["role"] == "assistant"
                )["message"]
                == result
            )
        else:
            with pytest.raises(AgentHarnessError) as raised:
                await asyncio.wait_for(harness.compact(), 2)
            assert raised.value.code == "compaction"
        await asyncio.wait_for(harness.wait_for_idle(), 1)
        # Idle-only operations remain usable after either failure path.
        await harness.set_active_tools([])

    assert len([payload for payload in requests if is_summary(payload)]) == 1
    assert is_summary(requests[-1])  # No continuation request after failure.
    end = next(event for event in events if event["type"] == "compaction_end")
    assert end["errorMessage"]
    reopened = await open_session((await session.get_metadata())["path"])
    entries = [entry for entry in await reopened.get_entries() if entry["type"] == "compaction"]
    assert len(entries) == (1 if failure == "oversized" else 0)


async def test_known_oversized_summary_request_is_rejected_before_http(tmp_path: Path) -> None:
    from aster_harness import AgentHarnessError

    session = await create_session(cwd=tmp_path, sessions_root="sessions")
    requests: list[httpx.Request] = []

    def respond(request: httpx.Request) -> httpx.Response:
        requests.append(request)
        return httpx.Response(200, content=sse(chunk("Unexpected", finish="stop")))

    async with httpx.AsyncClient(transport=httpx.MockTransport(respond)) as client:
        harness = compaction_sdk(tmp_path, client, session=session)
        await harness.append_message({"role": "user", "content": "x" * 50000, "timestamp": 1})
        await harness.append_message({"role": "user", "content": "recent:" + "r" * 5000, "timestamp": 2})
        with pytest.raises(AgentHarnessError, match="Summarization request exceeds"):
            await asyncio.wait_for(harness.compact(), 2)
    assert requests == []


@pytest.mark.parametrize("automatic", [False, True])
async def test_abort_during_summary_releases_http_and_settles(tmp_path: Path, automatic: bool) -> None:
    from aster_harness import AgentHarnessError

    session = await create_session(cwd=tmp_path, sessions_root="sessions")
    active, released = asyncio.Event(), asyncio.Event()
    requests: list[dict[str, Any]] = []

    class WaitingSummary(httpx.AsyncByteStream):
        async def __aiter__(self):
            yield sse(chunk("partial summary"), done=False)
            active.set()
            await asyncio.Event().wait()

        async def aclose(self):
            released.set()

    def respond(request: httpx.Request) -> httpx.Response:
        payload = json.loads(request.content)
        requests.append(payload)
        if is_summary(payload):
            return httpx.Response(200, stream=WaitingSummary())
        return httpx.Response(200, content=sse(chunk("Done.", finish="stop")))

    async with httpx.AsyncClient(transport=httpx.MockTransport(respond)) as client:
        harness = compaction_sdk(tmp_path, client, session=session)
        for label in ("old", "middle", "recent"):
            await harness.prompt(label + ":" + "x" * 3400)
        events: list[dict[str, Any]] = []
        harness.subscribe(lambda event: events.append(copy.deepcopy(event)))
        task = asyncio.create_task(harness.prompt("current:" + "x" * 3400) if automatic else harness.compact())
        await asyncio.wait_for(active.wait(), 1)
        with pytest.raises(AgentHarnessError) as busy:
            await harness.compact()
        assert busy.value.code == "busy"
        await asyncio.wait_for(harness.abort(), 1)
        if automatic:
            assert (await asyncio.wait_for(task, 1))["stopReason"] == "aborted"
        else:
            with pytest.raises(AgentHarnessError):
                await asyncio.wait_for(task, 1)
        await asyncio.wait_for(harness.wait_for_idle(), 1)
        assert released.is_set()
    assert next(event for event in events if event["type"] == "compaction_end")["aborted"] is True
    assert is_summary(requests[-1])
    assert not [entry for entry in await session.get_entries() if entry["type"] == "compaction"]


async def test_disabling_automatic_compaction_still_enforces_model_input_budget(tmp_path: Path) -> None:
    session = await create_session(cwd=tmp_path, sessions_root="sessions")
    requests: list[dict[str, Any]] = []

    def respond(request: httpx.Request) -> httpx.Response:
        requests.append(json.loads(request.content))
        return httpx.Response(200, content=sse(chunk("Done.", finish="stop")))

    async with httpx.AsyncClient(transport=httpx.MockTransport(respond)) as client:
        harness = compaction_sdk(tmp_path, client, session=session, compaction_settings={"enabled": False})
        for _ in range(4):
            assert (await harness.prompt("x" * 3400))["stopReason"] == "stop"
        result = await harness.prompt("x" * 3400)
        assert result["stopReason"] == "error"
        assert "input budget" in result["errorMessage"]
    assert len(requests) == 4
    assert not [entry for entry in await session.get_entries() if entry["type"] == "compaction"]


async def test_large_recent_tool_result_keeps_its_batch_and_drops_old_history(tmp_path: Path) -> None:
    from aster_harness import AgentTool

    from .test_sdk_tools import call, tool_chunk

    session = await create_session(cwd=tmp_path, sessions_root="sessions")
    requests: list[dict[str, Any]] = []
    executed: list[str] = []

    async def execute(call_id, arguments, signal, on_update):
        executed.append(call_id)
        return {"content": [{"type": "text", "text": "r" * 12000}]}

    tool = AgentTool("fetch", "Fetch", "Fetch information", {"type": "object"}, execute)

    def respond(request: httpx.Request) -> httpx.Response:
        payload = json.loads(request.content)
        requests.append(payload)
        if is_summary(payload):
            body = sse(chunk("Checkpoint.", finish="stop"))
        elif payload["messages"][-1]["content"] == "Fetch":
            body = sse(tool_chunk(call(0, "{}", call_id="large", name="fetch"), finish="tool_calls"))
        else:
            body = sse(chunk("Done.", finish="stop"))
        return httpx.Response(200, content=body)

    async with httpx.AsyncClient(transport=httpx.MockTransport(respond)) as client:
        harness = compaction_sdk(tmp_path, client, session=session, tools=[tool])
        for _ in range(4):
            assert (await harness.prompt("old:" + "x" * 1000))["stopReason"] == "stop"
        result = await asyncio.wait_for(harness.prompt("Fetch"), 2)
        assert result["stopReason"] == "stop", result
        reopened = await open_session((await session.get_metadata())["path"])
        resumed = compaction_sdk(tmp_path, client, session=reopened, tools=[tool])
        assert (await resumed.prompt("Continue"))["stopReason"] == "stop"

    assert executed == ["large"]
    # The immediate continuation must consume the complete large batch. A new
    # prompt after reopen may compact that now-completed batch as a whole.
    messages = next(payload["messages"] for payload in requests if payload["messages"][-1]["role"] == "tool")
    assert all(not message["content"].startswith("old:") for message in messages)
    tool_message = next(message for message in messages if message.get("tool_calls"))
    assert tool_message["tool_calls"][0]["id"] == "large"
    assert next(message for message in messages if message["role"] == "tool") == {
        "role": "tool",
        "tool_call_id": "large",
        "content": "r" * 12000,
    }
    assert "Checkpoint." in requests[-1]["messages"][1]["content"]
