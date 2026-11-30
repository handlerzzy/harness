"""Single-level general workers on retained local Git worktrees."""

from __future__ import annotations

import asyncio
import copy
import hashlib
import io
import json
import tarfile
import uuid
from collections.abc import AsyncIterator
from contextlib import asynccontextmanager
from pathlib import Path
from typing import Any, cast

from ._task_archive import extract_task_archive
from ._task_context import repository_instructions
from ._task_delegation import Delegation
from ._task_docker import DockerTaskEnv
from ._task_local import LocalTaskEnv
from ._task_patch import create_patch
from ._task_worktree import archive_paths, capture_git, prepare_worktree
from .abort import AbortSignal
from .harness.agent_harness import AgentHarness
from .harness.session import Session
from .harness.types import ExecutionEnv
from .models import Models
from .types import AgentTool, AgentToolResult, AgentToolUpdateCallback


class Workers(Delegation):
    @asynccontextmanager
    async def mutation_guard(
        self, env: DockerTaskEnv | LocalTaskEnv, signal: AbortSignal | None
    ) -> AsyncIterator[None]:
        self.task._check_stopped()
        if signal:
            signal.throw_if_aborted()
        yield

    def tools(self) -> list[AgentTool]:
        async def subagent(
            _id: str, args: Any, signal: AbortSignal | None, _update: AgentToolUpdateCallback | None
        ) -> AgentToolResult:
            self.task._check_stopped()
            if signal:
                signal.throw_if_aborted()
            if "worker_id" in args:
                raise ValueError("worker continuation is not available in this version")
            if args.get("sync_workspace"):
                raise ValueError("sync_workspace requires an existing idle worker and is not available in this version")
            receipt = await self.spawn(args["task"], args.get("context_mode", "fresh"), signal)
            return {"content": [{"type": "text", "text": json.dumps(receipt)}], "details": receipt}

        async def wait(
            _id: str, args: Any, signal: AbortSignal | None, _update: AgentToolUpdateCallback | None
        ) -> AgentToolResult:
            notice = await self.wait_notification(args.get("timeout", 10), signal)
            return {"content": [{"type": "text", "text": json.dumps(notice)}], "details": notice}

        return [
            AgentTool(
                "subagent",
                "Subagent",
                "Delegate an independent search, summary, analysis or implementation to a background worker. Returns its ID immediately; results arrive separately.",
                {
                    "type": "object",
                    "properties": {
                        "task": {"type": "string", "minLength": 1},
                        "worker_id": {"type": "string", "minLength": 1},
                        "context_mode": {
                            "type": "string",
                            "enum": ["fresh", "fork"],
                            "description": "New workers only; defaults to fresh.",
                        },
                        "sync_workspace": {
                            "type": "boolean",
                            "description": "Existing idle workers only; defaults to false.",
                        },
                    },
                    "required": ["task"],
                    "additionalProperties": False,
                },
                subagent,
                execution_mode="sequential",
            ),
            AgentTool(
                "wait_child",
                "Wait for worker",
                "Wait for a worker message or completion.",
                {
                    "type": "object",
                    "properties": {"timeout": {"type": "number", "minimum": 0, "maximum": 30}},
                    "additionalProperties": False,
                },
                wait,
                execution_mode="sequential",
            ),
        ]

    async def spawn(self, text: str, mode: str, signal: AbortSignal | None) -> dict[str, Any]:
        async with self.lifecycle_lock:
            task, cfg = self.task, self.task.config
            task._check_stopped()
            if len(self._children) >= 2:
                raise ValueError("worker capacity is occupied")
            if not text.strip() or cfg.api_key in text or len(text.encode()) > cfg.output_bytes:
                raise ValueError("invalid worker task or task exceeds output limit")
            if mode not in ("fresh", "fork"):
                raise ValueError("unknown context_mode")
            assert isinstance(task._env, LocalTaskEnv)
            # Native Git reads run off the event loop; tool execution is sequential
            # in this parent. External writers are detected by the capture itself.
            archive = await asyncio.to_thread(
                capture_git, Path(task._env.cwd), cfg.snapshot_bytes, cfg.worker_include_paths
            )
            if cfg.api_key.encode() in archive:
                raise ValueError("worker baseline contains model credential")
            worker_id, run_id = uuid.uuid4().hex, uuid.uuid4().hex
            directory = task.storage / task.task_id / "workers" / worker_id
            self.run_ids[worker_id] = run_id
            try:
                workspace = await asyncio.to_thread(prepare_worktree, archive, directory)
            except Exception as exc:
                self._event("child_start_failed", worker_id, workspace=str(directory), reason=str(exc))
                raise ValueError(f"worker preparation failed; retained artifacts at {directory}: {exc}") from exc
            task._check_stopped()
            if signal:
                signal.throw_if_aborted()
            env = LocalTaskEnv(workspace, cfg.command_timeout, cfg.output_bytes)
            storage = self.storage_factory()
            session = Session(storage)
            if mode == "fork":
                assert task._session is not None
                messages = (await task._session.build_context())["messages"]
                # Drop the current incomplete tool batch. Preserve effective
                # compaction summaries rather than replaying raw storage logs.
                pending: set[str] = set()
                end = 0
                for index, message in enumerate(messages):
                    if message.get("role") == "assistant":
                        pending.update(
                            block["id"] for block in message.get("content", []) if block.get("type") == "toolCall"
                        )
                    elif message.get("role") == "toolResult":
                        pending.discard(message["toolCallId"])
                    if not pending:
                        end = index + 1
                for message in copy.deepcopy(messages[:end]):
                    await session.append_message(message)
            instructions = repository_instructions(
                archive, min(16384, cfg.output_bytes, max(256, cfg.context_window - cfg.max_tokens))
            )
            if instructions is not None:
                await task._authorize(
                    "read", "context-" + worker_id, {"path": "AGENTS.md"}, signal, actor=worker_id, run_id=run_id
                )
                await session.append_custom_message_entry(
                    "repository_instructions", instructions[0], False, instructions[1]
                )
            tools = task._protected_tools(env, worker_id=worker_id, run_id=run_id)

            async def send(
                _id: str, args: Any, signal: AbortSignal | None, _update: AgentToolUpdateCallback | None
            ) -> AgentToolResult:
                task._check_stopped()
                if signal:
                    signal.throw_if_aborted()
                if cfg.api_key in args["message"]:
                    raise ValueError("worker message contains model credential")
                notice = self.notify_parent(worker_id, "message", message=args["message"])
                return {"content": [{"type": "text", "text": "Message accepted"}], "details": notice}

            tools.append(
                AgentTool(
                    "send_parent",
                    "Send parent",
                    "Send a message to the parent.",
                    {
                        "type": "object",
                        "properties": {"message": {"type": "string", "minLength": 1}},
                        "required": ["message"],
                        "additionalProperties": False,
                    },
                    send,
                    execution_mode="sequential",
                )
            )
            self.child_sequence += 1
            harness = AgentHarness(
                {
                    "env": env,
                    "session": session,
                    "models": Models(
                        api_key=cfg.api_key,
                        http_client=cfg.http_client,
                        task_budget=task._budget,
                        task_agent=f"child-{self.child_sequence}",
                        stream_max_retries=cfg.stream_max_retries,
                        retry_base_delay_ms=500,
                        max_retry_delay_ms=10000,
                    ),
                    "model": {
                        "id": cfg.model_id,
                        "api": "openai-completions",
                        "provider": cfg.provider,
                        "baseUrl": cfg.base_url,
                        "contextWindow": cfg.context_window,
                        "maxTokens": cfg.max_tokens,
                    },
                    "thinkingLevel": cfg.thinking_level,
                    "maxRepeatedToolFailures": cfg.max_repeated_tool_failures,
                    "systemPrompt": task._system_prompt(cast(ExecutionEnv, env), tools, worker=True),
                    "tools": tools,
                }
            )
            commands: list[dict[str, Any]] = []

            def event(value: dict[str, Any]) -> None:
                if value.get("type") == "tool_execution_end" and value.get("toolName") == "bash":
                    commands.append(
                        {
                            "tool_call_id": value.get("toolCallId"),
                            "is_error": value.get("isError"),
                            "result": value.get("result"),
                        }
                    )
                self._event(
                    "child_" + str(value.get("type")),
                    worker_id,
                    child_event=value,
                    toolCallId=value.get("toolCallId"),
                    toolName=value.get("toolName"),
                )

            harness.subscribe(event)
            self.run_ids[worker_id] = run_id
            self._harnesses[worker_id] = harness
            self._session_storages[worker_id] = storage
            self._children[worker_id] = asyncio.create_task(
                self._run_worker(worker_id, text, harness, env, directory, archive, commands)
            )
            self._event(
                "child_started",
                worker_id,
                workspace=str(workspace),
                baseline_sha256=hashlib.sha256(archive).hexdigest(),
                context_mode=mode,
            )
            return {
                "task_id": task.task_id,
                "worker_id": worker_id,
                "child_id": worker_id,
                "agent_id": worker_id,
                "parent_agent_id": task.agent_id,
                "run_id": run_id,
                "status": "started",
                "workspace": str(workspace),
            }

    async def _run_worker(
        self,
        worker_id: str,
        text: str,
        harness: AgentHarness,
        env: LocalTaskEnv,
        directory: Path,
        baseline: bytes,
        commands: list[dict[str, Any]],
    ) -> dict[str, Any]:
        task, cfg = self.task, self.task.config
        report: dict[str, Any] = {
            "worker_id": worker_id,
            "child_id": worker_id,
            "run_id": self.run_ids[worker_id],
            "parent_agent_id": task.agent_id,
            "workspace": env.cwd,
            "baseline": str(directory / "baseline.tar"),
            "baseline_sha256": hashlib.sha256(baseline).hexdigest(),
            "stopReason": "error",
            "conclusion": "",
            "patch": None,
            "patch_complete": False,
        }
        try:
            result = await harness.prompt(text)
            report["conclusion"] = "".join(
                str(block.get("text", "")) for block in result.get("content", []) if block.get("type") == "text"
            )
            report["stopReason"] = (
                "completed" if result.get("stopReason") == "stop" else result.get("stopReason", "error")
            )
            if result.get("errorMessage"):
                report["error"] = result["errorMessage"]
        except (Exception, asyncio.CancelledError) as exc:
            report.update(stopReason="aborted" if isinstance(exc, asyncio.CancelledError) else "error", error=str(exc))
        finally:
            try:
                # Export tracked and non-ignored files plus explicit includes,
                # without Git administrative data. The baseline itself stays immutable.
                data = await asyncio.to_thread(
                    capture_git, Path(env.cwd), cfg.workspace_bytes, cfg.worker_include_paths, archive_paths(baseline)
                )
                exported = directory / "delivery"
                exported.mkdir()
                with tarfile.open(fileobj=io.BytesIO(data), mode="r:") as source:
                    extract_task_archive(source, exported)
                patch = directory / "changes.patch"
                await asyncio.to_thread(create_patch, directory / "baseline.tar", exported, patch, cfg.output_bytes)
                report.update(patch=str(patch), patch_complete=True)
            except Exception as exc:
                report.update(stopReason="error", patch_error=str(exc))
            report["commands"] = commands
            report["logs"] = env.output_paths
            report["session_saved"] = await task._save_child_session(
                worker_id, self.run_ids[worker_id], self._session_storages[worker_id]
            )
            if not report["session_saved"]:
                report.update(stopReason="error", session_error="worker session could not be retained")
            try:
                task._save_child_report(report)
            except Exception as exc:
                task._record_child_report_failure(exc)
                report.update(stopReason="error", report_error=str(exc))
            # Keep notifications bounded; full artifacts remain on disk.
            notice = {key: value for key, value in report.items() if key != "commands"}
            if len(json.dumps(notice).encode()) > min(4096, cfg.output_bytes):
                notice["conclusion"] = str(notice["conclusion"]).encode()[:1024].decode(errors="replace")
                notice["truncated"] = True
            self._results.append(notice)
            self._event("child_completed", worker_id, reason=report["stopReason"], report=notice)
            try:
                if not task._cancelled:
                    try:
                        self.notify_parent(worker_id, "completed", reason=report["stopReason"])
                    except Exception as exc:
                        task._record_cleanup_failure("worker notification could not be queued: " + str(exc))
                    if task._harness:
                        try:
                            await task._harness.steer(self.result_message(notice))
                            self._steered.add(worker_id)
                        except Exception:
                            pass  # idle parent receives the queued result after its round
            finally:
                self._harnesses.pop(worker_id, None)
                self._children.pop(worker_id, None)
        return report
