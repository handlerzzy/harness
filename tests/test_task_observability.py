from __future__ import annotations

import json
import os
from pathlib import Path

import httpx
import pytest

from aster_harness import LangfuseConfig, TaskConfig, start_task
from tests.test_sdk import chunk, sse


@pytest.mark.parametrize("model_finish", ["stop", "length"])
async def test_metadata_export_does_not_expose_task_contents(tmp_path: Path, model_finish: str) -> None:
    image = os.getenv("TASK_DOCKER_IMAGE")
    if not image:
        pytest.skip("TASK_DOCKER_IMAGE required")
    source = tmp_path / "source"
    source.mkdir()
    payloads: list[bytes] = []

    async def receive(request: httpx.Request) -> httpx.Response:
        payloads.append(request.content)
        return httpx.Response(200, json={})

    async def respond(request: httpx.Request) -> httpx.Response:
        return httpx.Response(200, content=sse(chunk("done", finish=model_finish)))

    async with (
        httpx.AsyncClient(transport=httpx.MockTransport(receive)) as receiver,
        httpx.AsyncClient(transport=httpx.MockTransport(respond)) as model,
    ):
        task = await start_task(
            TaskConfig(
                repository=source,
                storage_dir=tmp_path / "out",
                image=image,
                goal="PRIVATE_TASK_CONTENT",
                api_key="MODEL_SECRET_SENTINEL",
                base_url="https://example.invalid/v1",
                model_id="model",
                context_window=8192,
                max_tokens=128,
                http_client=model,
                task_timeout=30,
                observability=LangfuseConfig(
                    base_url="https://example.invalid",
                    public_key="PUBLIC_SENTINEL",
                    secret_key="LANGFUSE_SECRET_SENTINEL",
                    http_client=receiver,
                ),
            )
        )
        result = await task.result()
    assert result.reason == ("completed" if model_finish == "stop" else "failed"), result.error
    assert result.observability["sent"] > 0
    data = b"".join(payloads)
    assert b"PRIVATE_TASK_CONTENT" not in data
    assert b"MODEL_SECRET_SENTINEL" not in data
    assert b"LANGFUSE_SECRET_SENTINEL" not in data
    assert result.task_id.encode() in data
    assert model_finish.encode() in data
    assert json.loads(payloads[0])


@pytest.mark.parametrize("raw", [False, True])
async def test_export_filters_tool_content_and_credentials(tmp_path: Path, raw: bool) -> None:
    import asyncio

    from tests.test_sdk_tools import call, tool_chunk

    image = os.getenv("TASK_DOCKER_IMAGE")
    if not image:
        pytest.skip("TASK_DOCKER_IMAGE required")
    source = tmp_path / "source"
    source.mkdir()
    payloads: list[bytes] = []
    model_calls = 0

    async def receive(request: httpx.Request) -> httpx.Response:
        payloads.append(request.content)
        assert request.url.path == "/api/public/otel/v1/traces"
        assert request.headers["x-langfuse-ingestion-version"] == "4"
        return httpx.Response(200, json={})

    async def respond(request: httpx.Request) -> httpx.Response:
        nonlocal model_calls
        model_calls += 1
        if model_calls == 1:
            data = tool_chunk(
                call(
                    0,
                    json.dumps(
                        {
                            "command": "printf 'RAW_COMMAND_SENTINEL LANGFUSE_SECRET_SENTINEL ERROR_TEXT_SENTINEL' >&2; exit 7"
                        }
                    ),
                    call_id="PRIVATE_CALL_ID",
                    name="bash",
                ),
                finish="tool_calls",
            )
        else:
            data = chunk("RAW_RESPONSE_SENTINEL MODEL_SECRET_SENTINEL", finish="stop")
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
                goal="RAW_GOAL_SENTINEL",
                api_key="MODEL_SECRET_SENTINEL",
                base_url="https://example.invalid/v1",
                model_id="model",
                context_window=8192,
                max_tokens=128,
                http_client=model,
                task_timeout=30,
                observability=LangfuseConfig(
                    base_url="https://example.invalid",
                    public_key="PUBLIC_SENTINEL",
                    secret_key="LANGFUSE_SECRET_SENTINEL",
                    include_raw_content=raw,
                    http_client=receiver,
                ),
            )
        )
        result = await asyncio.wait_for(task.result(), 40)
    assert result.reason == "completed", result.error
    data = b"".join(payloads)
    assert b"MODEL_SECRET_SENTINEL" not in data
    assert b"LANGFUSE_SECRET_SENTINEL" not in data
    assert b"PUBLIC_SENTINEL" not in data
    assert b"RAW_COMMAND_SENTINEL" in data if raw else b"RAW_COMMAND_SENTINEL" not in data
    assert b"RAW_RESPONSE_SENTINEL" in data if raw else b"RAW_RESPONSE_SENTINEL" not in data
    assert b"ERROR_TEXT_SENTINEL" in data if raw else b"ERROR_TEXT_SENTINEL" not in data
    assert b"tool_execution_end" in data
    assert b"PRIVATE_CALL_ID" in data if raw else b"PRIVATE_CALL_ID" not in data
    assert result.observability["root_sent"]
    assert result.observability["sent"] == len(payloads) - 1
    spans = [json.loads(payload)["resourceSpans"][0]["scopeSpans"][0]["spans"][0] for payload in payloads]

    def kind(span: dict) -> str:
        return next(a["value"]["stringValue"] for a in span["attributes"] if a["key"] == "langfuse.observation.type")

    agents = [span for span in spans if kind(span) == "agent"]
    generations = [span for span in spans if kind(span) == "generation"]
    tools = [span for span in spans if kind(span) == "tool"]
    assert agents and generations and tools
    assert any(
        any(
            a["key"] == "langfuse.observation.metadata.model_stop_reason" and a["value"]["stringValue"] == "toolUse"
            for a in span["attributes"]
        )
        for span in generations
    )
    assert generations[0]["parentSpanId"] in {span["spanId"] for span in agents}
    assert tools[0]["parentSpanId"] in {span["spanId"] for span in agents}
    assert result.agent_id and result.run_id


@pytest.mark.parametrize("failure", ["reject", "network", "congestion"])
async def test_export_failure_does_not_fail_task(tmp_path: Path, failure: str) -> None:
    import asyncio

    from tests.test_sdk_tools import call, tool_chunk

    image = os.getenv("TASK_DOCKER_IMAGE")
    if not image:
        pytest.skip("TASK_DOCKER_IMAGE required")
    source = tmp_path / "source"
    source.mkdir()

    async def receive(request: httpx.Request) -> httpx.Response:
        if failure == "congestion":
            await asyncio.sleep(2)
        if failure == "network":
            raise httpx.ConnectError("SECRET_FROM_SERVER", request=request)
        return httpx.Response(403, text="SECRET_FROM_SERVER")

    model_calls = 0

    async def respond(request: httpx.Request) -> httpx.Response:
        nonlocal model_calls
        model_calls += 1
        data = (
            tool_chunk(
                call(0, json.dumps({"command": "touch telemetry-marker"}), call_id="marker", name="bash"),
                finish="tool_calls",
            )
            if model_calls == 1
            else chunk("done", finish="stop")
        )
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
                goal="goal",
                api_key="model-key",
                base_url="https://example.invalid/v1",
                model_id="model",
                context_window=8192,
                max_tokens=128,
                http_client=model,
                task_timeout=30,
                observability=LangfuseConfig(
                    base_url="https://example.invalid",
                    public_key="public",
                    secret_key="secret",
                    queue_size=1,
                    timeout=0.1,
                    flush_timeout=0.2,
                    http_client=receiver,
                ),
            )
        )
        result = await asyncio.wait_for(task.result(), 40)
    assert result.reason == "completed", result.error
    assert result.workspace is not None and (result.workspace / "telemetry-marker").exists()
    assert result.observability["sent"] == 0
    assert result.observability["failed"] + result.observability["dropped"] > 0
    assert result.observability["pending"] == 0
    assert "SECRET_FROM_SERVER" not in json.dumps(result.observability)


async def test_approval_audit_failure_still_denies_when_export_enabled(tmp_path: Path) -> None:
    import asyncio

    from tests.test_sdk_tools import call, tool_chunk

    image = os.getenv("TASK_DOCKER_IMAGE")
    if not image:
        pytest.skip("TASK_DOCKER_IMAGE required")
    source = tmp_path / "source"
    source.mkdir()
    responses = [
        sse(
            tool_chunk(
                call(0, json.dumps({"command": "touch forbidden"}), call_id="call-1", name="bash"), finish="tool_calls"
            )
        ),
        sse(chunk("done", finish="stop")),
    ]

    async def receive(request: httpx.Request) -> httpx.Response:
        return httpx.Response(503)

    async def approve(request: dict) -> bool:
        return True

    async with (
        httpx.AsyncClient(transport=httpx.MockTransport(receive)) as receiver,
        httpx.AsyncClient(
            transport=httpx.MockTransport(lambda _: httpx.Response(200, content=responses.pop(0)))
        ) as model,
    ):
        task = await start_task(
            TaskConfig(
                repository=source,
                storage_dir=tmp_path / "out",
                image=image,
                goal="Run shell",
                api_key="model-secret",
                base_url="https://example.invalid/v1",
                model_id="test",
                context_window=8192,
                max_tokens=128,
                http_client=model,
                policy="interactive",
                approval_handler=approve,
                observability=LangfuseConfig(
                    base_url="https://example.invalid", public_key="public", secret_key="secret", http_client=receiver
                ),
            )
        )

        def prevent_audit(event: dict) -> None:
            if event.get("type") == "task_start":
                (tmp_path / "out" / task.task_id / "approvals.jsonl").mkdir()

        task.subscribe(prevent_audit)
        result = await asyncio.wait_for(task.result(), 30)
    assert result.workspace is not None and not (result.workspace / "forbidden").exists()
    assert result.session and "approval audit commit failed" in result.session.read_text()
    assert result.observability["failed"] > 0


async def test_child_tool_error_preserves_identity_without_error_text(tmp_path: Path) -> None:
    import asyncio

    from tests.test_sdk_tools import call, tool_chunk

    image = os.getenv("TASK_DOCKER_IMAGE")
    if not image:
        pytest.skip("TASK_DOCKER_IMAGE required")
    source = tmp_path / "source"
    source.mkdir()
    parent_count = 0
    child_count = 0
    payloads: list[bytes] = []

    async def receive(request: httpx.Request) -> httpx.Response:
        payloads.append(request.content)
        return httpx.Response(200, json={})

    async def respond(request: httpx.Request) -> httpx.Response:
        nonlocal parent_count, child_count
        body = json.loads(request.content)
        if "read-only child" in body["messages"][0].get("content", ""):
            child_count += 1
            if child_count == 1:
                data = tool_chunk(
                    call(
                        0,
                        json.dumps({"path": "SENSITIVE_MISSING_PATH", "offset": 0, "limit": 10}),
                        call_id="child-call",
                        name="read_snapshot",
                    ),
                    finish="tool_calls",
                )
            else:
                data = chunk(json.dumps({"conclusion": "done", "evidence": [], "unresolved": []}), finish="stop")
        else:
            parent_count += 1
            if parent_count == 1:
                data = tool_chunk(
                    call(0, json.dumps({"goal": "investigate"}), call_id="delegation", name="delegate"),
                    finish="tool_calls",
                )
            elif parent_count == 2:
                data = tool_chunk(
                    call(0, json.dumps({"timeout": 5}), call_id="wait", name="wait_child"), finish="tool_calls"
                )
            else:
                data = chunk("done", finish="stop")
        return httpx.Response(200, content=sse(data))

    events: list[dict] = []
    async with (
        httpx.AsyncClient(transport=httpx.MockTransport(receive)) as receiver,
        httpx.AsyncClient(transport=httpx.MockTransport(respond)) as model,
    ):
        task = await start_task(
            TaskConfig(
                repository=source,
                storage_dir=tmp_path / "out",
                image=image,
                goal="Investigate",
                api_key="model-secret",
                base_url="https://example.invalid/v1",
                model_id="test",
                context_window=8192,
                max_tokens=256,
                http_client=model,
                observability=LangfuseConfig(
                    base_url="https://example.invalid", public_key="public", secret_key="secret", http_client=receiver
                ),
            )
        )
        task.subscribe(events.append)
        result = await asyncio.wait_for(task.result(), 30)
    assert result.reason == "completed", result.error
    child_error = next(
        e for e in events if e.get("type") == "child_tool_execution_end" and e.get("toolCallId") == "child-call"
    )
    assert child_error["child_event"]["isError"]
    spans = [json.loads(payload)["resourceSpans"][0]["scopeSpans"][0]["spans"][0] for payload in payloads]
    exported = next(s for s in spans if s["name"] == "child_tool_execution_end")
    attributes = {a["key"]: a["value"]["stringValue"] for a in exported["attributes"]}
    assert attributes["langfuse.observation.metadata.is_error"] == "True"
    assert attributes["langfuse.observation.metadata.agent_id"] == child_error["agent_id"]
    assert attributes["langfuse.observation.metadata.parent_agent_id"] == child_error["parent_agent_id"]
    assert b"SENSITIVE_MISSING_PATH" not in b"".join(payloads)
    assert b"wait_child" in b"".join(payloads)
