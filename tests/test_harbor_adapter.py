"""The Agent adapter uses Harbor's public environment operations."""

import asyncio
import hashlib
import importlib.util
import json
from logging import getLogger
from pathlib import Path
from types import SimpleNamespace
from unittest.mock import AsyncMock

import pytest

pytest.importorskip("harbor")


def test_agent_setup_accepts_a_standard_environment(tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> None:
    source = Path(__file__).resolve().parents[1] / "evaluation" / "harbor" / "aster_agent.py"
    spec = importlib.util.spec_from_file_location("aster_harbor_adapter", source)
    assert spec and spec.loader
    module = importlib.util.module_from_spec(spec)
    spec.loader.exec_module(module)

    dataset = tmp_path / "dataset"
    task = dataset / "tasks" / "example"
    (task / "environment").mkdir(parents=True)
    image = "example@sha256:" + "a" * 64
    (task / "instruction.md").write_text("Implement the task")
    (task / "task.toml").write_text(f'[environment]\ndocker_image = "{image}"\n[agent]\ntimeout_sec = 3000\n')
    (task / "environment" / "Dockerfile").write_text(f"FROM {image}\n")
    commit = "b" * 40

    def git_command(*args: str) -> str:
        if args[-1] == "--show-toplevel":
            return str(dataset)
        if args[-1] == "HEAD":
            return commit
        return ""

    monkeypatch.setattr(module, "_command", git_command)
    monkeypatch.setattr(
        module.asyncio, "to_thread", AsyncMock(side_effect=lambda func, *args, **kwargs: func(*args, **kwargs))
    )

    # This environment deliberately has no custom backend or quota attributes.
    environment = SimpleNamespace(
        environment_dir=task / "environment",
        task_env_config=SimpleNamespace(docker_image=image),
        exec=AsyncMock(return_value=SimpleNamespace(return_code=0, stdout="", stderr="")),
        upload_file=AsyncMock(),
        upload_dir=AsyncMock(),
        type=lambda: "docker",
    )
    agent = module.AsterAgent.__new__(module.AsterAgent)
    agent.api_key = "private-test-credential"
    agent.input_manifest = {
        "dataset_commit": commit,
        "task": "tasks/example",
        "image": image,
        "task_file_sha256": {
            name: hashlib.sha256((task / name).read_bytes()).hexdigest()
            for name in ("instruction.md", "task.toml", "environment/Dockerfile")
        },
        "harbor_version": module.importlib.metadata.version("harbor"),
    }
    agent.runtime_config = {"repository": "/app", "task_timeout": 2700}
    agent.archive = b"source snapshot"
    agent.config = {}
    agent.python_root = tmp_path / "python"
    agent.site_packages = tmp_path / "site"
    agent.adapter_hash = "adapter"
    agent.runtime_hash = "runtime"
    agent.runtime_size = 1
    agent.site_hash = "dependencies"
    agent.site_size = 1
    agent.context_id = None
    agent.logs_dir = tmp_path / "logs"

    from harbor.agents.installed.base import BaseInstalledAgent

    assert issubclass(module.AsterAgent, BaseInstalledAgent)
    asyncio.run(agent.install(environment))

    assert environment.upload_file.await_count == 2
    assert environment.upload_dir.await_count == 2
    manifest_text = (agent.logs_dir / "aster-manifest.json").read_text()
    manifest = json.loads(manifest_text)
    assert manifest["environment_backend"] == "docker"
    assert "not independently verified" in manifest["actual_network_policy"]
    assert manifest["agent_integration"] == "installed; direct Chat Completions"
    assert manifest["environment_resources"]["declared"]["docker_image"] == image
    assert "storage_limits_mb" not in manifest
    assert agent.api_key not in manifest_text

    # Running an installed agent passes the credential through Harbor's standard
    # per-exec environment. It never uploads a credential file or polls a mailbox.
    agent.logger = getLogger("test.aster.installed")
    agent._compiled_error_patterns = []
    instruction = "Implement the task"
    agent.input_manifest["task_file_sha256"]["instruction.md"] = hashlib.sha256(instruction.encode()).hexdigest()
    environment.network_policy = SimpleNamespace(
        model_dump=lambda **kw: {"network_mode": "allowlist", "allowed_hosts": ["api.example.com"]}
    )
    uploaded = []

    def upload(local: Path, remote: str) -> None:
        uploaded.append((remote, local.read_text()))

    environment.upload_file = AsyncMock(side_effect=upload)
    context = SimpleNamespace()
    asyncio.run(agent.run(instruction, environment, context))
    command = environment.exec.call_args.kwargs
    assert command["env"] == {"ASTER_API_KEY": agent.api_key}
    assert "container_agent.py" in command["command"]
    assert agent.api_key not in command["command"]
    assert "mailbox" not in command["command"]
    assert len(uploaded) == 1 and uploaded[0][1] == instruction
    assert agent.api_key not in json.dumps(uploaded)

    (agent.logs_dir / "report.json").write_text(
        json.dumps({"budget": {"known_input_tokens": 10, "known_output_tokens": 3, "cache_read_tokens": 4}})
    )
    (agent.logs_dir / "aster-result.json").write_text(json.dumps({"reported_models": ["returned-model"]}))
    agent.populate_context_post_run(context)
    assert (context.n_input_tokens, context.n_output_tokens, context.n_cache_tokens) == (10, 3, 4)
    assert context.metadata["reported_models"] == ["returned-model"]
