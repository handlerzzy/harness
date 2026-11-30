"""Local execution using the existing process cancellation and coding tools.

This is a collaboration boundary, not an operating system sandbox.
"""

from __future__ import annotations

import asyncio
import uuid
from collections.abc import Mapping
from pathlib import Path
from typing import Any

from .abort import AbortController
from .harness.env.nodejs import NodeExecutionEnv
from .harness.types import ExecutionError, FileError, Result, err, ok


class LocalTaskEnv(NodeExecutionEnv):
    def __init__(self, workspace: Path, command_timeout: float, output_limit: int) -> None:
        super().__init__(cwd=str(workspace))
        self.command_timeout = command_timeout
        self.output_limit = output_limit
        self.fatal_error: str | None = None
        self.stopped = False
        self.interrupted_archive: bytes | None = None
        self.interrupted_export_error: str | None = None
        self.output_paths: list[str] = []
        self._abort = AbortController()
        self._running: set[asyncio.Task[Any]] = set()

    async def exec(
        self, command: str, options: Mapping[str, Any] | None = None
    ) -> Result[dict[str, Any], ExecutionError]:
        options = dict(options or {})
        parent_signal = options.get("abortSignal", options.get("abort_signal"))
        controller = AbortController()
        remove_parent = parent_signal.add_callback(controller.abort) if parent_signal else lambda: None
        remove_stop = self._abort.signal.add_callback(controller.abort)
        options["abortSignal"] = controller.signal
        options["timeout"] = min((options.get("timeout") or self.command_timeout), self.command_timeout)
        total = 0
        exceeded = False
        for name, alternate in [("onStdout", "on_stdout"), ("onStderr", "on_stderr")]:
            original = options.get(name, options.get(alternate))

            def output(chunk: str, callback: Any = original) -> None:
                nonlocal total, exceeded
                total += len(chunk.encode())
                if total > self.output_limit:
                    exceeded = True
                    controller.abort()
                    return
                if callback:
                    callback(chunk)

            options[name] = output
        running = asyncio.current_task()
        if running:
            self._running.add(running)
        try:
            result = await super().exec(command, options)
            if exceeded:
                return err(ExecutionError("output_limit", "command exceeds configured output limit"))
            return result
        finally:
            remove_parent()
            remove_stop()
            if running:
                self._running.discard(running)

    async def create_temp_file(self, options: Mapping[str, Any] | None = None) -> Result[str, FileError]:
        options = options or {}
        directory = Path(self.cwd).parent / "command-output"
        directory.mkdir(exist_ok=True)
        path = directory / (uuid.uuid4().hex + ".log")
        path.touch(exist_ok=False)
        self.output_paths.append(str(path))
        return ok(str(path))

    async def stop(self) -> None:
        self.stopped = True
        self._abort.abort()
        await asyncio.gather(*list(self._running), return_exceptions=True)
