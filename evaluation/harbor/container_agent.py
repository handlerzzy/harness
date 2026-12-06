"""Run the complete coding agent in Harbor, connecting directly to its model."""

from __future__ import annotations

import argparse
import asyncio
import hashlib
import io
import json
import os
import shutil
import signal
import subprocess
import tarfile
import tempfile
from pathlib import Path
from typing import Any

import httpx

from aster_harness import TaskConfig, TaskResult, start_task
from aster_harness._task_archive import extract_task_archive
from aster_harness._task_integration import apply as apply_changes
from aster_harness._task_integration import merge, read_tree
from aster_harness._task_patch import create_patch
from aster_harness._task_worktree import archive_paths, capture_git, prepare_worktree


def gitlinks(repository: str) -> tuple[bytes, ...]:
    entries = subprocess.run(
        ["git", "-C", repository, "ls-files", "--stage", "-z"],
        capture_output=True,
        check=True,
        timeout=60,
    ).stdout
    return tuple(entry for entry in entries.split(b"\0") if entry.startswith(b"160000 "))


def export_patch(config: dict[str, Any], result: TaskResult, baseline_gitlinks: tuple[bytes, ...], logs: Path) -> None:
    """Preserve both editing locations and merge them against the actual task baseline."""
    patch = result.patch.read_bytes() if result.patch is not None else None
    if patch is not None:
        (logs / "workspace.patch").write_bytes(patch)
    if result.baseline is None:
        if patch is None:
            return
        raise ValueError("task baseline is missing")
    baseline = result.baseline.read_bytes()
    if hashlib.sha256(baseline).hexdigest() != result.baseline_sha256:
        raise ValueError("task baseline digest changed")
    repository = Path(config["repository"])
    source = capture_git(
        repository,
        config["workspace_bytes"],
        tuple(config["worker_include_paths"]),
        archive_paths(baseline),
        True,
        True,
    )
    links_changed = baseline_gitlinks != gitlinks(config["repository"])
    if hashlib.sha256(source).hexdigest() == result.baseline_sha256 and not links_changed:
        if patch is None:
            return
        (logs / "model.patch").write_bytes(patch)
        if patch and result.patch_complete:
            for flags in (("--check",), ()):
                completed = subprocess.run(
                    ["git", "-C", str(repository), "apply", "--binary", *flags, str(logs / "model.patch")],
                    capture_output=True,
                    timeout=120,
                    check=False,
                )
                if completed.returncode:
                    raise ValueError("task patch could not be applied to the task repository")
        return

    # All reconciliation happens in temporary copies. A conflict never overwrites
    # either set of edits or turns one side into the canonical evaluation patch.
    (logs / "baseline.tar").write_bytes(baseline)
    with tempfile.TemporaryDirectory(prefix="aster-harbor-patch-") as temporary:
        root = Path(temporary)
        combined = root / "combined"
        combined.mkdir()
        with tarfile.open(fileobj=io.BytesIO(source)) as archive:
            extract_task_archive(archive, combined)
        create_patch(result.baseline, combined, logs / "source.patch", config["output_bytes"])
        if links_changed:
            raise ValueError("task repository gitlinks changed; cannot represent them in the exported patch")
        if patch is None:
            # The task's patch_complete / patch_error still describe the missing
            # workspace export; this is explicitly only the captured source side.
            shutil.copy2(logs / "source.patch", logs / "model.patch")
            return
        workspace = prepare_worktree(baseline, root / "workspace")
        if patch:
            subprocess.run(
                ["git", "-C", str(workspace), "apply", "--binary", str(logs / "workspace.patch")],
                capture_output=True,
                check=True,
                timeout=120,
            )
        source_tree = read_tree(source)
        changes, deleted, conflicts = merge(
            read_tree(baseline),
            source_tree,
            read_tree(capture_git(workspace, config["workspace_bytes"], (), (), False, True)),
        )
        if conflicts:
            raise ValueError("source/workspace patch conflict: " + ", ".join(conflicts))
        apply_changes(combined, source_tree, changes, deleted)
        for directory in sorted(combined.rglob("*"), key=lambda item: len(item.parts), reverse=True):
            if directory.is_dir() and not any(directory.iterdir()):
                directory.rmdir()
        create_patch(result.baseline, combined, logs / "model.patch", config["output_bytes"])
        if result.patch_complete:
            apply_changes(repository, source_tree, changes, deleted)


async def run(config_path: Path, instruction_path: Path) -> int:
    config = json.loads(await asyncio.to_thread(config_path.read_text))
    logs = Path(config["logs_dir"])
    await asyncio.to_thread(logs.mkdir, parents=True, exist_ok=True)
    client = httpx.AsyncClient(timeout=config["request_timeout"], follow_redirects=False)
    try:
        baseline_gitlinks = await asyncio.to_thread(gitlinks, config["repository"])
        instruction = await asyncio.to_thread(instruction_path.read_text)
        source_location = f"A code repository is available in the `{config['repository']}` directory."
        if instruction.startswith(source_location):
            instruction = instruction.replace(
                source_location, "A code repository is available in your current working directory.", 1
            )
        task = await start_task(
            TaskConfig(
                repository=Path(config["repository"]),
                storage_dir=Path(config["storage"]),
                goal=instruction,
                api_key=os.environ["ASTER_API_KEY"],
                base_url=config["base_url"],
                http_client=client,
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
                allow_ignored_submodules=True,
                allow_contained_symlinks=True,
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
        failure_class = {
            "completed": None,
            "cancelled": "cancelled",
            "deadline": "resource_stop",
            "budget_exhausted": "resource_stop",
            "cleanup_error": "environment",
        }.get(result.reason, "unknown")
        if (
            result.reason == "failed"
            and result.error
            and result.error.startswith("Chat Completions HTTP ")
            and not result.error.startswith(("Chat Completions HTTP 502:", "Chat Completions HTTP 504:"))
        ):
            failure_class = "model_service"
        status = {
            "task_id": result.task_id,
            "failure_class": failure_class,
            "reason": result.reason,
            "patch_complete": result.patch_complete,
            "patch_error": result.patch_error,
            "patch_sha256": None,
            "trace_complete": result.trace_complete,
            "stop_reason": result.stop_reason,
            "resources_released": result.resources_released,
            "verification": result.verification,
            "error": result.error,
            "export_error": None,
        }
        try:
            await asyncio.to_thread(export_patch, config, result, baseline_gitlinks, logs)
        except Exception as exc:
            status["export_error"] = (type(exc).__name__ + ": " + str(exc)).replace(
                os.environ["ASTER_API_KEY"], "[redacted]"
            )
            status["patch_complete"] = False
            status["patch_error"] = status["export_error"]
            status["failure_class"] = "environment"
        if (logs / "model.patch").is_file():
            status["patch_sha256"] = hashlib.sha256((logs / "model.patch").read_bytes()).hexdigest()
        reported: set[str] = set()

        def collect_models(value: object) -> None:
            if isinstance(value, dict):
                model = value.get("responseModel")
                if isinstance(model, str):
                    reported.add(model)
                for child in value.values():
                    collect_models(child)
            elif isinstance(value, list):
                for child in value:
                    collect_models(child)

        for path in [logs / "session.json", *sorted((logs / "child-sessions").glob("*.json"))]:
            if path.is_file():
                collect_models(json.loads(path.read_text()))
        status["reported_models"] = sorted(reported) or None
        (logs / "aster-result.json").write_text(json.dumps(status, indent=2))
        return 0 if result.reason == "completed" and status["patch_complete"] and not status["export_error"] else 1
    finally:
        await client.aclose()


def main() -> int:
    parser = argparse.ArgumentParser()
    parser.add_argument("--config", type=Path, required=True)
    parser.add_argument("--instruction", type=Path, required=True)
    args = parser.parse_args()
    return asyncio.run(run(args.config, args.instruction))


if __name__ == "__main__":
    raise SystemExit(main())
