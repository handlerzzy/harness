"""Single-level general workers on retained local Git worktrees."""

from __future__ import annotations

import asyncio
import base64
import copy
import hashlib
import io
import json
import shutil
import tarfile
import uuid
from collections.abc import AsyncIterator
from contextlib import asynccontextmanager, nullcontext
from dataclasses import dataclass, field
from pathlib import Path
from typing import Any, cast

from ._task_archive import extract_task_archive
from ._task_context import repository_instructions
from ._task_delegation import Delegation
from ._task_dependencies import install_dependencies
from ._task_docker import DockerTaskEnv
from ._task_integration import apply, merge, read_tree
from ._task_local import LocalTaskEnv
from ._task_patch import create_patch
from ._task_worktree import archive_paths, capture_git, prepare_worktree
from .abort import AbortSignal
from .harness.agent_harness import AgentHarness
from .harness.session import Session
from .harness.types import AgentHarnessError, ExecutionEnv
from .models import Models
from .types import AgentTool, AgentToolResult, AgentToolUpdateCallback


@dataclass
class WorkerData:
    env: LocalTaskEnv
    directory: Path
    baseline: bytes
    baseline_path: Path
    commands: list[dict[str, Any]]


@dataclass
class WorkerDelivery:
    """The captured baseline and completed runs for one worker."""

    directory: Path
    baseline: bytes
    runs: list[tuple[str, bytes]] = field(default_factory=list)
    integrated: int = -1
    receipts: dict[str, dict[str, Any]] = field(default_factory=dict)
    syncs: list[tuple[int, bytes]] = field(default_factory=list)


class Workers(Delegation):
    def __init__(self, *args: Any, **kwargs: Any) -> None:
        super().__init__(*args, **kwargs)
        self._worker_data: dict[str, WorkerData] = {}
        self._pending: dict[str, list[str]] = {}
        self._finishing: set[str] = set()
        self._stopping: set[str] = set()
        self._closed: dict[str, Path] = {}
        self._discarding: set[str] = set()
        self._accepted: dict[str, dict[str, str]] = {}
        self._in_context: dict[str, set[str]] = {}
        self._cancelled_messages: dict[str, set[str]] = {}
        self._integration_lock = asyncio.Lock()
        self._deliveries: dict[str, WorkerDelivery] = {}

    @staticmethod
    def _message_id(message: str) -> str | None:
        prefix = "[worker message "
        if not message.startswith(prefix) or "]" not in message:
            return None
        return message[len(prefix) :].partition("]")[0]

    def _settle_unprocessed(self, worker_id: str, message: str, reason: str) -> None:
        message_id = self._message_id(message)
        if message_id is None or self._accepted[worker_id].get(message_id) != "accepted":
            return
        self._accepted[worker_id][message_id] = "unprocessed"
        self._in_context[worker_id].discard(message_id)
        self._cancelled_messages[worker_id].add(message_id)
        self._event("child_message_unprocessed", worker_id, message_id=message_id, reason=reason)
        try:
            self.notify_parent(worker_id, "message_unprocessed", message_id=message_id, reason=reason)
        except Exception as exc:
            self.task._record_cleanup_failure("worker message settlement could not be queued: " + str(exc))

    def _settle_messages(self, worker_id: str, messages: list[Any], reason: str) -> None:
        for message in messages:
            content = message.get("content", [])
            if isinstance(content, list):
                for block in content:
                    if isinstance(block, dict) and block.get("type") == "text":
                        self._settle_unprocessed(worker_id, str(block.get("text", "")), reason)

    async def stop(self) -> None:
        self._stopping.update(self._children)
        for worker_id, harness in list(self._harnesses.items()):
            cleared = await harness.abort()
            self._settle_messages(worker_id, cleared["clearedSteer"], "task stopped")
        await asyncio.gather(*list(self._children.values()))

    @asynccontextmanager
    async def mutation_guard(
        self, env: DockerTaskEnv | LocalTaskEnv, signal: AbortSignal | None
    ) -> AsyncIterator[None]:
        # Main workspace writes serialize with integration; worker copies are independent.
        lock = self._integration_lock if env is self.task._env else nullcontext()
        async with lock:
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
                if "context_mode" in args:
                    raise ValueError("context_mode is only valid for a new worker")
                receipt = await self.continue_worker(
                    args["worker_id"], args["task"], signal, sync_workspace=args.get("sync_workspace", False)
                )
            else:
                if args.get("sync_workspace"):
                    raise ValueError("sync_workspace requires an existing idle worker")
                receipt = await self.spawn(args["task"], args.get("context_mode", "fresh"), signal)
            return {"content": [{"type": "text", "text": json.dumps(receipt)}], "details": receipt}

        async def wait(
            _id: str, args: Any, signal: AbortSignal | None, _update: AgentToolUpdateCallback | None
        ) -> AgentToolResult:
            notice = await self.wait_notification(args.get("timeout", 10), signal)
            return {"content": [{"type": "text", "text": json.dumps(notice)}], "details": notice}

        async def control(
            _id: str, args: Any, signal: AbortSignal | None, _update: AgentToolUpdateCallback | None, *, close: bool
        ) -> AgentToolResult:
            if signal:
                signal.throw_if_aborted()
            receipt = await self.stop_worker(args["worker_id"], close=close)
            return {"content": [{"type": "text", "text": json.dumps(receipt)}], "details": receipt}

        async def cancel_worker(
            call_id: str, args: Any, signal: AbortSignal | None, update: AgentToolUpdateCallback | None
        ) -> AgentToolResult:
            return await control(call_id, args, signal, update, close=False)

        async def close_worker(
            call_id: str, args: Any, signal: AbortSignal | None, update: AgentToolUpdateCallback | None
        ) -> AgentToolResult:
            return await control(call_id, args, signal, update, close=True)

        async def discard_worker(
            _id: str, args: Any, signal: AbortSignal | None, _update: AgentToolUpdateCallback | None
        ) -> AgentToolResult:
            if signal:
                signal.throw_if_aborted()
            receipt = await self.discard_worker(args["worker_id"])
            return {"content": [{"type": "text", "text": json.dumps(receipt)}], "details": receipt}

        async def integrate(
            call_id: str, args: Any, signal: AbortSignal | None, _update: AgentToolUpdateCallback | None
        ) -> AgentToolResult:
            receipt = await self.integrate_worker(
                args["worker_id"],
                args["run_id"],
                call_id,
                signal,
                resolve_conflicts=args.get("resolve_conflicts", False),
            )
            return {"content": [{"type": "text", "text": json.dumps(receipt)}], "details": receipt}

        return [
            AgentTool(
                "integrate_worker",
                "Integrate worker",
                (
                    "Integrate a completed worker run into the main workspace; conflicts retain both versions. "
                    "After reviewing or editing the main workspace, resolve_conflicts accepts the rest while "
                    "keeping the current main content for those paths."
                ),
                {
                    "type": "object",
                    "properties": {
                        "worker_id": {"type": "string"},
                        "run_id": {"type": "string"},
                        "resolve_conflicts": {
                            "type": "boolean",
                            "description": (
                                "Keep current main content for conflicting paths and accept the other changes. "
                                "Defaults to false."
                            ),
                        },
                    },
                    "required": ["worker_id", "run_id"],
                    "additionalProperties": False,
                },
                integrate,
                execution_mode="sequential",
            ),
            AgentTool(
                "subagent",
                "Subagent",
                "Delegate work to a background worker. Returns its ID immediately; results arrive separately. Pass worker_id to continue it.",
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
            *[
                AgentTool(
                    name,
                    label,
                    description,
                    {
                        "type": "object",
                        "properties": {"worker_id": {"type": "string", "minLength": 1}},
                        "required": ["worker_id"],
                        "additionalProperties": False,
                    },
                    execute,
                    execution_mode="sequential",
                )
                for name, label, description, execute in (
                    (
                        "cancel_worker",
                        "Cancel worker",
                        "Stop the current worker run, retaining its session and artifacts.",
                        cancel_worker,
                    ),
                    (
                        "close_worker",
                        "Close worker",
                        "Stop and close a worker, retaining its workspace and artifacts.",
                        close_worker,
                    ),
                    (
                        "discard_worker",
                        "Discard worker",
                        "Permanently discard a closed worker's retained workspace and artifacts.",
                        discard_worker,
                    ),
                )
            ],
        ]

    async def integrate_worker(
        self,
        worker_id: str,
        run_id: str,
        call_id: str,
        signal: AbortSignal | None,
        *,
        resolve_conflicts: bool = False,
    ) -> dict[str, Any]:
        async with self._integration_lock:
            self.task._check_stopped()
            delivery_state = self._deliveries.get(worker_id)
            if delivery_state is None:
                raise ValueError("unknown or unfinished worker run")
            index = next(
                (i for i, (run, _) in enumerate(delivery_state.runs) if run == run_id),
                -1,
            )
            if index < 0:
                raise ValueError("unknown or unfinished worker run")
            last = delivery_state.integrated
            if index <= last:
                previous = delivery_state.receipts.get(run_id)
                result: dict[str, Any] = {"worker_id": worker_id, "run_id": run_id, "status": "already_integrated"}
                if previous is not None:
                    result["integration_status"] = previous["status"]
                    result["workspace_sha256"] = previous.get("workspace_sha256")
                return result
            directory = delivery_state.directory
            base_run_id = delivery_state.runs[last][0] if last >= 0 else None
            base = delivery_state.baseline if last < 0 else delivery_state.runs[last][1]
            for boundary, synced_base in reversed(delivery_state.syncs):
                if last < boundary <= index:
                    base = synced_base
                    base_run_id = None
                    break
            delivery = delivery_state.runs[index][1]
            base_path = (
                directory / ("baseline-" + hashlib.sha256(base).hexdigest() + ".tar")
                if base_run_id is None and base != delivery_state.baseline
                else directory / ("baseline.tar" if base_run_id is None else "delivery-" + base_run_id)
            )
            env = self.task._env
            assert isinstance(env, LocalTaskEnv)
            config = self.task.config
            paths = tuple(set(archive_paths(base)) | set(archive_paths(delivery)))
            parent = await asyncio.to_thread(
                capture_git,
                Path(env.cwd),
                config.workspace_bytes,
                config.worker_include_paths,
                paths,
                False,
                config.allow_contained_symlinks,
            )
            parent_tree = await asyncio.to_thread(read_tree, parent)
            changes, deleted, conflicts = await asyncio.to_thread(
                merge, read_tree(base), parent_tree, read_tree(delivery)
            )
            resolved: list[str] = []
            if conflicts:
                if not resolve_conflicts:
                    return {
                        "worker_id": worker_id,
                        "run_id": run_id,
                        "status": "conflict",
                        "paths": conflicts,
                        "workspace": str(directory / "workspace"),
                        "delivery": str(directory / ("delivery-" + run_id)),
                        "baseline": str(directory / "baseline.tar"),
                        "base": str(base_path),
                        "base_run_id": base_run_id,
                    }
                # The main Agent owns the resolution. Keep its current content for
                # conflicting paths, accept the rest, and record the run as accepted
                # so later runs are measured against this delivery.
                resolved = sorted(conflicts)
            if any(config.api_key.encode() in content for content, _mode in changes.values()):
                raise ValueError("worker contribution contains model credential")
            for path in sorted(set(changes) | set(deleted)):
                content = changes[path][0] if path in changes else None
                # Integration writes are host-performed but use the main Agent's
                # write policy; the approval subject describes the actual change.
                await self.task._authorize(
                    "write",
                    call_id,
                    {
                        "path": path,
                        "operation": "delete" if path in deleted else "integrate",
                        "content_base64": base64.b64encode(content).decode("ascii") if content is not None else None,
                        "mode": changes[path][1] if path in changes else None,
                        "sha256": hashlib.sha256(content).hexdigest() if content is not None else None,
                        "worker_id": worker_id,
                        "run_id": run_id,
                    },
                    signal,
                )
            current = await asyncio.to_thread(
                capture_git,
                Path(env.cwd),
                config.workspace_bytes,
                config.worker_include_paths,
                paths,
                False,
                config.allow_contained_symlinks,
            )
            if current != parent:
                raise ValueError("workspace changed during integration; retry")
            self.task._check_stopped()
            if signal:
                signal.throw_if_aborted()
            self.task._version_paths.update(paths)
            apply(Path(env.cwd), parent_tree, changes, deleted)
            if changes or deleted:
                self.task._mutation_attempts += 1
            delivery_state.integrated = index
            receipt: dict[str, Any] = {
                "worker_id": worker_id,
                "run_id": run_id,
                "status": "integrated_unverified",
                "baseline_sha256": hashlib.sha256(delivery_state.baseline).hexdigest(),
                "base_sha256": hashlib.sha256(base).hexdigest(),
                "base_run_id": base_run_id,
                "delivery_sha256": hashlib.sha256(delivery).hexdigest(),
                "workspace_sha256": None,
            }
            if resolve_conflicts:
                receipt["conflicts_resolved"] = resolved
            # Record the applied state before an await can fail or be cancelled.
            delivery_state.receipts[run_id] = receipt
            self._event("child_integration_applied", worker_id, **receipt)
            try:
                version = await asyncio.to_thread(self.task._workspace_version, env)
            except Exception as exc:
                receipt["integration_error"] = str(exc).replace(config.api_key, "[redacted]")
                self._event("child_integrated", worker_id, **receipt)
                return receipt
            receipt["status"] = "integrated"
            receipt["workspace_sha256"] = version
            self._event("child_integrated", worker_id, **receipt)
            return receipt

    async def stop_worker(self, worker_id: str, *, close: bool) -> dict[str, Any]:
        async with self.lifecycle_lock:
            self.task._check_stopped()
            harness = self._harnesses.get(worker_id)
            if harness is None:
                raise ValueError("unknown or closed worker")
            if worker_id in self._stopping:
                raise ValueError("worker stop is already in progress or unconfirmed")
            self._stopping.add(worker_id)
            current = self._children.get(worker_id)
            finishing = worker_id in self._finishing
        try:
            if current is not None and not finishing:
                cleared = await asyncio.wait_for(asyncio.shield(harness.abort()), timeout=5)
                self._settle_messages(worker_id, cleared["clearedSteer"], "cancelled")
            report = await asyncio.wait_for(asyncio.shield(current), timeout=5) if current is not None else None
            if close:
                worker = self._worker_data[worker_id]
                await asyncio.wait_for(asyncio.shield(worker.env.stop()), timeout=5)
                async with self.lifecycle_lock:
                    self._harnesses.pop(worker_id, None)
                    self._session_storages.pop(worker_id, None)
                    self._worker_data.pop(worker_id, None)
                    self._pending.pop(worker_id, None)
                    self._accepted.pop(worker_id, None)
                    self._in_context.pop(worker_id, None)
                    self._cancelled_messages.pop(worker_id, None)
                    self._closed[worker_id] = worker.directory
                status = "closed"
                workspace = str(worker.directory / "workspace")
            else:
                status = "cancelled" if report and report["stopReason"] == "aborted" else "idle"
                workspace = self._worker_data[worker_id].env.cwd
            self._event("child_" + status, worker_id, workspace=workspace)
        except BaseException:
            # Keep the identity unavailable when stopping cannot be confirmed.
            raise
        else:
            self._stopping.discard(worker_id)
            return {"worker_id": worker_id, "run_id": self.run_ids[worker_id], "status": status, "workspace": workspace}

    async def discard_worker(self, worker_id: str) -> dict[str, Any]:
        async with self.lifecycle_lock:
            self.task._check_stopped()
            directory = self._closed.get(worker_id)
            if directory is None:
                raise ValueError("only a closed worker can be discarded")
            if worker_id in self._discarding:
                raise ValueError("worker discard is already in progress or unconfirmed")
            self._discarding.add(worker_id)
        try:

            def remove_artifacts() -> None:
                shutil.rmtree(directory)
                session_path = self.task.storage / self.task.task_id / "child-sessions" / (worker_id + ".json")
                session_path.unlink(missing_ok=True)

            await asyncio.to_thread(remove_artifacts)
        except BaseException:
            # Removal may have started; retain the tombstone and do not claim success.
            raise
        else:
            async with self.lifecycle_lock:
                self._closed.pop(worker_id, None)
                self._discarding.discard(worker_id)
                self._deliveries.pop(worker_id, None)
            self._event("child_discarded", worker_id)
            return {"worker_id": worker_id, "status": "discarded"}

    async def spawn(self, text: str, mode: str, signal: AbortSignal | None) -> dict[str, Any]:
        async with self.lifecycle_lock:
            task, cfg = self.task, self.task.config
            task._check_stopped()
            if len(self._children.keys() | self._stopping) >= cfg.worker_capacity:
                raise ValueError("worker capacity is occupied")
            if not text.strip() or cfg.api_key in text or len(text.encode()) > cfg.output_bytes:
                raise ValueError("invalid worker task or task exceeds output limit")
            if mode not in ("fresh", "fork"):
                raise ValueError("unknown context_mode")
            assert isinstance(task._env, LocalTaskEnv)
            # Native Git reads run off the event loop; tool execution is sequential
            # in this parent. External writers are detected by the capture itself.
            archive = await asyncio.to_thread(
                capture_git,
                Path(task._env.cwd),
                cfg.snapshot_bytes,
                cfg.worker_include_paths,
                (),
                False,
                cfg.allow_contained_symlinks,
            )
            if cfg.api_key.encode() in archive:
                raise ValueError("worker baseline contains model credential")
            worker_id, run_id = uuid.uuid4().hex, uuid.uuid4().hex
            directory = task.storage / task.task_id / "workers" / worker_id
            self.run_ids[worker_id] = run_id
            try:
                workspace = await asyncio.to_thread(prepare_worktree, archive, directory)
                if cfg.runtime_dependency_paths:
                    await asyncio.to_thread(
                        install_dependencies,
                        task.storage / task.task_id / "runtime-dependencies",
                        workspace,
                        cfg.runtime_dependency_paths,
                    )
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
            self._accepted[worker_id] = {}
            self._in_context[worker_id] = set()
            self._cancelled_messages[worker_id] = set()
            harness = AgentHarness(
                {
                    "env": env,
                    "session": session,
                    "models": Models(
                        api_key=cfg.api_key,
                        http_client=cfg.http_client,
                        task_budget=task._budget,
                        task_agent=f"child-{self.child_sequence}",
                        task_usage_agent=worker_id,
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

            def context_filter(value: dict[str, Any]) -> dict[str, Any]:
                messages = []
                for message in value["messages"]:
                    content = message.get("content", [])
                    blocks = content if isinstance(content, list) else []
                    cancelled = message.get("role") == "user" and any(
                        self._message_id(str(block.get("text", ""))) in self._cancelled_messages[worker_id]
                        for block in blocks
                        if isinstance(block, dict) and block.get("type") == "text"
                    )
                    if not cancelled:
                        messages.append(message)
                return {"messages": messages}

            harness.on("context", context_filter)

            def event(value: dict[str, Any]) -> None:
                if value.get("type") == "message_end":
                    message = value.get("message", {})
                    if message.get("role") == "user":
                        content = message.get("content", [])
                        if isinstance(content, list):
                            for block in content:
                                if isinstance(block, dict) and block.get("type") == "text":
                                    message_id = self._message_id(str(block.get("text", "")))
                                    if message_id and self._accepted[worker_id].get(message_id) == "accepted":
                                        self._in_context[worker_id].add(message_id)
                    elif message.get("role") == "assistant" and message.get("stopReason") not in {"aborted", "error"}:
                        for message_id in self._in_context[worker_id]:
                            self._accepted[worker_id][message_id] = "processed"
                        self._in_context[worker_id].clear()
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
            self._worker_data[worker_id] = WorkerData(env, directory, archive, directory / "baseline.tar", commands)
            self._deliveries[worker_id] = WorkerDelivery(directory, archive)
            self._pending[worker_id] = []
            self._children[worker_id] = asyncio.create_task(
                self._run_worker(
                    worker_id, text, harness, env, directory, archive, directory / "baseline.tar", commands
                )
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

    async def _sync_workspace(self, worker_id: str, signal: AbortSignal | None) -> dict[str, Any] | None:
        """Merge current main content into an idle worker without accepting its changes."""
        async with self._integration_lock:
            self.task._check_stopped()
            worker = self._worker_data[worker_id]
            delivery = self._deliveries[worker_id]
            base = delivery.baseline if delivery.integrated < 0 else delivery.runs[delivery.integrated][1]
            for boundary, synced_base in reversed(delivery.syncs):
                if delivery.integrated < boundary:
                    base = synced_base
                    break
            cfg = self.task.config
            main_env = self.task._env
            assert isinstance(main_env, LocalTaskEnv)
            paths = tuple(set(archive_paths(base)) | set(archive_paths(worker.baseline)))
            parent = await asyncio.to_thread(
                capture_git,
                Path(main_env.cwd),
                cfg.workspace_bytes,
                cfg.worker_include_paths,
                paths,
                False,
                cfg.allow_contained_symlinks,
            )
            paths = tuple(set(paths) | set(archive_paths(parent)))
            current = await asyncio.to_thread(
                capture_git,
                Path(worker.env.cwd),
                cfg.workspace_bytes,
                cfg.worker_include_paths,
                paths,
                False,
                cfg.allow_contained_symlinks,
            )
            paths = tuple(set(paths) | set(archive_paths(current)))
            parent = await asyncio.to_thread(
                capture_git,
                Path(main_env.cwd),
                cfg.workspace_bytes,
                cfg.worker_include_paths,
                paths,
                False,
                cfg.allow_contained_symlinks,
            )
            parent_tree, worker_tree = read_tree(parent), read_tree(current)
            changes, deleted, conflicts = await asyncio.to_thread(merge, read_tree(base), worker_tree, parent_tree)
            if conflicts:
                base_path = worker.directory / ("baseline-" + hashlib.sha256(base).hexdigest() + ".tar")
                base_path.write_bytes(base)
                return {
                    "worker_id": worker_id,
                    "status": "conflict",
                    "paths": conflicts,
                    "workspace": worker.env.cwd,
                    "main_workspace": main_env.cwd,
                    "base": str(base_path),
                }
            if cfg.api_key.encode() in parent:
                raise ValueError("main workspace contains model credential")
            parent_check = await asyncio.to_thread(
                capture_git,
                Path(main_env.cwd),
                cfg.workspace_bytes,
                cfg.worker_include_paths,
                paths,
                False,
                cfg.allow_contained_symlinks,
            )
            worker_check = await asyncio.to_thread(
                capture_git,
                Path(worker.env.cwd),
                cfg.workspace_bytes,
                cfg.worker_include_paths,
                paths,
                False,
                cfg.allow_contained_symlinks,
            )
            if parent_check != parent or worker_check != current:
                raise ValueError("workspace changed during synchronization; retry")
            baseline_path = worker.directory / ("baseline-" + hashlib.sha256(parent).hexdigest() + ".tar")
            baseline_path.write_bytes(parent)
            self.task._check_stopped()
            if signal:
                signal.throw_if_aborted()
            # No await between installing the merged content and recording its baseline.
            apply(Path(worker.env.cwd), worker_tree, changes, deleted)
            worker.baseline = parent
            worker.baseline_path = baseline_path
            delivery.syncs.append((len(delivery.runs), parent))
            self._event("child_workspace_synced", worker_id, baseline_sha256=hashlib.sha256(parent).hexdigest())
            return None

    async def continue_worker(
        self, worker_id: str, text: str, signal: AbortSignal | None, *, sync_workspace: bool = False
    ) -> dict[str, Any]:
        while True:
            current: asyncio.Task[dict[str, Any]] | None = None
            async with self.lifecycle_lock:
                self.task._check_stopped()
                if signal:
                    signal.throw_if_aborted()
                if (
                    not text.strip()
                    or self.task.config.api_key in text
                    or len(text.encode()) > self.task.config.output_bytes
                ):
                    raise ValueError("invalid worker task or task exceeds output limit")
                harness = self._harnesses.get(worker_id)
                if harness is None:
                    raise ValueError("unknown or closed worker")
                if worker_id in self._stopping:
                    raise ValueError("worker is stopping")
                current = self._children.get(worker_id)
                if sync_workspace and current is not None:
                    raise ValueError("sync_workspace requires an idle worker")
                if current is not None and worker_id in self._finishing:
                    pass  # Wait outside the lock until its report is durable.
                elif current is not None:
                    message_id = uuid.uuid4().hex
                    message = f"[worker message {message_id}] {text}"
                    self._accepted[worker_id][message_id] = "accepted"
                    try:
                        await harness.steer(message)
                    except AgentHarnessError as exc:
                        if exc.code != "invalid_state":
                            self._accepted[worker_id].pop(message_id, None)
                            raise
                        self._pending[worker_id].append(message)
                    self._event("child_message_accepted", worker_id, message_id=message_id)
                    return {
                        "worker_id": worker_id,
                        "run_id": self.run_ids[worker_id],
                        "message_id": message_id,
                        "status": "accepted",
                    }
                else:
                    if len(self._children.keys() | self._stopping) >= self.task.config.worker_capacity:
                        raise ValueError("worker capacity is occupied")
                    worker = self._worker_data[worker_id]
                    if sync_workspace:
                        result = await self._sync_workspace(worker_id, signal)
                        if result is not None:
                            return result
                        text = (
                            "The workspace has been synchronized with the main workspace. "
                            "Previous observations of files may be stale; recheck them.\n\n" + text
                        )
                    run_id = uuid.uuid4().hex
                    self.run_ids[worker_id] = run_id
                    self._children[worker_id] = asyncio.create_task(
                        self._run_worker(
                            worker_id,
                            text,
                            harness,
                            worker.env,
                            worker.directory,
                            worker.baseline,
                            worker.baseline_path,
                            worker.commands,
                        )
                    )
                    self._event("child_started", worker_id, workspace=worker.env.cwd, continuation=True)
                    return {"worker_id": worker_id, "run_id": run_id, "status": "started", "workspace": worker.env.cwd}
            assert current is not None
            if signal is None:
                await asyncio.shield(current)
            else:
                stopped = asyncio.create_task(signal.wait())
                try:
                    await asyncio.wait({current, stopped}, return_when=asyncio.FIRST_COMPLETED)
                    signal.throw_if_aborted()
                    await asyncio.shield(current)
                finally:
                    stopped.cancel()
                    await asyncio.gather(stopped, return_exceptions=True)

    async def _run_worker(
        self,
        worker_id: str,
        text: str,
        harness: AgentHarness,
        env: LocalTaskEnv,
        directory: Path,
        baseline: bytes,
        baseline_path: Path,
        commands: list[dict[str, Any]],
    ) -> dict[str, Any]:
        task, cfg = self.task, self.task.config
        report: dict[str, Any] = {
            "worker_id": worker_id,
            "child_id": worker_id,
            "run_id": self.run_ids[worker_id],
            "parent_agent_id": task.agent_id,
            "workspace": env.cwd,
            "baseline": str(baseline_path),
            "baseline_sha256": hashlib.sha256(baseline).hexdigest(),
            "stopReason": "error",
            "conclusion": "",
            "patch": None,
            "patch_complete": False,
        }
        try:
            result: Any
            while True:
                if worker_id in self._stopping:
                    result = {"stopReason": "aborted", "content": []}
                else:
                    result = await harness.prompt(text)
                async with self.lifecycle_lock:
                    remaining = await harness.take_idle_steering()
                    queued: list[str] = []
                    for queued_message in remaining:
                        content = queued_message.get("content", [])
                        if isinstance(content, list):
                            queued.extend(
                                str(block.get("text", "")) for block in content if block.get("type") == "text"
                            )
                    queued.extend(self._pending[worker_id])
                    self._pending[worker_id] = []
                    if queued and result.get("stopReason") == "stop" and worker_id not in self._stopping:
                        text, *self._pending[worker_id] = queued
                        continue
                    if queued:
                        for message in queued:
                            self._settle_unprocessed(worker_id, message, "worker stopped")
                    self._finishing.add(worker_id)
                    break
            result_content = result.get("content", [])
            report["conclusion"] = "".join(
                str(block.get("text", ""))
                for block in result_content
                if isinstance(block, dict) and block.get("type") == "text"
            )
            report["stopReason"] = (
                "completed" if result.get("stopReason") == "stop" else result.get("stopReason", "error")
            )
            if result.get("errorMessage"):
                report["error"] = result["errorMessage"]
        except (Exception, asyncio.CancelledError) as exc:
            report.update(stopReason="aborted" if isinstance(exc, asyncio.CancelledError) else "error", error=str(exc))
        finally:
            async with self.lifecycle_lock:
                self._finishing.add(worker_id)
                try:
                    leftover = await harness.take_idle_steering()
                except AgentHarnessError:
                    leftover = []
                self._settle_messages(worker_id, leftover, "worker stopped")
                for message in self._pending.pop(worker_id, []):
                    self._settle_unprocessed(worker_id, message, "worker stopped")
                for message_id, state in list(self._accepted[worker_id].items()):
                    if state == "accepted":
                        self._settle_unprocessed(worker_id, f"[worker message {message_id}]", "worker stopped")
                self._pending[worker_id] = []
            data: bytes | None = None
            try:
                # Export tracked and non-ignored files plus explicit includes,
                # without Git administrative data. The baseline itself stays immutable.
                data = await asyncio.to_thread(
                    capture_git,
                    Path(env.cwd),
                    cfg.workspace_bytes,
                    cfg.worker_include_paths,
                    archive_paths(baseline),
                    False,
                    cfg.allow_contained_symlinks,
                )
                exported = directory / ("delivery-" + report["run_id"])
                exported.mkdir()
                with tarfile.open(fileobj=io.BytesIO(data), mode="r:") as source:
                    extract_task_archive(source, exported)
                patch = directory / ("changes-" + report["run_id"] + ".patch")
                await asyncio.to_thread(create_patch, baseline_path, exported, patch, cfg.output_bytes)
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
            delivery = self._deliveries.get(worker_id)
            if (
                data is not None
                and report["patch_complete"]
                and not report.get("report_error")
                and delivery is not None
            ):
                delivery.runs.append((report["run_id"], data))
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
                            self._steered.add(report["run_id"])
                        except Exception:
                            pass  # idle parent receives the queued result after its round
            finally:
                self._children.pop(worker_id, None)
                self._finishing.discard(worker_id)
        return report
