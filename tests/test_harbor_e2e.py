"""Opt-in Harbor acceptance using a real task image and a controlled model."""

import hashlib
import json
import os
import secrets
import subprocess
import threading
from http.server import BaseHTTPRequestHandler, ThreadingHTTPServer
from pathlib import Path

import pytest


@pytest.mark.skipif(
    not (os.getenv("ASTER_HARBOR_TEST_TASK") and os.getenv("ASTER_HARBOR_TEST_MODEL_HOST")),
    reason="Harbor task image and container-reachable controlled model host not configured",
)
def test_harbor_single_task_includes_integrated_worker(tmp_path: Path) -> None:
    root = Path(__file__).resolve().parents[1]
    key = secrets.token_hex(24)
    calls = {"parent": 0, "child": 0}

    class Handler(BaseHTTPRequestHandler):
        def log_message(self, *args: object) -> None:
            pass

        def do_POST(self) -> None:
            assert self.headers.get("Authorization") == "Bearer " + key
            payload = json.loads(self.rfile.read(int(self.headers["Content-Length"])))
            users = [m.get("content", "") for m in payload["messages"] if m.get("role") == "user"]
            child = bool(users and "Write aster-worker-check.txt" in str(users[0]))
            who = "child" if child else "parent"
            calls[who] += 1
            turn = calls[who]
            spec = None
            if child and turn == 1:
                spec = ("write", {"path": "aster-worker-check.txt", "content": "worker\n"})
            if not child:
                actions = {
                    1: ("read", {"path": "package.json"}),
                    2: ("bash", {"command": "test -f package.json && test -d node_modules"}),
                    3: ("write", {"path": "aster-parent-check.txt", "content": "parent\n"}),
                    4: ("subagent", {"task": "Write aster-worker-check.txt"}),
                    5: ("wait_child", {"timeout": 30}),
                }
                spec = actions.get(turn)
                if turn == 6:
                    for message in payload["messages"]:
                        if message.get("role") != "tool":
                            continue
                        try:
                            obj = json.loads(message.get("content", ""))
                        except (TypeError, ValueError):
                            continue
                        if obj.get("status") == "started" and "worker_id" in obj:
                            spec = ("integrate_worker", {"worker_id": obj["worker_id"], "run_id": obj["run_id"]})
                            break
            if spec:
                name, args = spec
                delta = {
                    "tool_calls": [
                        {"index": 0, "id": f"{who}-{turn}", "function": {"name": name, "arguments": json.dumps(args)}}
                    ]
                }
                finish = "tool_calls"
            else:
                delta, finish = {"content": "controlled task complete"}, "stop"
            body = (
                "data: "
                + json.dumps(
                    {"model": "controlled-returned", "choices": [{"index": 0, "delta": delta, "finish_reason": finish}]}
                )
                + "\n\ndata: [DONE]\n\n"
            ).encode()
            self.send_response(200)
            self.send_header("Content-Type", "text/event-stream")
            self.send_header("Content-Length", str(len(body)))
            self.end_headers()
            self.wfile.write(body)

    server = ThreadingHTTPServer(("0.0.0.0", 0), Handler)
    thread = threading.Thread(target=server.serve_forever, daemon=True)
    thread.start()
    try:
        env = dict(
            os.environ,
            ASTER_API_KEY=key,
            ASTER_MODEL_ID="controlled",
            ASTER_BASE_URL=f"http://{os.environ['ASTER_HARBOR_TEST_MODEL_HOST']}:{server.server_port}/v1",
            PYTHONPATH=f"{root / 'src'}:{root / 'evaluation/harbor'}",
        )
        task = env["ASTER_HARBOR_TEST_TASK"]
        output = tmp_path / "jobs"
        manifest = tmp_path / "input.json"
        config = tmp_path / "config.json"
        config.write_text(
            json.dumps(
                {
                    "provider": "openai-compatible",
                    "thinking_level": "high",
                    "stream_max_retries": 2,
                    "max_verification_repairs": 2,
                    "max_repeated_tool_failures": 3,
                    "worker_include_paths": ["package.json"],
                    "runtime_dependency_paths": ["node_modules"],
                    "verification_command": "test -f package.json && test -d node_modules",
                    "request_timeout": 120,
                    "repository": "/app",
                }
            )
        )
        limits = {
            "context-window": 131072,
            "max-tokens": 4096,
            "workspace-bytes": 2000000000,
            "snapshot-bytes": 2000000000,
            "output-bytes": 10000000,
            "trace-bytes": 10000000,
            "command-timeout": 600,
            "task-timeout": 2700,
            "max-model-attempts": 200,
            "token-budget": 2000000,
            "worker-capacity": 2,
        }
        command = [
            env["ASTER_HARBOR_TEST_PYTHON"],
            "-m",
            "aster_harness.harbor_preflight",
            "--task",
            task,
            "--output",
            str(output),
        ]
        for name, value in limits.items():
            command.extend(["--" + name, str(value)])
        result = subprocess.run(command, env=env, capture_output=True, check=True, timeout=120)
        manifest.write_bytes(result.stdout)
        harbor = [
            "harbor",
            "run",
            "-p",
            task,
            "-e",
            "docker",
            "-n",
            "1",
            "-a",
            "aster_agent:AsterAgent",
            "-m",
            "controlled",
            "--allow-agent-host",
            env["ASTER_HARBOR_TEST_MODEL_HOST"],
            "--ak",
            f"input_manifest={manifest}",
            "--ak",
            f"agent_config={config}",
            "--ak",
            f"python_root={env['ASTER_HARBOR_TEST_PYTHON_ROOT']}",
            "--ak",
            f"site_packages={env['ASTER_HARBOR_TEST_SITE_PACKAGES']}",
            "-o",
            str(output),
            "--job-name",
            "controlled",
            "--disable-verification",
            "-y",
        ]
        subprocess.run(harbor, env=env, capture_output=True, check=True, timeout=1200)
        agent = next(output.glob("controlled/*/agent"))
        trial = json.loads((agent.parent / "result.json").read_text())
        assert trial["exception_info"] is None
        status = json.loads((agent / "aster-result.json").read_text())
        assert status["reason"] == "completed" and status["patch_complete"] and status["trace_complete"]
        patch = (agent / "model.patch").read_text()
        assert "aster-parent-check.txt" in patch and "aster-worker-check.txt" in patch
        assert status["patch_sha256"] == hashlib.sha256((agent / "model.patch").read_bytes()).hexdigest()
        assert list((agent / "child-sessions").glob("*.json"))
        report = json.loads((agent / "report.json").read_text())
        child = json.loads((agent / "child-results.jsonl").read_text().splitlines()[0])
        by_agent = report["budget_breakdown"]["by_agent"]
        assert by_agent["main"]["attempts"] > 0 and by_agent[child["worker_id"]]["attempts"] > 0
        assert sum(item["attempts"] for item in by_agent.values()) == report["budget"]["attempts"]
        assert sum(item["estimated_tokens"] for item in by_agent.values()) == report["budget"]["estimated_tokens"]
        assert (agent / "source.tar").is_file()
        assert json.loads((agent / "aster-manifest.json").read_text())["reported_models"] == ["controlled-returned"]
        for path in output.rglob("*"):
            if path.is_file():
                assert key.encode() not in path.read_bytes(), path
    finally:
        server.shutdown()
        server.server_close()
        thread.join()


@pytest.mark.skipif(
    not (os.getenv("ASTER_HARBOR_TEST_TASK") and os.getenv("ASTER_HARBOR_TEST_MODEL_HOST")),
    reason="Harbor task image and container-reachable controlled model host not configured",
)
@pytest.mark.parametrize("stop", ["deadline", "budget_exhausted", "cancelled", "model_failure", "ambiguous_failure"])
def test_harbor_stopped_task_preserves_partial_patch(tmp_path: Path, stop: str) -> None:
    import signal
    import time

    root = Path(__file__).resolve().parents[1]
    key = secrets.token_hex(24)
    calls = 0
    waiting = threading.Event()

    class Handler(BaseHTTPRequestHandler):
        def log_message(self, *args: object) -> None:
            pass

        def do_POST(self) -> None:
            nonlocal calls
            self.rfile.read(int(self.headers["Content-Length"]))
            calls += 1
            if calls > 1:
                if stop in {"budget_exhausted", "model_failure", "ambiguous_failure"}:
                    self.send_response(502 if stop == "ambiguous_failure" else 503)
                    self.send_header("Content-Length", "0")
                    self.end_headers()
                    return
                waiting.set()
                time.sleep(150)
                return
            delta = {
                "tool_calls": [
                    {
                        "index": 0,
                        "id": "partial",
                        "function": {
                            "name": "write",
                            "arguments": json.dumps({"path": "aster-partial.txt", "content": "partial\\n"}),
                        },
                    }
                ]
            }
            body = (
                "data: "
                + json.dumps(
                    {"model": "controlled", "choices": [{"index": 0, "delta": delta, "finish_reason": "tool_calls"}]}
                )
                + "\n\ndata: [DONE]\n\n"
            ).encode()
            self.send_response(200)
            self.send_header("Content-Type", "text/event-stream")
            self.send_header("Content-Length", str(len(body)))
            self.end_headers()
            self.wfile.write(body)

    server = ThreadingHTTPServer(("0.0.0.0", 0), Handler)
    thread = threading.Thread(target=server.serve_forever, daemon=True)
    thread.start()
    try:
        env = dict(
            os.environ,
            ASTER_API_KEY=key,
            ASTER_MODEL_ID="controlled",
            ASTER_BASE_URL=f"http://{os.environ['ASTER_HARBOR_TEST_MODEL_HOST']}:{server.server_port}/v1",
            PYTHONPATH=f"{root / 'src'}:{root / 'evaluation/harbor'}",
        )
        output = tmp_path / "jobs"
        manifest = tmp_path / "input.json"
        config = tmp_path / "config.json"
        config.write_text(
            json.dumps(
                {
                    "provider": "openai-compatible",
                    "thinking_level": "high",
                    "stream_max_retries": 0 if stop in {"model_failure", "ambiguous_failure"} else 2,
                    "max_verification_repairs": 2,
                    "max_repeated_tool_failures": 3,
                    "worker_include_paths": ["package.json"],
                    "runtime_dependency_paths": ["node_modules"],
                    "verification_command": None,
                    "request_timeout": 200,
                    "repository": "/app",
                }
            )
        )
        limits = {
            "context-window": 131072,
            "max-tokens": 4096,
            "workspace-bytes": 2000000000,
            "snapshot-bytes": 2000000000,
            "output-bytes": 10000000,
            "trace-bytes": 10000000,
            "command-timeout": 600,
            "task-timeout": 90,
            "max-model-attempts": 2 if stop == "budget_exhausted" else 200,
            "token-budget": 2000000,
            "worker-capacity": 2,
        }
        command = [
            env["ASTER_HARBOR_TEST_PYTHON"],
            "-m",
            "aster_harness.harbor_preflight",
            "--task",
            env["ASTER_HARBOR_TEST_TASK"],
            "--output",
            str(output),
        ]
        for name, value in limits.items():
            command.extend(["--" + name, str(value)])
        manifest.write_bytes(subprocess.run(command, env=env, capture_output=True, check=True, timeout=120).stdout)
        harbor = [
            "harbor",
            "run",
            "-p",
            env["ASTER_HARBOR_TEST_TASK"],
            "-e",
            "docker",
            "-n",
            "1",
            "-a",
            "aster_agent:AsterAgent",
            "-m",
            "controlled",
            "--allow-agent-host",
            env["ASTER_HARBOR_TEST_MODEL_HOST"],
            "--ak",
            f"input_manifest={manifest}",
            "--ak",
            f"agent_config={config}",
            "--ak",
            f"python_root={env['ASTER_HARBOR_TEST_PYTHON_ROOT']}",
            "--ak",
            f"site_packages={env['ASTER_HARBOR_TEST_SITE_PACKAGES']}",
            "-o",
            str(output),
            "--job-name",
            "deadline",
            "--disable-verification",
            "-y",
        ]
        if stop == "cancelled":
            process = subprocess.Popen(harbor, env=env, stdout=subprocess.PIPE, stderr=subprocess.PIPE)
            try:
                assert waiting.wait(180), "model did not reach the cancellable request"
                process.send_signal(signal.SIGINT)
                process.communicate(timeout=180)
            finally:
                if process.poll() is None:
                    process.kill()
                    process.communicate()
        else:
            subprocess.run(harbor, env=env, capture_output=True, timeout=600, check=False)
        agent = next(output.glob("deadline/*/agent"))
        status = json.loads((agent / "aster-result.json").read_text())
        assert status["reason"] == ("failed" if stop in {"model_failure", "ambiguous_failure"} else stop)
        if stop == "ambiguous_failure":
            assert status["failure_class"] == "unknown" and "HTTP 502" in status["error"]
        if stop == "model_failure":
            assert status["failure_class"] == "model_service" and "HTTP 503" in status["error"]
            report = json.loads((agent / "report.json").read_text())
            by_retry = report["budget_breakdown"]["by_retry"]
            assert by_retry["retry"]["attempts"] == 2
            assert by_retry["retry"]["unknown_attempts"] == 2
            assert sum(part["attempts"] for part in by_retry.values()) == report["budget"]["attempts"]
        assert status["resources_released"] is True
        if stop == "cancelled":
            cancellation = json.loads((agent.parent / "aster-cancellation.json").read_text())
            assert cancellation["agent_process_exited"] is True and cancellation["error"] is None
        assert status["patch_complete"]
        assert "aster-partial.txt" in (agent / "model.patch").read_text()
        assert status["patch_sha256"] == hashlib.sha256((agent / "model.patch").read_bytes()).hexdigest()
    finally:
        server.shutdown()
        server.server_close()
        thread.join()
