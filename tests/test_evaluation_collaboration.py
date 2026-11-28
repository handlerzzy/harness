from __future__ import annotations

import asyncio
import json
import os
from pathlib import Path

import httpx
import pytest

from aster_harness import TaskConfig, start_task
from tests.test_sdk import chunk, sse


@pytest.mark.parametrize("enabled", [False, True])
async def test_collaboration_switch_controls_advertised_tools(tmp_path: Path, enabled: bool) -> None:
    image = os.environ.get("TASK_DOCKER_IMAGE")
    if not image:
        pytest.skip("TASK_DOCKER_IMAGE required")
    source = tmp_path / "source"
    source.mkdir()
    requests: list[dict] = []

    def respond(request: httpx.Request) -> httpx.Response:
        requests.append(json.loads(request.content))
        return httpx.Response(200, content=sse(chunk("done", finish="stop")))

    async with httpx.AsyncClient(transport=httpx.MockTransport(respond)) as client:
        task = await start_task(
            TaskConfig(
                repository=source,
                storage_dir=tmp_path / "out",
                image=image,
                goal="Inspect",
                api_key="secret",
                base_url="https://example.invalid/v1",
                model_id="test",
                context_window=8192,
                max_tokens=256,
                http_client=client,
                collaboration=enabled,
            )
        )
        result = await asyncio.wait_for(task.result(), 30)
    assert result.reason == "completed"
    names = {tool["function"]["name"] for tool in requests[0]["tools"]}
    assert ("delegate" in names) is enabled
    assert ("send_child" in names) is enabled
    assert ("wait_child" in names) is enabled
    assert "read_evidence" in names
