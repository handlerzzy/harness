"""Run a repository task and separately evaluate its patch on a clean baseline."""

from __future__ import annotations

import asyncio
import dataclasses
import hashlib
import json
import shutil
import tempfile
import time
import uuid
from collections.abc import Callable
from pathlib import Path
from typing import Any

from .independent_acceptance import Acceptance, accept_patch
from .repository_task import TaskConfig, _redact, start_task


def _versions(baseline: Path, rule: str, goal: str) -> tuple[str, str]:
    digest = hashlib.sha256(rule.encode() + b"\0" + goal.encode() + b"\0")
    for path in sorted(baseline.rglob("*")):
        if path.is_file() and not path.is_symlink():
            digest.update(str(path.relative_to(baseline)).encode() + b"\0" + path.read_bytes() + b"\0")
    source_root = Path(__file__).resolve().parent
    source_digest = hashlib.sha256()
    for source in sorted(source_root.rglob("*.py")):
        source_digest.update(str(source.relative_to(source_root)).encode() + b"\0" + source.read_bytes() + b"\0")
    return digest.hexdigest(), "source-sha256:" + source_digest.hexdigest()


def _validate_output_location(repository: Path, storage: Path) -> None:
    source = repository.resolve()
    destination = storage.resolve()
    if destination == source or source in destination.parents:
        raise ValueError("evaluation storage must be outside the original repository")


async def evaluate(
    config: TaskConfig,
    *,
    rule: str,
    mode: str = "script",
    task_name: str | None = None,
    check_replay: Callable[[], None] | None = None,
    input_price_per_million: float | None = None,
    output_price_per_million: float | None = None,
    currency: str | None = None,
) -> dict[str, Any]:
    """Run one attempt with a host-supplied rule outside the task copy.

    Rules use the declarative source AST format supported by accept_patch.
    """
    started = time.monotonic()
    await asyncio.to_thread(_validate_output_location, config.repository, config.storage_dir)
    with tempfile.TemporaryDirectory(prefix="aster-evaluation-") as temporary:
        baseline = Path(temporary) / "baseline"
        await asyncio.to_thread(shutil.copytree, config.repository, baseline, symlinks=True)
        task_version, code_version = await asyncio.to_thread(_versions, baseline, rule, config.goal)
        try:
            task = await start_task(dataclasses.replace(config, repository=baseline))
        except Exception as exc:
            destination = config.storage_dir / ("startup-" + uuid.uuid4().hex) / "evaluation.json"
            destination.parent.mkdir(parents=True, exist_ok=False)
            failure = _redact(
                {
                    "mode": mode,
                    "task_name": task_name,
                    "task_version": task_version,
                    "code_version": code_version,
                    "execution": {"reason": "startup_failed", "error": str(exc)},
                    "ordinary_verification": "not_run",
                    "independent_acceptance": {"status": "not_run", "reason": "startup_failed"},
                    "artifacts": {"patch": None, "patch_complete": False},
                    "model": {"id": config.model_id, "base_url": config.base_url},
                    "elapsed_seconds": time.monotonic() - started,
                    "estimated_cost": None,
                },
                config.api_key,
            )
            await asyncio.to_thread(destination.write_text, json.dumps(failure, ensure_ascii=False, indent=2) + "\n")
            raise
        cancelled = False
        try:
            result = await task.result()
        except asyncio.CancelledError:
            cancelled = True
            await task.cancel()
            result = await task.result()
        patch = result.patch if result.patch_complete else None
        acceptance = (
            Acceptance("not_run", "attempt_cancelled")
            if cancelled
            else await asyncio.to_thread(accept_patch, baseline, patch, rule, config.image)
        )
        replay: dict[str, str] | None = None
        if check_replay is not None:
            try:
                check_replay()
                replay = {"status": "complete"}
            except ValueError as exc:
                replay = {"status": "failed", "reason": str(exc)}
        known_cost = None
        if input_price_per_million is not None and output_price_per_million is not None and currency:
            known_cost = (
                result.budget.get("known_input_tokens", 0) * input_price_per_million
                + result.budget.get("known_output_tokens", 0) * output_price_per_million
            ) / 1_000_000
        report: dict[str, Any] = {
            "mode": mode,
            "task_name": task_name,
            "task_version": task_version,
            "code_version": code_version,
            "replay": replay,
            "task_id": result.task_id,
            "execution": {"reason": result.reason, "error": result.error},
            "ordinary_verification": result.verification,
            "independent_acceptance": {
                **dataclasses.asdict(acceptance),
                "limitation": "Source AST rules can reject semantically equivalent implementations.",
            },
            "artifacts": {
                "patch": str(result.patch) if result.patch else None,
                "patch_complete": result.patch_complete,
            },
            "baseline_sha256": result.baseline_sha256,
            "model": {"id": config.model_id, "base_url": config.base_url},
            "limits": {
                "image": config.image,
                "policy": config.policy,
                "cpus": config.cpus,
                "memory_bytes": config.memory_bytes,
                "pids": config.pids,
                "workspace_bytes": config.workspace_bytes,
                "snapshot_bytes": config.snapshot_bytes,
                "task_timeout": config.task_timeout,
                "max_model_attempts": config.max_model_attempts,
                "token_budget": config.token_budget,
                "context_window": config.context_window,
                "max_tokens": config.max_tokens,
            },
            "budget": result.budget,
            "elapsed_seconds": time.monotonic() - started,
            "estimated_cost": known_cost,
            "estimated_cost_currency": currency,
            "estimated_cost_reason": (
                "provider pricing not configured"
                if known_cost is None
                else "known usage only; unknown or estimated usage is excluded"
            ),
        }
        report = _redact(report, config.api_key)
        destination = config.storage_dir / result.task_id / "evaluation.json"
        await asyncio.to_thread(destination.write_text, json.dumps(report, ensure_ascii=False, indent=2) + "\n")
        if cancelled:
            raise asyncio.CancelledError
        return report
