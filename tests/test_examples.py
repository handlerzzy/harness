from __future__ import annotations

import asyncio
import json
import os
import sys
from collections.abc import Callable, Iterator
from contextlib import contextmanager
from http.server import BaseHTTPRequestHandler, ThreadingHTTPServer
from pathlib import Path
from threading import Thread
from typing import Any

import pytest

from .test_sdk import chunk, sse
from .test_sdk_coding_tools import python_command
from .test_sdk_tools import call, tool_chunk

ROOT = Path(__file__).resolve().parents[1]


@contextmanager
def model_server(respond: Callable[[dict[str, Any]], bytes]) -> Iterator[str]:
    class Handler(BaseHTTPRequestHandler):
        def do_POST(self) -> None:
            assert self.path == "/v1/chat/completions"
            payload = json.loads(self.rfile.read(int(self.headers["Content-Length"])))
            body = respond(payload)
            self.send_response(200)
            self.send_header("Content-Type", "text/event-stream")
            self.send_header("Content-Length", str(len(body)))
            self.end_headers()
            self.wfile.write(body)

        def log_message(self, format: str, *args: Any) -> None:
            pass

    server = ThreadingHTTPServer(("127.0.0.1", 0), Handler)
    thread = Thread(target=server.serve_forever, daemon=True)
    thread.start()
    try:
        yield f"http://127.0.0.1:{server.server_port}/v1"
    finally:
        server.shutdown()
        server.server_close()
        thread.join(timeout=2)


async def example(name: str, cwd: Path, url: str, *args: str) -> tuple[int, str, str]:
    env = {key: value for key, value in os.environ.items() if not key.startswith("MODEL_")}
    env.update(
        MODEL_API_KEY="example-secret",
        MODEL_BASE_URL=url,
        MODEL_ID="acceptance-model",
        MODEL_CONTEXT_WINDOW="32000",
        MODEL_MAX_TOKENS="2048",
    )
    process = await asyncio.create_subprocess_exec(
        sys.executable,
        str(ROOT / "examples" / name),
        *args,
        cwd=cwd,
        env=env,
        stdout=asyncio.subprocess.PIPE,
        stderr=asyncio.subprocess.PIPE,
    )
    try:
        stdout, stderr = await asyncio.wait_for(process.communicate(), 15)
    finally:
        if process.returncode is None:
            process.kill()
            await process.wait()
    return process.returncode, stdout.decode(), stderr.decode()


async def test_cli_saves_and_reopens_session_in_new_process(tmp_path: Path) -> None:
    requests: list[dict[str, Any]] = []

    def respond(payload: dict[str, Any]) -> bytes:
        requests.append(payload)
        return sse(chunk("Remembered.", finish="stop"))

    with model_server(respond) as url:
        code, out, err = await example("chat.py", tmp_path, url, "--sessions-root", "sessions", "Remember apricot")
        assert code == 0, err
        path = next((tmp_path / "sessions").rglob("*.jsonl"))
        assert str(path) in err
        assert "Remembered." in out
        code, _, err = await example("chat.py", tmp_path, url, "--session", str(path), "What did I say?")
        assert code == 0, err

    assert requests[-1]["messages"][-3:] == [
        {"role": "user", "content": "Remember apricot"},
        {"role": "assistant", "content": "Remembered."},
        {"role": "user", "content": "What did I say?"},
    ]
    assert "example-secret" not in path.read_text()


@pytest.mark.parametrize("fake_verification", [False, True], ids=["real-command", "forged-marker"])
async def test_task_example_repairs_verifies_and_reopens_real_jsonl(tmp_path: Path, fake_verification: bool) -> None:
    requests: list[dict[str, Any]] = []
    responses = [
        sse(tool_chunk(call(0, '{"path":"calculator.py"}', call_id="read", name="read"), finish="tool_calls")),
        sse(
            tool_chunk(
                call(0, '{"path":"calculator.py","oldText":"a - b","newText":"a + b"}', call_id="edit", name="edit"),
                call(1, '{"path":"repair.txt","content":"Fixed addition."}', call_id="write", name="write"),
                call(
                    2,
                    json.dumps(
                        {
                            "command": "echo verified"
                            if fake_verification
                            else python_command(
                                "from calculator import add; assert [add(2, 3), add(-4, 1), add(0, 0)] == [5, -3, 0]; print('verified')"
                            )
                        }
                    ),
                    call_id="verify",
                    name="bash",
                ),
                finish="tool_calls",
            )
        ),
        sse(chunk("Validated using the command result.", finish="stop")),
        sse(chunk("The saved command succeeded.", finish="stop")),
    ]

    def respond(payload: dict[str, Any]) -> bytes:
        requests.append(payload)
        return responses[len(requests) - 1]

    report_path = tmp_path / "acceptance.json"
    with model_server(respond) as url:
        code, out, err = await example(
            "coding_task.py", tmp_path, url, "--cwd", str(tmp_path), "--report", str(report_path)
        )
    assert (tmp_path / "calculator.py").read_text() == "def add(a, b):\n    return a + b\n"
    assert (tmp_path / "repair.txt").read_text() == "Fixed addition."
    assert requests[1]["messages"][-1]["content"] == "def add(a, b):\n    return a - b\n"
    results = requests[2]["messages"][-3:]
    assert [message["tool_call_id"] for message in results] == ["edit", "write", "verify"]
    assert "verified" in results[-1]["content"] and "Exit code: 0" in results[-1]["content"]
    report = json.loads(report_path.read_text())
    if fake_verification:
        assert code == 1, out
        assert report["status"] == "failed"
        assert report["model_consumed_validation"] is False
        assert "validation_exit_code" not in report
        return
    assert code == 0, err
    assert "PASS" in out
    assert requests[3]["messages"][1:-2] == requests[2]["messages"][1:]
    assert report["status"] == "passed"
    assert report["validation_exit_code"] == 0
    assert report["tools"] == ["read", "edit", "write", "bash"]
    assert report["session_reopened"] is True
    assert "example-secret" not in report_path.read_text()
    session_path = Path(report["session"])
    assert await asyncio.to_thread(session_path.is_file)
    assert "example-secret" not in await asyncio.to_thread(session_path.read_text)


async def test_task_rejects_model_success_claim_without_file_and_command_evidence(tmp_path: Path) -> None:
    with model_server(lambda _: sse(chunk("All fixed and verified!", finish="stop"))) as url:
        code, _, _ = await example("coding_task.py", tmp_path, url, "--cwd", str(tmp_path), "--report", "report.json")
    assert code == 1
    report = json.loads((tmp_path / "report.json").read_text())
    assert report["status"] == "failed"
    assert report["tools"] == []
    assert (tmp_path / "calculator.py").read_text() == "def add(a, b):\n    return a - b\n"


@pytest.mark.parametrize("limit", ["0", "2048", "nonsense"])
async def test_cli_rejects_invalid_limits_without_making_requests(tmp_path: Path, limit: str) -> None:
    env = {key: value for key, value in os.environ.items() if not key.startswith("MODEL_")}
    env.update(
        MODEL_API_KEY="secret",
        MODEL_BASE_URL="http://unused.invalid",
        MODEL_ID="x",
        MODEL_CONTEXT_WINDOW=limit,
        MODEL_MAX_TOKENS="2048",
    )
    process = await asyncio.create_subprocess_exec(
        sys.executable,
        str(ROOT / "examples/chat.py"),
        "hello",
        cwd=tmp_path,
        env=env,
        stdout=asyncio.subprocess.PIPE,
        stderr=asyncio.subprocess.PIPE,
    )
    _, err = await asyncio.wait_for(process.communicate(), 5)
    assert process.returncode == 2
    assert b"MODEL_CONTEXT_WINDOW > MODEL_MAX_TOKENS" in err
