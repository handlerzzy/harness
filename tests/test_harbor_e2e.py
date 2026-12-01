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


@pytest.mark.skipif(not os.getenv("ASTER_HARBOR_TEST_TASK"), reason="Harbor task image not configured")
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
                    1: (
                        "bash",
                        {
                            "command": "dd if=/dev/zero of=/logs/agent/quota-probe bs=1M count=1 2>/dev/null && "
                            "{ if dd if=/dev/zero of=/logs/agent/quota-probe bs=1M count=24 "
                            "2>/tmp/aster-quota-error; then echo ASTER_QUOTA_UNBOUNDED; "
                            "elif grep -q 'No space left' /tmp/aster-quota-error; then echo ASTER_QUOTA_BOUNDED; "
                            "fi; }; rm -f /logs/agent/quota-probe /tmp/aster-quota-error"
                        },
                    ),
                    2: ("read", {"path": "package.json"}),
                    3: ("bash", {"command": "test -f package.json && test -d node_modules"}),
                    4: ("write", {"path": "aster-parent-check.txt", "content": "parent\n"}),
                    5: ("subagent", {"task": "Write aster-worker-check.txt"}),
                    6: ("wait_child", {"timeout": 30}),
                }
                spec = actions.get(turn)
                if turn == 7:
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

    server = ThreadingHTTPServer(("127.0.0.1", 0), Handler)
    thread = threading.Thread(target=server.serve_forever, daemon=True)
    thread.start()
    try:
        env = dict(
            os.environ,
            ASTER_API_KEY=key,
            ASTER_MODEL_ID="controlled",
            ASTER_BASE_URL=f"http://127.0.0.1:{server.server_port}/v1",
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
            "offline_docker:OfflineDockerEnvironment",
            "-n",
            "1",
            "-a",
            "aster_agent:AsterAgent",
            "-m",
            "controlled",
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
        session = json.loads((agent / "session.json").read_text())
        probe = next(entry["message"] for entry in session if entry.get("message", {}).get("toolCallId") == "parent-1")
        assert "ASTER_QUOTA_BOUNDED" in probe["details"]["output"]
        assert list((agent / "child-sessions").glob("*.json"))
        assert (agent / "source.tar").is_file()
        assert json.loads((agent / "aster-manifest.json").read_text())["reported_models"] == ["controlled-returned"]
        for suffix, extra, expected in (
            ("env", ["--ae", "INJECTED=benign"], "ValueError"),
            ("verifier", [], "requires Harbor verification"),
        ):
            negative = harbor.copy()
            negative[negative.index("controlled", negative.index("--job-name"))] = suffix
            if suffix == "verifier":
                negative.remove("--disable-verification")
            result = subprocess.run(negative + extra, env=env, capture_output=True, text=True, timeout=300, check=False)
            diagnostic = result.stdout + result.stderr
            for path in (output / suffix).rglob("exception.txt"):
                diagnostic += path.read_text()
            assert expected in diagnostic
        for path in output.rglob("*"):
            if path.is_file():
                assert key.encode() not in path.read_bytes(), path
    finally:
        server.shutdown()
        server.server_close()
        thread.join()


@pytest.mark.skipif(not os.getenv("ASTER_HARBOR_TEST_TASK"), reason="Harbor task image not configured")
def test_harbor_rejects_image_with_unbounded_volume(tmp_path: Path) -> None:
    root = Path(__file__).resolve().parents[1]
    image = "aster-volume-test-" + secrets.token_hex(8)
    base = (
        "ghcr.io/scaleapi/swe-bench_pro-v2@"
        "sha256:59acd02e331ac2cd1fb9f3d4d72e8922b01b4e7c1dc1e9130c3cd2cf44c9786d"
    )
    subprocess.run(
        ["docker", "build", "--pull=false", "-q", "-t", image, "-"],
        input=f"FROM {base}\nVOLUME /aster-unbounded\n",
        text=True,
        capture_output=True,
        check=True,
        timeout=300,
    )
    try:
        task = tmp_path / "task"
        (task / "environment").mkdir(parents=True)
        (task / "instruction.md").write_text("No work required.\n")
        (task / "environment" / "Dockerfile").write_text(f"FROM {image}\n")
        (task / "task.toml").write_text(
            f'[environment]\ndocker_image = "{image}"\ncpus = 1\nmemory_mb = 4096\nstorage_mb = 10240\n'
        )
        output = tmp_path / "jobs"
        env = dict(os.environ, PYTHONPATH=f"{root / 'src'}:{root / 'evaluation/harbor'}")
        subprocess.run(
            [
                "harbor", "run", "-p", str(task), "-e", "offline_docker:OfflineDockerEnvironment", "-a", "nop",
                "--disable-verification", "-o", str(output), "--job-name", "volume", "-y",
            ],
            env=env,
            capture_output=True,
            timeout=300,
            check=True,
        )
        trial = json.loads(next(output.glob("volume/*/result.json")).read_text())
        assert "unexpected writable mount" in trial["exception_info"]["exception_message"]
    finally:
        subprocess.run(["docker", "image", "rm", image], capture_output=True, check=False, timeout=60)


@pytest.mark.skipif(not os.getenv("ASTER_HARBOR_TEST_TASK"), reason="Harbor task image not configured")
def test_harbor_file_export_preserves_existing_host_artifact(tmp_path: Path) -> None:
    root = Path(__file__).resolve().parents[1]
    (tmp_path / "export_probe.py").write_text(
        "from harbor.agents.base import BaseAgent\n"
        "class ExportProbe(BaseAgent):\n"
        "    @staticmethod\n"
        "    def name(): return 'export-probe'\n"
        "    def version(self): return '1'\n"
        "    async def setup(self, environment): pass\n"
        "    async def run(self, instruction, environment, context):\n"
        "        self.logs_dir.mkdir(parents=True, exist_ok=True)\n"
        "        target = self.logs_dir / 'existing.txt'\n"
        "        target.write_text('preserved')\n"
        "        result = await environment.exec('printf changed > /tmp/export-probe')\n"
        "        if result.return_code: raise RuntimeError('probe setup failed')\n"
        "        try:\n"
        "            await environment.download_file('/tmp/export-probe', target)\n"
        "        except FileExistsError:\n"
        "            pass\n"
        "        context.metadata = {'existing': target.read_text()}\n"
    )
    output = tmp_path / "jobs"
    env = dict(os.environ, PYTHONPATH=f"{tmp_path}:{root / 'src'}:{root / 'evaluation/harbor'}")
    subprocess.run(
        [
            "harbor", "run", "-p", env["ASTER_HARBOR_TEST_TASK"], "-e", "offline_docker:OfflineDockerEnvironment",
            "-a", "export_probe:ExportProbe", "--disable-verification", "-o", str(output), "--job-name", "export", "-y",
        ],
        env=env,
        capture_output=True,
        timeout=300,
        check=True,
    )
    trial = json.loads(next(output.glob("export/*/result.json")).read_text())
    assert trial["exception_info"] is None
    assert trial["agent_result"]["metadata"]["existing"] == "preserved"
