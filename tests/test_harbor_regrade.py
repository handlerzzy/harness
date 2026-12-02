"""Public entry-point checks for independently grading a saved attempt."""

import hashlib
import json
import os
import shutil
import subprocess
import sys
from pathlib import Path

import pytest


def test_regrade_rejects_missing_attempt_patch_before_starting_verifier(tmp_path: Path) -> None:
    root = Path(__file__).resolve().parents[1]
    attempt = tmp_path / "attempt"
    (attempt / "agent").mkdir(parents=True)
    (attempt / "result.json").write_text(json.dumps({"id": "attempt-1"}))
    task = tmp_path / "task"
    task.mkdir()
    output = tmp_path / "regrade"
    env = dict(os.environ, PYTHONPATH=str(root / "src"))
    run = subprocess.run(
        [
            sys.executable,
            "-m",
            "aster_harness.harbor_regrade",
            "--task",
            str(task),
            "--attempt",
            str(attempt),
            "--output",
            str(output),
        ],
        env=env,
        capture_output=True,
        text=True,
        timeout=30,
        check=False,
    )
    assert run.returncode != 0
    assert "patch" in (run.stdout + run.stderr).lower()
    assert not list(output.rglob("reward.json"))


def test_regrade_rejects_patch_that_differs_from_attempt_record(tmp_path: Path) -> None:
    root = Path(__file__).resolve().parents[1]
    attempt = tmp_path / "attempt"
    agent = attempt / "agent"
    agent.mkdir(parents=True)
    (agent / "model.patch").write_text("modified after capture\n")
    (agent / "aster-result.json").write_text(json.dumps({"patch_complete": True, "patch_sha256": "0" * 64}))
    task = tmp_path / "task"
    task.mkdir()
    output = tmp_path / "regrade"
    run = subprocess.run(
        [
            sys.executable,
            "-m",
            "aster_harness.harbor_regrade",
            "--task",
            str(task),
            "--attempt",
            str(attempt),
            "--output",
            str(output),
        ],
        env=dict(os.environ, PYTHONPATH=str(root / "src")),
        capture_output=True,
        text=True,
        timeout=30,
        check=False,
    )
    assert run.returncode != 0
    assert "digest" in (run.stdout + run.stderr).lower()
    assert not list(output.rglob("reward.json"))


def test_regrade_reports_missing_immutable_image_evidence(tmp_path: Path) -> None:
    root = Path(__file__).resolve().parents[1]
    dataset = tmp_path / "dataset"
    task = dataset / "tasks" / "example"
    task.mkdir(parents=True)
    (task / "task.toml").write_text('[task]\nname = "example"\n[environment]\ndocker_image = "example:latest"\n')
    subprocess.run(["git", "init", "-q", str(dataset)], check=True)
    subprocess.run(["git", "-C", str(dataset), "add", "."], check=True)
    subprocess.run(
        [
            "git",
            "-C",
            str(dataset),
            "-c",
            "user.name=Test",
            "-c",
            "user.email=test@example.invalid",
            "commit",
            "-qm",
            "task",
        ],
        check=True,
    )
    commit = subprocess.check_output(["git", "-C", str(dataset), "rev-parse", "HEAD"], text=True).strip()
    attempt = tmp_path / "attempt"
    agent = attempt / "agent"
    agent.mkdir(parents=True)
    (agent / "model.patch").write_bytes(b"")
    (agent / "aster-result.json").write_text(
        json.dumps({"patch_complete": True, "patch_sha256": hashlib.sha256(b"").hexdigest()})
    )
    (agent / "aster-manifest.json").write_text(
        json.dumps(
            {
                "harbor_context_id": "attempt-1",
                "task": "tasks/example",
                "dataset_commit": commit,
                "task_file_sha256": {},
                "image": "example:latest",
                "image_digest": None,
            }
        )
    )
    (attempt / "result.json").write_text(json.dumps({"id": "attempt-1", "task_name": "example"}))
    output = tmp_path / "regrade"
    run = subprocess.run(
        [
            sys.executable,
            "-m",
            "aster_harness.harbor_regrade",
            "--task",
            str(task),
            "--attempt",
            str(attempt),
            "--output",
            str(output),
        ],
        env=dict(os.environ, PYTHONPATH=str(root / "src")),
        capture_output=True,
        text=True,
        timeout=30,
        check=False,
    )
    assert run.returncode != 0
    assert "immutable image digest" in run.stderr
    assert not output.exists()


@pytest.mark.skipif(not os.getenv("ASTER_HARBOR_REGRADE_ATTEMPT"), reason="real Harbor attempt not configured")
def test_saved_attempt_is_regraded_in_fresh_harbor_environment(tmp_path: Path) -> None:
    root = Path(__file__).resolve().parents[1]
    results = []
    for name in ("regrade", "retry"):
        output = tmp_path / name
        run = subprocess.run(
            [
                sys.executable,
                "-m",
                "aster_harness.harbor_regrade",
                "--task",
                os.environ["ASTER_HARBOR_TEST_TASK"],
                "--attempt",
                os.environ["ASTER_HARBOR_REGRADE_ATTEMPT"],
                "--output",
                str(output),
                "--public-replay",
            ],
            env=dict(os.environ, PYTHONPATH=str(root / "src")),
            capture_output=True,
            text=True,
            timeout=1200,
            check=False,
        )
        assert run.returncode == 0, run.stdout + run.stderr
        evidence = json.loads((output / "regrade.json").read_text())
        assert evidence["status"] == "graded"
        assert evidence["cleanup_confirmed"] is True
        assert evidence["reward"] == 0.0
        assert evidence["replay_network"] == "public"
        results.append(evidence)
    assert results[0]["attempt_id"] == results[1]["attempt_id"]
    assert results[0]["patch_sha256"] == results[1]["patch_sha256"]


@pytest.mark.skipif(not os.getenv("ASTER_HARBOR_REGRADE_ATTEMPT"), reason="real Harbor attempt not configured")
def test_failed_patch_application_is_not_a_task_failure_score(tmp_path: Path) -> None:
    root = Path(__file__).resolve().parents[1]
    attempt = tmp_path / "attempt"
    shutil.copytree(os.environ["ASTER_HARBOR_REGRADE_ATTEMPT"], attempt)
    patch = b"this cannot be applied as a git patch\n"
    (attempt / "agent" / "model.patch").write_bytes(patch)
    status_path = attempt / "agent" / "aster-result.json"
    status = json.loads(status_path.read_text())
    status["patch_sha256"] = hashlib.sha256(patch).hexdigest()
    status_path.write_text(json.dumps(status))
    output = tmp_path / "regrade"
    run = subprocess.run(
        [
            sys.executable,
            "-m",
            "aster_harness.harbor_regrade",
            "--task",
            os.environ["ASTER_HARBOR_TEST_TASK"],
            "--attempt",
            str(attempt),
            "--output",
            str(output),
            "--public-replay",
        ],
        env=dict(os.environ, PYTHONPATH=str(root / "src")),
        capture_output=True,
        text=True,
        timeout=1200,
        check=False,
    )
    assert run.returncode != 0
    evidence = json.loads((output / "regrade.json").read_text())
    assert evidence["status"] == "infrastructure_error" and evidence["reward"] is None
    assert not list(output.rglob("reward.txt"))


@pytest.mark.skipif(not os.getenv("ASTER_HARBOR_REGRADE_ATTEMPT"), reason="real Harbor attempt not configured")
def test_incomplete_but_available_patch_can_be_regraded(tmp_path: Path) -> None:
    root = Path(__file__).resolve().parents[1]
    attempt = tmp_path / "attempt"
    shutil.copytree(os.environ["ASTER_HARBOR_REGRADE_ATTEMPT"], attempt)
    status_path = attempt / "agent" / "aster-result.json"
    status = json.loads(status_path.read_text())
    status["patch_complete"] = False
    status_path.write_text(json.dumps(status))
    output = tmp_path / "regrade"
    run = subprocess.run(
        [
            sys.executable,
            "-m",
            "aster_harness.harbor_regrade",
            "--task",
            os.environ["ASTER_HARBOR_TEST_TASK"],
            "--attempt",
            str(attempt),
            "--output",
            str(output),
            "--public-replay",
        ],
        env=dict(os.environ, PYTHONPATH=str(root / "src")),
        capture_output=True,
        text=True,
        timeout=1200,
        check=False,
    )
    assert run.returncode == 0, run.stdout + run.stderr
    evidence = json.loads((output / "regrade.json").read_text())
    assert evidence["status"] == "graded" and evidence["patch_complete"] is False


@pytest.mark.skipif(not os.getenv("ASTER_HARBOR_REGRADE_ATTEMPT"), reason="real Harbor attempt not configured")
def test_verifier_infrastructure_failure_does_not_create_a_score(tmp_path: Path) -> None:
    root = Path(__file__).resolve().parents[1]
    attempt = tmp_path / "attempt"
    shutil.copytree(os.environ["ASTER_HARBOR_REGRADE_ATTEMPT"], attempt)
    source_task = Path(os.environ["ASTER_HARBOR_TEST_TASK"])
    dataset = tmp_path / "dataset"
    task = dataset / "v2" / "tasks" / source_task.name
    task.parent.mkdir(parents=True)
    shutil.copytree(source_task, task)
    (task / "tests" / "test.sh").write_text("#!/bin/sh\necho verifier infrastructure failure >&2\nexit 42\n")
    subprocess.run(["git", "init", "-q", str(dataset)], check=True)
    subprocess.run(["git", "-C", str(dataset), "add", "."], check=True)
    subprocess.run(
        [
            "git",
            "-C",
            str(dataset),
            "-c",
            "user.name=Test",
            "-c",
            "user.email=test@example.invalid",
            "commit",
            "-qm",
            "synthetic verifier failure",
        ],
        check=True,
    )
    commit = subprocess.check_output(["git", "-C", str(dataset), "rev-parse", "HEAD"], text=True).strip()
    manifest_path = attempt / "agent" / "aster-manifest.json"
    manifest = json.loads(manifest_path.read_text())
    manifest["dataset_commit"] = commit
    manifest["task"] = str(task.relative_to(dataset))
    manifest_path.write_text(json.dumps(manifest))
    output = tmp_path / "regrade"
    run = subprocess.run(
        [
            sys.executable,
            "-m",
            "aster_harness.harbor_regrade",
            "--task",
            str(task),
            "--attempt",
            str(attempt),
            "--output",
            str(output),
            "--public-replay",
        ],
        env=dict(os.environ, PYTHONPATH=str(root / "src")),
        capture_output=True,
        text=True,
        timeout=1200,
        check=False,
    )
    assert run.returncode != 0
    evidence = json.loads((output / "regrade.json").read_text())
    assert evidence["status"] == "infrastructure_error" and evidence["reward"] is None
    assert list(output.rglob("exception.txt"))
