"""Repair a disposable project with a real model, verify it, then reopen its Session.

Invoking this script explicitly selects live service acceptance. It never supplies
model replies. Tests may point MODEL_BASE_URL at a controlled HTTP server instead.
"""

from __future__ import annotations

import argparse
import asyncio
import json
import math
import os
import shlex
import sys
import tempfile
from datetime import UTC, datetime
from pathlib import Path
from typing import Any
from urllib.parse import urlsplit

from _common import display_event, model_options

from aster_harness import create_harness, create_session, open_session
from aster_harness.harness.agent_harness import AgentHarness

BROKEN = "def add(a, b):\n    return a - b\n"
VALIDATE = "from calculator import add; assert [add(2, 3), add(-4, 1), add(0, 0)] == [5, -3, 0]; print('verified')"


def parse_args() -> argparse.Namespace:
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("--cwd", type=Path, default=os.environ.get("MODEL_CWD"), help="Disposable project directory")
    parser.add_argument(
        "--sessions-root", type=Path, default=os.environ.get("MODEL_SESSIONS_ROOT", ".sessions"), help="JSONL directory"
    )
    parser.add_argument("--report", type=Path, help="Write an acceptance report without credentials")
    parser.add_argument("--timeout", type=float, default=180, help="Seconds allowed per prompt (default: 180)")
    args = parser.parse_args()
    if not math.isfinite(args.timeout) or args.timeout <= 0:
        parser.error("--timeout must be finite and positive")
    return args


async def prompt(harness: AgentHarness, text: str, deadline_seconds: float) -> dict[str, Any]:
    task = asyncio.create_task(harness.prompt(text))
    try:
        result = await asyncio.wait_for(asyncio.shield(task), deadline_seconds)
    finally:
        if not task.done():
            await harness.abort()
            await task
    if result.get("stopReason") != "stop":
        raise RuntimeError(f"Model ended with {result.get('stopReason')}; inspect the JSONL Session.")
    return result


async def task(args: argparse.Namespace, connection: dict[str, Any], report: dict[str, Any]) -> None:
    cwd = args.cwd.resolve() if args.cwd else Path(tempfile.mkdtemp(prefix="aster-coding-task-"))
    cwd.mkdir(parents=True, exist_ok=True)
    report["cwd"] = str(cwd)
    print(f"Project: {cwd}", file=sys.stderr)
    # Never reset an existing task or silently destroy a developer's files.
    if (cwd / "calculator.py").exists() or (cwd / "repair.txt").exists():
        raise RuntimeError("Use a fresh directory without calculator.py or repair.txt.")
    (cwd / "calculator.py").write_text(BROKEN, encoding="utf-8")
    command = f"{shlex.quote(sys.executable)} -c {shlex.quote(VALIDATE)}"
    report["validation_command"] = command
    session = await create_session(cwd=cwd, sessions_root=args.sessions_root)
    report["session"] = (await session.get_metadata())["path"]
    print(f"Session: {report['session']}", file=sys.stderr)
    harness = create_harness(**connection, cwd=cwd, session=session, builtin_tools=True)
    successful: list[str] = []
    bash_commands: dict[str, str] = {}
    verified_calls: set[str] = set()
    consumed = False

    def on_event(event: dict[str, Any]) -> None:
        display_event(event)
        if event["type"] == "tool_execution_start" and event["toolName"] == "bash":
            bash_commands[event["toolCallId"]] = event["args"].get("command", "")
        if event["type"] == "tool_execution_end" and not event["isError"]:
            successful.append(event["toolName"])
            text = "\n".join(item.get("text", "") for item in event["result"]["content"])
            if (
                event["toolName"] == "bash"
                and bash_commands.pop(event["toolCallId"], None) == command
                and "verified" in text
                and "Exit code: 0" in text
            ):
                verified_calls.add(event["toolCallId"])

    def on_payload(event: dict[str, Any]) -> None:
        nonlocal consumed
        consumed |= any(
            message.get("role") == "tool" and message.get("tool_call_id") in verified_calls
            for message in event["payload"]["messages"]
        )

    unsubscribe = harness.subscribe(on_event)
    harness.on("before_provider_payload", on_payload)
    try:
        await prompt(
            harness,
            "Use read to inspect calculator.py, then edit to repair add(a, b) so it adds its inputs. "
            "Use write to create repair.txt explaining the change. "
            f"Use bash to run this exact verification command: {command}\n"
            "Inspect the actual tool results before giving your conclusion. Do not claim success if verification fails.",
            args.timeout,
        )
    finally:
        unsubscribe()
    report["tools"] = successful
    report["model_consumed_validation"] = consumed
    if not {"read", "edit", "write", "bash"}.issubset(successful) or not consumed:
        raise RuntimeError(
            "Missing successful coding tools or model consumption of the specified verification command result."
        )
    if (cwd / "calculator.py").read_text(encoding="utf-8") == BROKEN or not (cwd / "repair.txt").read_text().strip():
        raise RuntimeError("Missing file repair or repair report.")

    # Independent verification uses a command supplied by the host, not a test file
    # the model could change. Judge results, never a fixed assistant phrase.
    process = await asyncio.create_subprocess_exec(
        sys.executable, "-c", VALIDATE, cwd=cwd, stdout=asyncio.subprocess.PIPE, stderr=asyncio.subprocess.PIPE
    )
    try:
        stdout, _ = await asyncio.wait_for(process.communicate(), 10)
    finally:
        if process.returncode is None:
            process.kill()
            await process.wait()
    report["validation_exit_code"] = process.returncode
    report["validation_output"] = stdout.decode("utf-8", errors="replace").strip()
    if process.returncode != 0 or stdout.strip() != b"verified":
        raise RuntimeError("Independent validation failed.")

    reopened = await open_session(report["session"])
    continued = create_harness(**connection, cwd=cwd, session=reopened, builtin_tools=True)
    unsubscribe = continued.subscribe(display_event)
    try:
        await prompt(
            continued, "From our saved history, what changed and what was the verification result?", args.timeout
        )
    finally:
        unsubscribe()
    report["session_reopened"] = True


async def run(args: argparse.Namespace) -> int:
    report: dict[str, Any] = {"status": "not-run", "timestamp": datetime.now(UTC).isoformat()}
    try:
        connection = model_options()
    except ValueError as error:
        report["reason"] = str(error)
        code = 2
    else:
        url = urlsplit(connection["base_url"])
        host = url.hostname or ""
        if ":" in host:
            host = f"[{host}]"
        port = f":{url.port}" if url.port else ""
        report.update(endpoint=f"{url.scheme}://{host}{port}{url.path}", model=connection["model_id"])
        report["status"] = "failed"
        try:
            await task(args, connection, report)
        except (RuntimeError, TimeoutError) as error:
            report["reason"] = str(error)
            code = 1
        except Exception as error:
            # Provider exceptions can include URLs or headers; keep secrets out of reports.
            report["reason"] = f"{type(error).__name__}: inspect the local Session for details."
            code = 1
        else:
            report["status"] = "passed"
            code = 0
    if args.report:
        args.report.parent.mkdir(parents=True, exist_ok=True)
        args.report.write_text(json.dumps(report, ensure_ascii=False, indent=2) + "\n", encoding="utf-8")
    print(
        f"\n{'PASS' if code == 0 else report['status'].upper()}: {report.get('reason', 'repair, validation and reopen')}"
    )
    return code


if __name__ == "__main__":
    try:
        raise SystemExit(asyncio.run(run(parse_args())))
    except KeyboardInterrupt:
        raise SystemExit(130) from None
