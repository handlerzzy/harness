"""Check selected Harbor inputs; this is not an agent or a complete preflight."""

from __future__ import annotations

import argparse
import hashlib
import json
import os
import re
import shutil
import subprocess
import sys
import tomllib
from pathlib import Path
from urllib.parse import urlsplit

from ._task_worktree import capture_git

_LIMITS = (
    "context-window",
    "max-tokens",
    "workspace-bytes",
    "snapshot-bytes",
    "output-bytes",
    "trace-bytes",
    "command-timeout",
    "task-timeout",
    "max-model-attempts",
    "token-budget",
    "worker-capacity",
)


def _command(*args: str) -> str:
    try:
        result = subprocess.run(args, capture_output=True, text=True, timeout=30, check=False)
    except (OSError, subprocess.TimeoutExpired) as exc:
        raise ValueError(f"Cannot run {args[0]}") from exc
    if result.returncode:
        raise ValueError(f"{args[0]} check failed")
    return result.stdout.strip()


def main() -> int:
    parser = argparse.ArgumentParser(description="Check configuration for a Harbor evaluation")
    parser.add_argument("--task", type=Path, required=True)
    parser.add_argument("--output", type=Path, required=True)
    for name in _LIMITS:
        parser.add_argument("--" + name, type=int)
    args = parser.parse_args()
    missing = [name for name in ("ASTER_API_KEY", "ASTER_MODEL_ID", "ASTER_BASE_URL") if not os.environ.get(name)]
    if missing:
        print("Missing model settings: " + ", ".join(missing), file=sys.stderr)
        return 2
    missing_files = [
        name for name in ("instruction.md", "task.toml", "environment/Dockerfile") if not (args.task / name).is_file()
    ]
    if missing_files:
        print("Missing Harbor task files: " + ", ".join(missing_files), file=sys.stderr)
        return 2
    missing_limits = ["--" + name for name in _LIMITS if getattr(args, name.replace("-", "_")) is None]
    if missing_limits:
        print("Explicit limits required: " + ", ".join(missing_limits), file=sys.stderr)
        return 2
    try:
        limits = {name.replace("-", "_"): getattr(args, name.replace("-", "_")) for name in _LIMITS}
        if any(value <= 0 for value in limits.values()):
            raise ValueError("Resource limits, including worker capacity, must be positive")
        if limits["max_tokens"] >= limits["context_window"]:
            raise ValueError("max-tokens must be smaller than context-window")
        endpoint = urlsplit(os.environ["ASTER_BASE_URL"])
        if (
            endpoint.scheme not in {"http", "https"}
            or not endpoint.hostname
            or endpoint.username
            or endpoint.password
            or endpoint.query
            or endpoint.fragment
        ):
            raise ValueError("ASTER_BASE_URL must be an HTTP(S) URL without credentials, query or fragment")
        task = args.task.resolve(strict=True)
        output = args.output.resolve()
        if output == task or task in output.parents:
            raise ValueError("Output must be outside the task directory")
        if output.exists():
            raise ValueError("Output already exists")
        for command in ("git", "docker", "harbor"):
            if not shutil.which(command):
                raise ValueError(f"Required command is unavailable: {command}")
        with (task / "task.toml").open("rb") as stream:
            task_config = tomllib.load(stream)
        environment = task_config.get("environment")
        if not isinstance(environment, dict):
            raise ValueError("task.toml must contain an environment table")
        image = environment.get("docker_image")
        if not isinstance(image, str) or not image:
            raise ValueError("task.toml must declare environment.docker_image")
        harbor_version = _command("harbor", "--version")
        _command("docker", "info", "--format", "{{.ServerVersion}}")
        image_data = json.loads(_command("docker", "image", "inspect", image))
        if not isinstance(image_data, list) or len(image_data) != 1:
            raise ValueError("Docker image inspection returned an invalid result")
        digest_list = image_data[0].get("RepoDigests") or []
        repository = image.split("@", 1)[0]
        if repository.rfind(":") > repository.rfind("/"):
            repository = repository.rsplit(":", 1)[0]
        digest = next(
            (
                d
                for d in digest_list
                if isinstance(d, str) and re.fullmatch(re.escape(repository) + r"@sha256:[0-9a-f]{64}", d)
            ),
            None,
        )
        if not digest:
            raise ValueError("Docker image has no registry digest")
        dataset_root = Path(_command("git", "-C", str(task), "rev-parse", "--show-toplevel"))
        dataset_commit = _command("git", "-C", str(task), "rev-parse", "HEAD")
        relative = task.relative_to(dataset_root)
        if _command(
            "git", "-C", str(dataset_root), "status", "--porcelain", "--untracked-files=all", "--", str(relative)
        ):
            raise ValueError("Task files have uncommitted changes")
        inputs = {}
        for name in ("instruction.md", "task.toml", "environment/Dockerfile"):
            inputs[name] = hashlib.sha256((task / name).read_bytes()).hexdigest()
        source = Path(__file__).resolve().parents[2]
        source_commit = _command("git", "-C", str(source), "rev-parse", "HEAD")
        source_archive = capture_git(source, 1024**3)
        if os.environ["ASTER_API_KEY"].encode() in source_archive:
            raise ValueError("Source contains the model credential")
        manifest = {
            "scope": "input_checks_only",
            "ready_to_run": False,
            "unchecked": [
                "task execution environment",
                "Python compatibility",
                "task Git worktree",
                "output writability",
                "network policy",
                "credentials isolation",
                "agent integration",
                "source snapshot retention",
            ],
            "task": str(relative),
            "dataset_commit": dataset_commit,
            "task_file_sha256": inputs,
            "harbor_version": harbor_version,
            "image": image,
            "image_digest": digest,
            "model_id": os.environ["ASTER_MODEL_ID"],
            "base_url": os.environ["ASTER_BASE_URL"],
            "source_commit": source_commit,
            "source_sha256": hashlib.sha256(source_archive).hexdigest(),
            "resource_limits": limits,
        }
        rendered = json.dumps(manifest, ensure_ascii=True, indent=2)
        if os.environ["ASTER_API_KEY"] in rendered:
            raise ValueError("Configuration contains the model credential")
        print(rendered)
        return 0
    except (ValueError, OSError, json.JSONDecodeError, tomllib.TOMLDecodeError) as exc:
        message = str(exc).replace(os.environ["ASTER_API_KEY"], "[redacted]")
        print("Preflight failed: " + message, file=sys.stderr)
        return 2


if __name__ == "__main__":
    raise SystemExit(main())
