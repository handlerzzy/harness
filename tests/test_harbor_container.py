"""Exercise the installed adapter against a controlled model and real worktree."""

import asyncio
import importlib.util
import json
import shlex
import subprocess
from pathlib import Path

import httpx
import pytest

from .test_sdk import chunk, sse
from .test_sdk_tools import call, tool_chunk


@pytest.mark.parametrize("submodule", ["none", "empty", "populated", "changed"])
def test_task_repository_location_targets_working_copy(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch, submodule: str
) -> None:
    source = Path(__file__).resolve().parents[1] / "evaluation/harbor/container_agent.py"
    spec = importlib.util.spec_from_file_location("harbor_container", source)
    assert spec and spec.loader
    module = importlib.util.module_from_spec(spec)
    spec.loader.exec_module(module)
    repo = tmp_path / "source"
    repo.mkdir()
    subprocess.run(["git", "init", "-q", str(repo)], check=True)
    subprocess.run(
        [
            "git",
            "-C",
            str(repo),
            "-c",
            "user.name=test",
            "-c",
            "user.email=test@example.invalid",
            "commit",
            "--allow-empty",
            "-qm",
            "base",
        ],
        check=True,
    )
    if submodule != "none":
        commit = subprocess.check_output(["git", "-C", str(repo), "rev-parse", "HEAD"], text=True).strip()
        subprocess.run(
            ["git", "-C", str(repo), "update-index", "--add", "--cacheinfo", "160000", commit, "integration"],
            check=True,
        )
        (repo / "integration").mkdir()
        if submodule == "populated":
            (repo / "integration" / "data").write_text("present")
    instruction = tmp_path / "instruction"
    instruction.write_text(
        f"A code repository is available in the `{repo}` directory. Your task is to implement the changes necessary to satisfy the following Pull Request (PR) description:\n\nCreate result.txt.\n"
    )
    logs = tmp_path / "logs"
    cfg = {
        "logs_dir": str(logs),
        "request_timeout": 30,
        "repository": str(repo),
        "storage": str(tmp_path / "tasks"),
        "base_url": "https://example.invalid/v1",
        "model_id": "test",
        "provider": "openai-compatible",
        "thinking_level": "off",
        "context_window": 8192,
        "max_tokens": 128,
        "workspace_bytes": 1000000,
        "snapshot_bytes": 1000000,
        "output_bytes": 1000000,
        "trace_bytes": 1000000,
        "command_timeout": 30,
        "task_timeout": 60,
        "max_model_attempts": 5,
        "token_budget": 50000,
        "worker_capacity": 1,
        "stream_max_retries": 0,
        "max_verification_repairs": 0,
        "max_repeated_tool_failures": 3,
        "worker_include_paths": [],
        "runtime_dependency_paths": [],
        "verification_command": None,
    }
    config = tmp_path / "config.json"
    config.write_text(json.dumps(cfg))
    requests = []

    def respond(request: httpx.Request) -> httpx.Response:
        payload = json.loads(request.content)
        requests.append(payload)
        if len(requests) == 1:
            if submodule == "changed":
                subprocess.run(
                    ["git", "-C", str(repo), "update-index", "--cacheinfo", "160000", "1" * 40, "integration"],
                    check=True,
                )
            user_goal = next(m["content"] for m in payload["messages"] if m["role"] == "user")
            directory = repo if f"`{repo}` directory" in user_goal else "."
            command = f"cd {shlex.quote(str(directory))} && printf result > result.txt"
            response = sse(
                tool_chunk(call(0, json.dumps({"command": command}), call_id="edit", name="bash"), finish="tool_calls")
            )
        else:
            response = sse(chunk("done", finish="stop"))
        return httpx.Response(200, content=response)

    client = httpx.AsyncClient(transport=httpx.MockTransport(respond))
    monkeypatch.setattr(module.httpx, "AsyncClient", lambda **kwargs: client)
    monkeypatch.setenv("ASTER_API_KEY", "test-secret")

    if submodule == "populated":
        with pytest.raises(ValueError, match="submodules"):
            asyncio.run(module.run(config, instruction))
        assert not requests
        return
    if submodule == "changed":
        with pytest.raises(ValueError, match="task repository changed"):
            asyncio.run(module.run(config, instruction))
        return
    assert asyncio.run(module.run(config, instruction)) == 0
    assert "result.txt" in (logs / "model.patch").read_text()
    assert (repo / "result.txt").read_text() == "result"
    assert len(requests) >= 2
