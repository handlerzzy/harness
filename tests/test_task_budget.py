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
                token_budget=5000,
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
        while not marker.exists():  # noqa: ASYNC110 - marker is written by the Docker subprocess
            await asyncio.sleep(0.01)
    await task.cancel()
    result = await asyncio.wait_for(task.result(), 2)
    assert result.reason == "cancelled"
    assert result.budget["attempts"] == 0


async def test_cancel_during_stream_records_unknown_usage_and_partial_artifacts(tmp_path: Path) -> None:
    from tests.test_sdk import chunk, sse

    image = os.environ.get("TASK_DOCKER_IMAGE")
    if not image:
        pytest.skip("TASK_DOCKER_IMAGE required")
    source = tmp_path / "source"
    source.mkdir()
    streaming = asyncio.Event()

    class PartialStream(httpx.AsyncByteStream):
        async def __aiter__(self):
            yield sse(chunk("partial"), done=False)
            streaming.set()
            await asyncio.Event().wait()

    async with httpx.AsyncClient(
        transport=httpx.MockTransport(lambda request: httpx.Response(200, stream=PartialStream()))
    ) as client:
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
            )
        )
        await asyncio.wait_for(streaming.wait(), 10)
        await asyncio.wait_for(task.cancel(), 10)
        result = await asyncio.wait_for(task.result(), 20)
    assert result.reason == "cancelled"
    assert result.budget["unknown_attempts"] == 1
    assert result.patch is not None or result.patch_error is not None
    assert result.resources_released is True


async def test_automatic_compaction_uses_the_same_budget(tmp_path: Path) -> None:
    from tests.test_sdk import chunk, sse
    from tests.test_sdk_tools import call, tool_chunk

    image = os.environ.get("TASK_DOCKER_IMAGE")
    if not image:
        pytest.skip("TASK_DOCKER_IMAGE required")
    source = tmp_path / "source"
    source.mkdir()
    requests = []

    def respond(request: httpx.Request) -> httpx.Response:
        payload = json.loads(request.content)
        requests.append(payload)
        if len(requests) == 1:
            body = sse(
                tool_chunk(
                    call(0, json.dumps({"command": "python -c 'print(\"x\" * 30000)'"}), call_id="c1", name="bash"),
                    finish="tool_calls",
                )
            )
        else:
            body = sse(
                chunk(
                    "Summary." if "summarization assistant" in payload["messages"][0].get("content", "") else "Done.",
                    finish="stop",
                )
            )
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
                context_window=10000,
                max_tokens=128,
                http_client=client,
            )
        )
        result = await asyncio.wait_for(task.result(), 30)
    assert result.reason == "completed", result.error
    assert any("summarization assistant" in payload["messages"][0].get("content", "") for payload in requests)
    assert result.budget["attempts"] == len(requests)


async def test_cancel_reports_unconfirmed_cleanup_and_export_failure(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    import shutil

    image = os.environ.get("TASK_DOCKER_IMAGE")
    if not image:
        pytest.skip("TASK_DOCKER_IMAGE required")
    docker = shutil.which("docker")
    assert docker
    fake_bin = tmp_path / "bin"
    fake_bin.mkdir()
    wrapper = fake_bin / "docker"
    wrapper.write_text(
        f'''#!/bin/sh
if [ "$1" = exec ] && [ "$3" = tar ] && [ "$4" = -cf ]; then echo forced-export-failure >&2; exit 1; fi
if [ "$1" = inspect ]; then echo forced-inspect-failure >&2; exit 1; fi
exec "{docker}" "$@"
'''
    )
    wrapper.chmod(0o755)
    monkeypatch.setenv("PATH", f"{fake_bin}:/usr/bin:/bin")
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
            )
        )
        await asyncio.wait_for(started.wait(), 10)
        await asyncio.wait_for(task.cancel(), 10)
        result = await asyncio.wait_for(task.result(), 20)
    assert result.reason == "cleanup_error"
    assert result.stop_reason == "cancelled"
    assert result.resources_released is False
    assert result.patch is None
    assert result.patch_error and "forced-export-failure" in result.patch_error
    assert result.error and "forced-inspect-failure" in result.error


async def test_unresponsive_model_cancellation_forces_cleanup(tmp_path: Path) -> None:
    image = os.environ.get("TASK_DOCKER_IMAGE")
    if not image:
        pytest.skip("TASK_DOCKER_IMAGE required")
    source = tmp_path / "source"
    source.mkdir()
    started = asyncio.Event()
    release = asyncio.Event()

    async def respond(request: httpx.Request) -> httpx.Response:
        started.set()
        try:
            await asyncio.Event().wait()
        except asyncio.CancelledError:
            await release.wait()
        return httpx.Response(503)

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
            )
        )
        try:
            await asyncio.wait_for(started.wait(), 10)
            await asyncio.wait_for(task.cancel(), 15)
            result = await asyncio.wait_for(task.result(), 15)
            assert result.reason == "cleanup_error"
            assert result.resources_released is False
            assert result.budget["unknown_attempts"] == 1
        finally:
            release.set()


async def test_cancel_before_start_does_not_dispatch_environment_work(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    source = tmp_path / "source"
    source.mkdir()
    marker = tmp_path / "docker-was-run"
    docker = tmp_path / "docker"
    docker.write_text(f"#!/bin/sh\ntouch '{marker}'\nexit 1\n")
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
    await task.cancel()
    result = await asyncio.wait_for(task.result(), 5)
    assert result.reason == "cancelled"
    assert not marker.exists()


async def test_cancel_during_process_creation_prevents_docker_dispatch(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    source = tmp_path / "source"
    source.mkdir()
    marker = tmp_path / "docker-was-run"
    docker = tmp_path / "docker"
    docker.write_text(f"#!/bin/sh\ntouch '{marker}'\nexit 1\n")
    docker.chmod(0o755)
    monkeypatch.setenv("PATH", f"{tmp_path}:/usr/bin:/bin")
    created = asyncio.Event()
    release = asyncio.Event()
    real_spawn = asyncio.create_subprocess_exec

    async def controlled_spawn(*args, **kwargs):
        process = await real_spawn(*args, **kwargs)
        created.set()
        await release.wait()
        return process

    monkeypatch.setattr(asyncio, "create_subprocess_exec", controlled_spawn)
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
    await asyncio.wait_for(created.wait(), 5)
    await task.cancel()
    release.set()
    result = await asyncio.wait_for(task.result(), 5)
    assert result.reason == "cancelled"
    assert not marker.exists()
