from __future__ import annotations

import asyncio

import httpx
import pytest

from aster_harness.evaluation_replay import Replay, ReplayCall


async def test_replay_requires_every_declared_call_and_rejects_extra_calls() -> None:
    replay = Replay("main", [ReplayCall("main", 1, "response", b"data: done\n\n")])
    with pytest.raises(ValueError, match="missing"):
        replay.assert_complete()
    async with httpx.AsyncClient(transport=replay.transport()) as client:
        response = await client.post("https://example.invalid")
        assert response.content == b"data: done\n\n"
        with pytest.raises(ValueError, match="unexpected"):
            await client.post("https://example.invalid")
    with pytest.raises(ValueError, match="unexpected"):
        replay.assert_complete()


async def test_replay_interrupts_stream_and_cancellation_releases_wait() -> None:
    replay = Replay("main", [ReplayCall("main", 1, "interrupt", b"partial"), ReplayCall("main", 2, "wait")])
    async with httpx.AsyncClient(transport=replay.transport()) as client:
        with pytest.raises(httpx.ReadError):
            await client.post("https://example.invalid")
        pending = asyncio.create_task(client.post("https://example.invalid"))
        await asyncio.sleep(0)
        pending.cancel()
        with pytest.raises(asyncio.CancelledError):
            await pending
    replay.assert_complete()


async def test_replay_drives_repository_task_through_http(tmp_path) -> None:
    import json
    import os

    from aster_harness import TaskConfig, start_task
    from tests.test_sdk import chunk, sse
    from tests.test_sdk_tools import call, tool_chunk

    image = os.environ.get("TASK_DOCKER_IMAGE")
    if not image:
        pytest.skip("TASK_DOCKER_IMAGE required")
    source = tmp_path / "source"
    source.mkdir()
    (source / "value.txt").write_text("before\n")
    command = "printf 'after\\n' > value.txt"
    replay = Replay(
        "main",
        [
            ReplayCall(
                "main",
                1,
                "response",
                sse(
                    tool_chunk(
                        call(0, json.dumps({"command": command}), call_id="edit", name="bash"), finish="tool_calls"
                    )
                ),
            ),
            ReplayCall("main", 2, "response", sse(chunk("done", finish="stop"))),
        ],
    )
    async with httpx.AsyncClient(transport=replay.transport()) as client:
        task = await start_task(
            TaskConfig(
                repository=source,
                storage_dir=tmp_path / "out",
                image=image,
                goal="Change value.txt to after",
                api_key="script-test-key",
                base_url="https://example.invalid/v1",
                model_id="script",
                context_window=4096,
                max_tokens=128,
                http_client=client,
            )
        )
        result = await asyncio.wait_for(task.result(), 30)
    replay.assert_complete()
    assert result.reason == "completed", result.error
    assert result.patch is not None and result.patch.stat().st_size > 0
    assert result.workspace is not None and (result.workspace / "value.txt").read_text() == "after\n"
    assert (source / "value.txt").read_text() == "before\n"


async def test_replay_routes_interleaved_calls_by_agent_identity() -> None:
    replay = Replay(
        "main",
        [
            ReplayCall("main", 1, "response", b"main"),
            ReplayCall("child-1", 1, "response", b"one-first"),
            ReplayCall("child-1", 2, "response", b"one-second"),
            ReplayCall("child-2", 1, "response", b"two-first"),
        ],
    )
    async with httpx.AsyncClient(transport=replay.transport()) as client:
        for identity, expected in [
            ("child-2", b"two-first"),
            ("child-1", b"one-first"),
            ("main", b"main"),
            ("child-1", b"one-second"),
        ]:
            response = await client.post("https://example.invalid", extensions={"aster_agent": identity})
            assert response.content == expected
    replay.assert_complete()
