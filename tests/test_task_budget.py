from __future__ import annotations

import asyncio
import json
import os
from pathlib import Path

import httpx
import pytest

from aster_harness import TaskConfig, start_task


async def test_request_budget_stops_retry_and_reports_unknown_usage(tmp_path: Path) -> None:
    image = os.environ.get("TASK_DOCKER_IMAGE")
    if not image:
        pytest.skip("TASK_DOCKER_IMAGE required")
    source = tmp_path / "source"
    source.mkdir()
    requests = []

    def respond(request: httpx.Request) -> httpx.Response:
        requests.append(json.loads(request.content))
        return httpx.Response(503, text="unavailable")

    async with httpx.AsyncClient(transport=httpx.MockTransport(respond)) as client:
        task = await start_task(
            TaskConfig(
                repository=source,
                storage_dir=tmp_path / "out",
                image=image,
                goal="Inspect",
                api_key="secret-unique",
                base_url="https://example.invalid/v1",
                model_id="test",
                context_window=4096,
                max_tokens=128,
                http_client=client,
                max_model_attempts=1,
            )
        )
        result = await asyncio.wait_for(task.result(), 30)
    assert len(requests) == 1
    assert result.reason == "budget_exhausted"
    assert result.budget["attempts"] == 1
    assert result.budget["unknown_attempts"] == 1
    assert result.budget["estimated_tokens"] > 0


async def test_known_usage_is_reported_and_limits_output(tmp_path: Path) -> None:
    from tests.test_sdk import chunk, sse

    image = os.environ.get("TASK_DOCKER_IMAGE")
    if not image:
        pytest.skip("TASK_DOCKER_IMAGE required")
    source = tmp_path / "source"
    source.mkdir()
    requests = []
    body = sse(
        chunk("done", finish="stop"),
        {"choices": [], "usage": {"prompt_tokens": 25, "completion_tokens": 4, "total_tokens": 29}},
    )

    def respond(request: httpx.Request) -> httpx.Response:
        requests.append(json.loads(request.content))
        return httpx.Response(200, content=body)

    async with httpx.AsyncClient(transport=httpx.MockTransport(respond)) as client:
        task = await start_task(
            TaskConfig(
                repository=source,
                storage_dir=tmp_path / "out",
                image=image,
                goal="Inspect",
                api_key="secret-unique",
                base_url="https://example.invalid/v1",
                model_id="test",
                context_window=4096,
                max_tokens=128,
                http_client=client,
                token_budget=2500,
            )
        )
        result = await asyncio.wait_for(task.result(), 30)
    assert result.reason == "completed", result.error
    assert requests[0]["max_completion_tokens"] <= 128
    assert result.budget["known_input_tokens"] == 25
    assert result.budget["known_output_tokens"] == 4
    assert result.budget["unknown_attempts"] == 0


async def test_deadline_interrupts_waiting_model_and_releases_container(tmp_path: Path) -> None:
    image = os.environ.get("TASK_DOCKER_IMAGE")
    if not image:
        pytest.skip("TASK_DOCKER_IMAGE required")
    source = tmp_path / "source"
    source.mkdir()
    started = asyncio.Event()

    async def respond(request: httpx.Request) -> httpx.Response:
        started.set()
        await asyncio.Event().wait()
        return httpx.Response(500)

    async with httpx.AsyncClient(transport=httpx.MockTransport(respond)) as client:
        task = await start_task(
            TaskConfig(
                repository=source,
                storage_dir=tmp_path / "out",
                image=image,
                goal="Inspect",
                api_key="secret-unique",
                base_url="https://example.invalid/v1",
                model_id="test",
                context_window=4096,
                max_tokens=128,
                http_client=client,
                task_timeout=4,
            )
        )
        await asyncio.wait_for(started.wait(), 3)
        result = await asyncio.wait_for(task.result(), 15)
    assert result.reason == "deadline"
    assert result.stop_reason == "deadline"
    assert result.resources_released is True
    assert result.budget["unknown_attempts"] == 1


async def test_token_budget_prevents_dispatch(tmp_path: Path) -> None:
    image = os.environ.get("TASK_DOCKER_IMAGE")
    if not image:
        pytest.skip("TASK_DOCKER_IMAGE required")
    source = tmp_path / "source"
    source.mkdir()
    requests = []

    def respond(request: httpx.Request) -> httpx.Response:
        requests.append(request)
        return httpx.Response(500)

    async with httpx.AsyncClient(transport=httpx.MockTransport(respond)) as client:
        task = await start_task(
            TaskConfig(
                repository=source,
                storage_dir=tmp_path / "out",
                image=image,
                goal="Inspect",
                api_key="secret-unique",
                base_url="https://example.invalid/v1",
                model_id="test",
                context_window=4096,
                max_tokens=128,
                http_client=client,
                token_budget=1,
            )
        )
        result = await asyncio.wait_for(task.result(), 30)
    assert requests == []
    assert result.reason == "budget_exhausted"
    assert result.budget["attempts"] == 0
    assert result.resources_released is True
    assert result.trace is not None
    events = [json.loads(line) for line in result.trace.read_text().splitlines()]
    assert any(event["type"] == "task_stop_requested" and event["reason"] == "budget_exhausted" for event in events)


async def test_cancel_interrupts_environment_startup(tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> None:
    source = tmp_path / "source"
    source.mkdir()
    marker = tmp_path / "started"
    docker = tmp_path / "docker"
    docker.write_text(f"#!/bin/sh\ntouch '{marker}'\nexec sleep 30\n")
    docker.chmod(0o755)
    monkeypatch.setenv("PATH", f"{tmp_path}:/usr/bin:/bin")
    task = await start_task(
        TaskConfig(
            repository=source,
            storage_dir=tmp_path / "out",
            image="sha256:" + "0" * 64,
            goal="Inspect",
            api_key="secret-unique",
            base_url="https://example.invalid/v1",
            model_id="test",
            context_window=4096,
            max_tokens=128,
        )
    )
    async with asyncio.timeout(5):
        while not marker.exists():
            await asyncio.sleep(0.01)
    await task.cancel()
    result = await asyncio.wait_for(task.result(), 2)
    assert result.reason == "cancelled"
    assert result.budget["attempts"] == 0
