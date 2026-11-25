from __future__ import annotations

import os
import subprocess
import sys
from pathlib import Path
from queue import Queue
from threading import Thread

import pytest


def _read_until(stream, expected):
    lines = Queue()

    def read():
        collected = ""
        while line := stream.readline():
            collected += line
            if expected in line:
                lines.put((collected, line.split()[-1]))
                return
        lines.put((collected, None))

    Thread(target=read, daemon=True).start()
    collected, request_id = lines.get(timeout=30)
    assert request_id is not None, collected
    return collected, request_id


def test_cli_rejects_missing_model_credential_without_exposing_arguments(tmp_path):
    env = dict(os.environ)
    env.pop("ASTER_API_KEY", None)
    result = subprocess.run(
        [
            sys.executable,
            "-m",
            "aster_harness.task_cli",
            "--repository",
            str(tmp_path),
            "--output",
            str(tmp_path.parent / "out"),
            "--image",
            "sha256:" + "0" * 64,
            "--goal",
            "test",
            "--base-url",
            "https://example.invalid/v1",
            "--model",
            "test",
            "--context-window",
            "4096",
            "--max-tokens",
            "128",
            "--verify",
            "true",
        ],
        capture_output=True,
        text=True,
        env=env,
        timeout=10,
    )
    assert result.returncode != 0
    assert "ASTER_API_KEY" in result.stderr


@pytest.mark.parametrize(("interactive", "stale"), [(False, False), (True, False), (True, True)])
def test_cli_executes_and_saves_report(tmp_path, interactive, stale):
    import json
    import threading
    from http.server import BaseHTTPRequestHandler, ThreadingHTTPServer

    import pytest

    from tests.test_sdk import chunk, sse
    from tests.test_sdk_tools import call, tool_chunk

    image = os.environ.get("TASK_DOCKER_IMAGE")
    if not image:
        pytest.skip("TASK_DOCKER_IMAGE required")
    replies = [
        sse(
            tool_chunk(
                call(
                    0,
                    json.dumps({"command": "printf 'changed\\n' > note.txt; test -s note.txt"}),
                    call_id="verify-1",
                    name="bash",
                ),
                finish="tool_calls",
            )
        ),
        sse(chunk("done", finish="stop")),
    ]

    class Handler(BaseHTTPRequestHandler):
        def do_POST(self):
            self.rfile.read(int(self.headers["Content-Length"]))
            body = replies.pop(0)
            self.send_response(200)
            self.send_header("Content-Type", "text/event-stream")
            self.send_header("Content-Length", str(len(body)))
            self.end_headers()
            self.wfile.write(body)

        def log_message(self, *args):
            pass

    server = ThreadingHTTPServer(("127.0.0.1", 0), Handler)
    thread = threading.Thread(target=server.serve_forever, daemon=True)
    thread.start()
    source = tmp_path / "source"
    source.mkdir()
    (source / "note.txt").write_text("before\n")
    env = {**os.environ, "ASTER_API_KEY": "secret-cli-sentinel"}
    cli = (
        [os.environ["ASTER_TEST_CLI"]]
        if "ASTER_TEST_CLI" in os.environ
        else [sys.executable, "-m", "aster_harness.task_cli"]
    )
    try:
        command = [
            *cli,
            "--repository",
            str(source),
            "--output",
            str(tmp_path / "out"),
            "--image",
            image,
            "--goal",
            "change the note and test it",
            "--base-url",
            f"http://127.0.0.1:{server.server_port}/v1",
            "--model",
            "test",
            "--context-window",
            "4096",
            "--max-tokens",
            "128",
            "--verify",
            "test -s note.txt",
            *(["--policy", "interactive"] if interactive else []),
        ]
        if interactive:
            process = subprocess.Popen(
                command,
                stdin=subprocess.PIPE,
                stdout=subprocess.PIPE,
                stderr=subprocess.PIPE,
                text=True,
                env=env,
                cwd=tmp_path,
            )
            prefix = ""
            try:
                assert process.stderr is not None and process.stdin is not None
                first_id = ""
                for index in range(2):
                    collected, current_id = _read_until(process.stderr, "Approval required: approve ")
                    prefix += collected
                    if index == 0:
                        first_id = current_id
                    process.stdin.write("approve " + (first_id if stale else current_id) + "\n")
                    process.stdin.flush()
                stdout, stderr = process.communicate(timeout=30)
                completed = subprocess.CompletedProcess(command, process.returncode, stdout, prefix + stderr)
            finally:
                if process.poll() is None:
                    process.kill()
                    process.wait()
        else:
            completed = subprocess.run(command, capture_output=True, text=True, env=env, cwd=tmp_path, timeout=30)
    finally:
        server.shutdown()
        thread.join()
        server.server_close()
    if stale:
        assert completed.returncode == 1, completed.stderr + completed.stdout
        report = json.loads(completed.stdout)
        assert report["reason"] == "failed"
        assert report["verification"] == "not_run"
        audit = Path(report["trace"]).parent / "approvals.jsonl"
        assert json.loads(audit.read_text().splitlines()[-1])["decision"] == "denied"
        return
    assert completed.returncode == 0, completed.stderr + completed.stdout
    if interactive:
        assert completed.stderr.count("Approval required") == 2
        assert "printf" in completed.stderr
    report = json.loads(completed.stdout)
    assert report["reason"] == "completed"
    assert report["commands"][0]["exit_code"] == 0
    assert Path(report["patch"]).is_file()
    assert Path(report["session"]).is_file()
    assert Path(report["report"]).is_file()
    assert "secret-cli-sentinel" not in completed.stdout
    assert (source / "note.txt").read_text() == "before\n"


@pytest.mark.parametrize("interactive", [False, True])
def test_cli_interrupt_waits_for_cleanup_and_returns_cancelled(tmp_path, interactive):
    import json
    import signal
    import threading
    import time
    from http.server import BaseHTTPRequestHandler, ThreadingHTTPServer

    import pytest

    from tests.test_sdk import chunk, sse

    image = os.environ.get("TASK_DOCKER_IMAGE")
    if not image:
        pytest.skip("TASK_DOCKER_IMAGE required")

    class Handler(BaseHTTPRequestHandler):
        def do_POST(self):
            self.rfile.read(int(self.headers["Content-Length"]))
            body = sse(chunk("done", finish="stop"))
            self.send_response(200)
            self.send_header("Content-Type", "text/event-stream")
            self.send_header("Content-Length", str(len(body)))
            self.end_headers()
            self.wfile.write(body)

        def log_message(self, *args):
            pass

    server = ThreadingHTTPServer(("127.0.0.1", 0), Handler)
    thread = threading.Thread(target=server.serve_forever, daemon=True)
    thread.start()
    source = tmp_path / "source"
    source.mkdir()
    cli = (
        [os.environ["ASTER_TEST_CLI"]]
        if "ASTER_TEST_CLI" in os.environ
        else [sys.executable, "-m", "aster_harness.task_cli"]
    )
    process = subprocess.Popen(
        [
            *cli,
            "--repository",
            str(source),
            "--output",
            str(tmp_path / "out"),
            "--image",
            image,
            "--goal",
            "verify",
            "--base-url",
            f"http://127.0.0.1:{server.server_port}/v1",
            "--model",
            "test",
            "--context-window",
            "4096",
            "--max-tokens",
            "128",
            "--verify",
            "echo partial > note; sleep 60",
            *(["--policy", "interactive"] if interactive else []),
        ],
        stdin=subprocess.PIPE if interactive else None,
        cwd=tmp_path,
        env={**os.environ, "ASTER_API_KEY": "cli-cancel-secret"},
        stdout=subprocess.PIPE,
        stderr=subprocess.PIPE,
        text=True,
    )
    try:
        assert process.stderr is not None
        _read_until(process.stderr, "Approval required" if interactive else "tool_execution_start")
        if interactive:
            assert process.stdin is not None
            process.stdin.write("y")
            process.stdin.flush()
        else:
            time.sleep(0.5)
        process.send_signal(signal.SIGINT)
        stdout, stderr = process.communicate(timeout=20)
        assert process.returncode == 130, stderr + stdout
        result = json.loads(stdout)
        assert result["reason"] == "cancelled"
        assert result["verification"] == ("not_run" if interactive else "incomplete")
        if not interactive:
            assert result["patch_complete"] is False
    finally:
        if process.poll() is None:
            process.kill()
            process.wait()
        server.shutdown()
        thread.join()
        server.server_close()


def test_installed_cli_reports_two_child_identities(tmp_path):
    import json
    import threading
    from http.server import BaseHTTPRequestHandler, ThreadingHTTPServer

    from tests.test_sdk import chunk, sse
    from tests.test_sdk_tools import call, tool_chunk

    image = os.environ.get("TASK_DOCKER_IMAGE")
    if not image:
        pytest.skip("TASK_DOCKER_IMAGE required")
    source = tmp_path / "source"
    source.mkdir()
    started = [threading.Event(), threading.Event()]
    release = threading.Event()
    parent_calls = 0
    lock = threading.Lock()

    class Handler(BaseHTTPRequestHandler):
        def do_POST(self):
            nonlocal parent_calls
            request = json.loads(self.rfile.read(int(self.headers["Content-Length"])))
            messages = request["messages"]
            if "read-only child" in messages[0].get("content", ""):
                index = 0 if "first investigation" in str(messages[-1]["content"]) else 1
                started[index].set()
                release.wait(timeout=15)
                delta = chunk(json.dumps({"conclusion": "done", "evidence": [], "unresolved": []}), finish="stop")
            else:
                with lock:
                    parent_calls += 1
                    number = parent_calls
                if number <= 2:
                    goal = ("first investigation", "second investigation")[number - 1]
                    delta = tool_chunk(
                        call(0, json.dumps({"goal": goal}), call_id=f"d{number}", name="delegate"), finish="tool_calls"
                    )
                elif number == 3:
                    assert all(event.wait(timeout=15) for event in started)
                    release.set()
                    delta = tool_chunk(
                        call(0, json.dumps({"command": "printf changed > note.txt"}), call_id="write", name="bash"),
                        finish="tool_calls",
                    )
                elif number <= 5:
                    delta = tool_chunk(
                        call(0, json.dumps({"timeout": 5}), call_id=f"wait{number}", name="wait_child"),
                        finish="tool_calls",
                    )
                else:
                    delta = chunk("done", finish="stop")
            body = sse(delta)
            self.send_response(200)
            self.send_header("Content-Type", "text/event-stream")
            self.send_header("Content-Length", str(len(body)))
            self.end_headers()
            self.wfile.write(body)

        def log_message(self, *args):
            pass

    server = ThreadingHTTPServer(("127.0.0.1", 0), Handler)
    thread = threading.Thread(target=server.serve_forever, daemon=True)
    thread.start()
    cli = (
        [os.environ["ASTER_TEST_CLI"]]
        if "ASTER_TEST_CLI" in os.environ
        else [sys.executable, "-m", "aster_harness.task_cli"]
    )
    try:
        completed = subprocess.run(
            [
                *cli,
                "--repository",
                str(source),
                "--output",
                str(tmp_path / "out"),
                "--image",
                image,
                "--goal",
                "Investigate with two children and write note",
                "--base-url",
                f"http://127.0.0.1:{server.server_port}/v1",
                "--model",
                "test",
                "--context-window",
                "8192",
                "--max-tokens",
                "256",
                "--verify",
                "test -s note.txt",
            ],
            capture_output=True,
            text=True,
            cwd=tmp_path,
            env={**os.environ, "ASTER_API_KEY": "cli-test-secret"},
            timeout=45,
        )
    finally:
        release.set()
        server.shutdown()
        thread.join()
        server.server_close()
    assert completed.returncode == 0, completed.stderr + completed.stdout
    result = json.loads(completed.stdout)
    trace = [json.loads(line) for line in Path(result["trace"]).read_text().splitlines()]
    children = [event for event in trace if event.get("type") == "child_started"]
    assert len(children) == 2
    assert len({event["agent_id"] for event in children}) == 2
    for child in children:
        assert f"agent={child['agent_id']} parent={child['parent_agent_id']} run={child['run_id']}" in completed.stderr
    assert result["resources_released"]
