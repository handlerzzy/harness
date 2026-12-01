"""Command-line entry point for isolated repository tasks."""

from __future__ import annotations

import argparse
import asyncio
import dataclasses
import json
import os
import signal
import sys
from pathlib import Path
from typing import Any, cast

from ._task_observability import LangfuseConfig
from .repository_task import TaskConfig, _redact, start_task
from .types import ThinkingLevel


def parser() -> argparse.ArgumentParser:
    p = argparse.ArgumentParser(
        description="Run one repository task in a local Git worktree or an explicit Docker copy"
    )
    p.add_argument("--repository", type=Path, required=True)
    p.add_argument("--output", type=Path, required=True)
    p.add_argument(
        "--image", default=None, help="Opt in to Docker with a fixed image sha256 ID; omitted uses local Git"
    )
    p.add_argument(
        "--worker-include",
        action="append",
        default=[],
        help="Explicit repository-relative ignored file or directory to include",
    )
    p.add_argument(
        "--runtime-dependency",
        action="append",
        default=[],
        help="Explicit ignored dependency directory copied separately to each local worktree",
    )
    p.add_argument("--goal", required=True)
    p.add_argument("--base-url", required=True)
    p.add_argument("--model", required=True)
    p.add_argument("--provider", default="openai-compatible", help="Use deepseek for a DeepSeek-compatible gateway")
    p.add_argument(
        "--thinking-level", choices=("off", "minimal", "low", "medium", "high", "xhigh", "max"), default="high"
    )
    p.add_argument("--context-window", type=int, required=True)
    p.add_argument("--max-tokens", type=int, required=True)
    p.add_argument("--verify", required=True, help="Ordinary verification command to run in the task copy")
    p.add_argument("--output-bytes", type=int, default=2 * 1024**2)
    p.add_argument("--workspace-bytes", type=int, default=64 * 1024**2)
    p.add_argument("--command-timeout", type=float, default=60)
    p.add_argument("--task-timeout", type=float, default=1800)
    p.add_argument("--max-model-attempts", type=int, default=40)
    p.add_argument("--token-budget", type=int, default=200_000)
    p.add_argument("--worker-capacity", type=int, default=2, help="Maximum concurrently running local workers")
    p.add_argument("--stream-max-retries", type=int, default=2)
    p.add_argument("--max-verification-repairs", type=int, default=2)
    p.add_argument("--max-repeated-tool-failures", type=int, default=3)
    p.add_argument("--policy", choices=("autonomous", "interactive"), default="autonomous")
    p.add_argument("--approve-tool", action="append", choices=("read", "write", "edit", "bash"), default=[])
    p.add_argument("--langfuse-url", help="Opt in to Langfuse OTLP export; keys come from environment")
    p.add_argument("--langfuse-raw-content", action="store_true", help="Also export filtered task event content")
    return p


def _json(value: Any) -> str:
    return json.dumps(value, ensure_ascii=True, indent=2, default=str)


async def _approval(request: dict[str, Any]) -> bool | None:
    request_id = request["request_id"]
    print(f"Approval required: approve {request_id}\n" + _json(request), file=sys.stderr, flush=True)
    loop = asyncio.get_running_loop()
    result: asyncio.Future[str] = loop.create_future()

    data = bytearray()
    fd = sys.stdin.fileno()
    original_blocking = os.get_blocking(fd)

    def readable() -> None:
        try:
            char = os.read(fd, 1)
            if not char or char == b"\n":
                if not result.done():
                    result.set_result(data.decode(errors="replace"))
            elif len(data) < 1024:
                data.extend(char)
            elif not result.done():
                result.set_result("")
        except BlockingIOError:
            pass
        except OSError:
            if not result.done():
                result.set_result("")

    try:
        os.set_blocking(fd, False)
        loop.add_reader(fd, readable)
        reply = await result
        return reply.strip() == f"approve {request_id}"
    except (OSError, ValueError, PermissionError, NotImplementedError):
        return None
    finally:
        try:
            loop.remove_reader(fd)
            os.set_blocking(fd, original_blocking)
        except (OSError, ValueError, PermissionError, NotImplementedError):
            pass


async def run(args: argparse.Namespace, api_key: str) -> int:
    if args.langfuse_raw_content and not args.langfuse_url:
        raise ValueError("--langfuse-raw-content requires --langfuse-url")
    observability = None
    if args.langfuse_url:
        observability = LangfuseConfig(
            base_url=args.langfuse_url,
            public_key=os.environ.get("LANGFUSE_PUBLIC_KEY", ""),
            secret_key=os.environ.get("LANGFUSE_SECRET_KEY", ""),
            include_raw_content=args.langfuse_raw_content,
        )
    task = await start_task(
        TaskConfig(
            repository=args.repository,
            storage_dir=args.output,
            image=args.image,
            worker_include_paths=tuple(getattr(args, "worker_include", [])),
            runtime_dependency_paths=tuple(getattr(args, "runtime_dependency", [])),
            goal=args.goal,
            api_key=api_key,
            base_url=args.base_url,
            model_id=args.model,
            context_window=args.context_window,
            max_tokens=args.max_tokens,
            provider=args.provider,
            thinking_level=cast(ThinkingLevel, args.thinking_level),
            output_bytes=args.output_bytes,
            workspace_bytes=args.workspace_bytes,
            command_timeout=args.command_timeout,
            verification_command=args.verify,
            task_timeout=args.task_timeout,
            max_model_attempts=args.max_model_attempts,
            token_budget=args.token_budget,
            worker_capacity=args.worker_capacity,
            stream_max_retries=args.stream_max_retries,
            max_verification_repairs=args.max_verification_repairs,
            max_repeated_tool_failures=args.max_repeated_tool_failures,
            policy=args.policy,
            approval_tools=tuple(dict.fromkeys(["bash", *args.approve_tool])),
            approval_handler=_approval if args.policy == "interactive" else None,
            observability=observability,
        )
    )

    def progress(event: dict[str, Any]) -> None:
        kind = event.get("type")
        if kind == "approval_waiting":
            print("waiting for approval", file=sys.stderr, flush=True)
        if kind == "message_start" and event.get("message", {}).get("role") == "assistant":
            print("model response", file=sys.stderr, flush=True)
        if kind in {
            "child_started",
            "child_start_failed",
            "child_completed",
            "child_message_accepted",
            "child_notification",
            "child_tool_execution_start",
            "child_tool_execution_end",
        }:
            print(
                f"{kind} agent={event.get('agent_id', '')} parent={event.get('parent_agent_id', '')} "
                f"run={event.get('run_id', '')} {event.get('reason') or event.get('notification_type') or ''}".rstrip(),
                file=sys.stderr,
                flush=True,
            )
        if kind in {"task_start", "task_end", "turn_start", "turn_end", "tool_execution_start", "tool_execution_end"}:
            name = str(event.get("toolName") or "").replace(api_key, "[redacted]")
            print(f"{kind} {name}".rstrip(), file=sys.stderr, flush=True)

    task.subscribe(progress)
    loop = asyncio.get_running_loop()
    for sig in (signal.SIGINT, signal.SIGTERM):
        loop.add_signal_handler(sig, lambda: asyncio.create_task(task.cancel()))
    try:
        result = await task.result()
    finally:
        for sig in (signal.SIGINT, signal.SIGTERM):
            loop.remove_signal_handler(sig)
    report = _json(_redact(dataclasses.asdict(result), api_key))
    print(report)
    failed_command = any(
        command.get("status") != "passed" and not command.get("verification") for command in result.commands
    )
    if result.reason == "cancelled":
        return 130
    if (
        result.reason != "completed"
        or result.patch is None
        or not result.patch_complete
        or result.patch.stat().st_size == 0
        or result.session is None
        or any(session.get("error") or not session.get("path") for session in result.child_sessions)
        or result.report is None
        or result.verification != "passed"
        or any("log_error" in command for command in result.commands)
        or not result.commands
        or failed_command
    ):
        return 1
    return 0


def main() -> int:
    p = parser()
    args = p.parse_args()
    api_key = os.environ.get("ASTER_API_KEY")
    if not api_key:
        p.error("ASTER_API_KEY must be set")
    try:
        return asyncio.run(run(args, api_key))
    except (ValueError, OSError) as exc:
        print(f"error: {str(exc).replace(api_key, '[redacted]')}", file=sys.stderr)
        return 2


if __name__ == "__main__":
    raise SystemExit(main())
