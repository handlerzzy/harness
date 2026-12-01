"""Harbor custom Agent for Aster's complete repository-task lifecycle.

The task sandbox stays offline. Model requests travel through a mailbox; the
host sends them to the configured service without placing its key in the task.
"""

from __future__ import annotations

import asyncio
import hashlib
import importlib.metadata
import json
import os
import re
import subprocess
import tempfile
import tomllib
from pathlib import Path
from typing import Any
from urllib.parse import urlsplit

import httpx
from harbor.agents.base import BaseAgent
from harbor.environments.base import BaseEnvironment
from harbor.models.agent.context import AgentContext
from harbor.models.task.config import NetworkMode

from aster_harness._task_dependencies import _fingerprint
from aster_harness._task_worktree import capture_git
from aster_harness.harbor_preflight import _LIMITS, _command

_SOURCE = Path(__file__).resolve().parents[2]
_REMOTE = "/tmp/aster-harbor"
_MAX_RESPONSE = 32 * 1024 * 1024


class AsterAgent(BaseAgent):
    def __init__(
        self, *args: Any, input_manifest: str, agent_config: str, python_root: str, site_packages: str, **kwargs: Any
    ) -> None:
        super().__init__(*args, **kwargs)
        if self.extra_env:
            raise ValueError("offline Docker does not accept task or agent environment variables")
        self.api_key = os.environ.get("ASTER_API_KEY", "")
        if not self.api_key or not re.fullmatch(r"[A-Za-z0-9._-]+", self.api_key):
            raise ValueError("ASTER_API_KEY must be set to a supported API credential")
        self.input_manifest = json.loads(Path(input_manifest).read_text())
        self.config = json.loads(Path(agent_config).read_text())
        if self.api_key in json.dumps([self.input_manifest, self.config]):
            raise ValueError("agent configuration contains the model credential")
        self.python_root = Path(python_root).resolve(strict=True)
        self.site_packages = Path(site_packages).resolve(strict=True)
        if not (self.python_root / "bin/python3.12").is_file() or not self.site_packages.is_dir():
            raise ValueError("a Python 3.12 runtime and its site-packages directory are required")
        self.model_id = os.environ.get("ASTER_MODEL_ID", "")
        self.reported_models: set[str] = set()
        self.base_url = os.environ.get("ASTER_BASE_URL", "")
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
            "mailbox": _REMOTE + "/mailbox",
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

    async def setup(self, environment: BaseEnvironment) -> None:
        task = environment.environment_dir.parent
        if type(environment).__module__ != "offline_docker" or type(environment).__name__ != "OfflineDockerEnvironment":
            raise ValueError("Aster requires its offline Docker environment")
        if getattr(environment, "repository", None) != self.runtime_config["repository"]:
            raise ValueError("task repository differs from the bounded environment")
        trial_config = json.loads(environment.trial_paths.config_path.read_text())
        if trial_config.get("agent", {}).get("env"):
            raise ValueError("offline Docker does not accept task or agent environment variables")
        if trial_config.get("verifier", {}).get("disable") is not True:
            raise ValueError("offline Docker requires Harbor verification to be disabled")
        if set(self.input_manifest["task_file_sha256"]) != {"instruction.md", "task.toml", "environment/Dockerfile"}:
            raise ValueError("task file checksums are incomplete")
        if importlib.metadata.version("harbor") != self.input_manifest["harbor_version"]:
            raise ValueError("Harbor version differs from the input manifest")
        if self.api_key in json.dumps(
            [getattr(environment, "_compose_task_env", {}), getattr(environment, "_persistent_env", {})]
        ):
            raise ValueError("task environment contains the model credential")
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
        inspected = await asyncio.to_thread(
            subprocess.run,
            ["docker", "image", "inspect", self.input_manifest["image"]],
            capture_output=True,
            text=True,
            check=True,
            timeout=30,
        )
        if self.input_manifest["image_digest"] not in (json.loads(inspected.stdout)[0].get("RepoDigests") or []):
            raise ValueError("task image digest differs from the input manifest")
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
            "actual_network_policy": "no-network; host mailbox relay",
            "storage_limit_scope": "read-only root; bounded tmpfs, shared with task memory",
            "storage_limits_mb": environment.storage_limits,
            "reported_models": None,
        }
        data = json.dumps(manifest, ensure_ascii=True, indent=2)
        if self.api_key in data:
            raise ValueError("manifest contains the model credential")
        self.logs_dir.mkdir(parents=True, exist_ok=True)
        (self.logs_dir / "source.tar").write_bytes(self.archive)
        (self.logs_dir / "aster-manifest.json").write_text(data)

    async def _respond(
        self, environment: BaseEnvironment, client: httpx.AsyncClient, name: str, directory: Path
    ) -> None:
        local_request = directory / (name + ".request")
        local_response = directory / (name + ".response")
        try:
            await environment.download_file(_REMOTE + "/mailbox/" + name + ".request", local_request)
            body = local_request.read_bytes()
            payload = json.loads(body)
            if len(body) > 32 * 1024**2 or payload.get("model") != self.model_id or self.api_key.encode() in body:
                raise ValueError("invalid model request")
            async with client.stream(
                "POST",
                self.base_url.rstrip("/") + "/chat/completions",
                content=body,
                headers={"Authorization": "Bearer " + self.api_key, "Content-Type": "application/json"},
            ) as response:
                status = response.status_code
                chunks = bytearray()
                async for chunk in response.aiter_bytes():
                    chunks.extend(chunk)
                    if len(chunks) > _MAX_RESPONSE:
                        raise ValueError("model response exceeds relay limit")
            data = bytes(chunks).replace(self.api_key.encode(), b"[redacted]")
            for line in data.splitlines():
                if line.startswith(b"data: ") and line != b"data: [DONE]":
                    try:
                        model = json.loads(line[6:]).get("model")
                        if isinstance(model, str) and model and "[redacted]" not in model:
                            self.reported_models.add(model)
                    except (ValueError, AttributeError):
                        pass
        except Exception:
            status, data = 502, b'{"error":"model relay failed"}'
        local_response.write_bytes(str(status).encode() + b"\n" + data)
        remote = _REMOTE + "/mailbox/" + name
        await environment.upload_file(local_response, remote + ".partial")
        result = await environment.exec(
            command=f"mv {remote}.partial {remote}.response; rm -f {remote}.request", timeout_sec=30
        )
        if result.return_code:
            raise RuntimeError("model relay could not deliver a response")
        local_request.unlink(missing_ok=True)
        local_response.unlink(missing_ok=True)

    async def run(self, instruction: str, environment: BaseEnvironment, context: AgentContext) -> None:
        if environment.network_policy.network_mode != NetworkMode.NO_NETWORK:
            raise ValueError("Aster requires the task Agent phase to have no network")
        if self.api_key in instruction:
            raise ValueError("task instruction contains the model credential")
        if (
            hashlib.sha256(instruction.encode()).hexdigest()
            != self.input_manifest["task_file_sha256"]["instruction.md"]
        ):
            raise ValueError("task instruction differs from the input manifest")
        with tempfile.TemporaryDirectory(prefix="aster-harbor-relay-") as temporary:
            directory = Path(temporary)
            input_path = directory / "instruction.md"
            input_path.write_text(instruction)
            await environment.upload_file(input_path, _REMOTE + "/instruction.md")
            python = _REMOTE + "/python/bin/python3.12"
            script = _REMOTE + "/source/evaluation/harbor/container_agent.py"
            command = (
                f"PYTHONPATH={_REMOTE}/source/src:{_REMOTE}/site {python} {script} "
                f"--config {_REMOTE}/config.json --instruction {_REMOTE}/instruction.md"
            )
            operation = asyncio.create_task(
                environment.exec(command=command, timeout_sec=int(self.runtime_config["task_timeout"]) + 120)
            )
            active: dict[str, asyncio.Task[None]] = {}
            seen: set[str] = set()
            try:
                async with httpx.AsyncClient(timeout=self.config["request_timeout"], follow_redirects=False) as client:
                    while not operation.done():
                        listing = await environment.exec(
                            command=f"find {_REMOTE}/mailbox -maxdepth 1 -name '*.request' -printf '%f\\n' 2>/dev/null || true",
                            timeout_sec=15,
                        )
                        for line in (listing.stdout or "").splitlines():
                            if re.fullmatch(r"[0-9a-f]{32}\.request", line):
                                name = line[:-8]
                                if name not in seen:
                                    seen.add(name)
                                    active[name] = asyncio.create_task(
                                        self._respond(environment, client, name, directory)
                                    )
                        for name, relay in list(active.items()):
                            if relay.done():
                                await relay
                                del active[name]
                        await asyncio.sleep(0.1)
                    result = await operation
                    if result.return_code:
                        raise RuntimeError("Aster task did not complete; inspect task artifacts")
                    manifest_path = self.logs_dir / "aster-manifest.json"
                    manifest = json.loads(manifest_path.read_text())
                    manifest["reported_models"] = sorted(self.reported_models) or None
                    manifest_path.write_text(json.dumps(manifest, ensure_ascii=True, indent=2))
                    context.metadata = {"reported_models": sorted(self.reported_models) or None}
            finally:
                for relay in active.values():
                    relay.cancel()
                if active:
                    await asyncio.gather(*active.values(), return_exceptions=True)
                if not operation.done():
                    operation.cancel()
                    await asyncio.gather(operation, return_exceptions=True)
