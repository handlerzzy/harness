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
                verification_command="echo partial > partial.txt; sleep 60",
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

        async def wait_for_partial_file():
            while True:
                process = await asyncio.create_subprocess_exec(
                    "docker",
                    "exec",
                    task.container,
                    "test",
                    "-f",
                    "/workspace/partial.txt",
                    stdout=asyncio.subprocess.DEVNULL,
                    stderr=asyncio.subprocess.DEVNULL,
                )
                if await process.wait() == 0:
                    return
                await asyncio.sleep(0.05)

        await asyncio.wait_for(wait_for_partial_file(), 10)
        await task.cancel()
        result = await asyncio.wait_for(task.result(), 20)
    assert result.reason == "cancelled", result.error
    assert result.verification == "incomplete"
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
                call(0, json.dumps({"command": "mkdir empty"}), call_id="bad-test", name="bash"),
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
                verification_command="exit 7",
            )
        )
        result = await task.result()
    assert result.reason == "completed"
    assert result.verification == "failed"
    assert result.commands[-1]["exit_code"] == 7
    assert await asyncio.to_thread(Path(result.commands[-1]["log"]).is_file)
    assert result.workspace and (result.workspace / "empty").is_dir()
    assert result.patch is None
    assert result.patch_error and "empty directory" in result.patch_error
    assert result.report and result.report.is_file()


async def test_permission_changes_that_git_cannot_represent_are_reported(tmp_path: Path) -> None:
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
    (source / "private.txt").write_text("private\n")
    (source / "private.txt").chmod(0o600)
    replies = [
        sse(
            tool_chunk(
                call(0, json.dumps({"command": "chmod 644 private.txt"}), call_id="mode", name="bash"),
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
                goal="Change mode",
                api_key="mode-secret-unique",
                base_url="https://example.invalid/v1",
                model_id="test",
                context_window=4096,
                max_tokens=128,
                http_client=client,
            )
        )
        result = await task.result()
    assert result.reason == "completed"
    assert result.patch is None
    assert result.patch_error and "permissions" in result.patch_error


async def test_credential_in_model_tool_input_is_blocked_and_redacted(tmp_path: Path) -> None:
    import json
    import os

    import httpx
    import pytest

    from tests.test_sdk import chunk, sse
    from tests.test_sdk_tools import call, tool_chunk

    image = os.environ.get("TASK_DOCKER_IMAGE")
    if not image:
        pytest.skip("TASK_DOCKER_IMAGE required")
    secret = 'key-with-"quote-and-\\slash'
    source = tmp_path / "source"
    source.mkdir()
    replies = [
        sse(
            tool_chunk(
                call(0, json.dumps({"path": "leak.txt", "content": secret}), call_id="leak", name="write"),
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
                goal="Perform task",
                api_key=secret,
                base_url="https://example.invalid/v1",
                model_id="test",
                context_window=4096,
                max_tokens=128,
                http_client=client,
            )
        )
        result = await task.result()
    assert result.workspace and not (result.workspace / "leak.txt").exists()
    assert result.session and secret not in json.dumps(json.loads(result.session.read_text()), ensure_ascii=False)
    assert result.report and secret not in json.dumps(json.loads(result.report.read_text()), ensure_ascii=False)


async def test_export_failure_preserves_execution_and_reports_missing_patch(tmp_path: Path, monkeypatch) -> None:
    import os
    import shutil

    import httpx
    import pytest

    from tests.test_sdk import chunk, sse

    image = os.environ.get("TASK_DOCKER_IMAGE")
    if not image:
        pytest.skip("TASK_DOCKER_IMAGE required")
    docker = shutil.which("docker")
    assert docker
    binary_dir = tmp_path / "bin"
    binary_dir.mkdir()
    wrapper = binary_dir / "docker"
    wrapper.write_text(
        f'#!/bin/sh\nif [ "$1" = exec ] && [ "$3" = tar ] && [ "$4" = -cf ]; then echo forced-export-failure >&2; exit 1; fi\nexec "{docker}" "$@"\n'
    )
    wrapper.chmod(0o755)
    monkeypatch.setenv("PATH", str(binary_dir) + os.pathsep + os.environ.get("PATH", ""))
    source = tmp_path / "source"
    source.mkdir()
    async with httpx.AsyncClient(
        transport=httpx.MockTransport(lambda request: httpx.Response(200, content=sse(chunk("done", finish="stop"))))
    ) as client:
        task = await start_task(
            TaskConfig(
                repository=source,
                storage_dir=tmp_path / "out",
                image=image,
                goal="Run task",
                api_key="export-secret-unique",
                base_url="https://example.invalid/v1",
                model_id="test",
                context_window=4096,
                max_tokens=128,
                http_client=client,
            )
        )
        result = await task.result()
    assert result.reason == "completed"
    assert result.workspace is None and result.patch is None
    assert result.patch_error and "forced-export-failure" in result.patch_error
    assert result.report and result.session


async def test_verification_resource_exhaustion_cannot_be_reported_as_success(tmp_path: Path) -> None:
    import os
    import shlex

    import httpx
    import pytest

    from tests.test_sdk import chunk, sse

    image = os.environ.get("TASK_DOCKER_IMAGE")
    if not image:
        pytest.skip("TASK_DOCKER_IMAGE required")
    source = tmp_path / "source"
    source.mkdir()
    script = "open('large','wb').write(b'x'*(3*1024*1024))"
    command = f"python -c {shlex.quote(script)} 2>/dev/null; rm -f large; true"
    async with httpx.AsyncClient(
        transport=httpx.MockTransport(lambda request: httpx.Response(200, content=sse(chunk("done", finish="stop"))))
    ) as client:
        task = await start_task(
            TaskConfig(
                repository=source,
                storage_dir=tmp_path / "out",
                image=image,
                goal="Run verification",
                api_key="quota-secret-unique",
                base_url="https://example.invalid/v1",
                model_id="test",
                context_window=4096,
                max_tokens=128,
                http_client=client,
                workspace_bytes=1024**2,
                verification_command=command,
            )
        )
        result = await task.result()
    assert result.reason == "failed"
    assert result.verification == "failed"
    assert result.error and "storage" in result.error


async def test_cancelling_verification_reports_incomplete(tmp_path: Path) -> None:
    import os

    import httpx
    import pytest

    from tests.test_sdk import chunk, sse

    image = os.environ.get("TASK_DOCKER_IMAGE")
    if not image:
        pytest.skip("TASK_DOCKER_IMAGE required")
    source = tmp_path / "source"
    source.mkdir()
    started = asyncio.Event()
    async with httpx.AsyncClient(
        transport=httpx.MockTransport(lambda request: httpx.Response(200, content=sse(chunk("done", finish="stop"))))
    ) as client:
        task = await start_task(
            TaskConfig(
                repository=source,
                storage_dir=tmp_path / "out",
                image=image,
                goal="Run verification",
                api_key="verify-cancel-secret",
                base_url="https://example.invalid/v1",
                model_id="test",
                context_window=4096,
                max_tokens=128,
                http_client=client,
                verification_command="sleep 60",
            )
        )
        task.subscribe(
            lambda event: (
                started.set()
                if event.get("type") == "tool_execution_start"
                and str(event.get("toolCallId", "")).startswith("verification-")
                else None
            )
        )
        await asyncio.wait_for(started.wait(), 10)
        await asyncio.sleep(0.5)
        await task.cancel()
        result = await asyncio.wait_for(task.result(), 20)
    assert result.reason == "cancelled"
    assert result.verification == "incomplete"
    assert result.commands[-1]["status"] == "incomplete"
