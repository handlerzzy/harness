"""Install and run the complete Aster agent inside Harbor's task environment."""

from __future__ import annotations

import asyncio
import hashlib
import importlib.metadata
import json
import tempfile
import tomllib
from pathlib import Path
from typing import Any
from urllib.parse import urlsplit

from harbor.agents.installed.base import BaseInstalledAgent, NonZeroAgentExitCodeError
from harbor.agents.model_connection import ModelConnectionSpec
from harbor.environments.base import BaseEnvironment
from harbor.models.agent.context import AgentContext

from aster_harness._task_dependencies import _fingerprint
from aster_harness._task_worktree import capture_git
from aster_harness.harbor_preflight import _LIMITS, _command

_SOURCE = Path(__file__).resolve().parents[2]
_REMOTE = "/tmp/aster-harbor"


class AsterAgent(BaseInstalledAgent):
    MODEL_CONNECTION = ModelConnectionSpec(
        default_provider="openai",
        api_key_envs=("ASTER_API_KEY",),
        base_url_envs=("ASTER_BASE_URL",),
    )

    def __init__(
        self, *args: Any, input_manifest: str, agent_config: str, python_root: str, site_packages: str, **kwargs: Any
    ) -> None:
        super().__init__(*args, **kwargs)
        self.api_key = self.model_connection.api_key or ""
        if not self.api_key:
            raise ValueError("ASTER_API_KEY must be set")
        self.input_manifest = json.loads(Path(input_manifest).read_text())
        self.config = json.loads(Path(agent_config).read_text())
        if self.api_key in json.dumps([self.input_manifest, self.config]):
            raise ValueError("agent configuration contains the model credential")
        self.python_root = Path(python_root).resolve(strict=True)
        self.site_packages = Path(site_packages).resolve(strict=True)
        if not (self.python_root / "bin/python3.12").is_file() or not self.site_packages.is_dir():
            raise ValueError("a Python 3.12 runtime and its site-packages directory are required")
        self.model_id = self._get_env("ASTER_MODEL_ID") or self.model_name or ""
        self.base_url = self.model_connection.base_url or ""
        endpoint = urlsplit(self.base_url)
        if (
            not self.model_id
            or endpoint.scheme not in {"http", "https"}
            or not endpoint.hostname
            or endpoint.username
            or endpoint.password
            or endpoint.query
            or endpoint.fragment
        ):
            raise ValueError("model ID and HTTP(S) base URL without credentials are required")
        if self.input_manifest.get("model_id") != self.model_id or self.input_manifest.get("base_url") != self.base_url:
            raise ValueError("model configuration does not match the input manifest")
        self.archive = capture_git(_SOURCE, 1024**3)
        if self.api_key.encode() in self.archive:
            raise ValueError("source contains the model credential")
        if hashlib.sha256(self.archive).hexdigest() != self.input_manifest.get("source_sha256"):
            raise ValueError("source does not match the input manifest")
        limits = self.input_manifest["resource_limits"]
        if (
            not isinstance(limits, dict)
            or set(limits) != {name.replace("-", "_") for name in _LIMITS}
            or any(type(value) is not int or value <= 0 for value in limits.values())
            or limits["max_tokens"] >= limits["context_window"]
        ):
            raise ValueError("resource limits must be positive integers")
        required = (
            "provider",
            "thinking_level",
            "stream_max_retries",
            "max_verification_repairs",
            "max_repeated_tool_failures",
            "worker_include_paths",
            "runtime_dependency_paths",
            "verification_command",
            "request_timeout",
        )
        if any(key not in self.config for key in required):
            raise ValueError("agent configuration must specify all execution and recovery settings")
        if self.config["verification_command"] is not None and not self.config["verification_command"].strip():
            raise ValueError("verification command must be null or nonempty")
        if not isinstance(self.config["request_timeout"], int) or self.config["request_timeout"] <= 0:
            raise ValueError("request timeout must be a positive integer")
        self.runtime_config = {
            **self.config,
            **limits,
            "model_id": self.model_id,
            "repository": self.config.get("repository", "/app"),
            "base_url": self.base_url,
            "storage": _REMOTE + "/results",
            "logs_dir": "/logs/agent",
        }
        if self.runtime_config["repository"] not in {"/app", "/testbed"}:
            raise ValueError("task repository must be /app or /testbed")
        self.adapter_hash = hashlib.sha256(Path(__file__).read_bytes()).hexdigest()
        self.runtime_hash, self.runtime_size = _fingerprint(self.python_root, 2 * 1024**3, self.api_key.encode())
        self.site_hash, self.site_size = _fingerprint(self.site_packages, 2 * 1024**3, self.api_key.encode())

    @staticmethod
    def name() -> str:
        return "aster-harness"

    def version(self) -> str:
        return self.adapter_hash[:16]

    async def install(self, environment: BaseEnvironment) -> None:
        task = environment.environment_dir.parent
        if set(self.input_manifest["task_file_sha256"]) != {"instruction.md", "task.toml", "environment/Dockerfile"}:
            raise ValueError("task file checksums are incomplete")
        if importlib.metadata.version("harbor") != self.input_manifest["harbor_version"]:
            raise ValueError("Harbor version differs from the input manifest")
        dataset_root = Path(await asyncio.to_thread(_command, "git", "-C", str(task), "rev-parse", "--show-toplevel"))
        commit = await asyncio.to_thread(_command, "git", "-C", str(task), "rev-parse", "HEAD")
        relative = (await asyncio.to_thread(task.resolve)).relative_to(await asyncio.to_thread(dataset_root.resolve))
        dirty = await asyncio.to_thread(
            _command,
            "git",
            "-C",
            str(dataset_root),
            "status",
            "--porcelain",
            "--untracked-files=all",
            "--",
            str(relative),
        )
        if commit != self.input_manifest["dataset_commit"] or str(relative) != self.input_manifest["task"] or dirty:
            raise ValueError("dataset task differs from the input manifest")
        for name, expected in self.input_manifest["task_file_sha256"].items():
            if name not in {"instruction.md", "task.toml", "environment/Dockerfile"}:
                raise ValueError("unexpected task input in manifest")
            if hashlib.sha256((task / name).read_bytes()).hexdigest() != expected:
                raise ValueError("task files differ from the input manifest")
        if environment.task_env_config.docker_image != self.input_manifest["image"]:
            raise ValueError("task image differs from the input manifest")
        task_settings = tomllib.loads((task / "task.toml").read_text())
        agent_timeout = task_settings.get("agent", {}).get("timeout_sec")
        if not isinstance(agent_timeout, (int, float)) or self.runtime_config["task_timeout"] + 120 >= agent_timeout:
            raise ValueError("task timeout must leave at least 120 seconds before the Harbor agent timeout")
        result = await environment.exec(command=f"mkdir -p {_REMOTE}/source", timeout_sec=30)
        if result.return_code:
            raise ValueError("cannot prepare task environment")
        with tempfile.TemporaryDirectory(prefix="aster-harbor-") as temporary:
            root = Path(temporary)
            source = root / "source.tar"
            source.write_bytes(self.archive)
            config = root / "config.json"
            config.write_text(json.dumps(self.runtime_config))
            await environment.upload_file(source, _REMOTE + "/source.tar")
            await environment.upload_file(config, _REMOTE + "/config.json")
            await environment.upload_dir(self.python_root, _REMOTE + "/python")
            await environment.upload_dir(self.site_packages, _REMOTE + "/site")
        result = await environment.exec(
            command=(
                f"tar --no-same-owner -xf {_REMOTE}/source.tar -C {_REMOTE}/source && "
                f"PYTHONPATH={_REMOTE}/site {_REMOTE}/python/bin/python3.12 -c "
                "'import tarfile,httpx,jsonschema,pathspec,yaml; assert hasattr(tarfile, \"data_filter\")' && "
                "git --version"
            ),
            timeout_sec=120,
        )
        if result.return_code:
            detail = ((result.stdout or "") + (result.stderr or ""))[-4000:].replace(self.api_key, "[redacted]")
            raise ValueError("task environment lacks the required Python dependencies or Git: " + detail)
        manifest = {
            **self.input_manifest,
            "adapter_sha256": self.adapter_hash,
            "runtime_sha256": self.runtime_hash,
            "runtime_bytes": self.runtime_size,
            "site_packages_sha256": self.site_hash,
            "site_packages_bytes": self.site_size,
            "agent_config": self.config,
            "environment_backend": str(environment.type()),
            "environment_class": type(environment).__module__ + "." + type(environment).__qualname__,
            "harbor_context_id": str(self.context_id) if self.context_id else None,
            "agent_integration": "installed; direct Chat Completions",
            "actual_network_policy": "managed by Harbor; not independently verified",
            "environment_resources": {
                "declared": task_settings.get("environment", {}),
                "enforcement": "managed by Harbor environment provider; not independently verified",
            },
            "reported_models": None,
        }
        data = json.dumps(manifest, ensure_ascii=True, indent=2)
        if self.api_key in data:
            raise ValueError("manifest contains the model credential")
        self.logs_dir.mkdir(parents=True, exist_ok=True)
        (self.logs_dir / "source.tar").write_bytes(self.archive)
        (self.logs_dir / "aster-manifest.json").write_text(data)

    def populate_context_post_run(self, context: AgentContext) -> None:
        """Read usage after Harbor has synchronized the agent logs."""
        report_path = self.logs_dir / "report.json"
        if report_path.is_file():
            budget = json.loads(report_path.read_text()).get("budget", {})
            context.n_input_tokens = budget.get("known_input_tokens")
            context.n_output_tokens = budget.get("known_output_tokens")
            context.n_cache_tokens = budget.get("cache_read_tokens")
        status_path = self.logs_dir / "aster-result.json"
        reported = json.loads(status_path.read_text()).get("reported_models") if status_path.is_file() else None
        manifest_path = self.logs_dir / "aster-manifest.json"
        if manifest_path.is_file():
            manifest = json.loads(manifest_path.read_text())
            manifest["reported_models"] = reported
            manifest_path.write_text(json.dumps(manifest, ensure_ascii=True, indent=2))
        context.metadata = {"reported_models": reported}

    async def run(self, instruction: str, environment: BaseEnvironment, context: AgentContext) -> None:
        if self.api_key in instruction:
            raise ValueError("task instruction contains the model credential")
        if (
            hashlib.sha256(instruction.encode()).hexdigest()
            != self.input_manifest["task_file_sha256"]["instruction.md"]
        ):
            raise ValueError("task instruction differs from the input manifest")
        manifest_path = self.logs_dir / "aster-manifest.json"
        manifest = json.loads(manifest_path.read_text())
        manifest["effective_agent_network_policy"] = environment.network_policy.model_dump(mode="json")
        manifest_path.write_text(json.dumps(manifest, ensure_ascii=True, indent=2))
        with tempfile.TemporaryDirectory(prefix="aster-harbor-instruction-") as temporary:
            input_path = Path(temporary) / "instruction.md"
            input_path.write_text(instruction)
            await environment.upload_file(input_path, _REMOTE + "/instruction.md")
        python = _REMOTE + "/python/bin/python3.12"
        script = _REMOTE + "/source/evaluation/harbor/container_agent.py"
        command = (
            f"PYTHONPATH={_REMOTE}/source/src:{_REMOTE}/site {python} {script} "
            f"--config {_REMOTE}/config.json --instruction {_REMOTE}/instruction.md & "
            f"child=$!; echo $child > {_REMOTE}/agent.pid; wait $child"
        )
        operation = asyncio.create_task(
            self.exec_as_agent(
                environment,
                command=command,
                env={"ASTER_API_KEY": self.api_key},
                timeout_sec=int(self.runtime_config["task_timeout"]) + 120,
            )
        )
        try:
            await asyncio.shield(operation)
        except asyncio.CancelledError:
            cancellation = {"reason": "cancelled", "agent_process_exited": False, "error": None}
            try:
                stop = await environment.exec(
                    command=(
                        f"read -r pid < {_REMOTE}/agent.pid || exit 1; "
                        'case "$pid" in \'\'|*[!0-9]*) exit 1 ;; esac; kill -TERM "$pid"'
                    ),
                    timeout_sec=15,
                )
                if stop.return_code != 0:
                    raise RuntimeError("could not signal task process")
                # A cancelled task normally exits nonzero after saving partial artifacts.
                stopped = await asyncio.wait_for(
                    asyncio.shield(asyncio.gather(operation, return_exceptions=True)), timeout=90
                )
                if (
                    stopped
                    and isinstance(stopped[0], BaseException)
                    and not isinstance(stopped[0], NonZeroAgentExitCodeError)
                ):
                    raise RuntimeError("task process exit could not be confirmed") from stopped[0]
                cancellation["agent_process_exited"] = True
            except Exception as exc:
                cancellation["error"] = (type(exc).__name__ + ": " + str(exc)).replace(self.api_key, "[redacted]")
            (self.logs_dir.parent / "aster-cancellation.json").write_text(json.dumps(cancellation, indent=2))
            raise
        finally:
            if not operation.done():
                operation.cancel()
                await asyncio.gather(operation, return_exceptions=True)
