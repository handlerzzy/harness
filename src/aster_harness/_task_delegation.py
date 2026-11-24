"""One-level, read-only investigation for repository tasks."""

from __future__ import annotations

import asyncio
import hashlib
import json
import posixpath
import uuid
from collections.abc import Callable
from typing import TYPE_CHECKING, Any

from ._task_docker import DockerError
from ._task_snapshot import RepositorySnapshot, SnapshotCleanupError, capture_snapshot
from .abort import AbortSignal
from .harness.agent_harness import AgentHarness
from .harness.session import Session
from .models import Models
from .types import AgentTool, AgentToolResult, AgentToolUpdateCallback

if TYPE_CHECKING:
    from .repository_task import RepositoryTask


class Delegation:
    def __init__(self, task: RepositoryTask, storage_factory: Callable[[], Any]) -> None:
        self.task = task
        self.storage_factory = storage_factory
        self.active = False
        self.child: asyncio.Task[dict[str, Any]] | None = None
        self.harness: AgentHarness | None = None
        self.results: list[dict[str, Any]] = []
        self.steered: set[str] = set()
        self.delivered: set[str] = set()
        self.run_ids: dict[str, str] = {}
        self.evidence_lock = asyncio.Lock()
        self.evidence: dict[str, str] = {}
        self.verified: dict[str, str] = {}

    def _event(self, kind: str, child_id: str, **data: Any) -> None:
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

    def acknowledge(self, message: dict[str, Any]) -> None:
        if message.get("role") != "user":
            return
        content = message.get("content", [])
        for block in content if isinstance(content, list) else []:
            text = block.get("text", "") if isinstance(block, dict) else ""
            for report in self.results:
                if text == self.result_message(report):
                    self.delivered.add(str(report["child_id"]))

    async def _stop_container(self) -> None:
        env = self.task._env
        if env is not None:
            if not self.task._cancelled:
                env.fatal_error = "snapshot operation timed out or was interrupted"
            await env.stop()

    async def start(self, goal: str, context: str, signal: AbortSignal | None) -> dict[str, Any]:
        self.task._check_stopped()
        if self.active:
            raise DockerError("child capacity is occupied")
        if self.task.config.api_key in goal or self.task.config.api_key in context:
            raise DockerError("child input contains model credential")
        self.active = True
        child_id = uuid.uuid4().hex
        self.run_ids[child_id] = uuid.uuid4().hex
        try:
            snapshot = await capture_snapshot(
                self.task.container,
                self.task.config.snapshot_bytes,
                self.task.config.command_timeout,
                signal,
                self._stop_container,
            )
            try:
                self.task._check_stopped()
                observed: dict[str, str] = {}
                harness = self._create_harness(child_id, snapshot, observed)
                self.harness = harness
                self.child = asyncio.create_task(self._run(child_id, goal, context, snapshot, harness, observed))
            except BaseException:
                self.harness = None
                try:
                    await snapshot.cleanup()
                except Exception as exc:
                    raise SnapshotCleanupError(f"snapshot cleanup could not be confirmed: {exc}") from exc
                raise
            self._event("child_started", child_id, snapshot_version=snapshot.version)
            return {"child_id": child_id, "snapshot_version": snapshot.version, "status": "started"}
        except BaseException as exc:
            if isinstance(exc, SnapshotCleanupError):
                self.task._stop_error = "snapshot startup cleanup could not be confirmed: " + str(exc)
                self.task._request_stop("failed")
            else:
                self.active = False
            self._event("child_start_failed", child_id)
            raise

    def _create_harness(self, child_id: str, snapshot: RepositorySnapshot, observed: dict[str, str]) -> AgentHarness:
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
            data = await snapshot.read(args["path"], cfg.output_bytes, signal, self._stop_container)
            task._check_stopped()
            observed[name] = hashlib.sha256(data).hexdigest()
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
        harness = AgentHarness(
            {
                "env": task._env,
                "session": Session(self.storage_factory()),
                "models": Models(api_key=cfg.api_key, http_client=cfg.http_client, task_budget=task._budget),
                "model": {
                    "id": cfg.model_id,
                    "api": "openai-completions",
                    "provider": "openai-compatible",
                    "baseUrl": cfg.base_url,
                    "contextWindow": cfg.context_window,
                    "maxTokens": cfg.max_tokens,
                },
                "systemPrompt": "You are a read-only child investigator. Read only using read_snapshot. Return JSON with conclusion (string), evidence (list of paths read), and unresolved (list of strings).",
                "tools": [tool],
            }
        )
        harness.subscribe(
            lambda event: self._event(
                "child_" + str(event.get("type")),
                child_id,
                child_event=event,
                toolCallId=event.get("toolCallId"),
                toolName=event.get("toolName"),
            )
        )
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
            async with self.evidence_lock:
                self.evidence.update(observed)
                for path in observed:
                    self.verified.pop(path, None)
            cleanup_ok = True
            try:
                if not (task._cancelled and task._env is not None and task._env._stopped):
                    await snapshot.cleanup()
            except Exception as exc:
                cleanup_ok = False
                report["stopReason"] = "error"
                report["unresolved"].append("snapshot cleanup failed: " + str(exc))
                task._stop_error = "snapshot cleanup could not be confirmed"
                task._request_stop("failed")
            self.harness = None
            if len(self.result_message(report).encode()) > cfg.output_bytes:
                report = {
                    "child_id": child_id,
                    "snapshot_version": snapshot.version,
                    "stopReason": "error",
                    "unresolved": ["child report exceeds output limit"],
                }
            saved = False
            try:
                task._save_child_report(report)
                saved = True
            except Exception as exc:
                task._child_reports_error = str(exc).replace(cfg.api_key, "[redacted]")
                report["stopReason"] = "error"
                report.setdefault("unresolved", []).append("child report was not saved: " + task._child_reports_error)
            self.results.append(report)
            self._event(
                "child_completed",
                child_id,
                reason=report["stopReason"],
                snapshot_version=snapshot.version,
                report_saved=saved,
                report=report if len(json.dumps(report).encode()) <= cfg.output_bytes else None,
            )
            if (
                not task._cancelled
                and task._harness is not None
                and len(self.result_message(report).encode()) <= cfg.output_bytes
            ):
                try:
                    await task._harness.steer(self.result_message(report))
                    self.steered.add(child_id)
                except Exception:
                    # An idle parent will receive the result in its next prompt.
                    pass
            self.active = not cleanup_ok
        return report

    async def stop(self) -> None:
        if self.harness:
            await self.harness.abort()
        if self.child:
            await self.child
