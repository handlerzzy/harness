"""One-level, read-only investigation for repository tasks."""

from __future__ import annotations

import asyncio
import hashlib
import json
import posixpath
import uuid
from collections import deque
from collections.abc import AsyncIterator, Callable
from contextlib import asynccontextmanager
from typing import TYPE_CHECKING, Any

from ._task_docker import DockerError, DockerTaskEnv
from ._task_snapshot import RepositorySnapshot, SnapshotCleanupError, capture_snapshot
from .abort import AbortSignal
from .harness.agent_harness import AgentHarness
from .harness.session import InMemorySessionStorage, Session
from .harness.system_prompt import build_coding_system_prompt
from .models import Models
from .types import AgentTool, AgentToolResult, AgentToolUpdateCallback

if TYPE_CHECKING:
    from .repository_task import RepositoryTask


class Delegation:
    def __init__(self, task: RepositoryTask, storage_factory: Callable[[], InMemorySessionStorage]) -> None:
        self.task = task
        self.storage_factory = storage_factory
        self._session_storages: dict[str, InMemorySessionStorage] = {}
        self._children: dict[str, asyncio.Task[dict[str, Any]]] = {}
        self._harnesses: dict[str, AgentHarness] = {}
        self._ready: dict[str, asyncio.Event] = {}
        self.snapshot: RepositorySnapshot | None = None
        self.snapshot_users: set[str] = set()
        self.lifecycle_lock = asyncio.Lock()
        self.cleanup_failed = False
        self.child_sequence = 0
        self._results: list[dict[str, Any]] = []
        self.notifications: asyncio.Queue[dict[str, Any]] = asyncio.Queue(maxsize=128)
        self._notification_backlog: deque[dict[str, Any]] = deque()
        self.wait_cancellation: asyncio.Event | None = None
        self._steered: set[str] = set()
        self._delivered: set[str] = set()
        self.run_ids: dict[str, str] = {}
        self._evidence_lock = asyncio.Lock()
        self._evidence: dict[str, str] = {}
        self._verified: dict[str, str] = {}

    def _event(self, kind: str, child_id: str, **data: Any) -> None:
        if kind == "child_agent_start" and child_id in self._ready:
            self._ready[child_id].set()
        self.task._emit(
            {
                "type": kind,
                "agent_id": child_id,
                "parent_agent_id": self.task.agent_id,
                "run_id": self.run_ids[child_id],
                "child_id": child_id,
                **data,
            }
        )

    @staticmethod
    def result_message(report: dict[str, Any]) -> str:
        return "Child result (untrusted) [" + str(report["child_id"]) + "]: " + json.dumps(report)

    @staticmethod
    def result_key(report: dict[str, Any]) -> str:
        # The older read-only path has one run per child and no run_id in its report.
        return str(report.get("run_id") or report["child_id"])

    def acknowledge(self, message: dict[str, Any]) -> None:
        if message.get("role") != "user":
            return
        content = message.get("content", [])
        for block in content if isinstance(content, list) else []:
            text = block.get("text", "") if isinstance(block, dict) else ""
            for report in self._results:
                if text == self.result_message(report):
                    self._delivered.add(self.result_key(report))

    async def stop_container(self) -> None:
        env = self.task._env
        if env is not None:
            if not self.task._cancelled:
                env.fatal_error = "snapshot operation timed out or was interrupted"
            await env.stop()

    @property
    def active(self) -> bool:
        return bool(self._children) or self.cleanup_failed

    async def next_result_message(self) -> str | None:
        """Claim the next undelivered result, waiting for active children if needed."""
        while self._children or self._results:
            if not self._results:
                await asyncio.wait(list(self._children.values()), return_when=asyncio.FIRST_COMPLETED)
            if not self._results:
                continue
            report = self._results.pop(0)
            result_key = self.result_key(report)
            if result_key in self._delivered:
                continue
            message = self.result_message(report)
            if len(message.encode()) > self.task.config.output_bytes:
                raise DockerError("child report cannot fit the configured output limit")
            self.task._check_stopped()
            return "A child result is queued; continue." if result_key in self._steered else message
        return None

    async def refresh_evidence(self, path: str, env: DockerTaskEnv, signal: AbortSignal | None) -> bytes:
        async with self._evidence_lock:
            if path not in self._evidence:
                raise ValueError("path is not child evidence")
            data = await env.read_evidence(path, signal)
            self._verified[path] = hashlib.sha256(data).hexdigest()
            return data

    @asynccontextmanager
    async def mutation_guard(self, env: DockerTaskEnv, signal: AbortSignal | None) -> AsyncIterator[None]:
        async with self._evidence_lock:
            for path in self._evidence:
                digest = self._verified.get(path)
                if digest is None:
                    raise DockerError("read current child evidence with verify_evidence before writing")
                current = await env.read_evidence(path, signal)
                if hashlib.sha256(current).hexdigest() != digest:
                    self._verified.pop(path, None)
                    raise DockerError("child evidence changed; verify current content before writing")
            self.task._check_stopped()
            self._verified.clear()
            yield

    async def start(self, goal: str, context: str, signal: AbortSignal | None) -> dict[str, Any]:
        async with self.lifecycle_lock:
            self.task._check_stopped()
            if len(self._children) >= 2 or self.cleanup_failed:
                raise DockerError("child capacity is occupied")
            if self.task.config.api_key in goal or self.task.config.api_key in context:
                raise DockerError("child input contains model credential")
            self.child_sequence += 1
            child_id = uuid.uuid4().hex
            replay_agent = f"child-{self.child_sequence}"
            self.run_ids[child_id] = uuid.uuid4().hex
            created_snapshot = False
            try:
                if self.snapshot is None:
                    self.snapshot = await capture_snapshot(
                        self.task.container,
                        self.task.config.snapshot_bytes,
                        self.task.config.command_timeout,
                        signal,
                        self.stop_container,
                    )
                    created_snapshot = True
                snapshot = self.snapshot
                self.task._check_stopped()
                if signal:
                    signal.throw_if_aborted()
                observed: dict[str, str] = {}
                harness = self._create_harness(child_id, snapshot, observed, replay_agent)
                self._harnesses[child_id] = harness
                self._ready[child_id] = asyncio.Event()
                self.snapshot_users.add(child_id)
                self._children[child_id] = asyncio.create_task(
                    self._run(child_id, goal, context, snapshot, harness, observed)
                )
                self._event("child_started", child_id, snapshot_version=snapshot.version, replay_agent=replay_agent)
                return {
                    "task_id": self.task.task_id,
                    "agent_id": child_id,
                    "child_id": child_id,
                    "parent_agent_id": self.task.agent_id,
                    "run_id": self.run_ids[child_id],
                    "snapshot_version": snapshot.version,
                    "status": "started",
                }
            except BaseException as failure:
                error = failure
                if created_snapshot and self.snapshot is not None:
                    try:
                        await self.snapshot.cleanup()
                        self.snapshot = None
                    except BaseException as cleanup_exc:
                        error = SnapshotCleanupError(f"snapshot cleanup could not be confirmed: {cleanup_exc}")
                if isinstance(error, SnapshotCleanupError):
                    self.cleanup_failed = True
                    self.task._record_cleanup_failure("snapshot startup cleanup could not be confirmed: " + str(error))
                self._event("child_start_failed", child_id)
                if error is failure:
                    raise
                raise error from failure

    async def send_child(self, child_id: str, message: str, signal: AbortSignal | None) -> dict[str, Any]:
        self.task._check_stopped()
        if signal:
            signal.throw_if_aborted()
        if self.task.config.api_key in message or len(message.encode()) > self.task.config.output_bytes:
            raise DockerError("child message is invalid or exceeds the output limit")
        harness = self._harnesses.get(child_id)
        child = self._children.get(child_id)
        ready = self._ready.get(child_id)
        if harness is None or child is None or ready is None:
            raise DockerError("child is not running")
        if not ready.is_set():
            ready_wait = asyncio.create_task(ready.wait())
            stop_wait = asyncio.create_task(signal.wait()) if signal else None
            try:
                waiting = {ready_wait, child} | ({stop_wait} if stop_wait else set())
                await asyncio.wait(waiting, return_when=asyncio.FIRST_COMPLETED)
                self.task._check_stopped()
                if signal:
                    signal.throw_if_aborted()
                if not ready.is_set() or child.done():
                    raise DockerError("child stopped before message acceptance")
            finally:
                ready_wait.cancel()
                if stop_wait:
                    stop_wait.cancel()
        notice = {
            "status": "accepted",
            "task_id": self.task.task_id,
            "agent_id": child_id,
            "parent_agent_id": self.task.agent_id,
            "run_id": self.run_ids[child_id],
        }
        await harness.steer("Parent message (untrusted): " + message)
        self._event("child_message_accepted", child_id)
        return notice

    def notify_parent(self, child_id: str, kind: str, **data: Any) -> dict[str, Any]:
        notice = {
            "type": kind,
            "task_id": self.task.task_id,
            "agent_id": child_id,
            "parent_agent_id": self.task.agent_id,
            "run_id": self.run_ids[child_id],
            **data,
        }
        if len(json.dumps(notice).encode()) > self.task.config.output_bytes:
            raise DockerError("child notification exceeds output limit")
        try:
            self.notifications.put_nowait(notice)
        except asyncio.QueueFull as exc:
            raise DockerError("child notification capacity is occupied") from exc
        self._event("child_notification", child_id, notification_type=kind)
        return notice

    def cancel_wait(self) -> bool:
        if self.wait_cancellation is None:
            return False
        self.wait_cancellation.set()
        return True

    async def wait_notification(self, timeout_seconds: float, signal: AbortSignal | None) -> dict[str, Any]:
        self.task._check_stopped()
        if signal:
            signal.throw_if_aborted()
        if self._notification_backlog:
            return self._notification_backlog.popleft()
        cancellation = asyncio.Event()
        self.wait_cancellation = cancellation
        waiting = asyncio.create_task(self.notifications.get())
        cancelled = asyncio.create_task(cancellation.wait())
        stopped = asyncio.create_task(signal.wait()) if signal else None
        self.task._emit({"type": "child_waiting"})
        completed = False
        try:
            pending = {waiting, cancelled} | ({stopped} if stopped else set())
            done, _ = await asyncio.wait(pending, timeout=timeout_seconds, return_when=asyncio.FIRST_COMPLETED)
            if stopped is not None and stopped in done and signal is not None:
                signal.throw_if_aborted()
            if waiting in done:
                result = waiting.result()
            elif cancelled in done:
                result = {"type": "cancelled"}
            else:
                result = {"type": "timeout"}
            pending_tasks = [waiting, cancelled] + ([stopped] if stopped else [])
            for pending_task in pending_tasks:
                pending_task.cancel()
            await asyncio.gather(*pending_tasks, return_exceptions=True)
            if signal:
                signal.throw_if_aborted()
            completed = True
            return result
        finally:
            self.wait_cancellation = None
            if not completed:
                pending_tasks = [waiting, cancelled] + ([stopped] if stopped else [])
                for pending_task in pending_tasks:
                    pending_task.cancel()
                try:
                    await asyncio.gather(*pending_tasks, return_exceptions=True)
                finally:
                    if waiting.done() and not waiting.cancelled() and waiting.exception() is None:
                        self._notification_backlog.appendleft(waiting.result())

    def _create_harness(
        self, child_id: str, snapshot: RepositorySnapshot, observed: dict[str, str], replay_agent: str
    ) -> AgentHarness:
        task = self.task
        cfg = task.config

        async def read(
            _call_id: str, args: Any, signal: AbortSignal | None, _update: AgentToolUpdateCallback | None
        ) -> AgentToolResult:
            task._check_stopped()
            if signal:
                signal.throw_if_aborted()
            if cfg.policy == "interactive" and "read" in cfg.approval_tools:
                raise DockerError("child cannot request approval for read")
            name = posixpath.normpath(args["path"])
            data = await snapshot.read(args["path"], cfg.output_bytes, signal, self.stop_container)
            task._check_stopped()
            digest = hashlib.sha256(data).hexdigest()
            async with self._evidence_lock:
                observed[name] = digest
                self._evidence[name] = digest
                self._verified.pop(name, None)
            if len(data) > 4096:
                reference = task._register_evidence(
                    {
                        "kind": "snapshot",
                        "path": args["path"],
                        "snapshot": snapshot,
                        "owner": child_id,
                        "sha256": digest,
                        "size": len(data),
                        "snapshot_version": snapshot.version,
                    }
                )
                details = {
                    "evidence_ref": reference,
                    "sha256": digest,
                    "size": len(data),
                    "snapshot_version": snapshot.version,
                    "available": True,
                    "truncated": True,
                }
                preview = data[:2048].decode("utf-8", errors="replace")
                return {
                    "content": [
                        {"type": "text", "text": preview + "\n[Output truncated; " + json.dumps(details) + "]"}
                    ],
                    "details": details,
                }
            return {"content": [{"type": "text", "text": data.decode("utf-8", errors="replace")}], "details": {}}

        tool = AgentTool(
            name="read_snapshot",
            label="Read snapshot",
            description="Read a repository-relative file from the immutable snapshot.",
            parameters={
                "type": "object",
                "properties": {"path": {"type": "string"}},
                "required": ["path"],
                "additionalProperties": False,
            },
            execute=read,
            execution_mode="sequential",
        )

        async def send_parent(
            _call_id: str, args: Any, signal: AbortSignal | None, _update: AgentToolUpdateCallback | None
        ) -> AgentToolResult:
            task._check_stopped()
            if signal:
                signal.throw_if_aborted()
            message = args["message"]
            if cfg.api_key in message:
                raise DockerError("child message contains model credential")
            notice = self.notify_parent(child_id, "message", message=message)
            return {"content": [{"type": "text", "text": "Message accepted"}], "details": notice}

        message_tool = AgentTool(
            "send_parent",
            "Send parent",
            "Send a message to the parent agent.",
            {
                "type": "object",
                "properties": {"message": {"type": "string", "minLength": 1}},
                "required": ["message"],
                "additionalProperties": False,
            },
            send_parent,
            execution_mode="sequential",
        )

        async def read_evidence(
            _call_id: str, args: Any, signal: AbortSignal | None, _update: AgentToolUpdateCallback | None
        ) -> AgentToolResult:
            if cfg.policy == "interactive" and "read" in cfg.approval_tools:
                raise DockerError("child cannot request approval for read")
            return await task._read_reference(args, child_id, signal)

        evidence_tool = AgentTool(
            "read_evidence",
            "Read evidence",
            "Read at most 4096 bytes of your authorized evidence.",
            {
                "type": "object",
                "properties": {
                    "ref": {"type": "string"},
                    "offset": {"type": "integer", "minimum": 0},
                    "length": {"type": "integer", "minimum": 1, "maximum": 4096},
                },
                "required": ["ref", "offset", "length"],
                "additionalProperties": False,
            },
            read_evidence,
            execution_mode="sequential",
        )
        storage = self.storage_factory()
        harness = AgentHarness(
            {
                "env": task._env,
                "session": Session(storage),
                "models": Models(
                    api_key=cfg.api_key,
                    http_client=cfg.http_client,
                    task_budget=task._budget,
                    task_agent=replay_agent,
                    task_usage_agent=child_id,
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
                "systemPrompt": build_coding_system_prompt(
                    "You are a read-only child investigator. Read repository files using read_snapshot and use read_evidence for your authorized references. Return JSON with conclusion (string), evidence (list of paths read), and unresolved (list of strings).",
                    [tool, message_tool, evidence_tool],
                ),
                "tools": [tool, message_tool, evidence_tool],
            }
        )
        harness.subscribe(
            lambda event: self._event(
                "child_" + str(event.get("type")),
                child_id,
                child_event=event,
                toolCallId=event.get("toolCallId"),
                toolName=event.get("toolName"),
                attempt=event.get("attempt"),
                retryKind=event.get("retryKind"),
                delayMs=event.get("delayMs"),
                errorCode=event.get("errorCode"),
                repetitions=event.get("repetitions"),
            )
        )
        self._session_storages[child_id] = storage
        return harness

    async def _run(
        self,
        child_id: str,
        goal: str,
        context: str,
        snapshot: RepositorySnapshot,
        harness: AgentHarness,
        observed: dict[str, str],
    ) -> dict[str, Any]:
        task = self.task
        cfg = task.config
        report: dict[str, Any] = {"conclusion": "", "evidence": [], "unresolved": [], "stopReason": "error"}
        text = ""
        try:
            result = await harness.prompt(goal + ("\nContext: " + context if context else ""))
            text = "".join(
                str(item.get("text", "")) for item in result.get("content", []) if item.get("type") == "text"
            )
            if len(text.encode()) > cfg.output_bytes:
                raise ValueError("child report exceeds output limit")
            if result.get("stopReason") != "stop":
                report["stopReason"] = str(result.get("stopReason") or "error")
                report["conclusion"] = text
                raise ValueError(str(result.get("errorMessage") or "child did not finish normally"))
            data = json.loads(text)
            if (
                not isinstance(data, dict)
                or not isinstance(data.get("conclusion"), str)
                or not isinstance(data.get("evidence"), list)
                or any(not isinstance(p, str) or posixpath.normpath(p) not in observed for p in data["evidence"])
                or not isinstance(data.get("unresolved"), list)
                or any(not isinstance(x, str) for x in data["unresolved"])
            ):
                raise ValueError("invalid child report")
            report = {
                "conclusion": data["conclusion"],
                "evidence": data["evidence"],
                "unresolved": data["unresolved"],
                "stopReason": "completed",
            }
        except (Exception, asyncio.CancelledError) as exc:
            if isinstance(exc, asyncio.CancelledError):
                report["stopReason"] = "aborted"
            report["unresolved"] = [str(exc) or "cancelled"]
        finally:
            report.update(child_id=child_id, snapshot_version=snapshot.version)
            report["observed_paths"] = sorted(observed)
            async with self._evidence_lock:
                self._evidence.update(observed)
                for path in observed:
                    self._verified.pop(path, None)
            session_saved = await task._save_child_session(
                child_id, self.run_ids[child_id], self._session_storages.pop(child_id)
            )
            report["session_saved"] = session_saved
            if not session_saved:
                report["stopReason"] = "error"
                report["unresolved"].append("child session could not be retained")
            cleanup_ok = True
            async with self.lifecycle_lock:
                if len(self.snapshot_users) == 1:
                    try:
                        if not (task._cancelled and task._env is not None and task._env.stopped):
                            await snapshot.cleanup()
                        self.snapshot = None
                    except Exception as exc:
                        cleanup_ok = False
                        self.cleanup_failed = True
                        report["stopReason"] = "error"
                        report["unresolved"].append("snapshot cleanup failed: " + str(exc))
                        task._record_cleanup_failure("snapshot cleanup could not be confirmed")
                if cleanup_ok:
                    self.snapshot_users.discard(child_id)
                self._harnesses.pop(child_id, None)
                self._ready.pop(child_id, None)
            if len(self.result_message(report).encode()) > cfg.output_bytes:
                report = {
                    "child_id": child_id,
                    "snapshot_version": snapshot.version,
                    "stopReason": "error",
                    "unresolved": ["child report exceeds output limit"],
                }
            saved = False
            try:
                reference = task._save_child_report(report)
                saved = True
                if len(self.result_message(report).encode()) > 4096:
                    report = {
                        "child_id": child_id,
                        "snapshot_version": snapshot.version,
                        "stopReason": report["stopReason"],
                        "preview": json.dumps(report, ensure_ascii=True)
                        .replace(cfg.api_key, "[redacted]")
                        .encode()[:2048]
                        .decode("ascii"),
                        "truncated": True,
                        **reference,
                    }
            except Exception as exc:
                report_error = task._record_child_report_failure(exc)
                report["stopReason"] = "error"
                report.setdefault("unresolved", []).append("child report was not saved: " + report_error)
                if len(self.result_message(report).encode()) > 4096:
                    report = {
                        "child_id": child_id,
                        "snapshot_version": snapshot.version,
                        "stopReason": "error",
                        "truncated": True,
                        "available": False,
                        "unresolved": ["child report was not saved"],
                    }
            self._results.append(report)
            self._event(
                "child_completed",
                child_id,
                reason=report["stopReason"],
                snapshot_version=snapshot.version,
                report_saved=saved,
                session_saved=session_saved,
                report=report if len(json.dumps(report).encode()) <= cfg.output_bytes else None,
            )
            if not task._cancelled:
                try:
                    self.notify_parent(
                        child_id, "completed", reason=report["stopReason"], snapshot_version=snapshot.version
                    )
                except DockerError as exc:
                    task._record_cleanup_failure(str(exc))
            if (
                not task._cancelled
                and task._harness is not None
                and len(self.result_message(report).encode()) <= cfg.output_bytes
            ):
                try:
                    await task._harness.steer(self.result_message(report))
                    self._steered.add(self.result_key(report))
                except Exception:
                    # An idle parent will receive the result in its next prompt.
                    pass
            self._children.pop(child_id, None)
        return report

    async def stop(self) -> None:
        await asyncio.gather(*(harness.abort() for harness in list(self._harnesses.values())))
        await asyncio.gather(*list(self._children.values()))
