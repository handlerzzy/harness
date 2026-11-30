from pathlib import Path

import pytest

from aster_harness.repository_task import TaskConfig, start_task


async def test_task_rejects_missing_repository_before_contacting_model(tmp_path: Path) -> None:
    config = TaskConfig(
        repository=tmp_path / "missing",
        storage_dir=tmp_path / "tasks",
        image="python:3.12.11-slim-bookworm",
        goal="Inspect the repository",
        api_key="unused",
        base_url="https://example.invalid/v1",
        model_id="test",
        context_window=4096,
        max_tokens=128,
    )
    with pytest.raises(ValueError, match="repository"):
        await start_task(config)
