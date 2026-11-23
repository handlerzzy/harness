from __future__ import annotations

import asyncio
import io
import tarfile
from pathlib import Path

from aster_harness import TaskConfig, start_task


async def test_task_preserves_exact_input_baseline_even_when_docker_fails(tmp_path: Path) -> None:
    source = tmp_path / "source"
    source.mkdir()
    (source / "modified.txt").write_text("uncommitted change\n")
    (source / "untracked.txt").write_text("new file\n")
    task = await start_task(
        TaskConfig(
            repository=source,
            storage_dir=tmp_path / "tasks",
            image="sha256:" + "0" * 64,
            goal="Change repository",
            api_key="secret-test-key",
            base_url="https://example.invalid/v1",
            model_id="test",
            context_window=4096,
            max_tokens=128,
            trace_bytes=100,
        )
    )
    (source / "modified.txt").write_text("changed after start\n")
    result = await asyncio.wait_for(task.result(), 3)
    assert result.reason == "failed"
    assert result.baseline is not None
    with tarfile.open(fileobj=io.BytesIO(result.baseline.read_bytes())) as archive:
        assert archive.extractfile("modified.txt").read() == b"uncommitted change\n"
        assert archive.extractfile("untracked.txt").read() == b"new file\n"


async def test_task_exports_patch_against_original_content(tmp_path: Path) -> None:
    import json
    import os
    import subprocess

    import httpx
    import pytest

    from tests.test_sdk import chunk, sse
    from tests.test_sdk_tools import call, tool_chunk

    image = os.environ.get("TASK_DOCKER_IMAGE")
    if not image:
        pytest.skip("TASK_DOCKER_IMAGE required")
    source = tmp_path / "source"
    source.mkdir()
    (source / "change.txt").write_text("user change\n")
    (source / "remove.txt").write_text("remove me\n")
    replies = [
        sse(
            tool_chunk(
                call(
                    0,
                    json.dumps(
                        {"command": "printf 'agent change\\n' > change.txt; rm remove.txt; printf 'new\\n' > added.txt"}
                    ),
                    call_id="c1",
                    name="bash",
                ),
                finish="tool_calls",
            )
        ),
        sse(chunk("done", finish="stop")),
    ]
    async with httpx.AsyncClient(
        transport=httpx.MockTransport(lambda request: httpx.Response(200, content=replies.pop(0)))
    ) as client:
        task = await start_task(
            TaskConfig(
                repository=source,
                storage_dir=tmp_path / "out",
                image=image,
                goal="Edit files",
                api_key="secret-key-unique",
                base_url="https://example.invalid/v1",
                model_id="test",
                context_window=4096,
                max_tokens=128,
                http_client=client,
            )
        )
        result = await task.result()
    assert result.reason == "completed", result.error
    assert result.patch is not None
    target = tmp_path / "apply"
    target.mkdir()
    with tarfile.open(result.baseline) as archive:
        archive.extractall(target, filter="data")
    await asyncio.to_thread(subprocess.run, ["git", "apply", str(result.patch)], cwd=target, check=True)
    assert (target / "change.txt").read_text() == "agent change\n"
    assert (target / "added.txt").read_text() == "new\n"
    assert not (target / "remove.txt").exists()
    assert (source / "change.txt").read_text() == "user change\n"


async def test_cancel_preserves_an_explicitly_incomplete_patch(tmp_path: Path) -> None:
    import json
    import os

    import httpx
    import pytest

    from tests.test_sdk import sse
    from tests.test_sdk_tools import call, tool_chunk

    image = os.environ.get("TASK_DOCKER_IMAGE")
    if not image:
        pytest.skip("TASK_DOCKER_IMAGE required")
    source = tmp_path / "source"
    source.mkdir()
    started = asyncio.Event()
    body = sse(
        tool_chunk(
            call(0, json.dumps({"command": "echo partial > partial.txt; sleep 60"}), call_id="slow", name="bash"),
            finish="tool_calls",
        )
    )
    async with httpx.AsyncClient(
        transport=httpx.MockTransport(lambda request: httpx.Response(200, content=body))
    ) as client:
        task = await start_task(
            TaskConfig(
                repository=source,
                storage_dir=tmp_path / "out",
                image=image,
                goal="Write and wait",
                api_key="cancel-secret-unique",
                base_url="https://example.invalid/v1",
                model_id="test",
                context_window=4096,
                max_tokens=128,
                http_client=client,
            )
        )
        task.subscribe(lambda event: started.set() if event.get("type") == "tool_execution_start" else None)
        await asyncio.wait_for(started.wait(), 10)
        await asyncio.sleep(0.5)
        await task.cancel()
        result = await asyncio.wait_for(task.result(), 20)
    assert result.reason == "cancelled", result.error
    assert result.patch is not None, result.patch_error
    assert not result.patch_complete
    assert result.patch_error and "running" in result.patch_error
    assert result.workspace and (result.workspace / "partial.txt").read_text() == "partial\n"


async def test_failed_command_and_unrepresentable_changes_have_distinct_states(tmp_path: Path) -> None:
    import json
    import os

    import httpx
    import pytest

    from tests.test_sdk import chunk, sse
    from tests.test_sdk_tools import call, tool_chunk

    image = os.environ.get("TASK_DOCKER_IMAGE")
    if not image:
        pytest.skip("TASK_DOCKER_IMAGE required")
    source = tmp_path / "source"
    source.mkdir()
    replies = [
        sse(
            tool_chunk(
                call(0, json.dumps({"command": "mkdir empty; exit 7"}), call_id="bad-test", name="bash"),
                finish="tool_calls",
            )
        ),
        sse(chunk("success", finish="stop")),
    ]
    async with httpx.AsyncClient(
        transport=httpx.MockTransport(lambda request: httpx.Response(200, content=replies.pop(0)))
    ) as client:
        task = await start_task(
            TaskConfig(
                repository=source,
                storage_dir=tmp_path / "out",
                image=image,
                goal="Run test",
                api_key="fail-secret-unique",
                base_url="https://example.invalid/v1",
                model_id="test",
                context_window=4096,
                max_tokens=128,
                http_client=client,
            )
        )
        result = await task.result()
    assert result.reason == "completed"
    assert result.verification == "failed"
    assert result.commands[0]["exit_code"] == 7
    assert result.workspace and (result.workspace / "empty").is_dir()
    assert result.patch is None
    assert result.patch_error and "empty directory" in result.patch_error
    assert result.report and result.report.is_file()
