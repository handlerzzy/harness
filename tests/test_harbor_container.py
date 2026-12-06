"""Exercise the installed adapter against a controlled model and real worktree."""

import asyncio
import hashlib
import importlib.util
import json
import shlex
import subprocess
from dataclasses import replace
from pathlib import Path

import httpx
import pytest

from .test_sdk import chunk, sse
from .test_sdk_tools import call, tool_chunk


@pytest.mark.parametrize(
    ("submodule", "edit_location"),
    [
        ("none", "workspace"),
        ("empty", "workspace"),
        ("populated", "workspace"),
        ("changed", "workspace"),
        ("none", "source"),
        ("none", "source-stopped"),
        ("none", "source-partial"),
        ("empty", "source"),
        ("none", "mixed"),
        ("none", "duplicate"),
        ("none", "nonoverlap"),
        ("none", "delete"),
        ("none", "conflict"),
        ("none", "apply-failure"),
    ],
)
def test_task_repository_location_targets_working_copy(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch, submodule: str, edit_location: str
) -> None:
    source = Path(__file__).resolve().parents[1] / "evaluation/harbor/container_agent.py"
    spec = importlib.util.spec_from_file_location("harbor_container", source)
    assert spec and spec.loader
    module = importlib.util.module_from_spec(spec)
    spec.loader.exec_module(module)
    repo = tmp_path / "source"
    repo.mkdir()
    subprocess.run(["git", "init", "-q", str(repo)], check=True)
    if edit_location == "conflict":
        (repo / "result.txt").write_text("baseline\n")
        subprocess.run(["git", "-C", str(repo), "add", "result.txt"], check=True)
    if edit_location == "nonoverlap":
        (repo / "result.txt").write_text("first\n" + "middle\n" * 10 + "last\n")
        subprocess.run(["git", "-C", str(repo), "add", "result.txt"], check=True)
    if edit_location == "delete":
        (repo / "nested").mkdir()
        (repo / "nested/remove.txt").write_text("remove me\n")
        subprocess.run(["git", "-C", str(repo), "add", "nested/remove.txt"], check=True)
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
        "max_model_attempts": 1 if edit_location == "source-stopped" else 5,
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
            if edit_location in ("source", "source-stopped", "source-partial"):
                command = f"cd {shlex.quote(str(repo))} && printf result > result.txt"
            elif edit_location == "mixed":
                command = (
                    f"printf workspace > workspace.txt && cd {shlex.quote(str(repo))} && printf result > result.txt"
                )
            elif edit_location == "duplicate":
                command = f"printf result > result.txt && cd {shlex.quote(str(repo))} && printf result > result.txt"
            elif edit_location == "nonoverlap":
                command = (
                    "sed -i 's/^first$/workspace/' result.txt && "
                    f"cd {shlex.quote(str(repo))} && sed -i 's/^last$/source/' result.txt"
                )
            elif edit_location == "delete":
                command = f"rm nested/remove.txt && cd {shlex.quote(str(repo))} && printf result > result.txt"
            elif edit_location == "conflict":
                command = f"printf workspace > result.txt && cd {shlex.quote(str(repo))} && printf source > result.txt"
            response = sse(
                tool_chunk(call(0, json.dumps({"command": command}), call_id="edit", name="bash"), finish="tool_calls")
            )
        else:
            response = sse(chunk("done", finish="stop"))
        return httpx.Response(200, content=response)

    client = httpx.AsyncClient(transport=httpx.MockTransport(respond))
    monkeypatch.setattr(module.httpx, "AsyncClient", lambda **kwargs: client)
    monkeypatch.setenv("ASTER_API_KEY", "test-secret")

    if edit_location == "source-partial":
        real_start = module.start_task

        async def start_without_workspace_patch(config):
            task = await real_start(config)
            real_result = task.result

            async def incomplete_result():
                return replace(
                    await real_result(),
                    reason="failed",
                    patch=None,
                    patch_complete=False,
                    patch_error="workspace export failed",
                )

            monkeypatch.setattr(task, "result", incomplete_result)
            return task

        monkeypatch.setattr(module, "start_task", start_without_workspace_patch)

    if edit_location == "apply-failure":
        real_run = subprocess.run

        def reject_application(command, *args, **kwargs):
            if command[:4] == ["git", "-C", str(repo), "apply"]:
                return subprocess.CompletedProcess(command, 1)
            return real_run(command, *args, **kwargs)

        monkeypatch.setattr(module.subprocess, "run", reject_application)

    if submodule == "populated":
        assert asyncio.run(module.run(config, instruction)) == 0
        status = json.loads((logs / "aster-result.json").read_text())
        assert status["patch_complete"]
        patch = (logs / "model.patch").read_text()
        assert "result.txt" in patch
        assert "integration/data" not in patch
        return
    if submodule == "changed":
        assert asyncio.run(module.run(config, instruction)) == 1
        status = json.loads((logs / "aster-result.json").read_text())
        assert "gitlink" in status["patch_error"]
        assert not status["patch_complete"]
        assert "result.txt" in (logs / "workspace.patch").read_text()
        return
    if edit_location == "conflict":
        assert asyncio.run(module.run(config, instruction)) == 1
        status = json.loads((logs / "aster-result.json").read_text())
        assert "conflict" in status["patch_error"]
        assert not status["patch_complete"] and status["patch_sha256"] is None
        for name, expected in (("workspace", "workspace"), ("source", "source")):
            replay = tmp_path / ("replay-" + name)
            replay.mkdir()
            (replay / "result.txt").write_text("baseline\n")
            subprocess.run(["git", "-C", str(replay), "apply", "--binary", str(logs / (name + ".patch"))], check=True)
            assert (replay / "result.txt").read_text() == expected
        assert not (logs / "model.patch").exists()
        assert (repo / "result.txt").read_text() == "source"
        return
    if edit_location == "apply-failure":
        assert asyncio.run(module.run(config, instruction)) == 1
        status = json.loads((logs / "aster-result.json").read_text())
        assert "could not be applied" in status["export_error"]
        assert status["patch_sha256"] is not None
        assert (logs / "model.patch").is_file()
        assert status["reason"] == "completed"
        return
    assert asyncio.run(module.run(config, instruction)) == (
        1 if edit_location in ("source-stopped", "source-partial") else 0
    )
    if edit_location == "source-stopped":
        status = json.loads((logs / "aster-result.json").read_text())
        assert status["stop_reason"] == "budget_exhausted"
        assert status["patch_complete"]
    assert "result.txt" in (logs / "model.patch").read_text()
    expected = "workspace\n" + "middle\n" * 10 + "source\n" if edit_location == "nonoverlap" else "result"
    assert (repo / "result.txt").read_text() == expected
    status = json.loads((logs / "aster-result.json").read_text())
    if edit_location == "source-partial":
        assert not status["patch_complete"]
        assert status["patch_error"] == "workspace export failed"
        assert not (logs / "workspace.patch").exists()
        assert (logs / "source.patch").is_file()
    assert status["patch_sha256"] == hashlib.sha256((logs / "model.patch").read_bytes()).hexdigest()
    replay = tmp_path / "fresh-replay"
    replay.mkdir()
    if edit_location == "nonoverlap":
        (replay / "result.txt").write_text("first\n" + "middle\n" * 10 + "last\n")
    if edit_location == "delete":
        (replay / "nested").mkdir()
        (replay / "nested/remove.txt").write_text("remove me\n")
    subprocess.run(["git", "-C", str(replay), "apply", "--binary", str(logs / "model.patch")], check=True)
    assert (replay / "result.txt").read_text() == expected
    if edit_location == "delete":
        assert not (replay / "nested/remove.txt").exists()
        assert not (repo / "nested/remove.txt").exists()
    if edit_location == "mixed":
        assert "workspace.txt" in (logs / "model.patch").read_text()
        assert (repo / "workspace.txt").read_text() == "workspace"
        assert (replay / "workspace.txt").read_text() == "workspace"
    assert len(requests) >= (1 if edit_location == "source-stopped" else 2)
