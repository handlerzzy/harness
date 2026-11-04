"""Run with an isolated wheel environment's Python, outside the source checkout."""

from __future__ import annotations

import asyncio
import json
import sys
import tempfile
from importlib.metadata import version
from pathlib import Path
from typing import Any

import httpx

import aster_harness
from aster_harness import create_harness, create_session, open_session


async def smoke() -> None:
    requests: list[dict[str, Any]] = []

    def respond(request: httpx.Request) -> httpx.Response:
        assert str(request.url) == "https://wheel.invalid/v1/chat/completions"
        payload = json.loads(request.content)
        requests.append(payload)
        if len(requests) == 1:
            delta: dict[str, Any] = {
                "tool_calls": [
                    {
                        "index": 0,
                        "id": "read-wheel",
                        "type": "function",
                        "function": {"name": "read", "arguments": '{"path":"note.txt"}'},
                    }
                ]
            }
            finish = "tool_calls"
        else:
            delta = {"content": "Installed SDK works."}
            finish = "stop"
        body = {"choices": [{"index": 0, "delta": delta, "finish_reason": finish}]}
        return httpx.Response(200, text=f"data: {json.dumps(body)}\n\ndata: [DONE]\n\n")

    with tempfile.TemporaryDirectory(prefix="aster-wheel-") as directory:
        cwd = Path(directory)
        (cwd / "note.txt").write_text("wheel boundary verified", encoding="utf-8")
        session = await create_session(cwd=cwd, sessions_root="sessions")
        async with httpx.AsyncClient(transport=httpx.MockTransport(respond)) as client:
            options: dict[str, Any] = dict(
                api_key="offline-wheel-secret",
                base_url="https://wheel.invalid/v1",
                model_id="wheel-model",
                context_window=8192,
                max_tokens=256,
                cwd=cwd,
                http_client=client,
                builtin_tools=True,
            )
            harness = create_harness(**options, session=session)
            events: list[dict[str, Any]] = []
            unsubscribe = harness.subscribe(events.append)
            result = await asyncio.wait_for(harness.prompt("Read note.txt"), 5)
            unsubscribe()
            assert result["stopReason"] == "stop"
            assert requests[1]["messages"][-1] == {
                "role": "tool",
                "tool_call_id": "read-wheel",
                "content": "wheel boundary verified",
            }
            assert any(event["type"] == "tool_execution_end" and not event["isError"] for event in events)
            assert events[-1]["type"] == "settled"
            reopened = await open_session((await session.get_metadata())["path"])
            continued = create_harness(**options, session=reopened)
            assert (await asyncio.wait_for(continued.prompt("What was read?"), 5))["stopReason"] == "stop"
            assert requests[-1]["messages"][1:-2] == requests[1]["messages"][1:]


if __name__ == "__main__":
    package = Path(aster_harness.__file__).resolve()
    assert package.is_relative_to(Path(sys.prefix).resolve()), f"Not installed in the isolated environment: {package}"
    assert aster_harness.__version__ == version("aster-harness")
    assert package.with_name("py.typed").is_file()
    asyncio.run(smoke())
    print(f"Wheel SDK/HTTP/tools/JSONL/reopen passed: {package}")
