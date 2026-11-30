from __future__ import annotations

import asyncio
import dataclasses
import json
import os
from pathlib import Path

import httpx
import pytest

from aster_harness import TaskConfig, start_task

from .test_sdk import chunk, sse
from .test_sdk_tools import call, tool_chunk


def config(tmp_path: Path, client: httpx.AsyncClient, **options) -> TaskConfig:
    image = os.environ.get("TASK_DOCKER_IMAGE")
    if not image:
        pytest.skip("TASK_DOCKER_IMAGE required")
    source = tmp_path / "source"
    source.mkdir()
    return TaskConfig(
        repository=source,
        storage_dir=tmp_path / "tasks",
        image=image,
        goal="Create ready.txt",
        api_key="recovery-test-secret",
        base_url="https://test/v1",
        model_id="test",
        context_window=8192,
        max_tokens=128,
        http_client=client,
        verification_command="test -f ready.txt",
        collaboration=False,
        **options,
    )


async def test_failed_verification_returns_evidence_to_agent_then_rechecks_patch(tmp_path: Path) -> None:
    requests = []

    def respond(request: httpx.Request):
        requests.append(json.loads(request.content))
        if len(requests) == 2:
            return httpx.Response(
                200,
                content=sse(
                    tool_chunk(
                        call(0, '{"path":"ready.txt","content":"ready"}', call_id="fix", name="write"),
                        finish="tool_calls",
                    )
                ),
            )
        return httpx.Response(200, content=sse(chunk("done", finish="stop")))

    async with httpx.AsyncClient(transport=httpx.MockTransport(respond)) as client:
        task = await start_task(config(tmp_path, client))
        events = []
        task.subscribe(events.append)
        result = await asyncio.wait_for(task.result(), 30)
    assert result.reason == "completed", result.error
    assert result.verification == "passed"
    assert result.workspace and (result.workspace / "ready.txt").read_text() == "ready"
    assert len(requests) == 3
    assert "Host verification failed" in requests[1]["messages"][-1]["content"]
    assert [e["reason"] for e in events if e["type"] == "verification_result"] == ["failed", "passed"]
    assert [c["status"] for c in result.commands if c.get("verification")] == ["failed", "passed"]
    assert result.budget["attempts"] == 3 and result.resources_released


@pytest.mark.parametrize("repairs", [0, 2])
async def test_verification_failure_stops_on_limit_or_no_progress(tmp_path: Path, repairs: int) -> None:
    calls = []

    def respond(request: httpx.Request):
        calls.append(request)
        return httpx.Response(200, content=sse(chunk("done", finish="stop")))

    async with httpx.AsyncClient(transport=httpx.MockTransport(respond)) as client:
        task = await start_task(config(tmp_path, client, max_verification_repairs=repairs))
        result = await asyncio.wait_for(task.result(), 30)
    assert result.reason == "failed" and result.verification == "failed"
    assert len(calls) == (1 if repairs == 0 else 2)
    assert ("limit" if repairs == 0 else "without progress") in (result.error or "")
    assert result.resources_released


async def test_repair_requests_obey_the_original_task_budget(tmp_path: Path) -> None:
    calls = []

    def respond(request: httpx.Request):
        calls.append(request)
        return httpx.Response(200, content=sse(chunk("done", finish="stop")))

    async with httpx.AsyncClient(transport=httpx.MockTransport(respond)) as client:
        task = await start_task(config(tmp_path, client, max_model_attempts=1))
        result = await asyncio.wait_for(task.result(), 30)
    assert result.reason == "budget_exhausted", result.error
    assert len(calls) == result.budget["attempts"] == 1
    assert result.verification == "failed" and result.resources_released


async def test_cancel_after_failed_verification_never_starts_a_repair(tmp_path: Path) -> None:
    calls = []

    def respond(request: httpx.Request):
        calls.append(request)
        return httpx.Response(200, content=sse(chunk("done", finish="stop")))

    async with httpx.AsyncClient(transport=httpx.MockTransport(respond)) as client:
        task = await start_task(config(tmp_path, client))
        task.subscribe(
            lambda event: task._request_stop("cancelled") if event["type"] == "verification_result" else None
        )
        result = await asyncio.wait_for(task.result(), 30)
    assert result.reason == "cancelled", result.error
    assert len(calls) == 1 and result.resources_released


async def test_changed_workspace_with_same_failure_can_use_remaining_repair_rounds(tmp_path: Path) -> None:
    calls = []

    def respond(request: httpx.Request):
        calls.append(request)
        if len(calls) in (2, 4):
            return httpx.Response(
                200,
                content=sse(
                    tool_chunk(
                        call(
                            0,
                            json.dumps({"path": "attempt.txt", "content": str(len(calls))}),
                            call_id=f"fix{len(calls)}",
                            name="write",
                        ),
                        finish="tool_calls",
                    )
                ),
            )
        return httpx.Response(200, content=sse(chunk("done", finish="stop")))

    async with httpx.AsyncClient(transport=httpx.MockTransport(respond)) as client:
        task = await start_task(config(tmp_path, client))
        result = await asyncio.wait_for(task.result(), 30)
    assert result.reason == "failed" and "limit" in (result.error or "")
    assert len(calls) == 5
    assert result.workspace and (result.workspace / "attempt.txt").read_text() == "4"


async def test_cli_returns_success_after_final_verification_recovers(tmp_path: Path, monkeypatch, capsys) -> None:
    from aster_harness import task_cli

    calls = []

    def respond(request: httpx.Request):
        calls.append(request)
        if len(calls) == 2:
            return httpx.Response(
                200,
                content=sse(
                    tool_chunk(
                        call(0, '{"path":"ready.txt","content":"ready"}', call_id="fix", name="write"),
                        finish="tool_calls",
                    )
                ),
            )
        return httpx.Response(200, content=sse(chunk("done", finish="stop")))

    async with httpx.AsyncClient(transport=httpx.MockTransport(respond)) as client:
        cfg = config(tmp_path, client)

        async def start_with_client(configuration):
            return await start_task(dataclasses.replace(configuration, http_client=client, collaboration=False))

        monkeypatch.setattr(task_cli, "start_task", start_with_client)
        args = task_cli.parser().parse_args(
            [
                "--repository",
                str(cfg.repository),
                "--output",
                str(cfg.storage_dir),
                "--image",
                cfg.image,
                "--goal",
                cfg.goal,
                "--base-url",
                cfg.base_url,
                "--model",
                cfg.model_id,
                "--context-window",
                "8192",
                "--max-tokens",
                "128",
                "--verify",
                str(cfg.verification_command),
            ]
        )
        status = await asyncio.wait_for(task_cli.run(args, cfg.api_key), 30)
    report = json.loads(capsys.readouterr().out)
    assert status == 0 and report["verification"] == "passed"
    assert [c["status"] for c in report["commands"] if c.get("verification")] == ["failed", "passed"]


async def test_repeated_shell_failures_ignore_changing_evidence_reference_ids(tmp_path: Path) -> None:
    calls = []

    def respond(request: httpx.Request):
        calls.append(request)
        command = "python -c \"print('x'*5000); raise SystemExit(1)\""
        return httpx.Response(
            200,
            content=sse(
                tool_chunk(
                    call(0, json.dumps({"command": command}), call_id=f"c{len(calls)}", name="bash"),
                    finish="tool_calls",
                )
            ),
        )

    async with httpx.AsyncClient(transport=httpx.MockTransport(respond)) as client:
        task = await start_task(config(tmp_path, client))
        result = await asyncio.wait_for(task.result(), 30)
    assert result.reason == "failed" and "repeated identical" in (result.error or "")
    assert len(calls) == 3 and result.resources_released
