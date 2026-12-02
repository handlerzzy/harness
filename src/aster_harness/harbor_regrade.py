"""Independently regrade one saved Harbor task attempt."""

from __future__ import annotations

import argparse
import hashlib
import io
import json
import os
import re
import subprocess
import sys
import tarfile
import time
import tomllib
from datetime import datetime
from pathlib import Path


def _command(*args: str) -> str:
    result = subprocess.run(args, capture_output=True, text=True, check=False, timeout=30)
    if result.returncode:
        raise ValueError(f"{args[0]} failed: {result.stderr.strip()}")
    return result.stdout.strip()


def _seconds(start: str | None, end: str | None) -> float | None:
    if not start or not end:
        return None
    try:
        seconds = (
            datetime.fromisoformat(end.replace("Z", "+00:00")) - datetime.fromisoformat(start.replace("Z", "+00:00"))
        ).total_seconds()
        return seconds if seconds >= 0 else None
    except (TypeError, ValueError):
        return None


def _regrade(args: argparse.Namespace) -> int:
    agent = args.attempt / "agent"
    patch_path = agent / "model.patch"
    if not patch_path.is_file():
        raise ValueError("saved attempt patch is missing")
    status = json.loads((agent / "aster-result.json").read_text())
    patch = patch_path.read_bytes()
    digest = hashlib.sha256(patch).hexdigest()
    if not isinstance(status.get("patch_complete"), bool) or status.get("patch_sha256") != digest:
        raise ValueError("patch digest or completeness does not match the attempt record")
    manifest = json.loads((agent / "aster-manifest.json").read_text())
    original = json.loads((args.attempt / "result.json").read_text())
    if original.get("id") != manifest.get("harbor_context_id"):
        raise ValueError("attempt identity does not match the manifest")
    task = args.task.resolve(strict=True)
    dataset = Path(_command("git", "-C", str(task), "rev-parse", "--show-toplevel"))
    relative = task.relative_to(dataset)
    if str(relative) != manifest.get("task") or _command("git", "-C", str(task), "rev-parse", "HEAD") != manifest.get(
        "dataset_commit"
    ):
        raise ValueError("task or dataset commit differs from the attempt")
    if _command("git", "-C", str(dataset), "status", "--porcelain", "--untracked-files=all", "--", str(relative)):
        raise ValueError("task files have uncommitted changes")
    for name, expected in manifest["task_file_sha256"].items():
        if hashlib.sha256((task / name).read_bytes()).hexdigest() != expected:
            raise ValueError(f"task file differs from the attempt: {name}")
    task_text = (task / "task.toml").read_text()
    config = tomllib.loads(task_text)
    if original.get("task_name") != config["task"]["name"]:
        raise ValueError("task name differs from the attempt")
    image = config["environment"]["docker_image"]
    if image != manifest.get("image"):
        raise ValueError("task image differs from the attempt")
    image_digest = manifest.get("image_digest")
    if not isinstance(image_digest, str) or not re.fullmatch(r"[^\s@]+@sha256:[0-9a-f]{64}", image_digest):
        raise ValueError("attempt does not identify an immutable image digest")
    output = args.output.resolve()
    if (
        output.exists()
        or output == task
        or task in output.parents
        or output == args.attempt.resolve()
        or args.attempt.resolve() in output.parents
    ):
        raise ValueError("output must be a new directory outside the task and attempt")
    output.mkdir(parents=True)
    archive = subprocess.run(
        ["git", "-C", str(dataset), "archive", "--format=tar", manifest["dataset_commit"], "--", str(relative)],
        capture_output=True,
        check=True,
        timeout=120,
    )
    task_root = output / "dataset"
    task_root.mkdir()
    with tarfile.open(fileobj=io.BytesIO(archive.stdout), mode="r:") as source:
        source.extractall(task_root, filter="data")
    bundle = task_root / relative
    image_line = f'docker_image = "{image}"'
    if task_text.count(image_line) != 1:
        raise ValueError("cannot safely pin task image in task configuration")
    task_text = task_text.replace(image_line, f'docker_image = "{image_digest}"')
    if args.public_replay:
        old = '[agent]\nnetwork_mode = "no-network"'
        if task_text.count(old) != 1:
            raise ValueError("cannot safely enable public replay for this task")
        task_text = task_text.replace(old, '[agent]\nnetwork_mode = "public"')
    (bundle / "task.toml").write_text(task_text)
    saved_patch = output / "model.patch"
    saved_patch.write_bytes(patch)
    (output / "original-result.json").write_text(json.dumps(original, indent=2))
    (output / "original-agent-result.json").write_text(json.dumps(status, indent=2))
    (output / "original-manifest.json").write_text(json.dumps(manifest, indent=2))
    project = Path(__file__).resolve().parents[2]
    env = os.environ.copy()
    env.pop("ASTER_API_KEY", None)
    env["PYTHONPATH"] = str(project / "evaluation" / "harbor") + os.pathsep + env.get("PYTHONPATH", "")
    command = [
        "harbor",
        "run",
        "-p",
        str(bundle),
        "-e",
        "docker",
        "-n",
        "1",
        "-a",
        "regrade_agent:RegradeAgent",
        "-m",
        "replay",
        "--ak",
        f"patch_path={saved_patch}",
        "--ak",
        f"patch_sha256={digest}",
        "-o",
        str(output / "jobs"),
        "--job-name",
        "regrade",
        "-y",
    ]
    started = time.monotonic()
    evidence = {
        "status": "infrastructure_error",
        "attempt_id": original["id"],
        "task_name": original["task_name"],
        "dataset_commit": manifest["dataset_commit"],
        "source_sha256": manifest["source_sha256"],
        "image_digest": image_digest,
        "patch_sha256": digest,
        "patch_complete": status["patch_complete"],
        "reward": None,
        "failure_cause": "unknown",
        "cleanup_confirmed": False,
        "replay_network": "public" if args.public_replay else "task policy",
        "original_local_verification": status.get("verification"),
    }
    timeout = (
        float(config.get("agent", {}).get("timeout_sec", 3000))
        + float(config.get("verifier", {}).get("timeout_sec", 3000))
        + float(config.get("environment", {}).get("build_timeout_sec", 1800))
        + 600
    )
    try:
        proc = subprocess.run(command, env=env, capture_output=True, text=True, check=False, timeout=timeout)
        (output / "harbor-stdout.txt").write_text(proc.stdout)
        (output / "harbor-stderr.txt").write_text(proc.stderr)
    except (OSError, subprocess.TimeoutExpired) as exc:
        evidence["error"] = type(exc).__name__ + ": " + str(exc)
        evidence["duration_sec"] = time.monotonic() - started
        (output / "regrade.json").write_text(json.dumps(evidence, indent=2))
        return 2
    trials = list((output / "jobs" / "regrade").glob("*/result.json"))
    if len(trials) == 1:
        result = json.loads(trials[0].read_text())
        trial_name = result.get("trial_name")
        if isinstance(trial_name, str) and trial_name:
            project_name = re.sub(r"[^a-z0-9_-]", "-", (trial_name + "__env").lower())
            if not re.match(r"^[a-z0-9]", project_name):
                project_name = "0" + project_name
            try:
                label = "label=com.docker.compose.project=" + project_name
                evidence["cleanup_confirmed"] = not any(
                    _command("docker", kind, "ls", "-q", "--filter", label)
                    if kind != "container"
                    else _command("docker", "ps", "-aq", "--filter", label)
                    for kind in ("container", "network", "volume")
                )
            except (OSError, ValueError, subprocess.SubprocessError):
                pass
        replay_file = trials[0].parent / "agent" / "replay.json"
        replay = json.loads(replay_file.read_text()) if replay_file.is_file() else {}
        verifier = result.get("verifier_result") or {}
        reward = (verifier.get("rewards") or {}).get("reward")
        if (
            proc.returncode == 0
            and result.get("exception_info") is None
            and replay.get("patch_sha256") == digest
            and replay.get("applied") is True
            and reward in (0.0, 1.0)
        ):
            verifier_dir = trials[0].parent / "verifier"
            summary = verifier_dir / "test-stdout.txt"
            expected = "RESULT: PASSED" if reward == 1.0 else "RESULT: FAILED"
            if (
                summary.is_file()
                and expected in summary.read_text(errors="replace")
                and (verifier_dir / "output.json").is_file()
            ):
                evidence["status"] = "graded" if evidence["cleanup_confirmed"] else "graded_cleanup_unconfirmed"
                evidence["reward"] = reward
            else:
                evidence["status"] = "evidence_insufficient"
        timings = {}
        for name in ("environment_setup", "agent_setup", "agent_execution", "verifier"):
            phase = result.get(name) or {}
            timings[name] = _seconds(phase.get("started_at"), phase.get("finished_at"))
        timings["cleanup"] = _seconds((result.get("verifier") or {}).get("finished_at"), result.get("finished_at"))
        evidence["phase_seconds"] = timings
        old_reward = ((original.get("verifier_result") or {}).get("rewards") or {}).get("reward")
        evidence["comparison"] = {
            "original_reward": old_reward,
            "regrade_reward": evidence["reward"],
            "same": old_reward == evidence["reward"]
            if old_reward is not None and evidence["reward"] is not None
            else None,
        }
    evidence["duration_sec"] = time.monotonic() - started
    (output / "regrade.json").write_text(json.dumps(evidence, indent=2))
    return 0 if evidence["status"] == "graded" else 2


def main() -> int:
    parser = argparse.ArgumentParser(description="Regrade a saved Harbor attempt")
    parser.add_argument("--task", type=Path, required=True)
    parser.add_argument("--attempt", type=Path, required=True)
    parser.add_argument("--output", type=Path, required=True)
    parser.add_argument(
        "--public-replay",
        action="store_true",
        help="allow public network during patch replay; records a protocol deviation",
    )
    args = parser.parse_args()
    try:
        return _regrade(args)
    except (OSError, ValueError, KeyError, TypeError, subprocess.SubprocessError) as exc:
        print(f"Regrade failed: {exc}", file=sys.stderr)
        return 2


if __name__ == "__main__":
    raise SystemExit(main())
