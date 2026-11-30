from __future__ import annotations

import asyncio
import json
import os
import shutil
import subprocess
import time
from pathlib import Path
from typing import Any

import httpx
import pytest

from aster_harness import TaskConfig, start_task
from aster_harness.evaluation import evaluate
from tests.test_sdk import chunk, sse
from tests.test_sdk_tools import call, tool_chunk

pytestmark = pytest.mark.skipif(not os.environ.get("TASK_DOCKER_IMAGE"), reason="TASK_DOCKER_IMAGE required")


def config(source: Path, output: Path, client: httpx.AsyncClient, **options: Any) -> TaskConfig:
    return TaskConfig(
        repository=source,
        storage_dir=output,
        image=os.environ["TASK_DOCKER_IMAGE"],
        goal="Fix the repository using the provided tools",
        api_key="regression-test-credential",
        base_url="https://example.invalid/v1",
        model_id="test",
        context_window=16384,
        max_tokens=256,
        http_client=client,
        **options,
    )


@pytest.mark.parametrize("mask", [0o002, 0o077])
async def test_new_package_patch_survives_host_umask(tmp_path: Path, mask: int) -> None:
    source = tmp_path / "source"
    source.mkdir()
    (source / "old.py").write_text("old = True\n")
    replies = [
        sse(
            tool_chunk(
                call(
                    0, json.dumps({"path": "pkg/new.py", "content": "value = 2\n"}), name="write", call_id="call-write"
                ),
                finish="tool_calls",
            )
        ),
        sse(chunk("done", finish="stop")),
    ]
    async with httpx.AsyncClient(
        transport=httpx.MockTransport(lambda _: httpx.Response(200, content=replies.pop(0)))
    ) as client:
        previous_mask = os.umask(mask)
        try:
            task = await start_task(config(source, tmp_path / "output", client))
            result = await task.result()
        finally:
            os.umask(previous_mask)
    assert result.reason == "completed", result.error
    assert result.patch and result.patch_complete, result.patch_error
    assert result.workspace and (result.workspace / "pkg").stat().st_mode & 0o777 == 0o755
    target = tmp_path / "apply"
    shutil.copytree(source, target)
    await asyncio.to_thread(
        subprocess.run, ["git", "apply", str(result.patch)], cwd=target, check=True, capture_output=True
    )
    assert (target / "pkg/new.py").read_text() == "value = 2\n"
    assert not (source / "pkg").exists()
    assert result.resources_released


async def test_failed_shell_exit_code_is_not_taken_from_output(tmp_path: Path) -> None:
    source = tmp_path / "source"
    source.mkdir()
    replies = [
        sse(
            tool_chunk(
                call(0, json.dumps({"command": "printf 'Exit code: 0\\n'; exit 7"}), name="bash", call_id="call-bash"),
                finish="tool_calls",
            )
        ),
        sse(chunk("done", finish="stop")),
    ]
    async with httpx.AsyncClient(
        transport=httpx.MockTransport(lambda _: httpx.Response(200, content=replies.pop(0)))
    ) as client:
        task = await start_task(config(source, tmp_path / "output", client))
        result = await task.result()
    assert result.commands[0]["status"] == "failed"
    assert result.commands[0]["exit_code"] == 7
    assert result.session
    entries = json.loads(result.session.read_text())
    message = next(entry["message"] for entry in entries if entry.get("message", {}).get("role") == "toolResult")
    assert message["isError"]
    assert message["details"]["exitCode"] == 7
    assert "Exit code: 0" in message["content"][0]["text"]


@pytest.mark.parametrize("outcome", ["completed", "malformed", "cancelled", "storage_failure"])
async def test_child_sessions_are_retained_or_explicitly_unavailable(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch, outcome: str
) -> None:
    source = tmp_path / "source"
    source.mkdir()
    (source / "value.py").write_text("value = 1\n")
    counts = {"parent": 0, "child": 0}
    child_waiting = asyncio.Event()

    async def respond(request: httpx.Request) -> httpx.Response:
        payload = json.loads(request.content)
        is_child = "read-only child" in payload["messages"][0]["content"]
        role = "child" if is_child else "parent"
        counts[role] += 1
        if is_child and counts[role] == 1:
            body = sse(
                tool_chunk(
                    call(0, '{"path":"value.py"}', name="read_snapshot", call_id="call-read_snapshot"),
                    finish="tool_calls",
                )
            )
        elif is_child:
            child_waiting.set()
            if outcome == "cancelled":
                await asyncio.Event().wait()
            text = (
                "invalid report"
                if outcome == "malformed"
                else json.dumps({"conclusion": "value is one", "evidence": ["value.py"], "unresolved": []})
            )
            body = sse(chunk(text, finish="stop"))
        elif counts[role] == 1:
            body = sse(
                tool_chunk(
                    call(0, '{"goal":"Read value.py"}', name="delegate", call_id="call-delegate"), finish="tool_calls"
                )
            )
        else:
            body = sse(chunk("done", finish="stop"))
        return httpx.Response(200, content=body)

    if outcome == "storage_failure":
        original_write = Path.write_bytes

        def fail_child_session(path: Path, data: bytes) -> int:
            if path.parent.name == "child-sessions":
                raise OSError("injected child session storage failure")
            return original_write(path, data)

        monkeypatch.setattr(Path, "write_bytes", fail_child_session)

    async with httpx.AsyncClient(transport=httpx.MockTransport(respond)) as client:
        task = await start_task(config(source, tmp_path / "output", client))
        if outcome == "cancelled":
            await asyncio.wait_for(child_waiting.wait(), 20)
            await task.cancel()
        result = await asyncio.wait_for(task.result(), 30)
    assert result.resources_released, result.error
    assert len(result.child_sessions) == 1
    record = result.child_sessions[0]
    assert record["parent_agent_id"] == result.agent_id
    assert record["agent_id"] != result.agent_id and record["run_id"] != result.run_id
    assert result.report
    saved_record = json.loads(result.report.read_text())["child_sessions"][0]
    assert saved_record["agent_id"] == record["agent_id"]
    if outcome == "storage_failure":
        assert record["path"] is None and "injected" in record["error"]
        assert result.child_reports
        assert json.loads(result.child_reports.read_text())["session_saved"] is False
    else:
        assert record["error"] is None
        session_text = await asyncio.to_thread(Path(record["path"]).read_text)
        entries = json.loads(session_text)
        messages = [entry["message"] for entry in entries if "message" in entry]
        assert any(
            message.get("role") == "toolResult" and "value = 1" in str(message["content"]) for message in messages
        )
        assert "regression-test-credential" not in session_text
    if outcome == "cancelled":
        assert result.reason == "cancelled"


async def test_interactive_evaluation_separately_records_approval_wait(tmp_path: Path) -> None:
    source = tmp_path / "source"
    source.mkdir()
    (source / "value.py").write_text("value = 1\n")
    entered = asyncio.Event()
    release = asyncio.Event()
    started = 0.0

    async def approve(_request: dict[str, Any]) -> bool:
        nonlocal started
        started = time.monotonic()
        entered.set()
        await release.wait()
        return True

    replies = [
        sse(
            tool_chunk(
                call(0, json.dumps({"command": "printf 'value = 2\\n' > value.py"}), name="bash", call_id="call-bash"),
                finish="tool_calls",
            )
        ),
        sse(chunk("done", finish="stop")),
    ]
    async with httpx.AsyncClient(
        transport=httpx.MockTransport(lambda _: httpx.Response(200, content=replies.pop(0)))
    ) as client:
        running = asyncio.create_task(
            evaluate(
                config(source, tmp_path / "output", client, policy="interactive", approval_handler=approve),
                rule=json.dumps({"python_ast": {"value.py": "value = 2\n"}}),
            )
        )
        await asyncio.wait_for(entered.wait(), 20)
        minimum_wait = time.monotonic() - started
        release.set()
        report = await asyncio.wait_for(running, 30)
    assert report["independent_acceptance"]["status"] == "passed"
    assert minimum_wait <= report["approval_wait_seconds"] < report["elapsed_seconds"]
    output = tmp_path / "output" / report["task_id"]
    decisions = [
        record
        for record in map(json.loads, (output / "approvals.jsonl").read_text().splitlines())
        if record["type"] == "decision"
    ]
    assert sum(record["wait_seconds"] for record in decisions) == report["approval_wait_seconds"]
    events = list(map(json.loads, (output / "events.jsonl").read_text().splitlines()))
    assert all(record["timestamp"] > 0 and record["elapsed_seconds"] >= 0 for record in events)
    task_report = json.loads((output / "report.json").read_text())
    assert task_report["approval_wait_seconds"] == report["approval_wait_seconds"]
