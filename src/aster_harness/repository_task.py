"""Run a repository task in a disposable, resource-limited Docker container."""

from __future__ import annotations

import asyncio
import io
import json
import math
import os
import tarfile
import uuid
from collections.abc import Callable
from dataclasses import dataclass, field
from pathlib import Path
from typing import Any, Literal, cast

import httpx

from ._task_docker import DockerError, DockerTaskEnv, run_docker
from .coding_tools import create_coding_tools
from .harness.agent_harness import AgentHarness
from .harness.session import InMemorySessionStorage, Session
from .harness.types import ExecutionEnv
from .models import Models


@dataclass(frozen=True)
class TaskConfig:
    repository: Path
    storage_dir: Path
    image: str
    goal: str
    api_key: str = field(repr=False)
    base_url: str
    model_id: str
    context_window: int
    max_tokens: int
    http_client: httpx.AsyncClient | None = field(default=None, repr=False, compare=False)
    cpus: float = 2
    memory_bytes: int = 2 * 1024**3
    pids: int = 128
    workspace_bytes: int = 64 * 1024**2
    snapshot_bytes: int = 64 * 1024**2
    output_bytes: int = 2 * 1024**2
    trace_bytes: int = 2 * 1024**2
    command_timeout: float = 60


@dataclass(frozen=True)
class TaskResult:
    task_id: str
    reason: Literal["completed", "cancelled", "failed", "cleanup_error"]
    workspace: Path | None
    error: str | None = None
    trace: Path | None = None
    trace_complete: bool = False


class _LimitedBuffer(io.BytesIO):
    def __init__(self, limit: int) -> None:
        super().__init__()
        self.limit = limit

    def write(self, data: Any) -> int:
        if self.tell() + len(data) > self.limit:
            raise ValueError("repository archive exceeds workspace limit")
        return super().write(data)


def _archive_source(path: Path, limit: int) -> bytes:
    buffer = _LimitedBuffer(limit + 8 * 1024**2)
    total = 0
    with tarfile.open(fileobj=buffer, mode="w") as archive:
        for directory, names, files in os.walk(path, followlinks=False):
            names.sort()
            files.sort()
            # A source checkout is content, not a mounted repository or its credentials.
            if Path(directory) == path and ".git" in names:
                names.remove(".git")
            if Path(directory) == path and ".git" in files:
                files.remove(".git")
            for name in [*names, *files]:
                item = Path(directory) / name
                if item.is_file() and not item.is_symlink():
                    total += item.stat().st_size
                    if total > limit:
                        raise ValueError("repository exceeds workspace limit")
                archive.add(item, arcname=str(item.relative_to(path)), recursive=False)
    return buffer.getvalue()


def _validate(config: TaskConfig) -> tuple[Path, Path]:
    source = Path(config.repository).resolve()
    if not source.is_dir():
        raise ValueError("repository must be an existing directory")
    storage = Path(config.storage_dir).resolve()
    if storage == source or source in storage.parents:
        raise ValueError("task storage must be outside the repository")
    if not config.goal.strip() or not config.model_id.strip() or not config.base_url.strip() or not config.api_key:
        raise ValueError("goal and model configuration must be supplied")
    if (
        not config.image.startswith("sha256:")
        or len(config.image) != 71
        or any(c not in "0123456789abcdef" for c in config.image[7:])
    ):
        raise ValueError("image must be a fixed sha256 image ID")
    if any(
        isinstance(v, bool) or not isinstance(v, int) or v <= 0
        for v in (
            config.memory_bytes,
            config.pids,
            config.workspace_bytes,
            config.snapshot_bytes,
            config.output_bytes,
            config.trace_bytes,
            config.context_window,
            config.max_tokens,
        )
    ):
        raise ValueError("resource limits must be positive integers")
    if (
        not math.isfinite(config.cpus)
        or config.cpus <= 0
        or not math.isfinite(config.command_timeout)
        or config.command_timeout <= 0
    ):
        raise ValueError("CPU and command timeout must be positive finite numbers")
    return source, storage


class RepositoryTask:
    def __init__(self, config: TaskConfig, source: Path, storage: Path, archive: bytes) -> None:
        self.config = config
        self.source = source
        self.storage = storage
        self.archive = archive
        self.task_id = uuid.uuid4().hex
        self.agent_id = uuid.uuid4().hex
        self.run_id = uuid.uuid4().hex
        self.container = "aster-task-" + self.task_id
        self._listeners: list[Callable[[dict[str, Any]], object]] = []
        self._harness: AgentHarness | None = None
        self._cancelled = False
        self._trace_path: Path | None = None
        self._trace_size = 0
        self._trace_error: str | None = None
        self._runner = asyncio.create_task(self._run())

    def subscribe(self, listener: Callable[[dict[str, Any]], object]) -> Callable[[], None]:
        self._listeners.append(listener)

        def unsubscribe() -> None:
            if listener in self._listeners:
                self._listeners.remove(listener)

        return unsubscribe

    def _emit(self, event: dict[str, Any]) -> None:
        wrapped = {
            "task_id": self.task_id,
            "agent_id": self.agent_id,
            "parent_agent_id": None,
            "run_id": self.run_id,
            "tool_call_id": event.get("toolCallId"),
            **event,
        }
        if self._trace_path is not None and self._trace_error is None:
            record = {
                key: wrapped.get(key)
                for key in (
                    "type",
                    "task_id",
                    "agent_id",
                    "parent_agent_id",
                    "run_id",
                    "tool_call_id",
                    "reason",
                    "isError",
                )
            }
            data = (json.dumps(record, ensure_ascii=True) + "\n").encode()
            if self._trace_size + len(data) > self.config.trace_bytes:
                self._trace_error = "task trace exceeds configured storage limit"
            else:
                try:
                    with self._trace_path.open("ab") as trace:
                        trace.write(data)
                    self._trace_size += len(data)
                except OSError as exc:
                    self._trace_error = f"task trace write failed: {exc}"
        for listener in list(self._listeners):
            try:
                listener(wrapped)
            except Exception:
                # Observation must not prevent resource cleanup.
                continue

    async def cancel(self) -> None:
        self._cancelled = True
        if self._harness:
            await self._harness.abort()

    async def result(self) -> TaskResult:
        return await asyncio.shield(self._runner)

    async def _checked(self, args: list[str], **options: Any) -> bytes:
        status, output, error = await run_docker(args, **options)
        if status:
            raise DockerError(error.decode(errors="replace").strip() or f"docker exited {status}")
        return output

    async def _run(self) -> TaskResult:
        cfg = self.config
        env = DockerTaskEnv(self.container, output_limit=cfg.output_bytes, command_timeout=cfg.command_timeout)
        create_attempted = False
        create_confirmed = False
        reason: Literal["completed", "cancelled", "failed", "cleanup_error"] = "failed"
        error: str | None = None
        exported: Path | None = None
        try:
            task_dir = self.storage / self.task_id
            task_dir.mkdir(parents=True, exist_ok=False)
            trace_path = task_dir / "events.jsonl"
            trace_path.touch(exist_ok=False)
            self._trace_path = trace_path
            self._emit({"type": "task_start"})
            if self._trace_error:
                raise DockerError(self._trace_error)
            image_volumes = await self._checked(
                ["image", "inspect", "--format", "{{json .Config.Volumes}}", cfg.image],
                limit=1024 * 1024,
            )
            if json.loads(image_volumes):
                raise DockerError("image declares volumes, which are not permitted for task containers")
            create_attempted = True
            create_status, _, create_error = await run_docker(
                [
                    "create",
                    "--name",
                    self.container,
                    "--network",
                    "none",
                    "--read-only",
                    "--cap-drop",
                    "ALL",
                    "--security-opt",
                    "no-new-privileges",
                    "--pids-limit",
                    str(cfg.pids),
                    "--cpus",
                    str(cfg.cpus),
                    "--memory",
                    str(cfg.memory_bytes),
                    "--memory-swap",
                    str(cfg.memory_bytes),
                    "--log-driver",
                    "none",
                    "--tmpfs",
                    f"/workspace:rw,nosuid,nodev,size={cfg.workspace_bytes}",
                    "--tmpfs",
                    f"/snapshots:rw,nosuid,nodev,size={cfg.snapshot_bytes}",
                    "--tmpfs",
                    "/tmp:rw,nosuid,nodev,size=16777216",
                    "--shm-size",
                    "16m",
                    "--workdir",
                    "/workspace",
                    "--entrypoint",
                    "python",
                    cfg.image,
                    "-c",
                    "import time; time.sleep(2147483647)",
                ]
            )
            create_confirmed = True
            if create_status:
                raise DockerError(create_error.decode(errors="replace").strip() or "docker create failed")
            await self._checked(["start", self.container])
            # Verify cgroup values from inside the container; unsupported controls fail closed.
            check = (
                'import pathlib,sys; p=pathlib.Path("/sys/fs/cgroup"); '
                'print((p/"cpu.max").read_text().strip()); print((p/"memory.max").read_text().strip()); '
                'print((p/"pids.max").read_text().strip())'
            )
            values = (await self._checked(["exec", self.container, "python", "-c", check])).decode().splitlines()
            quota, period = values[0].split()
            if (
                quota == "max"
                or int(quota) / int(period) > cfg.cpus + 0.001
                or int(values[1]) > cfg.memory_bytes
                or int(values[2]) > cfg.pids
            ):
                raise DockerError("required cgroup limits were not established")
            await self._checked(
                ["exec", "-i", self.container, "tar", "--no-same-owner", "-xf", "-", "-C", "/workspace"],
                data=self.archive,
                timeout_seconds=cfg.command_timeout,
            )
            if self._cancelled:
                reason = "cancelled"
            else:
                harness = AgentHarness(
                    {
                        "env": env,
                        "session": Session(InMemorySessionStorage()),
                        "models": Models(api_key=cfg.api_key, http_client=cfg.http_client),
                        "model": {
                            "id": cfg.model_id,
                            "api": "openai-completions",
                            "provider": "openai-compatible",
                            "baseUrl": cfg.base_url,
                            "contextWindow": cfg.context_window,
                            "maxTokens": cfg.max_tokens,
                        },
                        "systemPrompt": "Work only in /workspace. Use the provided tools to complete the repository task.",
                        "tools": create_coding_tools(cast(ExecutionEnv, env)),
                    }
                )
                self._harness = harness
                harness.subscribe(self._emit)
                reply = await harness.prompt(cfg.goal)
                if self._trace_error:
                    raise DockerError(self._trace_error)
                if env.fatal_error and not self._cancelled:
                    raise DockerError(env.fatal_error)
                reason = (
                    "cancelled" if self._cancelled else ("completed" if reply.get("stopReason") == "stop" else "failed")
                )
                if reason == "failed":
                    error = str(reply.get("errorMessage") or reply.get("stopReason"))
            # Export is bounded independently of model-visible output. Tar extraction rejects unsafe links.
            data = await self._checked(
                ["exec", self.container, "tar", "-cf", "-", "-C", "/workspace", "."],
                limit=cfg.workspace_bytes + 8 * 1024**2,
                timeout_seconds=cfg.command_timeout,
            )
            destination = self.storage / self.task_id / "workspace"
            destination.mkdir(parents=True, exist_ok=False)
            with tarfile.open(fileobj=io.BytesIO(data), mode="r:*") as archive:
                archive.extractall(destination, filter="data")
            exported = destination
        except Exception as exc:
            reason = "cancelled" if self._cancelled else "failed"
            error = str(exc)
        finally:
            if create_attempted:
                try:
                    await run_docker(["rm", "-f", self.container], timeout_seconds=30)
                    code, _, inspection_error = await run_docker(["inspect", self.container], timeout_seconds=15)
                    if code == 0 or b"no such object" not in inspection_error.lower():
                        raise DockerError(
                            "container removal could not be confirmed: " + inspection_error.decode(errors="replace")
                        )
                    if not create_confirmed:
                        raise DockerError(
                            "container creation did not return; late resource creation cannot be excluded"
                        )
                except Exception as exc:
                    reason = "cleanup_error"
                    error = f"{error}; cleanup: {exc}" if error else f"cleanup: {exc}"
            self._emit({"type": "task_end", "reason": reason, "error": error})
            if self._trace_error:
                if reason != "cleanup_error":
                    reason = "failed"
                error = f"{error}; {self._trace_error}" if error else self._trace_error
        return TaskResult(
            self.task_id,
            reason,
            exported,
            error,
            self._trace_path,
            self._trace_error is None and self._trace_path is not None,
        )


async def start_task(config: TaskConfig) -> RepositoryTask:
    """Start a task from an explicitly selected source directory."""
    source, storage = _validate(config)
    archive = await asyncio.to_thread(_archive_source, source, config.workspace_bytes)
    if config.api_key and config.api_key.encode() in archive:
        raise ValueError("repository contains the configured model API credential")
    return RepositoryTask(config, source, storage, archive)
