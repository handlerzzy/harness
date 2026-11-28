from __future__ import annotations

import json
import os
import subprocess
import sys
from pathlib import Path

import pytest

from tests.test_sdk import chunk, sse
from tests.test_sdk_tools import call, tool_chunk


@pytest.mark.parametrize("name", ["addition", "even", "maximum", "normalize", "discount"])
def test_packaged_development_replay_runs_to_independent_acceptance(tmp_path: Path, name: str) -> None:
    image = os.environ.get("TASK_DOCKER_IMAGE")
    if not image:
        pytest.skip("TASK_DOCKER_IMAGE required")
    task = Path(__file__).resolve().parents[1] / "evaluation" / "development" / name
    run = subprocess.run(
        [
            sys.executable,
            "-m",
            "aster_harness.evaluation_cli",
            "--task",
            str(task),
            "--output",
            str(tmp_path / "out"),
            "--script",
            str(task / "script.json"),
            "--image",
            image,
        ],
        capture_output=True,
        text=True,
        timeout=40,
    )
    assert run.returncode == 0, run.stdout + run.stderr
    report = json.loads(next((tmp_path / "out").glob("*/evaluation.json")).read_text())
    assert report["task_name"] == name + "-v1"
    assert report["independent_acceptance"]["status"] == "passed"
    assert report["replay"]["status"] == "complete"


@pytest.mark.parametrize("disable_collaboration", [False, True])
def test_scripted_evaluation_cli_saves_a_reproducible_attempt(tmp_path: Path, disable_collaboration: bool) -> None:
    image = os.environ.get("TASK_DOCKER_IMAGE")
    if not image:
        pytest.skip("TASK_DOCKER_IMAGE required")
    fixture = Path(__file__).resolve().parents[1] / "evaluation" / "development" / "addition"
    response = sse(
        tool_chunk(
            call(
                0,
                json.dumps({"path": "calculator.py", "content": "def add(a, b):\n    return a + b\n"}),
                call_id="write",
                name="write",
            ),
            finish="tool_calls",
        )
    )
    script = tmp_path / "script.json"
    script.write_text(
        json.dumps(
            [
                {"agent": "main", "ordinal": 1, "action": "response", "content": response.decode()},
                {
                    "agent": "main",
                    "ordinal": 2,
                    "action": "response",
                    "content": sse(chunk("done", finish="stop")).decode(),
                },
            ]
        )
    )
    result = subprocess.run(
        [
            sys.executable,
            "-m",
            "aster_harness.evaluation_cli",
            "--task",
            str(fixture),
            "--output",
            str(tmp_path / "out"),
            "--script",
            str(script),
            "--image",
            image,
            *(["--no-collaboration"] if disable_collaboration else []),
        ],
        capture_output=True,
        text=True,
        timeout=40,
    )
    assert result.returncode == 0, result.stderr + result.stdout
    reports = list((tmp_path / "out").glob("*/evaluation.json"))
    assert len(reports) == 1
    report = json.loads(reports[0].read_text())
    assert report["independent_acceptance"]["status"] == "passed"
    assert report["mode"] == "script"
    assert report["task_version"] and report["code_version"]
    assert report["budget"]["attempts"] == 2
    assert report["limits"]["collaboration"] is not disable_collaboration
    assert report["replay"]["status"] == "complete"


def test_scripted_evaluation_cli_reports_unused_calls(tmp_path: Path) -> None:
    image = os.environ.get("TASK_DOCKER_IMAGE")
    if not image:
        pytest.skip("TASK_DOCKER_IMAGE required")
    fixture = Path(__file__).resolve().parents[1] / "evaluation" / "development" / "addition"
    script = tmp_path / "script.json"
    script.write_text(
        json.dumps(
            [
                {
                    "agent": "main",
                    "ordinal": 1,
                    "action": "response",
                    "content": sse(chunk("done", finish="stop")).decode(),
                },
                {
                    "agent": "main",
                    "ordinal": 2,
                    "action": "response",
                    "content": sse(chunk("unused", finish="stop")).decode(),
                },
            ]
        )
    )
    result = subprocess.run(
        [
            sys.executable,
            "-m",
            "aster_harness.evaluation_cli",
            "--task",
            str(fixture),
            "--output",
            str(tmp_path / "out"),
            "--script",
            str(script),
            "--image",
            image,
        ],
        capture_output=True,
        text=True,
        timeout=40,
    )
    assert result.returncode == 1
    report = json.loads(next((tmp_path / "out").glob("*/evaluation.json")).read_text())
    assert report["replay"]["status"] == "failed"
    assert "missing" in report["replay"]["reason"]
    assert report["independent_acceptance"]["status"] != "passed"


def test_scripted_exception_records_unknown_usage_and_failure(tmp_path: Path) -> None:
    image = os.environ.get("TASK_DOCKER_IMAGE")
    if not image:
        pytest.skip("TASK_DOCKER_IMAGE required")
    task = Path(__file__).resolve().parents[1] / "evaluation" / "development" / "addition"
    script = tmp_path / "fault.json"
    script.write_text(json.dumps([{"agent": "main", "ordinal": 1, "action": "exception"}]))
    result = subprocess.run(
        [
            sys.executable,
            "-m",
            "aster_harness.evaluation_cli",
            "--task",
            str(task),
            "--output",
            str(tmp_path / "out"),
            "--script",
            str(script),
            "--image",
            image,
            "--max-model-attempts",
            "1",
        ],
        capture_output=True,
        text=True,
        timeout=40,
    )
    assert result.returncode == 1
    report = json.loads(next((tmp_path / "out").glob("*/evaluation.json")).read_text())
    assert report["execution"]["reason"] != "completed"
    assert report["replay"]["status"] == "complete"
    assert report["budget"]["attempts"] == 1
    assert report["budget"]["unknown_attempts"] == 1
    assert report["independent_acceptance"]["status"] != "passed"
