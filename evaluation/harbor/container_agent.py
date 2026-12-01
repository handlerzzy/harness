"""Run the full repository task in a Harbor environment with an offline relay."""

from __future__ import annotations

import argparse
import asyncio
import hashlib
import json
import shutil
import signal
import subprocess
import threading
import time
import uuid
from http.server import BaseHTTPRequestHandler, ThreadingHTTPServer
from pathlib import Path

from aster_harness import TaskConfig, start_task
from aster_harness._task_worktree import capture_git


class MailboxServer(ThreadingHTTPServer):
    daemon_threads = True

    def __init__(self, mailbox: Path, timeout: int) -> None:
        self.mailbox = mailbox
        self.timeout = timeout
        super().__init__(("127.0.0.1", 0), MailboxHandler)


class MailboxHandler(BaseHTTPRequestHandler):
    server: MailboxServer

    def log_message(self, *args: object) -> None:
        pass

    def do_POST(self) -> None:
        if self.path != "/v1/chat/completions":
            self.send_error(404)
            return
        try:
            length = int(self.headers.get("Content-Length", "-1"))
        except ValueError:
            length = -1
        if not 0 <= length <= 32 * 1024 * 1024:
            self.send_error(413)
            return
        data = self.rfile.read(length)
        name = uuid.uuid4().hex
        pending = self.server.mailbox / (name + ".tmp")
        pending.write_bytes(data)
        pending.rename(self.server.mailbox / (name + ".request"))
        result = self.server.mailbox / (name + ".response")
        deadline = time.monotonic() + self.server.timeout
        while not result.is_file() and time.monotonic() < deadline:
            time.sleep(0.05)
        if not result.is_file():
            self.send_error(504)
            return
        raw = result.read_bytes()
        result.unlink(missing_ok=True)
        try:
            status, body = raw.split(b"\n", 1)
            code = int(status)
            if not 100 <= code <= 599:
                raise ValueError("invalid relay status")
        except ValueError:
            self.send_error(502)
            return
        self.send_response(code)
        self.send_header("Content-Type", "text/event-stream" if code == 200 else "application/json")
        self.send_header("Content-Length", str(len(body)))
        self.end_headers()
        self.wfile.write(body)


async def run(config_path: Path, instruction_path: Path) -> int:
    config = json.loads(await asyncio.to_thread(config_path.read_text))
    mailbox = Path(config["mailbox"])
    await asyncio.to_thread(mailbox.mkdir, parents=True, exist_ok=False)
    server = MailboxServer(mailbox, config["request_timeout"])
    thread = threading.Thread(target=server.serve_forever, daemon=True)
    thread.start()
    logs = Path(config["logs_dir"])
    await asyncio.to_thread(logs.mkdir, parents=True, exist_ok=True)
    task = None
    try:
        task = await start_task(
            TaskConfig(
                repository=Path(config["repository"]),
                storage_dir=Path(config["storage"]),
                goal=await asyncio.to_thread(instruction_path.read_text),
                api_key="aster-relay-placeholder",
                base_url=f"http://127.0.0.1:{server.server_port}/v1",
                model_id=config["model_id"],
                provider=config["provider"],
                thinking_level=config["thinking_level"],
                context_window=config["context_window"],
                max_tokens=config["max_tokens"],
                workspace_bytes=config["workspace_bytes"],
                snapshot_bytes=config["snapshot_bytes"],
                output_bytes=config["output_bytes"],
                trace_bytes=config["trace_bytes"],
                command_timeout=config["command_timeout"],
                task_timeout=config["task_timeout"],
                max_model_attempts=config["max_model_attempts"],
                token_budget=config["token_budget"],
                worker_capacity=config["worker_capacity"],
                stream_max_retries=config["stream_max_retries"],
                max_verification_repairs=config["max_verification_repairs"],
                max_repeated_tool_failures=config["max_repeated_tool_failures"],
                worker_include_paths=tuple(config["worker_include_paths"]),
                runtime_dependency_paths=tuple(config["runtime_dependency_paths"]),
                verification_command=config["verification_command"],
            )
        )
        loop = asyncio.get_running_loop()
        for sig in (signal.SIGTERM, signal.SIGINT):
            loop.add_signal_handler(sig, lambda: asyncio.create_task(task.cancel()))
        try:
            result = await task.result()
        finally:
            for sig in (signal.SIGTERM, signal.SIGINT):
                loop.remove_signal_handler(sig)
        source_dir = Path(config["storage"]) / result.task_id
        for name in ("events.jsonl", "session.json", "report.json", "child-results.jsonl", "runtime-dependencies.json"):
            path = source_dir / name
            if path.is_file():
                shutil.copy2(path, logs / name)
        for name in ("child-sessions", "logs"):
            path = source_dir / name
            if path.is_dir():
                shutil.copytree(path, logs / name)
        status = {
            "task_id": result.task_id,
            "reason": result.reason,
            "patch_complete": result.patch_complete,
            "patch_sha256": None,
            "trace_complete": result.trace_complete,
            "verification": result.verification,
            "error": result.error,
        }
        if result.patch and result.patch_complete:
            patch = result.patch.read_bytes()
            before = result.baseline_sha256
            after = hashlib.sha256(
                await asyncio.to_thread(
                    capture_git,
                    Path(config["repository"]),
                    config["workspace_bytes"],
                    tuple(config["worker_include_paths"]),
                )
            ).hexdigest()
            if before != after:
                raise ValueError("task repository changed while the agent ran")
            (logs / "model.patch").write_bytes(patch)
            status["patch_sha256"] = hashlib.sha256(patch).hexdigest()
            if patch:
                for flags in (("--check",), ()):
                    completed = await asyncio.to_thread(
                        subprocess.run,
                        ["git", "-C", config["repository"], "apply", "--binary", *flags, str(logs / "model.patch")],
                        capture_output=True,
                        timeout=120,
                        check=False,
                    )
                    if completed.returncode:
                        raise ValueError("task patch could not be applied to the task repository")
        (logs / "aster-result.json").write_text(json.dumps(status, indent=2))
        return 0 if result.reason == "completed" and result.patch_complete else 1
    finally:
        await asyncio.to_thread(server.shutdown)
        server.server_close()
        thread.join(timeout=5)


def main() -> int:
    parser = argparse.ArgumentParser()
    parser.add_argument("--config", type=Path, required=True)
    parser.add_argument("--instruction", type=Path, required=True)
    args = parser.parse_args()
    return asyncio.run(run(args.config, args.instruction))


if __name__ == "__main__":
    raise SystemExit(main())
