"""Opt-in live acceptance; uses the same task example a developer runs."""

from __future__ import annotations

import asyncio
import json
import os
import sys
from pathlib import Path

import pytest

SCRIPT = Path(__file__).resolve().parents[1] / "examples" / "coding_task.py"


@pytest.mark.live
async def test_live_coding_task(tmp_path: Path) -> None:
    report_path = Path(os.environ.get("MODEL_ACCEPTANCE_REPORT", str(tmp_path / "live-report.json")))
    report_path = await asyncio.to_thread(report_path.resolve)
    process = await asyncio.create_subprocess_exec(
        sys.executable, str(SCRIPT), "--cwd", str(tmp_path / "project"), "--report", str(report_path)
    )
    try:
        await asyncio.wait_for(process.wait(), 400)
    finally:
        if process.returncode is None:
            process.kill()
            await process.wait()
    report = json.loads(await asyncio.to_thread(report_path.read_text))
    print(f"Live acceptance report: {report_path}")
    if report["status"] == "not-run":
        pytest.skip(report["reason"])
    assert process.returncode == 0, report
    assert report["status"] == "passed"
    assert report["validation_exit_code"] == 0
    assert report["session_reopened"] is True
