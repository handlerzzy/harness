from __future__ import annotations

import asyncio
from pathlib import Path

import httpx
import pytest

from aster_harness import TaskConfig, start_task


async def test_missing_repository_is_rejected(tmp_path: Path) -> None:
    with pytest.raises(ValueError, match="repository"):
        await start_task(
            TaskConfig(
                repository=tmp_path / "missing",
                storage_dir=tmp_path / "tasks",
                image="sha256:" + "0" * 64,
                goal="Run the task",
                api_key="a-secret",
                base_url="https://example.invalid/v1",
                model_id="test",
                context_window=4096,
                max_tokens=128,
            )
        )


async def test_task_reports_unavailable_docker_without_contacting_model(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    source = tmp_path / "source"
    source.mkdir()
    called = False

    def respond(request: httpx.Request) -> httpx.Response:
        nonlocal called
        called = True
        return httpx.Response(500)

    docker = tmp_path / "docker"
    docker.write_text("#!/bin/sh\necho docker-unavailable >&2\nexit 1\n")
    docker.chmod(0o755)
    monkeypatch.setenv("PATH", str(tmp_path))
    async with httpx.AsyncClient(transport=httpx.MockTransport(respond)) as client:
        task = await start_task(
            TaskConfig(
                repository=source,
                storage_dir=tmp_path / "tasks",
                image="sha256:" + "0" * 64,
                goal="Run the task",
                api_key="a-secret",
                base_url="https://example.invalid/v1",
                model_id="test",
                context_window=4096,
                max_tokens=128,
                http_client=client,
            )
        )
        result = await asyncio.wait_for(task.result(), 5)
    assert result.reason == "failed"
    assert result.error and "docker" in result.error
    assert not called
    assert result.workspace is None
    assert result.trace and result.trace_complete


async def test_model_credential_in_source_is_rejected(tmp_path: Path) -> None:
    source = tmp_path / "source"
    source.mkdir()
    (source / "config.env").write_text("KEY=credential-sentinel")
    with pytest.raises(ValueError, match="credential"):
        await start_task(
            TaskConfig(
                repository=source,
                storage_dir=tmp_path / "tasks",
                image="sha256:" + "0" * 64,
                goal="Run the task",
                api_key="credential-sentinel",
                base_url="https://example.invalid/v1",
                model_id="test",
                context_window=4096,
                max_tokens=128,
            )
        )


async def test_trace_capacity_failure_is_reported(tmp_path: Path) -> None:
    source = tmp_path / "source"
    source.mkdir()
    task = await start_task(
        TaskConfig(
            repository=source,
            storage_dir=tmp_path / "tasks",
            image="sha256:" + "0" * 64,
            goal="Run the task",
            api_key="trace-limit-secret",
            base_url="https://example.invalid/v1",
            model_id="test",
            context_window=4096,
            max_tokens=128,
            trace_bytes=100,
        )
    )
    result = await task.result()
    assert result.reason == "failed"
    assert result.error and "trace" in result.error
    assert not result.trace_complete


async def test_trace_creation_failure_does_not_claim_a_complete_trace(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    source = tmp_path / "source"
    source.mkdir()
    original_touch = Path.touch

    def fail_trace(path: Path, *args: object, **kwargs: object) -> None:
        if path.name == "events.jsonl":
            raise OSError("simulated trace failure")
        original_touch(path, *args, **kwargs)

    monkeypatch.setattr(Path, "touch", fail_trace)
    task = await start_task(
        TaskConfig(
            repository=source,
            storage_dir=tmp_path / "tasks",
            image="sha256:" + "0" * 64,
            goal="Run the task",
            api_key="trace-failure-secret",
            base_url="https://example.invalid/v1",
            model_id="test",
            context_window=4096,
            max_tokens=128,
        )
    )
    result = await task.result()
    assert result.reason == "failed"
    assert result.error and "trace failure" in result.error
    assert result.trace is None and not result.trace_complete
