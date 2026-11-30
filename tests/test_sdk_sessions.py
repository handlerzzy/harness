from __future__ import annotations

import asyncio
import json
import sys
import textwrap
from pathlib import Path
from types import MappingProxyType
from typing import Any

import httpx
import pytest

from aster_harness import (
    NodeExecutionEnv,
    PromptTemplate,
    Skill,
    create_session,
    load_prompt_templates,
    load_skills,
    open_session,
)

from .test_sdk import chunk, sdk, sse
from .test_sdk_tools import call, recorder, tool_chunk


async def continue_in_new_process(tmp_path: Path, session_path: str) -> dict[str, Any]:
    script = textwrap.dedent("""\
        import asyncio
        import json
        import sys
        from pathlib import Path
        import httpx
        from aster_harness import AgentTool, create_harness, open_session

        async def main():
            session = await open_session(sys.argv[1])
            path = Path(sys.argv[2]) / "recorded.txt"
            async def record(*args):
                with path.open("a") as output:
                    output.write("REPLAYED\\n")
                raise RuntimeError("Saved calls must not be replayed")
            def respond(request):
                payload = json.loads(request.content)
                (Path(sys.argv[2]) / "request.json").write_text(json.dumps(payload))
                body = {"choices": [{"index": 0, "delta": {"content": "Continued."}, "finish_reason": "stop"}]}
                return httpx.Response(200, content="data: " + json.dumps(body) + "\\n\\ndata: [DONE]\\n\\n")
            async with httpx.AsyncClient(transport=httpx.MockTransport(respond)) as client:
                harness = create_harness(
                    api_key="fresh-secret", base_url="https://model.example/v1", model_id="resume-model",
                    context_window=8192, max_tokens=123, cwd=sys.argv[2], system_prompt="Continue carefully.",
                    http_client=client, session=session,
                    tools=[AgentTool(name="record", label="Record", description="Record a value",
                                     parameters={"type": "object"}, execute=record)],
                )
                result = await harness.prompt("What was recorded?")
                assert result["stopReason"] == "stop", result
                print(json.dumps(await session.get_metadata()))
        asyncio.run(main())
    """)
    process = await asyncio.create_subprocess_exec(
        sys.executable,
        "-c",
        script,
        session_path,
        str(tmp_path),
        cwd=tmp_path,
        stdout=asyncio.subprocess.PIPE,
        stderr=asyncio.subprocess.PIPE,
    )
    try:
        stdout, stderr = await asyncio.wait_for(process.communicate(), 10)
    finally:
        if process.returncode is None:
            process.kill()
            await process.wait()
    assert process.returncode == 0, stderr.decode()
    assert json.loads(stdout)["path"] == session_path
    return json.loads((tmp_path / "request.json").read_text())


@pytest.mark.parametrize("persistent", [False, True])
async def test_explicit_session_continues_tool_history_without_replaying_tools(
    tmp_path: Path, persistent: bool
) -> None:
    session = await create_session(cwd=tmp_path, sessions_root="sessions" if persistent else None)
    path = tmp_path / "recorded.txt"
    requests: list[dict[str, Any]] = []

    def respond(request: httpx.Request) -> httpx.Response:
        requests.append(json.loads(request.content))
        body = (
            sse(tool_chunk(call(0, '{"value":"世界"}', call_id="saved-call", name="record"), finish="tool_calls"))
            if len(requests) == 1
            else sse(chunk("Saved.", finish="stop"))
        )
        return httpx.Response(200, content=body)

    async with httpx.AsyncClient(transport=httpx.MockTransport(respond)) as client:
        harness = sdk(tmp_path, client, session=session, tools=[recorder(path)])
        await harness.set_thinking_level("low")
        await harness.set_active_tools(["record"])
        result = await asyncio.wait_for(harness.prompt("Record 世界"), 2)
        assert result["stopReason"] == "stop"
        metadata = await session.get_metadata()
        if persistent:
            session = await open_session(metadata["path"])
            assert await session.get_metadata() == metadata
            assert "test-secret" not in await asyncio.to_thread(Path(metadata["path"]).read_text)
        else:
            assert "path" not in metadata
            assert not (tmp_path / "sessions").exists()
        context = await session.build_context()
        assert context["thinkingLevel"] == "low"
        assert context["activeToolNames"] == ["record"]
        resumed = sdk(tmp_path, client, session=session, tools=[recorder(path)])
        await asyncio.wait_for(resumed.prompt("What was recorded?"), 2)

    assert path.read_text() == "saved-call:世界\n"
    assert requests[2]["messages"][1:] == [
        {"role": "user", "content": "Record 世界"},
        {
            "role": "assistant",
            "content": "",
            "tool_calls": [
                {
                    "id": "saved-call",
                    "type": "function",
                    "function": {"name": "record", "arguments": '{"value": "世界"}'},
                }
            ],
        },
        {"role": "tool", "tool_call_id": "saved-call", "content": "recorded 世界"},
        {"role": "assistant", "content": "Saved."},
        {"role": "user", "content": "What was recorded?"},
    ]


@pytest.mark.parametrize("representation", ["loaded", "mapping", "objects"])
async def test_explicit_resources_drive_skill_and_template_requests(tmp_path: Path, representation: str) -> None:
    skill_dir = tmp_path / "skills" / "record-note"
    skill_dir.mkdir(parents=True)
    (skill_dir / "SKILL.md").write_text(
        "---\nname: record-note\ndescription: Record a note\ndisable-model-invocation: true\n---\n"
        "Record the user's note with the record tool.",
        encoding="utf-8",
    )
    (tmp_path / "recall.md").write_text("Recall $1, then compare $2. All: $ARGUMENTS", encoding="utf-8")
    env = NodeExecutionEnv(cwd=str(tmp_path))
    skills = await load_skills(env, "skills")
    templates = await load_prompt_templates(env, "recall.md")
    assert skills["diagnostics"] == templates["diagnostics"] == []
    configured_skills = skills["skills"]
    configured_templates = templates["promptTemplates"]
    if representation == "mapping":
        configured_skills = [MappingProxyType(skill) for skill in configured_skills]
        configured_templates = [MappingProxyType(template) for template in configured_templates]
    elif representation == "objects":
        configured_skills = [
            Skill(
                name=skill["name"],
                description=skill["description"],
                content=skill["content"],
                file_path=skill["filePath"],
            )
            for skill in configured_skills
        ]
        configured_templates = [PromptTemplate(**template) for template in configured_templates]
    requests: list[dict[str, Any]] = []
    path = tmp_path / "recorded.txt"

    def respond(request: httpx.Request) -> httpx.Response:
        requests.append(json.loads(request.content))
        body = (
            sse(tool_chunk(call(0, '{"value":"note"}', call_id="resource-call", name="record"), finish="tool_calls"))
            if len(requests) == 1
            else sse(chunk("Done.", finish="stop"))
        )
        return httpx.Response(200, content=body)

    async with httpx.AsyncClient(transport=httpx.MockTransport(respond)) as client:
        harness = sdk(
            tmp_path,
            client,
            tools=[recorder(path)],
            skills=configured_skills,
            prompt_templates=configured_templates,
        )
        assert (await harness.skill("record-note", "Note: 世界"))["stopReason"] == "stop"
        assert (await harness.prompt_from_template("recall", ["世界", "yesterday"]))["stopReason"] == "stop"

    invocation = requests[0]["messages"][-1]["content"]
    assert f'location="{skill_dir / "SKILL.md"}"' in invocation
    assert "Record the user's note with the record tool." in invocation
    assert invocation.endswith("Note: 世界")
    assert path.read_text() == "resource-call:note\n"
    assert requests[1]["messages"][-1] == {"role": "tool", "tool_call_id": "resource-call", "content": "recorded note"}
    assert requests[2]["messages"][-1] == {
        "role": "user",
        "content": "Recall 世界, then compare yesterday. All: 世界 yesterday",
    }
    assert requests[0]["messages"][0] == {"role": "system", "content": "Be helpful."}


async def test_new_process_uses_saved_tool_results_with_fresh_configuration(tmp_path: Path) -> None:
    session = await create_session(cwd=tmp_path, sessions_root="sessions")
    path = tmp_path / "recorded.txt"
    requests: list[dict[str, Any]] = []

    def respond(request: httpx.Request) -> httpx.Response:
        requests.append(json.loads(request.content))
        body = (
            sse(tool_chunk(call(0, '{"value":"saved"}', call_id="saved-call", name="record"), finish="tool_calls"))
            if len(requests) == 1
            else sse(chunk("Saved.", finish="stop"))
        )
        return httpx.Response(200, content=body)

    async with httpx.AsyncClient(transport=httpx.MockTransport(respond)) as client:
        result = await sdk(tmp_path, client, session=session, tools=[recorder(path)]).prompt("Record saved")
        assert result["stopReason"] == "stop"

    metadata = await session.get_metadata()
    payload = await continue_in_new_process(tmp_path, metadata["path"])
    assert payload["model"] == "resume-model"
    assert payload["messages"][0] == {"role": "system", "content": "Continue carefully."}
    assert payload["messages"][1:-2] == requests[1]["messages"][1:]
    assert payload["messages"][-2:] == [
        {"role": "assistant", "content": "Saved."},
        {"role": "user", "content": "What was recorded?"},
    ]
    assert path.read_text() == "saved-call:saved\n"
    persisted = await asyncio.to_thread(Path(metadata["path"]).read_text)
    assert "test-secret" not in persisted and "fresh-secret" not in persisted
    assert (await (await open_session(metadata["path"])).build_context())["messages"][-1]["content"] == [
        {"type": "text", "text": "Continued."}
    ]


@pytest.mark.parametrize("after_side_effect", [False, True])
async def test_interrupted_history_fills_only_missing_results_without_replaying_tools(
    tmp_path: Path, after_side_effect: bool
) -> None:
    session = await create_session(cwd=tmp_path, sessions_root="sessions")
    path = tmp_path / "recorded.txt"
    tool = recorder(path)
    tool.execution_mode = "sequential"
    body = sse(
        tool_chunk(
            call(0, '{"value":"first"}', call_id="first", name="record"),
            call(1, '{"value":"second"}', call_id="second", name="record"),
            finish="tool_calls",
        )
    )

    def interrupt(event):
        if after_side_effect:
            should_interrupt = event["type"] == "tool_execution_end" and event["toolCallId"] == "second"
        else:
            should_interrupt = event["type"] == "message_end" and event["message"].get("stopReason") == "toolUse"
        if should_interrupt:
            raise RuntimeError("Application interrupted before saving tool results")

    async with httpx.AsyncClient(transport=httpx.MockTransport(lambda _: httpx.Response(200, content=body))) as client:
        harness = sdk(tmp_path, client, session=session, tools=[tool])
        harness.subscribe(interrupt)
        result = await asyncio.wait_for(harness.prompt("Record both"), 2)
        assert result["stopReason"] == "error"

    metadata = await session.get_metadata()
    entries_before = await session.get_entries()
    saved_results = [e["message"] for e in entries_before if e.get("message", {}).get("role") == "toolResult"]
    assert [m["toolCallId"] for m in saved_results] == (["first"] if after_side_effect else [])
    payload = await continue_in_new_process(tmp_path, metadata["path"])
    results = [message for message in payload["messages"] if message["role"] == "tool"]
    assert results == [
        {
            "role": "tool",
            "tool_call_id": "first",
            "content": "recorded first"
            if after_side_effect
            else "TOOL_OUTCOME_UNKNOWN: no recorded result; inspect actual state before repeating this action.",
        },
        {
            "role": "tool",
            "tool_call_id": "second",
            "content": "TOOL_OUTCOME_UNKNOWN: no recorded result; inspect actual state before repeating this action.",
        },
    ]
    if after_side_effect:
        assert path.read_text() == "first:first\nsecond:second\n"
    else:
        assert not path.exists()
    reopened = await open_session(metadata["path"])
    assert (await reopened.get_entries())[: len(entries_before)] == entries_before
    # Synthetic results belong to request projection, not the saved execution history.
    assert [
        e["message"] for e in await reopened.get_entries() if e.get("message", {}).get("role") == "toolResult"
    ] == saved_results


@pytest.mark.parametrize("cancel", [False, True])
async def test_failed_and_cancelled_tools_stay_errors_after_reopening(tmp_path: Path, cancel: bool) -> None:
    session = await create_session(cwd=tmp_path, sessions_root="sessions")
    path = tmp_path / "recorded.txt"
    tool = recorder(path)
    active = asyncio.Event()
    requests: list[dict[str, Any]] = []

    async def execute(call_id, args, signal, on_update):
        active.set()
        if cancel:
            await signal.wait()
            signal.throw_if_aborted()
        raise RuntimeError("Recording failed")

    tool.execute = execute

    def respond(request: httpx.Request) -> httpx.Response:
        requests.append(json.loads(request.content))
        body = (
            sse(tool_chunk(call(0, '{"value":"failed"}', call_id="failed-call", name="record"), finish="tool_calls"))
            if len(requests) == 1
            else sse(chunk("The recording failed.", finish="stop"))
        )
        return httpx.Response(200, content=body)

    async with httpx.AsyncClient(transport=httpx.MockTransport(respond)) as client:
        harness = sdk(tmp_path, client, session=session, tools=[tool])
        task = asyncio.create_task(harness.prompt("Record something"))
        if cancel:
            await asyncio.wait_for(active.wait(), 2)
            await asyncio.wait_for(harness.abort(), 2)
        result = await asyncio.wait_for(task, 2)
        assert result["stopReason"] == ("aborted" if cancel else "stop")

    metadata = await session.get_metadata()
    saved_results = [m for m in (await session.build_context())["messages"] if m["role"] == "toolResult"]
    assert len(saved_results) == 1 and saved_results[0]["isError"] is True
    if cancel:
        assert "aborted" in saved_results[0]["content"][0]["text"]
    else:
        assert saved_results[0]["content"] == [{"type": "text", "text": "Recording failed"}]
    payload = await continue_in_new_process(tmp_path, metadata["path"])
    assert [m for m in payload["messages"] if m["role"] == "tool"] == [
        {"role": "tool", "tool_call_id": "failed-call", "content": saved_results[0]["content"][0]["text"]}
    ]
    assert not path.exists()


async def test_reopened_session_uses_selected_branch_in_http_history(tmp_path: Path) -> None:
    session = await create_session(cwd=tmp_path, sessions_root="sessions")
    async with httpx.AsyncClient(
        transport=httpx.MockTransport(lambda _: httpx.Response(200, content=sse(chunk("Saved.", finish="stop"))))
    ) as client:
        harness = sdk(tmp_path, client, session=session)
        await harness.prompt("Keep this")
        branch_point = await session.get_leaf_id()
        await harness.prompt("Abandoned branch")
        await session.move_to(branch_point)

    metadata = await session.get_metadata()
    payload = await continue_in_new_process(tmp_path, metadata["path"])
    assert payload["messages"][1:] == [
        {"role": "user", "content": "Keep this"},
        {"role": "assistant", "content": "Saved."},
        {"role": "user", "content": "What was recorded?"},
    ]
    reopened = await open_session(metadata["path"])
    assert any("Abandoned branch" in str(e.get("message", {}).get("content")) for e in await reopened.get_entries())
