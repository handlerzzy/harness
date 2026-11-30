from __future__ import annotations

import copy
import json
import os
from pathlib import Path
from types import MappingProxyType
from typing import Any

import httpx
import pytest

from aster_harness import AgentTool, Models, TaskConfig, create_harness, start_task
from aster_harness._task_budget import TaskBudget, cache_statistics
from aster_harness._task_context import repository_instructions
from aster_harness.evaluation import evaluate
from aster_harness.harness.compaction import estimate_tokens
from aster_harness.harness.session import InMemorySessionStorage, Session
from aster_harness.repository_task import _archive_source

from .test_sdk import chunk, sse
from .test_sdk_tools import call, tool_chunk


def harness(tmp_path: Path, client: httpx.AsyncClient, **options: Any):
    return create_harness(
        api_key="test-secret",
        base_url=options.pop("base_url", "https://api.deepseek.com/v1"),
        model_id="deepseek-flash",
        context_window=8192,
        max_tokens=256,
        cwd=tmp_path,
        http_client=client,
        **options,
    )


@pytest.mark.parametrize(
    "level,effort",
    [
        ("off", None),
        ("minimal", "low"),
        ("low", "low"),
        ("medium", "high"),
        ("high", "high"),
        ("xhigh", "high"),
        ("max", "max"),
    ],
)
async def test_deepseek_thinking_reaches_http(tmp_path: Path, level: str, effort: str | None) -> None:
    requests = []

    def respond(request: httpx.Request) -> httpx.Response:
        requests.append(json.loads(request.content))
        return httpx.Response(200, content=sse(chunk("done", finish="stop")))

    async with httpx.AsyncClient(transport=httpx.MockTransport(respond)) as client:
        result = await harness(tmp_path, client, thinking_level=level).prompt("work")
    payload = requests[0]
    assert payload["max_tokens"] == 256 and "max_completion_tokens" not in payload
    assert payload["thinking"] == {"type": "enabled" if effort else "disabled"}
    assert payload.get("reasoning_effort") == effort
    assert result["durationMs"] >= result["timeToFirstTokenMs"] >= 0


@pytest.mark.parametrize("level", ["off", "high"])
async def test_thinking_setting_survives_tool_turns_and_new_prompts(tmp_path: Path, level: str) -> None:
    requests = []
    executions = []

    async def execute(_id, args, _signal, _update):
        executions.append(args)
        return {"content": [{"type": "text", "text": "recorded"}]}

    tool = AgentTool("record", "Record", "Record", {"type": "object"}, execute)

    def respond(request: httpx.Request) -> httpx.Response:
        requests.append(json.loads(request.content))
        if len(requests) <= 2:
            body = sse(tool_chunk(call(0, "{}", call_id=f"t{len(requests)}", name="record"), finish="tool_calls"))
        else:
            body = sse(chunk("done", finish="stop"))
        return httpx.Response(200, content=body)

    async with httpx.AsyncClient(transport=httpx.MockTransport(respond)) as client:
        instance = harness(tmp_path, client, tools=[tool], thinking_level=level)
        await instance.prompt("record twice")
        await instance.prompt("continue")
    assert executions == [{}, {}]
    assert len(requests) == 4
    assert [payload.get("thinking") for payload in requests] == [
        {"type": "disabled" if level == "off" else "enabled"}
    ] * 4
    assert [payload.get("reasoning_effort") for payload in requests] == [None if level == "off" else "high"] * 4


@pytest.mark.parametrize(
    "url,provider,deepseek",
    [
        ("https://api.deepseek.com.evil.invalid/v1", "openai-compatible", False),
        ("https://gateway.example/v1", "openai-compatible", False),
        ("https://gateway.example/v1", "deepseek", True),
    ],
)
async def test_gateway_capability_is_explicit(tmp_path: Path, url: str, provider: str, deepseek: bool) -> None:
    requests = []

    def respond(request: httpx.Request) -> httpx.Response:
        requests.append(json.loads(request.content))
        return httpx.Response(200, content=sse(chunk("done", finish="stop")))

    async with httpx.AsyncClient(transport=httpx.MockTransport(respond)) as client:
        await harness(tmp_path, client, base_url=url, provider=provider, thinking_level="high").prompt("work")
    assert ("thinking" in requests[0]) is deepseek
    assert ("max_tokens" in requests[0]) is deepseek


@pytest.mark.parametrize(
    "extra,expected",
    [
        ({"prompt_cache_hit_tokens": 8000, "prompt_cache_miss_tokens": 2000}, {"input": 2000, "cacheRead": 8000}),
        ({"prompt_tokens_details": {"cached_tokens": 8000}}, {"input": 2000, "cacheRead": 8000}),
        (
            {"prompt_tokens_details": {"cached_tokens": 8000}, "prompt_cache_hit_tokens": 8000},
            {"input": 2000, "cacheRead": 8000},
        ),
        ({"prompt_cache_hit_tokens": 0}, {"input": 10000, "cacheRead": 0}),
        ({}, {"input": 10000}),
        ({"prompt_cache_hit_tokens": 10001}, {"input": 10000}),
        ({"prompt_cache_hit_tokens": -1}, {"input": 10000}),
    ],
)
async def test_cache_usage_normalizes_once_at_http(extra: dict[str, Any], expected: dict[str, int]) -> None:
    usage = {"prompt_tokens": 10000, "completion_tokens": 200, "total_tokens": 10200, **extra}
    async with httpx.AsyncClient(
        transport=httpx.MockTransport(
            lambda _: httpx.Response(200, content=sse(chunk("done", finish="stop", usage=usage)))
        )
    ) as client:
        result = await Models(api_key="test", http_client=client).complete_simple(
            {"id": "model", "baseUrl": "https://api.deepseek.com", "maxTokens": 256}, {"messages": []}
        )
    assert result["usage"] == {**expected, "output": 200, "totalTokens": 10200}


async def test_reasoning_and_raw_arguments_survive_session_reconstruction(tmp_path: Path) -> None:
    raw = '{\n  "value" : "世界"\n}'
    requests = []
    executions = []

    async def execute(_id, args, _signal, _update):
        executions.append(args)
        return {"content": [{"type": "text", "text": "recorded"}]}

    tool = AgentTool(
        "record", "Record", "Record", {"type": "object", "properties": {"value": {"type": "string"}}}, execute
    )

    def respond(request: httpx.Request) -> httpx.Response:
        requests.append(json.loads(request.content))
        if len(requests) == 1:
            body = sse(
                {"choices": [{"delta": {"reasoning_content": "use tool"}}]},
                tool_chunk(call(0, raw, call_id="t", name="record"), finish="tool_calls"),
            )
        else:
            body = sse({"choices": [{"delta": {"reasoning_content": "finished"}}]}, chunk("done", finish="stop"))
        return httpx.Response(200, content=body)

    async with httpx.AsyncClient(transport=httpx.MockTransport(respond)) as client:
        session = Session(InMemorySessionStorage())
        instance = harness(tmp_path, client, tools=[tool], thinking_level="high", session=session)
        await instance.prompt("record")
        entries = json.loads(json.dumps(await session.get_entries()))
        restored = harness(
            tmp_path,
            client,
            tools=[tool],
            thinking_level="high",
            session=Session(InMemorySessionStorage(entries=entries)),
        )
        await restored.prompt("continue")
    assert executions == [{"value": "世界"}]
    replayed = [m for m in requests[-1]["messages"] if m["role"] == "assistant"]
    assert replayed[0]["tool_calls"][0]["function"]["arguments"] == raw
    assert [m["reasoning_content"] for m in replayed] == ["use tool", "finished"]
    assert requests[-1]["messages"][: len(requests[1]["messages"])] == requests[1]["messages"]


@pytest.mark.parametrize("readonly_skills", [False, True])
async def test_coding_prompt_and_schema_are_stable_across_catalog_order(tmp_path: Path, readonly_skills: bool) -> None:
    def tool(name: str, properties: dict[str, Any]) -> AgentTool:
        return AgentTool(name, name, name, {"type": "object", "properties": properties}, lambda *_: {"content": []})

    requests = []

    def respond(request: httpx.Request) -> httpx.Response:
        requests.append(json.loads(request.content))
        return httpx.Response(200, content=sse(chunk("done", finish="stop")))

    skills = [
        {
            "name": "inspect",
            "description": "Inspect",
            "filePath": "/workspace/skills/inspect/SKILL.md",
            "content": "SECRET_SKILL_BODY",
        }
    ]
    configured_skills = [MappingProxyType(skill) for skill in skills] if readonly_skills else skills
    first = tool("read", {"path": {"type": "string"}, "offset": {"type": "integer"}})
    second = tool("read", {"offset": {"type": "integer"}, "path": {"type": "string"}})
    async with httpx.AsyncClient(transport=httpx.MockTransport(respond)) as client:
        await harness(
            tmp_path, client, tools=[tool("write", {}), first], skills=configured_skills, coding_prompt=True
        ).prompt("same")
        await harness(
            tmp_path, client, tools=[second, tool("write", {})], skills=configured_skills, coding_prompt=True
        ).prompt("same")
    assert requests[0] == requests[1]
    prompt = requests[0]["messages"][0]["content"]
    assert "AGENTS.md" in prompt and "<available_skills>" in prompt
    assert "<name>inspect</name>" in prompt
    assert "<description>Inspect</description>" in prompt
    assert "<location>/workspace/skills/inspect/SKILL.md</location>" in prompt
    assert "SECRET_SKILL_BODY" not in prompt


async def test_two_compactions_reuse_prefix_and_keep_original_evidence(tmp_path: Path) -> None:
    requests = []

    def respond(request: httpx.Request) -> httpx.Response:
        payload = json.loads(request.content)
        requests.append(payload)
        text = (
            "Goal: repair. Evidence: evidence_ref=abc; unresolved: test failure."
            if payload.get("tool_choice") == "none"
            else "continue"
        )
        return httpx.Response(
            200,
            content=sse(
                chunk(
                    text,
                    finish="stop",
                    usage={"prompt_tokens": 100, "completion_tokens": 10, "prompt_cache_hit_tokens": 80},
                )
            ),
        )

    async with httpx.AsyncClient(transport=httpx.MockTransport(respond)) as client:
        session = Session(InMemorySessionStorage())
        await session.append_custom_message_entry(
            "repository_instructions", "ROOT_RULE: always preserve public names.", False
        )
        instance = harness(
            tmp_path,
            client,
            session=session,
            builtin_tools=True,
            compaction_settings={"reserveTokens": 1024, "keepRecentTokens": 40},
        )
        await instance.prompt("original goal: " + "x" * 4000)
        await instance.prompt("progress: " + "y" * 4000)
        await instance.prompt("recent: " + "z" * 200)
        original_request = copy.deepcopy(requests[-1])
        first = await instance.compact()
        summary_request = requests[-1]
        assert summary_request["messages"][0] == original_request["messages"][0]
        assert summary_request["tools"] == original_request["tools"]
        n = len(summary_request["messages"]) - 2  # exclude system and final summary instruction
        assert summary_request["messages"][1:-1] == original_request["messages"][1 : 1 + n]
        assert "original goal" in json.dumps(summary_request["messages"][1:])
        assert first["details"]["summaryStrategy"] == "prefix"
        assert first["details"]["summaryUsage"]["cacheRead"] == 80
        restored = Session(InMemorySessionStorage(entries=json.loads(json.dumps(await session.get_entries()))))
        instance = harness(
            tmp_path,
            client,
            builtin_tools=True,
            session=restored,
            compaction_settings={"reserveTokens": 1024, "keepRecentTokens": 40},
        )
        await instance.prompt("later work: " + "w" * 4000)
        await instance.prompt("new recent: " + "v" * 200)
        second = await instance.compact()
        assert second["details"]["summaryStrategy"] == "prefix"
        assert "ROOT_RULE" in requests[-1]["messages"][1]["content"]
        assert "evidence_ref=abc" in requests[-1]["messages"][2]["content"]
        context = await restored.build_context()
        assert context["messages"][0]["customType"] == "repository_instructions"
        assert context["messages"][1]["summary"].startswith("Goal: repair")
        assert "original goal" in json.dumps(await restored.get_entries())
        assert "original goal" not in json.dumps(context["messages"])


@pytest.mark.parametrize("failure", ["length", "tool_calls", "no_shrink"])
async def test_bad_summary_never_commits_or_executes_tools(tmp_path: Path, failure: str) -> None:
    executed = []

    def execute(*_):
        executed.append(True)
        return {"content": []}

    tool = AgentTool("record", "record", "record", {"type": "object"}, execute)

    def respond(request: httpx.Request) -> httpx.Response:
        payload = json.loads(request.content)
        if payload.get("tool_choice") != "none":
            return httpx.Response(200, content=sse(chunk("done", finish="stop")))
        if failure == "tool_calls":
            body = sse(tool_chunk(call(0, "{}", call_id="bad", name="record"), finish="tool_calls"))
        else:
            body = sse(
                chunk(
                    "x" * 15000 if failure == "no_shrink" else "partial",
                    finish="stop" if failure == "no_shrink" else "length",
                )
            )
        return httpx.Response(200, content=body)

    async with httpx.AsyncClient(transport=httpx.MockTransport(respond)) as client:
        session = Session(InMemorySessionStorage())
        instance = harness(
            tmp_path,
            client,
            session=session,
            tools=[tool],
            compaction_settings={"reserveTokens": 1024, "keepRecentTokens": 40},
        )
        await instance.prompt("old: " + "x" * 4000)
        await instance.prompt("recent: " + "y" * 200)
        with pytest.raises(Exception, match=r"Summarization failed|did not reduce"):
            await instance.compact()
    assert not executed
    assert not [entry for entry in await session.get_entries() if entry["type"] == "compaction"]


def test_budget_tracks_cache_coverage_and_both_output_fields() -> None:
    budget = TaskBudget(10, 100000, 8192, lambda: pytest.fail("unexpected exhaustion"), lambda: None)
    for field, usage in [
        ("max_tokens", {"input": 2, "cacheRead": 8, "output": 1}),
        ("max_completion_tokens", {"input": 900, "cacheRead": 100, "output": 1}),
        ("max_tokens", {"input": 20, "output": 1}),
    ]:
        payload = {field: 100, "messages": []}
        budget.settle(budget.reserve(payload), usage)
        assert 1 <= payload[field] <= 100
    stats = cache_statistics(budget.snapshot())
    assert stats["hit_ratio"] == pytest.approx(108 / 1010)
    assert stats["unreported_attempts"] == 1 and stats["reported_attempts"] == 2
    assert stats["known_input_without_cache_usage"] == 20
    assert budget.snapshot()["known_input_tokens"] == 1030


@pytest.mark.parametrize("transform", [False, True])
async def test_automatic_compaction_checks_actual_projected_prefix(tmp_path: Path, transform: bool) -> None:
    requests = []

    def respond(request: httpx.Request) -> httpx.Response:
        payload = json.loads(request.content)
        requests.append(payload)
        return httpx.Response(200, content=sse(chunk("Checkpoint.", finish="stop")))

    async with httpx.AsyncClient(transport=httpx.MockTransport(respond)) as client:
        instance = harness(tmp_path, client, compaction_settings={"reserveTokens": 7000, "keepRecentTokens": 40})
        if transform:
            instance.on(
                "context", lambda event: {"messages": [{"role": "user", "content": "hook context"}, *event["messages"]]}
            )
        assert (await instance.prompt("old: " + "x" * 4000))["stopReason"] == "stop"
        assert (await instance.prompt("new: " + "y" * 4000))["stopReason"] == "stop"
    summaries = [
        p
        for p in requests
        if p.get("tool_choice") == "none"
        or p["messages"][0]["content"].startswith("You are a context summarization assistant.")
    ]
    assert len(summaries) == 1
    assert (summaries[0].get("tool_choice") == "none") is not transform


async def test_read_page_returns_middle_of_file_through_sdk(tmp_path: Path) -> None:
    (tmp_path / "large.txt").write_text("".join(f"line {i}\n" for i in range(1, 5001)))
    requests = []

    def respond(request: httpx.Request) -> httpx.Response:
        requests.append(json.loads(request.content))
        if len(requests) == 1:
            body = sse(
                tool_chunk(
                    call(0, json.dumps({"path": "large.txt", "offset": 2500, "limit": 3}), call_id="page", name="read"),
                    finish="tool_calls",
                )
            )
        else:
            body = sse(chunk("done", finish="stop"))
        return httpx.Response(200, content=body)

    async with httpx.AsyncClient(transport=httpx.MockTransport(respond)) as client:
        result = await harness(tmp_path, client, builtin_tools=True).prompt("read a page")
    assert result["stopReason"] == "stop"
    content = requests[1]["messages"][-1]["content"]
    assert content.startswith("line 2500\nline 2501\nline 2502\n")
    assert "offset=2503" in content and "line 4999" not in content


@pytest.mark.parametrize("allow", [False, True])
async def test_task_bootstrap_instructions_honor_read_policy(tmp_path: Path, allow: bool) -> None:
    image = os.environ.get("TASK_DOCKER_IMAGE")
    if not image:
        pytest.skip("TASK_DOCKER_IMAGE required")
    source = tmp_path / "repo"
    source.mkdir()
    (source / "AGENTS.md").write_text("ROOT_RULE: verify the change.\n")
    requests = []
    approvals = []

    async def approve(request):
        approvals.append(request)
        return allow

    def respond(request: httpx.Request) -> httpx.Response:
        requests.append(json.loads(request.content))
        return httpx.Response(
            200,
            content=sse(
                chunk(
                    "done",
                    finish="stop",
                    usage={"prompt_tokens": 100, "completion_tokens": 2, "prompt_cache_hit_tokens": 80},
                )
            ),
        )

    async with httpx.AsyncClient(transport=httpx.MockTransport(respond)) as client:
        task = await start_task(
            TaskConfig(
                repository=source,
                storage_dir=tmp_path / "out",
                image=image,
                goal="inspect",
                api_key="test-secret",
                base_url="https://api.deepseek.com",
                model_id="deepseek-flash",
                context_window=8192,
                max_tokens=256,
                http_client=client,
                policy="interactive",
                approval_tools=("read",),
                approval_handler=approve,
            )
        )
        result = await task.result()
    assert len(approvals) == 1 and approvals[0]["tool_name"] == "read"
    if allow:
        assert result.reason == "completed", result.error
        assert requests[0]["thinking"] == {"type": "enabled"}
        assert "ROOT_RULE" not in requests[0]["messages"][0]["content"]
        assert "ROOT_RULE" in requests[0]["messages"][1]["content"]
        assert result.budget["cache_read_tokens"] == 80
    else:
        assert result.reason == "failed"
        assert not requests


def test_repository_instruction_budget_and_no_link_resolution(tmp_path: Path) -> None:
    source = tmp_path / "repo"
    source.mkdir()
    rules = source / "AGENTS.md"
    rules.write_text("rule " * 1000)
    loaded = repository_instructions(_archive_source(source, 10000), 100)
    assert loaded is not None
    content, details = loaded
    assert details["included_bytes"] == 100 and details["truncated"] is True
    assert "Read the remaining" in content
    rules.unlink()
    outside = tmp_path / "private-rules"
    outside.write_text("outside sentinel")
    rules.symlink_to(outside)
    assert repository_instructions(_archive_source(source, 10000), 100) is None


async def test_modified_arguments_override_old_raw_json() -> None:
    requests = []
    raw = '{"flag": true}'
    message = {
        "role": "assistant",
        "content": [{"type": "toolCall", "id": "t", "name": "record", "arguments": {"flag": 1}, "argumentsJson": raw}],
    }

    def respond(request: httpx.Request) -> httpx.Response:
        requests.append(json.loads(request.content))
        return httpx.Response(200, content=sse(chunk("done", finish="stop")))

    async with httpx.AsyncClient(transport=httpx.MockTransport(respond)) as client:
        await Models(api_key="test", http_client=client).complete_simple(
            {"id": "model", "baseUrl": "https://api.deepseek.com", "maxTokens": 128}, {"messages": [message]}
        )
    arguments = requests[0]["messages"][0]["tool_calls"][0]["function"]["arguments"]
    assert json.loads(arguments) == {"flag": 1} and "true" not in arguments
    # Whitespace retained for cache stability must also count toward context.
    verbose = copy.deepcopy(message)
    verbose["content"][0]["argumentsJson"] = '{"flag":' + " " * 8000 + "1}"
    assert estimate_tokens(verbose) > 2000


@pytest.mark.parametrize("cache_price,expected", [(None, 216 / 1_000_000), (0.1, 64 / 1_000_000)])
async def test_evaluation_reports_cache_coverage_and_configured_cost(
    tmp_path: Path, cache_price: float | None, expected: float
) -> None:
    image = os.environ.get("TASK_DOCKER_IMAGE")
    if not image:
        pytest.skip("TASK_DOCKER_IMAGE required")
    source = tmp_path / "repo"
    source.mkdir()
    async with httpx.AsyncClient(
        transport=httpx.MockTransport(
            lambda _: httpx.Response(
                200,
                content=sse(
                    chunk(
                        "done",
                        finish="stop",
                        usage={"prompt_tokens": 100, "completion_tokens": 2, "prompt_cache_hit_tokens": 80},
                    )
                ),
            )
        )
    ) as client:
        report = await evaluate(
            TaskConfig(
                repository=source,
                storage_dir=tmp_path / "out",
                image=image,
                goal="inspect",
                api_key="test-secret",
                base_url="https://api.deepseek.com",
                model_id="deepseek-flash",
                context_window=8192,
                max_tokens=256,
                http_client=client,
            ),
            rule="{}",
            mode="script",
            input_price_per_million=2,
            output_price_per_million=8,
            cached_input_price_per_million=cache_price,
            currency="TEST",
        )
    assert report["cache"]["hit_ratio"] == 0.8
    assert report["cache"]["reported_attempts"] == 1 and report["cache"]["unreported_attempts"] == 0
    assert report["estimated_cost"] == pytest.approx(expected)
    assert report["pricing"]["cached_input_per_million"] == cache_price
    assert report["limits"]["thinking_level"] == "high"
