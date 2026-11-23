from __future__ import annotations

import os
import subprocess
import sys
from pathlib import Path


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


def test_cli_executes_and_saves_report(tmp_path):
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
            ],
            capture_output=True,
            text=True,
            env=env,
            cwd=tmp_path,
            timeout=30,
        )
    finally:
        server.shutdown()
        thread.join()
        server.server_close()
    assert completed.returncode == 0, completed.stderr + completed.stdout
    report = json.loads(completed.stdout)
    assert report["reason"] == "completed"
    assert report["commands"][0]["exit_code"] == 0
    assert Path(report["patch"]).is_file()
    assert Path(report["session"]).is_file()
    assert Path(report["report"]).is_file()
    assert "secret-cli-sentinel" not in completed.stdout
    assert (source / "note.txt").read_text() == "before\n"
