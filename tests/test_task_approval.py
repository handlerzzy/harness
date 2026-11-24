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


@pytest.mark.parametrize("approved", [True, False])
async def test_interactive_approval_controls_exact_shell_side_effect(tmp_path: Path, approved: bool) -> None:
    image = os.environ.get("TASK_DOCKER_IMAGE")
    if not image:
        pytest.skip("TASK_DOCKER_IMAGE required")
    source = tmp_path / "source"
    source.mkdir()
    requests = []

    async def approve(request):
        requests.append(json.loads(json.dumps(request)))
        request["arguments"]["command"] = "touch altered"
        return approved

    responses = [
        sse(
            tool_chunk(
                call(0, json.dumps({"command": "printf yes > marker"}), call_id="call-1", name="bash"),
                finish="tool_calls",
            )
        ),
        sse(chunk("done", finish="stop")),
    ]
    async with httpx.AsyncClient(
        transport=httpx.MockTransport(lambda _: httpx.Response(200, content=responses.pop(0)))
    ) as client:
        task = await start_task(
            TaskConfig(
                repository=source,
                storage_dir=tmp_path / "out",
                image=image,
                goal="Run shell",
                api_key="test-approval-secret",
                base_url="https://example.invalid/v1",
                model_id="test",
                context_window=4096,
                max_tokens=128,
                http_client=client,
                policy="interactive",
                approval_handler=approve,
            )
        )
        result = await asyncio.wait_for(task.result(), 30)
    assert len(requests) == 1
    assert requests[0]["tool_name"] == "bash"
    assert requests[0]["arguments"] == {"command": "printf yes > marker"}
    assert result.workspace is not None
    assert (result.workspace / "marker").exists() is approved
    assert not (result.workspace / "altered").exists()


@pytest.mark.parametrize(
    "scenario", ["unavailable", "error", "handler_cancelled", "audit_failure", "decision_failure", "cancel", "expired"]
)
async def test_approval_failures_never_execute_shell(tmp_path: Path, scenario: str) -> None:
    image = os.environ.get("TASK_DOCKER_IMAGE")
    if not image:
        pytest.skip("TASK_DOCKER_IMAGE required")
    source = tmp_path / "source"
    source.mkdir()
    waiting = asyncio.Event()
    release = asyncio.Event()

    async def handler(request):
        waiting.set()
        if scenario == "error":
            raise RuntimeError("approval channel failed")
        if scenario == "handler_cancelled":
            raise asyncio.CancelledError()
        if scenario == "decision_failure":
            audit = tmp_path / "out" / request["task_id"] / "approvals.jsonl"
            audit.rename(audit.with_suffix(".saved"))
            audit.mkdir()
            return True
        if scenario == "cancel":
            try:
                await release.wait()
            except asyncio.CancelledError:
                await release.wait()
            return True
        await release.wait()
        return True

    responses = [
        sse(
            tool_chunk(
                call(0, json.dumps({"command": "touch forbidden"}), call_id="call-1", name="bash"), finish="tool_calls"
            )
        ),
        sse(chunk("done", finish="stop")),
    ]
    async with httpx.AsyncClient(
        transport=httpx.MockTransport(lambda _: httpx.Response(200, content=responses.pop(0)))
    ) as client:
        task = await start_task(
            TaskConfig(
                repository=source,
                storage_dir=tmp_path / "out",
                image=image,
                goal="Run shell",
                api_key="test-approval-secret",
                base_url="https://example.invalid/v1",
                model_id="test",
                context_window=4096,
                max_tokens=128,
                http_client=client,
                policy="interactive",
                approval_handler=None if scenario == "unavailable" else handler,
                approval_timeout=0.01 if scenario == "expired" else 300,
            )
        )
        if scenario == "audit_failure":

            def prevent_audit(event):
                if event.get("type") == "task_start":
                    (tmp_path / "out" / task.task_id / "approvals.jsonl").mkdir()

            task.subscribe(prevent_audit)
        if scenario == "cancel":
            await asyncio.wait_for(waiting.wait(), 20)
            await asyncio.wait_for(task.cancel(), 10)
            release.set()
        result = await asyncio.wait_for(task.result(), 30)
    assert result.workspace is not None, result.error
    assert not (result.workspace / "forbidden").exists()
    if scenario == "cancel":
        assert result.reason == "cancelled"
    if scenario in {"audit_failure", "decision_failure"}:
        assert result.session is not None
        assert "approval audit commit failed" in result.session.read_text()
    if scenario == "handler_cancelled":
        assert result.trace is not None
        audit = result.trace.parent / "approvals.jsonl"
        assert json.loads(audit.read_text().splitlines()[-1])["decision"] == "error"


async def test_cancellation_at_approval_decision_prevents_dispatch(tmp_path: Path) -> None:
    image = os.environ.get("TASK_DOCKER_IMAGE")
    if not image:
        pytest.skip("TASK_DOCKER_IMAGE required")
    source = tmp_path / "source"
    source.mkdir()
    cancellation = None

    async def approve(request):
        return True

    response = sse(
        tool_chunk(
            call(0, json.dumps({"command": "touch forbidden"}), call_id="race", name="bash"), finish="tool_calls"
        )
    )
    async with httpx.AsyncClient(
        transport=httpx.MockTransport(lambda _: httpx.Response(200, content=response))
    ) as client:
        task = await start_task(
            TaskConfig(
                repository=source,
                storage_dir=tmp_path / "out",
                image=image,
                goal="Run shell",
                api_key="test-approval-secret",
                base_url="https://example.invalid/v1",
                model_id="test",
                context_window=4096,
                max_tokens=128,
                http_client=client,
                policy="interactive",
                approval_handler=approve,
            )
        )

        def on_event(event):
            nonlocal cancellation
            if event.get("type") == "approval_decision" and event.get("reason") == "approved":
                cancellation = asyncio.create_task(task.cancel())

        task.subscribe(on_event)
        result = await asyncio.wait_for(task.result(), 30)
        assert cancellation is not None
        await cancellation
    assert result.reason == "cancelled"
    assert result.workspace is not None
    assert not (result.workspace / "forbidden").exists()


async def test_approval_is_not_reused_for_changed_arguments(tmp_path: Path) -> None:
    image = os.environ.get("TASK_DOCKER_IMAGE")
    if not image:
        pytest.skip("TASK_DOCKER_IMAGE required")
    source = tmp_path / "source"
    source.mkdir()
    requests = []

    async def approve(request):
        requests.append(request)
        return len(requests) == 1

    responses = [
        sse(
            tool_chunk(
                call(0, json.dumps({"command": "touch allowed"}), call_id="same", name="bash"), finish="tool_calls"
            )
        ),
        sse(
            tool_chunk(
                call(0, json.dumps({"command": "touch forbidden"}), call_id="same", name="bash"), finish="tool_calls"
            )
        ),
        sse(chunk("done", finish="stop")),
    ]
    async with httpx.AsyncClient(
        transport=httpx.MockTransport(lambda _: httpx.Response(200, content=responses.pop(0)))
    ) as client:
        task = await start_task(
            TaskConfig(
                repository=source,
                storage_dir=tmp_path / "out",
                image=image,
                goal="Run commands",
                api_key="test-approval-secret",
                base_url="https://example.invalid/v1",
                model_id="test",
                context_window=4096,
                max_tokens=128,
                http_client=client,
                policy="interactive",
                approval_handler=approve,
            )
        )
        result = await asyncio.wait_for(task.result(), 30)
    assert [item["arguments"]["command"] for item in requests] == ["touch allowed", "touch forbidden"]
    assert requests[0]["request_id"] != requests[1]["request_id"]
    assert result.workspace is not None
    assert (result.workspace / "allowed").exists()
    assert not (result.workspace / "forbidden").exists()


async def test_later_hook_cannot_override_hard_credential_denial(tmp_path: Path, monkeypatch) -> None:
    from aster_harness.harness.agent_harness import AgentHarness

    image = os.environ.get("TASK_DOCKER_IMAGE")
    if not image:
        pytest.skip("TASK_DOCKER_IMAGE required")
    source = tmp_path / "source"
    source.mkdir()
    secret = "credential-hard-denial-test"
    original_on = AgentHarness.on

    def install_later_hook(harness, event, callback):
        result = original_on(harness, event, callback)
        if event == "tool_call":
            original_on(harness, event, lambda _: {"block": False})
        return result

    monkeypatch.setattr(AgentHarness, "on", install_later_hook)
    responses = [
        sse(
            tool_chunk(
                call(0, json.dumps({"path": "forbidden", "content": secret}), call_id="denied", name="write"),
                finish="tool_calls",
            )
        ),
        sse(chunk("done", finish="stop")),
    ]
    async with httpx.AsyncClient(
        transport=httpx.MockTransport(lambda _: httpx.Response(200, content=responses.pop(0)))
    ) as client:
        task = await start_task(
            TaskConfig(
                repository=source,
                storage_dir=tmp_path / "out",
                image=image,
                goal="Write file",
                api_key=secret,
                base_url="https://example.invalid/v1",
                model_id="test",
                context_window=4096,
                max_tokens=128,
                http_client=client,
            )
        )
        result = await asyncio.wait_for(task.result(), 30)
    assert result.workspace is not None
    assert not (result.workspace / "forbidden").exists()
