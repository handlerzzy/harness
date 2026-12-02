"""Harbor evaluation preflight through its command-line interface."""

import os
import subprocess
import sys
from pathlib import Path

import pytest


def test_preflight_reports_missing_model_settings_without_leaking_secrets(tmp_path: Path) -> None:
    env = {k: v for k, v in os.environ.items() if not k.startswith("ASTER_")}
    env["ASTER_API_KEY"] = "private-sentinel"
    result = subprocess.run(
        [
            sys.executable,
            "-m",
            "aster_harness.harbor_preflight",
            "--task",
            str(tmp_path),
            "--output",
            str(tmp_path / "out"),
        ],
        env=env,
        capture_output=True,
        text=True,
        check=False,
    )
    assert result.returncode != 0
    assert "ASTER_MODEL_ID" in result.stderr
    assert "ASTER_BASE_URL" in result.stderr
    assert "private-sentinel" not in result.stdout + result.stderr
    assert not (tmp_path / "out").exists()


def test_preflight_rejects_non_task_directory_before_creating_artifacts(tmp_path: Path) -> None:
    env = {
        **os.environ,
        "ASTER_API_KEY": "secret",
        "ASTER_MODEL_ID": "example-model",
        "ASTER_BASE_URL": "https://example.invalid/v1",
    }
    result = subprocess.run(
        [
            sys.executable,
            "-m",
            "aster_harness.harbor_preflight",
            "--task",
            str(tmp_path),
            "--output",
            str(tmp_path / "out"),
        ],
        env=env,
        capture_output=True,
        text=True,
        check=False,
    )
    assert result.returncode != 0
    assert "instruction.md" in result.stderr
    assert "task.toml" in result.stderr
    assert not (tmp_path / "out").exists()


def test_preflight_requires_explicit_resource_limits(tmp_path: Path) -> None:
    task = tmp_path / "task"
    task.mkdir()
    (task / "instruction.md").write_text("Do the task")
    (task / "task.toml").write_text('[environment]\ndocker_image = "example:fixed"\n')
    (task / "environment").mkdir()
    (task / "environment" / "Dockerfile").write_text("FROM example:fixed\n")
    env = {
        **os.environ,
        "ASTER_API_KEY": "secret",
        "ASTER_MODEL_ID": "example-model",
        "ASTER_BASE_URL": "https://example.invalid/v1",
    }
    result = subprocess.run(
        [
            sys.executable,
            "-m",
            "aster_harness.harbor_preflight",
            "--task",
            str(task),
            "--output",
            str(tmp_path / "out"),
        ],
        env=env,
        capture_output=True,
        text=True,
        check=False,
    )
    assert result.returncode != 0
    assert "--context-window" in result.stderr
    assert "--workspace-bytes" in result.stderr
    assert not (tmp_path / "out").exists()


@pytest.mark.parametrize("pinned", [True, False])
def test_preflight_uses_task_image_without_querying_local_docker(tmp_path: Path, pinned: bool) -> None:
    import json
    import uuid

    dataset = tmp_path / "dataset"
    task = dataset / "tasks" / "example"
    digest = "0123456789abcdef" * 4
    image = "example@sha256:" + digest if pinned else "example:fixed"
    (task / "environment").mkdir(parents=True)
    (task / "instruction.md").write_text("Implement the task")
    (task / "task.toml").write_text(f'[environment]\ndocker_image = "{image}"\n')
    (task / "environment" / "Dockerfile").write_text("FROM example:fixed\n")
    subprocess.run(["git", "init", "-q", str(dataset)], check=True)
    subprocess.run(["git", "-C", str(dataset), "add", "."], check=True)
    subprocess.run(
        ["git", "-C", str(dataset), "-c", "user.name=Test", "-c", "user.email=test@invalid", "commit", "-qm", "task"],
        check=True,
    )
    commit = subprocess.check_output(["git", "-C", str(dataset), "rev-parse", "HEAD"], text=True).strip()
    bin_dir = tmp_path / "bin"
    bin_dir.mkdir()
    harbor = bin_dir / "harbor"
    harbor.write_text("#!/bin/sh\necho 0.22.0\n")
    harbor.chmod(0o755)
    docker = bin_dir / "docker"
    docker.write_text("#!/bin/sh\necho 'Local Docker must not be queried' >&2\nexit 99\n")
    docker.chmod(0o755)
    credential = uuid.uuid4().hex
    env = {
        **os.environ,
        "PATH": str(bin_dir) + os.pathsep + os.environ["PATH"],
        "ASTER_API_KEY": credential,
        "ASTER_MODEL_ID": "controlled",
        "ASTER_BASE_URL": "https://example.invalid/v1",
    }
    limits = {
        "context-window": 8192,
        "max-tokens": 1024,
        "workspace-bytes": 1000000,
        "snapshot-bytes": 1000000,
        "output-bytes": 100000,
        "trace-bytes": 100000,
        "command-timeout": 60,
        "task-timeout": 3000,
        "max-model-attempts": 50,
        "token-budget": 100000,
        "worker-capacity": 2,
    }
    args = [value for name, limit in limits.items() for value in ("--" + name, str(limit))]
    result = subprocess.run(
        [
            sys.executable,
            "-m",
            "aster_harness.harbor_preflight",
            "--task",
            str(task),
            "--output",
            str(tmp_path / "out"),
            *args,
        ],
        env=env,
        capture_output=True,
        text=True,
        check=False,
    )
    assert result.returncode == 0, result.stderr
    assert credential not in result.stdout + result.stderr
    manifest = json.loads(result.stdout)
    assert manifest["dataset_commit"] == commit
    assert manifest["model_id"] == "controlled"
    assert manifest["task"] == "tasks/example"
    assert manifest["image"] == image
    assert manifest["image_digest"] == (image if pinned else None)
    assert manifest["ready_to_run"] is False
    assert len(manifest["source_sha256"]) == 64
    assert not (tmp_path / "out").exists()
